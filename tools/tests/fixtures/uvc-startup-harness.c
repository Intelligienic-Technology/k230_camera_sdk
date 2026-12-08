/* Run the actual package C, replacing only encoder/camera and USB ioctls. */
#include <assert.h>
#include <stdatomic.h>
#include <pthread.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/eventfd.h>
#include "uvc-startup-ffmpeg.h"
#undef _DEFAULT_SOURCE
#include "lib/events.c"
#include "lib/video-buffers.c"
#include "lib/video-source.c"
static FILE *open_camera_profile(const char *path, const char *mode);
#define fopen open_camera_profile
#include "lib/vpu-source.c"
#undef fopen
#include "lib/stream.c"
#include "lib/uvc.c"

static pthread_t main_thread;
static struct v4l2_device sink;
static struct events event_loop;
static struct uvc_stream *stream;
static struct video_source *source;
static int qbuf_count, empty_count, stream_on_count, stream_off_count;
static int queue_error, stream_error, complete_index = -1;
static unsigned int lengths[128];
static int64_t timestamps[128];
static int owned[2];
static atomic_int packet_objects;
static pthread_mutex_t camera_mutex = PTHREAD_MUTEX_INITIALIZER;
static int camera_sizes[128], camera_head, camera_tail;
static int64_t camera_times[128];
static int use_gc2093_profile, negotiated_gc2093_fps;
static _Thread_local int64_t capture_time = 1000000, encoded_pts;
static _Thread_local int encoded_size, encoded_ready;
static atomic_int reads, produced, eagain_reads;
static int send_error, receive_wedged;
static atomic_int receive_entered;
#ifdef VPU_PACKET_EXTRA_MAX
static int metadata_test;
static int64_t metadata_pts;
static const uint8_t app15[] = { 0xff, 0xef, 0, 4, 'A', 'I' };

static void metadata_frame(void *context, uint8_t *y, uint8_t *uv,
                           unsigned int width, unsigned int height, int64_t pts)
{
    assert(context == &metadata_pts);
    assert(!pthread_equal(pthread_self(), main_thread));
    assert(width == 1920 && height == 1080 && uv == y + width * height);
    y[0] = 0xa5;
    metadata_pts = pts;
}

static size_t metadata_extra(void *context, int64_t pts, uint8_t *extra)
{
    assert(context == &metadata_pts);
    assert(!pthread_equal(pthread_self(), main_thread));
    assert(pts == metadata_pts);
    memcpy(extra, app15, sizeof(app15));
    return sizeof(app15);
}

static size_t metadata_copy(uint8_t *dst, size_t capacity, const uint8_t *jpeg,
                            size_t size, const uint8_t *extra, size_t extra_size)
{
    assert(pthread_equal(pthread_self(), main_thread));
    assert(extra_size == sizeof(app15) && !memcmp(extra, app15, extra_size));
    if (size + extra_size > capacity)
        return 0;
    memcpy(dst, jpeg, 2);
    memcpy(dst + 2, extra, extra_size);
    memcpy(dst + 2 + extra_size, jpeg + 2, size - 2);
    return size + extra_size;
}

static const struct vpu_source_hooks metadata_hooks = {
    .frame = metadata_frame,
    .packet_extra = metadata_extra,
    .copy_packet = metadata_copy,
};
#endif

static void on_main(void) { assert(pthread_equal(pthread_self(), main_thread)); }
static long long milliseconds(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return now.tv_sec * 1000LL + now.tv_nsec / 1000000;
}
static void provide_timed_frame(int size, int64_t timestamp)
{
    pthread_mutex_lock(&camera_mutex);
    assert(camera_tail < 128);
    camera_times[camera_tail] = timestamp;
    camera_sizes[camera_tail++] = size;
    pthread_mutex_unlock(&camera_mutex);
}
static void provide_frame(int size) { provide_timed_frame(size, 0); }

static FILE *open_camera_profile(const char *path, const char *mode)
{
    assert(!strcmp(path, "/etc/vvcam/uvc-profile"));
    assert(!strcmp(mode, "r"));
    if (!use_gc2093_profile) return NULL;
    FILE *file = tmpfile();
    assert(file && fputs("gc2093\n", file) >= 0);
    rewind(file);
    return file;
}
int64_t av_gettime_relative(void)
{
    struct timespec now;
    if (use_gc2093_profile) return capture_time;
    assert(clock_gettime(CLOCK_MONOTONIC, &now) == 0);
    return now.tv_sec * 1000000LL + now.tv_nsec / 1000;
}

