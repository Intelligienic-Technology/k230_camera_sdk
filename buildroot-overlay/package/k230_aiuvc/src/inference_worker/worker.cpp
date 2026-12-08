#include "inference_worker/worker.hpp"

#include <cerrno>
#include <cstdio>
#include <ctime>
#include <exception>
#include <new>
#include <fcntl.h>
#include <linux/memfd.h>
#include <mmz.h>
#include <nncase/runtime/util.h>
#include <poll.h>
#include <signal.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <unistd.h>

namespace aiuvc {
namespace {

constexpr unsigned SampleWidth = 648;
constexpr unsigned SampleHeight = 486;
constexpr uint64_t SampleIntervalUs = 50000;
constexpr unsigned LoadTimeoutSeconds = 30;
constexpr unsigned InferenceTimeoutSeconds = 2;
constexpr uint64_t SecondUs = 1000000;

enum class ReplyType { Ready, Result, Failed };
struct Reply {
    ReplyType type;
    InferenceResult result;
};

struct SampleSlot {
    InferenceInput input;
    uint8_t y[SampleWidth * SampleHeight];
    uint8_t uv[SampleWidth * SampleHeight / 2];
};

void sample(SampleSlot& slot, const InferenceInput& input,
            const uint8_t *y, const uint8_t *uv)
{
    unsigned step = (input.width + SampleWidth - 1) / SampleWidth;
    const unsigned vertical_step = (input.height + SampleHeight - 1) / SampleHeight;
    if (vertical_step > step)
        step = vertical_step;
    const unsigned width = (input.width / step) & ~1U;
    const unsigned height = (input.height / step) & ~1U;
    slot.input = input;
    slot.input.sample_width = width;
    slot.input.sample_height = height;
    for (unsigned row = 0; row < height; ++row) {
        const auto *source = y + row * step * input.width;
        auto *dest = slot.y + row * width;
        for (unsigned x = 0; x < width; ++x)
            dest[x] = source[x * step];
    }
    for (unsigned row = 0; row < height / 2; ++row) {
        const auto *source = uv + row * step * input.width;
        auto *dest = slot.uv + row * width;
        for (unsigned x = 0; x < width; x += 2) {
            dest[x] = source[x * step];
            dest[x + 1] = source[x * step + 1];
        }
    }
}

}  // namespace

struct Worker::Slots {
    SampleSlot input[2];
};

uint64_t monotonic_us()
{
    timespec ts{};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return static_cast<uint64_t>(ts.tv_sec) * 1000000 + ts.tv_nsec / 1000;
}

Worker::~Worker()
{
    if (fd_ >= 0)
        close(fd_);
    if (pidfd_ >= 0) {
        // Closing the socket lets the child unwind the detector and release
        // its MMZ allocations before resorting to a forced stop.
        pollfd worker{pidfd_, POLLIN, 0};
        if (poll(&worker, 1, 2200) <= 0)
            syscall(SYS_pidfd_send_signal, pidfd_, SIGKILL, nullptr, 0U);
        close(pidfd_);
    }
    if (slots_)
        munmap(slots_, sizeof(Slots));
}

void Worker::fail(const char *reason, bool abort_worker)
{
    std::fprintf(stderr, "k230_aiuvc: inference unavailable: %s\n", reason);
    status_ = AIUVC_METADATA_UNAVAILABLE;
    latest_ = {};
    pending_ = false;
    if (fd_ >= 0) {
        close(fd_);
        fd_ = -1;
    }
    if (abort_worker && pidfd_ >= 0)
        syscall(SYS_pidfd_send_signal, pidfd_, SIGKILL, nullptr, 0U);
}

void Worker::start()
{
    if (!config_.ai_enabled)
        return;
    // An exec'd worker gets a clean vendor runtime even when Apply is requested
    // during capture. Only its IPC endpoint and sample memory cross exec.
    const auto document = config_json(config_);
    const int backing = static_cast<int>(syscall(SYS_memfd_create, "aiuvc-samples", MFD_CLOEXEC));
    if (backing < 0 || ftruncate(backing, sizeof(Slots)) < 0) {
        if (backing >= 0)
            close(backing);
        fail("cannot create sample buffers");
        return;
    }
    void *mapped = mmap(nullptr, sizeof(Slots), PROT_READ | PROT_WRITE, MAP_SHARED, backing, 0);
    if (mapped == MAP_FAILED) {
        close(backing);
        fail("cannot allocate sample buffers");
        return;
    }
    slots_ = new (mapped) Slots;
    int sockets[2];
    if (socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, sockets) < 0) {
        close(backing);
        fail("cannot open worker socket");
        return;
    }
    int child_ipc = fcntl(sockets[1], F_DUPFD_CLOEXEC, 5);
    int child_mem = fcntl(backing, F_DUPFD_CLOEXEC, 5);
    close(backing);
    close(sockets[1]);
    if (child_ipc < 0 || child_mem < 0) {
        if (child_ipc >= 0) close(child_ipc);
        if (child_mem >= 0) close(child_mem);
        close(sockets[0]);
        fail("cannot prepare worker descriptors");
        return;
    }
    const char *config_text = document.c_str();
    const pid_t pid = fork();
    if (pid == 0) {
        if (dup2(child_ipc, 3) < 0 || dup2(child_mem, 4) < 0 ||
            syscall(SYS_close_range, 5U, ~0U, 0U) < 0)
            _exit(1);
        execl("/proc/self/exe", "k230_aiuvc", "--inference-worker", config_text, nullptr);
        _exit(1);
    }
    close(child_ipc);
    close(child_mem);
    fd_ = sockets[0];
    if (pid < 0) {
        fail("cannot launch worker");
        return;
    }
    // The event loop reaps SIGCHLD. Keep a pidfd for signaling even after
    // the child's numeric PID has been released.
    pidfd_ = static_cast<int>(syscall(SYS_pidfd_open, pid, 0U));
    if (pidfd_ < 0) {
        kill(pid, SIGKILL);  // The event loop has not yet started reaping.
        fail("cannot open worker process handle");
        return;
    }
    deadline_ = monotonic_us() + LoadTimeoutSeconds * SecondUs;
    status_ = AIUVC_METADATA_LOADING;
}

