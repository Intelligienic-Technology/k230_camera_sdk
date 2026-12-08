#pragma once

#include "inference_worker/worker.hpp"

#include <array>
#include <mutex>
#include <memory>

extern "C" {
#include <uvcgadget/vpu-source.h>
}

namespace aiuvc {

class Pipeline {
public:
    explicit Pipeline(const Config& config) : config_(config), worker_(std::make_unique<Worker>(config_)) {}
    void attach(video_source *source);
    void start_worker() { worker_->start(); }
    void configure(const Config& config);
    aiuvc_metadata_status worker_status();

private:
    struct FrameSegment {
        int64_t pts = -1;
        size_t size = 0;
        std::array<uint8_t, AIUVC_METADATA_MAX_SEGMENT> data;
    };

    void begin_stream();
    void capture(uint8_t *y, uint8_t *uv, unsigned width, unsigned height, int64_t pts);
    size_t packet_extra(int64_t pts, uint8_t *extra);

    std::mutex mutex_;
    Config config_;
    std::unique_ptr<Worker> worker_;
    std::array<FrameSegment, 16> segments_{};
    uint64_t stream_id_ = 0;
    uint64_t frame_id_ = 0;
    uint64_t reported_result_ = 0;
    uint64_t interval_start_ = 0;
    uint64_t completed_ = 0;
    uint64_t max_latency_ = 0;
    uint64_t max_age_ = 0;
    bool warned_metadata_ = false;
};

}  // namespace aiuvc