void avdevice_register_all(void) {}
AVInputFormat *av_find_input_format(const char *name)
{ static AVInputFormat format; return &format; }
int av_dict_set(AVDictionary **dict, const char *key, const char *value, int flags)
{
    if (!*dict) {
        *dict = calloc(1, sizeof(**dict));
        assert(*dict);
    }
    if (!strcmp(key, "fflags"))
        (*dict)->fflags = value;
    else if (!strcmp(key, "framerate"))
        (*dict)->framerate = atoi(value);
    else if (!strcmp(key, "video_size"))
        assert(sscanf(value, "%dx%d", &(*dict)->width, &(*dict)->height) == 2);
    return 0;
}
int av_dict_set_int(AVDictionary **dict, const char *key, int64_t value, int flags)
{ return 0; }
void av_dict_free(AVDictionary **dict) { free(*dict); *dict = NULL; }
AVFormatContext *avformat_alloc_context(void) { return calloc(1, sizeof(AVFormatContext)); }
int avformat_open_input(AVFormatContext **ctx, const char *device,
                        AVInputFormat *format, AVDictionary **options)
{
    if (!*ctx) *ctx = avformat_alloc_context();
#if !LEGACY_STARTUP
    assert(!pthread_equal(pthread_self(), main_thread));
    /* FFmpeg applies dictionary flags before calling the demuxer header.
     * An unprefixed fflags value replaces flags set directly on context. */
    if (*options && (*options)->fflags && (*options)->fflags[0] != '+')
        (*ctx)->flags = 0;
    assert((*ctx)->flags & AVFMT_FLAG_NONBLOCK);
    assert(*options && (*options)->framerate == (use_gc2093_profile ? 0 : 30));
#endif
    (*ctx)->nb_streams = 1;
    (*ctx)->streams = calloc(1, sizeof(AVStream *));
    (*ctx)->streams[0] = calloc(1, sizeof(AVStream));
    AVCodecParameters *params = calloc(1, sizeof(*params));
    params->width = (*options)->width;
    params->height = (*options)->height;
    params->format = AV_PIX_FMT_NV12;
    (*ctx)->streams[0]->codecpar = params;
    return 0;
}
int avformat_find_stream_info(AVFormatContext *ctx, void *options) { return 0; }
void avformat_close_input(AVFormatContext **ctx)
{
    if (!*ctx) return;
    free((*ctx)->streams[0]->codecpar);
    free((*ctx)->streams[0]); free((*ctx)->streams); free(*ctx); *ctx = NULL;
}
const AVCodec *avcodec_find_encoder_by_name(const char *name)
{ static AVCodec codec; return &codec; }
AVCodecContext *avcodec_alloc_context3(const AVCodec *codec)
{ return calloc(1, sizeof(AVCodecContext)); }
int avcodec_open2(AVCodecContext *ctx, const AVCodec *codec, AVDictionary **options)
{
#if !LEGACY_STARTUP
    assert(!pthread_equal(pthread_self(), main_thread));
    assert(ctx->time_base.num == 1 && ctx->time_base.den == AV_TIME_BASE);
    assert(ctx->framerate.num == negotiated_gc2093_fps);
#endif
    return 0;
}
void avcodec_free_context(AVCodecContext **ctx) { free(*ctx); *ctx = NULL; }
AVFrame *av_frame_alloc(void) { return calloc(1, sizeof(AVFrame)); }
int av_frame_get_buffer(AVFrame *frame, int alignment) { return 0; }
void av_frame_free(AVFrame **frame) { free(*frame); *frame = NULL; }
AVPacket *av_packet_alloc(void)
{
    atomic_fetch_add(&packet_objects, 1);
    return calloc(1, sizeof(AVPacket));
}
void av_packet_free(AVPacket **packet)
{
    if (!*packet) return;
    free((*packet)->data); free(*packet); *packet = NULL;
    atomic_fetch_sub(&packet_objects, 1);
}
void av_packet_move_ref(AVPacket *dest, AVPacket *packet)
{ *dest = *packet; memset(packet, 0, sizeof(*packet)); }
void av_packet_unref(AVPacket *packet)
{ free(packet->data); memset(packet, 0, sizeof(*packet)); }
int av_read_frame(AVFormatContext *ctx, AVPacket *packet)
{
    for (;;) {
#if LEGACY_STARTUP
        if (ctx->interrupt_callback.callback &&
            ctx->interrupt_callback.callback(ctx->interrupt_callback.opaque))
            return -EINTR;
#endif
        pthread_mutex_lock(&camera_mutex);
        if (camera_head < camera_tail) {
            capture_time = camera_times[camera_head];
            encoded_size = camera_sizes[camera_head++];
            pthread_mutex_unlock(&camera_mutex);
            AVCodecParameters *params = ctx->streams[0]->codecpar;
            packet->size = params->width * params->height * 3 / 2;
            packet->data = calloc(1, packet->size);
            assert(packet->data);
            atomic_fetch_add(&reads, 1);
            return 0;
        }
        pthread_mutex_unlock(&camera_mutex);
#if !LEGACY_STARTUP
        /* Match the vendor V4L2 demuxer: nonblocking DQBUF immediately
         * reports EAGAIN while capture has no completed frame. */
        atomic_fetch_add(&eagain_reads, 1);
        return -EAGAIN;
#else
        usleep(1000);
#endif
    }
}
int avcodec_send_frame(AVCodecContext *ctx, AVFrame *frame)
{
    if (send_error) return -EIO;
#ifdef VPU_PACKET_EXTRA_MAX
    if (metadata_test) assert(frame->data[0][0] == 0xa5);
#endif
    encoded_pts = frame->pts;
    encoded_ready = 1;
    return 0;
}
int avcodec_receive_packet(AVCodecContext *ctx, AVPacket *packet)
{
    if (!encoded_ready) return -EAGAIN;
    if (receive_wedged) {
        /* Vendor encoder poll(-1) can ignore camera nonblock and stop flags. */
        atomic_store(&receive_entered, 1);
        for (;;) usleep(10000);
    }
    encoded_ready = 0;
    packet->size = encoded_size;
    packet->data = malloc(encoded_size > 0 ? encoded_size : 1);
    memset(packet->data, 0x5a, encoded_size > 0 ? encoded_size : 1);
    if (encoded_size >= 4) {
        packet->data[0] = 0xff; packet->data[1] = 0xd8;
        packet->data[encoded_size - 2] = 0xff;
        packet->data[encoded_size - 1] = 0xd9;
    }
    packet->pts = use_gc2093_profile ? encoded_pts : 1234567;
    atomic_fetch_add(&produced, 1);
    return 0;
}