int Worker::child_main(const std::string& document)
{
    prctl(PR_SET_NAME, "aiuvc-infer");
    sigset_t alarms;
    sigemptyset(&alarms);
    sigaddset(&alarms, SIGALRM);
    if (signal(SIGALRM, SIG_DFL) == SIG_ERR || sigprocmask(SIG_UNBLOCK, &alarms, nullptr) < 0)
        return 1;
    alarm(LoadTimeoutSeconds);
    const Config config = parse_config(document);
    Worker worker(config);
    void *mapped = mmap(nullptr, sizeof(Slots), PROT_READ | PROT_WRITE, MAP_SHARED, 4, 0);
    close(4);
    if (mapped == MAP_FAILED)
        return 1;
    worker.slots_ = static_cast<Slots *>(mapped);
    worker.run(3);
    alarm(InferenceTimeoutSeconds);
    nncase::runtime::shrink_memory_pool();
    kd_mpi_mmz_deinit();
    return 0;
}

void Worker::poll_ready()
{
    if (fd_ < 0)
        return;
    pollfd worker{pidfd_, POLLIN, 0};
    if (poll(&worker, 1, 0) > 0) {
        fail("worker exited");
        return;
    }
    if (status_ == AIUVC_METADATA_LOADING)
        receive(monotonic_us());
}

void Worker::begin_stream()
{
    latest_ = {};
    pending_ = false;
    next_sample_ = 0;
}

