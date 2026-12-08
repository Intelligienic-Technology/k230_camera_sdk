#include "camera/pipeline.hpp"
#include "outputs/overlay.hpp"

#include <algorithm>
#include <cstdio>
#include <cstring>
#include <inttypes.h>

namespace aiuvc {
namespace {

constexpr uint64_t MaxResultAgeUs = 250000;
constexpr uint64_t LogIntervalUs = 10000000;
static_assert(AIUVC_METADATA_MAX_SEGMENT <= VPU_PACKET_EXTRA_MAX);

size_t copy_packet(uint8_t *dst, size_t capacity, const uint8_t *jpeg,
                   size_t size, const uint8_t *extra, size_t extra_size)
{
    const auto bytes = aiuvc_metadata_insert(dst, capacity, jpeg, size, extra, extra_size);
    static bool warned = false;
    if (!bytes && !warned) {
        std::fprintf(stderr, "k230_aiuvc: cannot insert APP15 (JPEG %zu, extra %zu, buffer %zu)\n",
                     size, extra_size, capacity);
        warned = true;
    }
    return bytes;
}

}  // namespace

void Pipeline::configure(const Config& config)
{
    std::lock_guard<std::mutex> lock(mutex_);
    worker_->poll_ready();
    const bool restart = config.model.id != config_.model.id || config.ai_enabled != config_.ai_enabled ||
        config.threshold != config_.threshold || config.classes != config_.classes ||
        worker_->status() == AIUVC_METADATA_UNAVAILABLE;
    Config next = config;
    // Allocate before replacing the current worker. Its config reference stays
    // bound to config_ while that object's contents change.
    auto replacement = restart ? std::make_unique<Worker>(config_) : nullptr;
    config_ = std::move(next);
    if (restart) {
        worker_ = std::move(replacement);
        worker_->start(); // Previous accelerator allocations have been released.
    }
}

aiuvc_metadata_status Pipeline::worker_status()
{
    std::lock_guard<std::mutex> lock(mutex_);
    worker_->poll_ready(); // Apply can complete with no host frames flowing.
    return worker_->status();
}

void Pipeline::attach(video_source *source)
{
    static const vpu_source_hooks hooks{
        [](void *context, unsigned, unsigned) {
            static_cast<Pipeline *>(context)->begin_stream();
        },
        [](void *context, uint8_t *y, uint8_t *uv, unsigned width, unsigned height, int64_t pts) {
            static_cast<Pipeline *>(context)->capture(y, uv, width, height, pts);
        },
        [](void *context, int64_t pts, uint8_t *extra) {
            return static_cast<Pipeline *>(context)->packet_extra(pts, extra);
        },
        copy_packet,
    };
    vpu_source_set_hooks(source, &hooks, this);
}

void Pipeline::begin_stream()
{
    std::lock_guard<std::mutex> lock(mutex_);
    stream_id_ = std::max(stream_id_ + 1, monotonic_us());
    interval_start_ = stream_id_;
    completed_ = max_latency_ = max_age_ = 0;
    warned_metadata_ = false;
    for (auto& segment : segments_)
        segment.pts = -1;
    worker_->begin_stream();
}

void Pipeline::capture(uint8_t *y, uint8_t *uv, unsigned width, unsigned height, int64_t pts)
{
    std::lock_guard<std::mutex> lock(mutex_);
    const uint64_t now = pts;
    const InferenceInput input{stream_id_, ++frame_id_, now, width, height};
    worker_->update(input, y, uv);

    aiuvc_frame_metadata frame{};
    frame.stream_id = stream_id_;
    frame.frame_id = frame_id_;
    frame.capture_time_us = now;
    frame.encode_pts_us = now;
    frame.width = width;
    frame.height = height;
    frame.model_id = config_.model.id.c_str();
    frame.label_set_id = config_.model.labels_id.c_str();
    frame.status = worker_->status();
    const auto& result = worker_->result();
    if (result.input.stream_id == stream_id_ && result.input.capture_time_us <= now) {
        const auto age = now - result.input.capture_time_us;
        if (reported_result_ != result.input.frame_id) {
            reported_result_ = result.input.frame_id;
            ++completed_;
            max_latency_ = std::max(max_latency_, result.completed_time_us - result.input.capture_time_us);
        }
        frame.has_result = true;
        frame.source_frame_id = result.input.frame_id;
        frame.source_capture_time_us = result.input.capture_time_us;
        frame.completed_time_us = result.completed_time_us;
        frame.result_age_us = age;
        if (age <= MaxResultAgeUs) {
            frame.status = AIUVC_METADATA_VALID;
            frame.reused = frame.frame_id != frame.source_frame_id;
            frame.overlay_drawn = config_.overlay_enabled && result.count > 0;
            frame.truncated = result.truncated;
            frame.count = result.count;
            std::copy_n(result.detections, result.count, frame.detections);
            max_age_ = std::max(max_age_, age);
        }
    }
    if (frame.overlay_drawn)
        draw_overlay(y, uv, frame, config_.model.labels);
    auto& segment = segments_[frame_id_ % segments_.size()];
    segment.pts = pts;
    segment.size = 0;
    if (config_.metadata_enabled) {
        segment.size = aiuvc_metadata_encode(&frame, segment.data.data(), segment.data.size());
        if (!segment.size && !warned_metadata_) {
            std::fprintf(stderr, "k230_aiuvc: could not serialize frame metadata\n");
            warned_metadata_ = true;
        }
    }
    if (config_.ai_enabled && now - interval_start_ >= LogIntervalUs) {
        std::fprintf(stderr, "k230_aiuvc: stream=%" PRIu64 " interval_us=%" PRIu64
                     " results=%" PRIu64 " max_latency_us=%" PRIu64 " max_age_us=%" PRIu64 "\n",
                     stream_id_, now - interval_start_, completed_, max_latency_, max_age_);
        interval_start_ = now;
        completed_ = max_latency_ = max_age_ = 0;
    }
}

size_t Pipeline::packet_extra(int64_t pts, uint8_t *extra)
{
    std::lock_guard<std::mutex> lock(mutex_);
    // A configuration change can arrive between capture and encoder dequeue.
    // Return the metadata prepared for this PTS, using its capture-time settings.
    for (auto& segment : segments_) {
        if (segment.pts != pts)
            continue;
        segment.pts = -1;
        std::memcpy(extra, segment.data.data(), segment.size);
        return segment.size;
    }
    if (config_.metadata_enabled && !warned_metadata_) {
        std::fprintf(stderr, "k230_aiuvc: no capture metadata for encoder PTS %" PRId64 "\n", pts);
        warned_metadata_ = true;
    }
    return 0;
}

}  // namespace aiuvc