struct v4l2_device *v4l2_open(const char *name) { return &sink; }
void v4l2_close(struct v4l2_device *dev)
{ events_unwatch_fd(&event_loop, dev->fd, EVENT_EXCEPTION); }
int v4l2_set_format(struct v4l2_device *dev, struct v4l2_pix_format *format)
{ return 0; }
int v4l2_alloc_buffers(struct v4l2_device *dev, enum v4l2_memory mem, unsigned int count)
{
    on_main(); assert(count == 2); assert(!dev->buffers.nbufs);
    dev->buffers.nbufs = count;
    dev->buffers.buffers = calloc(count, sizeof(struct video_buffer));
    for (unsigned int i = 0; i < count; i++) {
        dev->buffers.buffers[i].index = i;
        dev->buffers.buffers[i].size = 128;
        dev->buffers.buffers[i].mem = calloc(1, 128);
    }
    return 0;
}
int v4l2_free_buffers(struct v4l2_device *dev)
{
    on_main();
    for (unsigned int i = 0; i < dev->buffers.nbufs; i++) free(dev->buffers.buffers[i].mem);
    free(dev->buffers.buffers); memset(&dev->buffers, 0, sizeof(dev->buffers));
    memset(owned, 0, sizeof(owned)); complete_index = -1;
    return 0;
}
int v4l2_mmap_buffers(struct v4l2_device *dev) { on_main(); return 0; }
int v4l2_import_buffers(struct v4l2_device *dev, const struct video_buffer_set *buffers)
{ assert(0); return -EINVAL; }
int v4l2_queue_buffer(struct v4l2_device *dev, struct video_buffer *buf)
{
    on_main();
    assert(buf->index < 2); assert(!owned[buf->index]);
    if (queue_error) return -EIO;
    owned[buf->index] = 1;
    timestamps[qbuf_count] = buf->timestamp.tv_sec * 1000000LL + buf->timestamp.tv_usec;
    lengths[qbuf_count++] = buf->bytesused;
    if (!buf->bytesused) empty_count++;
#if !LEGACY_STARTUP
    assert(buf->bytesused > 0 && buf->bytesused <= buf->size);
    unsigned char *jpeg = buf->mem;
    assert(jpeg[0] == 0xff && jpeg[1] == 0xd8);
    assert(jpeg[buf->bytesused - 2] == 0xff && jpeg[buf->bytesused - 1] == 0xd9);
    unsigned int body = 2;
#ifdef VPU_PACKET_EXTRA_MAX
    if (metadata_test && qbuf_count == 1) {
        assert(!memcmp(jpeg + body, app15, sizeof(app15)));
        body += sizeof(app15);
    }
#endif
    for (unsigned int i = body; i + 2 < buf->bytesused; i++) assert(jpeg[i] == 0x5a);
    if (!use_gc2093_profile)
        assert(buf->timestamp.tv_sec == 1 && buf->timestamp.tv_usec == 234567);
#endif
    return 0;
}
int v4l2_dequeue_buffer(struct v4l2_device *dev, struct video_buffer *buf)
{
    on_main();
    if (complete_index < 0) return -EAGAIN;
    int index = complete_index; complete_index = -1;
    assert(owned[index]); owned[index] = 0;
    *buf = dev->buffers.buffers[index];
    return 0;
}
int v4l2_stream_on(struct v4l2_device *dev)
{
    on_main(); stream_on_count++;
    assert(qbuf_count >= 2);
    return stream_error ? -EIO : 0;
}
int v4l2_stream_off(struct v4l2_device *dev)
{ on_main(); stream_off_count++; return 0; }