void Worker::run(int fd)
{
    try {
        alarm(LoadTimeoutSeconds);
        k230_ai::Detector detector(config_.model, config_.threshold);
        alarm(0);
        std::fprintf(stderr, "k230_aiuvc: model ready: %s\n", config_.model.id.c_str());
        Reply reply{};
        reply.type = ReplyType::Ready;
        if (send(fd, &reply, sizeof(reply), MSG_NOSIGNAL) != sizeof(reply))
            return;
        unsigned index;
        while (recv(fd, &index, sizeof(index), 0) == sizeof(index)) {
            if (index > 1)
                return;
            const auto& slot = slots_->input[index];
            const auto& input = slot.input;
            alarm(InferenceTimeoutSeconds);
            const auto detections = detector.detect({slot.y, slot.uv, input.sample_width,
                input.sample_height, input.sample_width, input.sample_width});
            alarm(0);
            reply = {};
            reply.type = ReplyType::Result;
            auto& result = reply.result;
            result.input = input;
            result.completed_time_us = monotonic_us();
            for (const auto& box : detections) {
                if (box.class_id >= config_.classes.size() || !config_.classes[box.class_id])
                    continue;
                if (result.count == AIUVC_METADATA_MAX_DETECTIONS) {
                    result.truncated = true;
                    break;
                }
                result.detections[result.count++] = {
                    box.class_id, box.confidence,
                    box.left * input.width / input.sample_width,
                    box.top * input.height / input.sample_height,
                    (box.right * input.width + input.sample_width - 1) / input.sample_width,
                    (box.bottom * input.height + input.sample_height - 1) / input.sample_height,
                };
            }
            if (send(fd, &reply, sizeof(reply), MSG_NOSIGNAL) != sizeof(reply))
                return;
        }
    } catch (const std::exception& error) {
        std::fprintf(stderr, "k230_aiuvc: inference worker: %s\n", error.what());
        Reply reply{};
        reply.type = ReplyType::Failed;
        (void)send(fd, &reply, sizeof(reply), MSG_NOSIGNAL);
    }
}

void Worker::receive(uint64_t now)
{
    Reply reply{};
    const auto count = recv(fd_, &reply, sizeof(reply), MSG_DONTWAIT);
    if (count == sizeof(reply)) {
        switch (reply.type) {
        case ReplyType::Ready:
            status_ = AIUVC_METADATA_STALE;
            break;
        case ReplyType::Result:
            busy_ = false;
            latest_ = reply.result;
            break;
        case ReplyType::Failed:
            fail("model initialization or inference failed");
            break;
        }
        return;
    }
    if (count == 0 || (count < 0 && errno != EAGAIN && errno != EINTR)) {
        fail("worker disconnected");
        return;
    }
    if (now > deadline_ && (busy_ || status_ == AIUVC_METADATA_LOADING))
        fail(busy_ ? "inference timed out" : "model load timed out", true);
}

void Worker::update(const InferenceInput& input, const uint8_t *y, const uint8_t *uv)
{
    if (fd_ < 0)
        return;
    receive(input.capture_time_us);
    if (status_ != AIUVC_METADATA_STALE)
        return;
    if (input.capture_time_us >= next_sample_) {
        sample(slots_->input[pending_slot_], input, y, uv);
        next_sample_ = input.capture_time_us + SampleIntervalUs;
        pending_ = true;
    }
    if (!busy_ && pending_) {
        const auto sent = send(fd_, &pending_slot_, sizeof(pending_slot_),
                               MSG_NOSIGNAL | MSG_DONTWAIT);
        if (sent == sizeof(pending_slot_)) {
            pending_slot_ ^= 1;
            pending_ = false;
            busy_ = true;
            deadline_ = input.capture_time_us + InferenceTimeoutSeconds * SecondUs;
        } else if (sent < 0 && errno != EAGAIN && errno != EINTR) {
            fail("cannot submit a sample");
        }
    }
}

}  // namespace aiuvc