/* Use production events_dispatch with real source/timer readability. V4L2
 * writable readiness is controlled by the mocked device completion state. */
static void pump_once(void)
{
    fd_set readfds = event_loop.rfds, writefds = event_loop.wfds;
    fd_set exceptfds = event_loop.efds;
    if (complete_index < 0) FD_CLR(sink.fd, &writefds);
    struct timeval timeout = { .tv_usec = 2000 };
    int result = select(event_loop.maxfd + 1, &readfds, &writefds, &exceptfds, &timeout);
    assert(result >= 0);
    if (result) events_dispatch(&event_loop, &readfds, &writefds, &exceptfds);
}
static void pump_for(int duration)
{
    long long until = milliseconds() + duration;
    do { pump_once(); } while (milliseconds() < until && !event_loop.done);
}
static void wait_qbuf(int expected)
{
    long long until = milliseconds() + 1000;
    while (qbuf_count < expected && !event_loop.done && milliseconds() < until) pump_once();
    assert(qbuf_count == expected);
}
static void wait_produced(int expected)
{
    long long until = milliseconds() + 1000;
    while (atomic_load(&produced) < expected && milliseconds() < until) usleep(1000);
    assert(atomic_load(&produced) >= expected);
}

#ifdef VPU_PACKET_EXTRA_MAX
static long long remaining_stream_timer_ms(void)
{
    struct itimerspec timer;
    assert(timerfd_gettime(stream->startup_fd, &timer) == 0);
    return timer.it_value.tv_sec * 1000LL + timer.it_value.tv_nsec / 1000000;
}

static void arm_short_stream_timer(long nanoseconds)
{
    struct itimerspec timer = { .it_value.tv_nsec = nanoseconds };
    assert(timerfd_settime(stream->startup_fd, 0, &timer, NULL) == 0);
}

static void verify_progress_timer(int watched, int stop_stream)
{
    long long remaining = remaining_stream_timer_ms();
    assert(remaining > 9000 && remaining <= 10000);
    provide_frame(31);
    wait_qbuf(1);
    assert(!stream_on_count && remaining_stream_timer_ms() > 8000);
    provide_frame(47);
    wait_qbuf(2);
    assert(stream_on_count == 1);

    remaining = remaining_stream_timer_ms();
    if (watched) {
        assert(remaining > 2000 && remaining <= 3000);
        /* Move the deadline near enough to distinguish a USB completion's
         * refresh without introducing a real multi-second wait. */
        arm_short_stream_timer(900000000);
    } else {
        assert(!remaining);
    }
    complete_index = 0;
    pump_once();
    assert(complete_index == -1 && !event_loop.done);
    remaining = remaining_stream_timer_ms();
    if (!watched) {
        assert(!remaining);
        return;
    }
    assert(remaining > 2000 && remaining <= 3000);

    if (stop_stream) {
        /* Leave a progress expiration waiting on the event loop at stop. */
        arm_short_stream_timer(1);
        uvc_stream_enable(stream, 0);
        assert(!remaining_stream_timer_ms() && stream_off_count == 1);
        pump_for(20);
        assert(!event_loop.done);
        uvc_stream_enable(stream, 1);
        remaining = remaining_stream_timer_ms();
        assert(remaining > 9000 && remaining <= 10000);
    } else {
        arm_short_stream_timer(10000000);
        pump_for(100);
        assert(event_loop.done && stream->vpu_failed && qbuf_count == 2);
    }
}
#endif

#define GC2093_FAST_FRAME_INTERVAL 166666U

static void setup(void)
{
    static unsigned int gc2093_intervals[] = { GC2093_FAST_FRAME_INTERVAL, 333333 };
    static unsigned int legacy_intervals[] = { 333333 };
    static struct uvc_function_config_frame frames[] = {
        { .index = 1, .width = 1920, .height = 1080,
          .num_intervals = 2, .intervals = gc2093_intervals },
        { .index = 2, .width = 1280, .height = 720,
          .num_intervals = 2, .intervals = gc2093_intervals },
        { .index = 3, .width = 640, .height = 360,
          .num_intervals = 2, .intervals = gc2093_intervals },
    };
    static struct uvc_function_config_format format = {
        .index = 1, .fcc = V4L2_PIX_FMT_MJPEG, .num_frames = 3, .frames = frames,
    };
    static struct uvc_function_config config = {
        .streaming = { .num_formats = 1, .formats = &format },
    };

    if (!use_gc2093_profile) {
        frames[0] = (struct uvc_function_config_frame){
            .index = 1, .width = 8, .height = 8, .num_intervals = 1,
            .intervals = legacy_intervals,
        };
        format.num_frames = 1;
    }
    main_thread = pthread_self();
    sink.fd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC); assert(sink.fd >= 0);
    events_init(&event_loop);
    source = vpu_source_create("host-camera"); assert(source);
    vpu_source_init(source, &event_loop);
    stream = uvc_stream_new("host-usb"); assert(stream);
    uvc_stream_set_event_handler(stream, &event_loop);
#ifdef VPU_PACKET_EXTRA_MAX
    if (metadata_test)
        uvc_stream_set_mjpeg_overhead(stream, VPU_PACKET_EXTRA_MAX);
#endif
    uvc_stream_set_video_source(stream, source);
    uvc_stream_init_uvc(stream, &config);
    if (!use_gc2093_profile) {
        struct v4l2_pix_format pixfmt = { .width = 8, .height = 8,
                                         .pixelformat = V4L2_PIX_FMT_MJPEG };
        assert(uvc_stream_set_format(stream, &pixfmt) == 0);
    }
}
static void teardown(void)
{
    uvc_stream_enable(stream, 0);
    uvc_stream_delete(stream);
    video_source_destroy(source);
    assert(!sink.buffers.nbufs);
    assert(atomic_load(&packet_objects) == 0);
    assert(list_empty(&event_loop.events));
    events_cleanup(&event_loop); close(sink.fd);
}

#if !LEGACY_STARTUP
static void commit_mode(unsigned int frame, unsigned int interval)
{
    const struct uvc_streaming_control ctrl = {
        .bFormatIndex = 1, .bFrameIndex = frame, .dwFrameInterval = interval,
    };
    struct uvc_request_data data = { .length = sizeof(ctrl) };
    memcpy(data.data, &ctrl, sizeof(ctrl));
    stream->uvc->control = UVC_VS_COMMIT_CONTROL;
    uvc_events_process_data(stream->uvc, &data);
}

static void verify_gc2093_frames(void)
{
    provide_timed_frame(31, 1234000);
    provide_timed_frame(47, 1249000);
    if (negotiated_gc2093_fps == 60) {
        wait_qbuf(2);
        assert(lengths[0] == 31 && lengths[1] == 47);
        assert(timestamps[0] == 1234000 && timestamps[1] == 1249000);
        unsigned int frame = stream->uvc->commit.bFrameIndex;
        commit_mode(frame == 1 ? 2 : 1, 333333);
        assert(stream->uvc->commit.bFrameIndex == frame);
        assert(stream->uvc->commit.dwFrameInterval == GC2093_FAST_FRAME_INTERVAL);
        return;
    }

    provide_timed_frame(63, 1265900);
    provide_timed_frame(71, 1282000);
    provide_timed_frame(79, 1400000);
    provide_timed_frame(87, 1401000);
    provide_timed_frame(95, 1432000);
    provide_timed_frame(99, 1457333);
    provide_timed_frame(103, 1473000);
    wait_qbuf(2);
    complete_index = 0;
    wait_qbuf(3);
    complete_index = 1;
    wait_qbuf(4);
    complete_index = 0;
    wait_qbuf(5);
    assert(atomic_load(&reads) == 9 && atomic_load(&produced) == 5);
    assert(lengths[0] == 31 && lengths[1] == 63 && lengths[2] == 79);
    assert(lengths[3] == 95 && lengths[4] == 103);
    assert(timestamps[0] == 1234000 && timestamps[1] == 1265900);
    assert(timestamps[2] == 1400000 && timestamps[3] == 1432000 && timestamps[4] == 1473000);
}
#endif

#ifdef UVC_AI_CONTROL_SIZE
static void exchange_control(void *context, const uint8_t request[60], uint8_t reply[60])
{
    unsigned int *calls = context;
    ++*calls;
    memcpy(reply, request, 60);
    reply[59] = 0x5a;
}

static void verify_ai_control(void)
{
    struct usb_ctrlrequest req = {
        .bRequestType = USB_DIR_IN | USB_TYPE_CLASS | USB_RECIP_INTERFACE,
        .wIndex = 4 << 8, .wValue = 1 << 8, .bRequest = UVC_GET_LEN, .wLength = 2,
    };
    struct uvc_request_data resp = { .length = -EL2HLT };
    struct uvc_request_data data = { .length = 60, .data = { 1, 3 } };
    unsigned int calls = 0;
    uvc_events_process_setup(stream->uvc, &req, &resp);
    assert(resp.length < 0);
    uvc_stream_set_ai_control(stream, exchange_control, &calls);
    uvc_events_process_setup(stream->uvc, &req, &resp);
    assert(resp.length == 2 && resp.data[0] == 60 && resp.data[1] == 0);
    req.bRequest = UVC_GET_INFO;
    req.wLength = 1;
    uvc_events_process_setup(stream->uvc, &req, &resp);
    assert(resp.length == 1 && resp.data[0] == 3);

    req.bRequestType &= ~USB_DIR_IN;
    req.bRequest = UVC_SET_CUR;
    req.wLength = 60;
    uvc_events_process_setup(stream->uvc, &req, &resp);
    assert(resp.length == 60);
    uvc_events_process_data(stream->uvc, &data);
    assert(calls == 2);
    req.bRequestType |= USB_DIR_IN;
    req.bRequest = UVC_GET_CUR;
    uvc_events_process_setup(stream->uvc, &req, &resp);
    assert(resp.length == 60 && resp.data[1] == 3 && resp.data[59] == 0x5a);
    assert(!stream->uvc->commit_applied);

    req.bRequestType &= ~USB_DIR_IN;
    req.bRequest = UVC_SET_CUR;
    req.wLength = 59;
    resp.length = -EL2HLT;
    uvc_events_process_setup(stream->uvc, &req, &resp);
    assert(resp.length < 0 && !stream->uvc->ai_set_pending);
    req.wLength = 60;
    req.wValue = 2 << 8;
    uvc_events_process_setup(stream->uvc, &req, &resp);
    assert(resp.length < 0 && !stream->uvc->ai_set_pending);
    req.wValue = 1 << 8;
    uvc_events_process_setup(stream->uvc, &req, &resp);
    data.length = 59;
    uvc_events_process_data(stream->uvc, &data);
    assert(calls == 2 && !stream->uvc->ai_set_pending);
}
#endif

int main(int argc, char **argv)
{
    assert(argc == 2);
    const char *scenario = argv[1];
    use_gc2093_profile = !strncmp(scenario, "gc2093-", 7);
#ifdef VPU_PACKET_EXTRA_MAX
    metadata_test = !strcmp(scenario, "gc2093-metadata");
#endif
    setup();
#ifdef UVC_AI_CONTROL_SIZE
    if (!strcmp(scenario, "ai-control")) {
        verify_ai_control();
        teardown();
        return 0;
    }
#endif
#if LEGACY_STARTUP
    /* Keep the legacy worker's FFmpeg boundary interruptible for teardown;
     * the QBUF regression itself runs entirely unchanged production code. */
    struct vpu_source *vpu = to_vpu_source(source);
    uvc_stream_enable(stream, 1);
    assert(qbuf_count == 2 && empty_count == 2 && stream_on_count == 1);
    vpu->fmt_ctx->interrupt_callback.callback = NULL;
    /* Old stream_off cannot interrupt read_frame; one host frame releases it. */
    vpu->stop_flag = 1; provide_frame(32);
    teardown();
#else
    if (!strcmp(scenario, "queue-error")) queue_error = 1;
    if (!strcmp(scenario, "stream-error")) stream_error = 1;
    if (!strcmp(scenario, "encoder-error")) send_error = 1;
    if (!strcmp(scenario, "wedged-encoder")) receive_wedged = 1;
    if (use_gc2093_profile) {
        unsigned int frame = 1;
        unsigned int interval = GC2093_FAST_FRAME_INTERVAL;
        if (strcmp(scenario, "gc2093-default") && strcmp(scenario, "gc2093-metadata")) {
            unsigned int height;
            unsigned int fps;
            assert(sscanf(scenario, "gc2093-%up%u", &height, &fps) == 2);
            assert(height == 1080 || height == 720 || height == 360);
            assert(fps == 60 || fps == 30);
            frame = height == 1080 ? 1 : height == 720 ? 2 : 3;
            interval = fps == 60 ? GC2093_FAST_FRAME_INTERVAL : 333333;
            commit_mode(frame, interval);
        }
        negotiated_gc2093_fps = interval == GC2093_FAST_FRAME_INTERVAL ? 60 : 30;
        assert(stream->uvc->commit.bFrameIndex == frame);
        assert(stream->uvc->commit.dwFrameInterval == interval);
    }
#ifdef VPU_PACKET_EXTRA_MAX
    if (metadata_test) {
        assert(stream->uvc->commit.dwMaxVideoFrameSize == 1920 * 1080 * 2 + VPU_PACKET_EXTRA_MAX);
        vpu_source_set_hooks(source, &metadata_hooks, &metadata_pts);
    }
    const int progress_test = !strncmp(scenario, "progress-", 9);
    if (progress_test)
        uvc_stream_watch_progress(stream);
#endif
    uvc_stream_enable(stream, 1);
    assert(qbuf_count == 0 && stream_on_count == 0);
    struct vpu_source *vpu = to_vpu_source(source);
    if (use_gc2093_profile) {
        unsigned int frame = stream->uvc->commit.bFrameIndex;
        assert(vpu->set_width == (frame == 1 ? 1920 : frame == 2 ? 1280 : 640));
        assert(vpu->set_height == (frame == 1 ? 1080 : frame == 2 ? 720 : 360));
        assert(vpu->frame_rate == negotiated_gc2093_fps);
#ifdef VPU_PACKET_EXTRA_MAX
        if (metadata_test) {
            provide_timed_frame(31, 1234000);
            provide_timed_frame(127, 1249000);
            wait_qbuf(2);
            assert(lengths[0] == 31 + sizeof(app15) && lengths[1] == 127);
            assert(timestamps[0] == 1234000 && timestamps[1] == 1249000);
        } else
#endif
            verify_gc2093_frames();
#ifdef VPU_PACKET_EXTRA_MAX
    } else if (progress_test || !strcmp(scenario, "legacy-no-progress")) {
        verify_progress_timer(progress_test, !strcmp(scenario, "progress-streamoff"));
#endif
    } else if (!strcmp(scenario, "wedged-encoder")) {
        provide_frame(32);
        long long until = milliseconds() + 1000;
        while (!atomic_load(&receive_entered) && milliseconds() < until) usleep(1000);
        assert(atomic_load(&receive_entered));
        /* Production must fail the process within the join deadline. */
        uvc_stream_enable(stream, 0);
        assert(0);
    } else if (!strcmp(scenario, "delayed")) {
        pump_for(30); assert(qbuf_count == 0);
        assert(atomic_load(&eagain_reads) > 0);
        /* An early wake has no packet and must not consume pending buffers. */
        uint64_t wake = 1;
        assert(write(vpu->event_fd, &wake, sizeof(wake)) == sizeof(wake));
        pump_for(10); assert(qbuf_count == 0);
        provide_frame(31); provide_frame(47);
        wait_produced(2); /* Multiple packets can coalesce into one wake. */
        wait_qbuf(2); assert(lengths[0] == 31 && lengths[1] == 47);
        assert(stream_on_count == 1);
        complete_index = 0; pump_for(10);
        assert(qbuf_count == 2); /* No replacement JPEG: hold this buffer. */
        provide_frame(63); wait_qbuf(3); assert(lengths[2] == 63);
        assert(stream_on_count == 1);
    } else if (!strcmp(scenario, "oversize") || !strcmp(scenario, "zero")) {
        provide_frame(!strcmp(scenario, "zero") ? 0 : 129);
        pump_for(100); assert(event_loop.done && qbuf_count == 0);
    } else if (!strcmp(scenario, "encoder-error")) {
        provide_frame(32); pump_for(100);
        assert(event_loop.done && qbuf_count == 0);
    } else if (!strcmp(scenario, "queue-error") || !strcmp(scenario, "stream-error")) {
        provide_frame(31); provide_frame(47); pump_for(100);
        assert(event_loop.done);
        assert(qbuf_count == (queue_error ? 0 : 2));
    } else if (!strcmp(scenario, "timeout")) {
        /* Arm the production startup timer for 10ms instead of waiting 10s. */
        struct itimerspec timeout = { .it_value.tv_nsec = 10000000 };
        assert(timerfd_settime(stream->startup_fd, 0, &timeout, NULL) == 0);
        pump_for(100); assert(event_loop.done && qbuf_count == 0);
    } else if (!strcmp(scenario, "stop")) {
        pump_for(10); assert(atomic_load(&eagain_reads) > 0);
        long long start = milliseconds();
        uvc_stream_enable(stream, 0);
        assert(milliseconds() - start < 500);
        pump_for(10); assert(!event_loop.done && qbuf_count == 0);
        /* A partially primed startup must release the first queued JPEG too. */
        uvc_stream_enable(stream, 1);
        provide_frame(31); wait_qbuf(1);
        assert(stream_on_count == 0);
        uvc_stream_enable(stream, 0);
        assert(!sink.buffers.nbufs && !vpu->pending_buffers);
    } else if (!strcmp(scenario, "cycles")) {
        for (int cycle = 0; cycle < 4; cycle++) {
            if (cycle) {
                uvc_stream_enable(stream, 1);
            }
            /* Leave the main loop idle: two queued packets fill the bounded
             * ring and the third producer blocks until stream_off wakes it. */
            int expected = atomic_load(&produced) + 3;
            provide_frame(31); provide_frame(47); provide_frame(63);
            wait_produced(expected);
            long long start = milliseconds();
            uvc_stream_enable(stream, 0);
            assert(milliseconds() - start < 500);
            assert(!vpu->thread_started && !vpu->packet_queue && !vpu->pending_buffers);
            assert(atomic_load(&packet_objects) == 0);
            pump_for(10); assert(!event_loop.done && qbuf_count == 0);
        }
    } else if (!strcmp(scenario, "restart")) {
        for (int cycle = 0; cycle < 3; cycle++) {
            if (cycle) uvc_stream_enable(stream, 1);
            assert(qbuf_count == cycle * 2);
            /* Stale or duplicate readiness without a packet is harmless. */
            uint64_t wake = 7;
            assert(write(vpu->event_fd, &wake, sizeof(wake)) == sizeof(wake));
            pump_for(5); assert(qbuf_count == cycle * 2);
            provide_frame(31); wait_qbuf(cycle * 2 + 1);
            assert(stream_on_count == cycle);
            provide_frame(47); wait_qbuf(cycle * 2 + 2);
            assert(stream_on_count == cycle + 1);
            uvc_stream_enable(stream, 0);
            assert(atomic_load(&packet_objects) == 0);
            /* Leave source readiness and timer expiration pending at stop,
             * then verify production stop/start drains both descriptors. */
            assert(write(vpu->event_fd, &wake, sizeof(wake)) == sizeof(wake));
            struct itimerspec expired = { .it_value.tv_nsec = 1 };
            assert(timerfd_settime(stream->startup_fd, 0, &expired, NULL) == 0);
            usleep(1000);
            uvc_stream_enable(stream, 0);
            pump_for(5); assert(!event_loop.done);
        }
    } else assert(0);
    assert(empty_count == 0);
    teardown();
#endif
    return 0;
}
