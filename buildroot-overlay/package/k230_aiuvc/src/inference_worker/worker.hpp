#pragma once

#include "outputs/metadata.h"
#include "settings/config.hpp"

#include <cstdint>
#include <sys/types.h>

namespace aiuvc {

struct InferenceInput {
    uint64_t stream_id = 0;
    uint64_t frame_id = 0;
    uint64_t capture_time_us = 0;
    unsigned width = 0;
    unsigned height = 0;
    unsigned sample_width = 0;
    unsigned sample_height = 0;
};

struct InferenceResult {
    InferenceInput input;
    uint64_t completed_time_us = 0;
    size_t count = 0;
    bool truncated = false;
    aiuvc_metadata_detection detections[AIUVC_METADATA_MAX_DETECTIONS]{};
};

class Worker {
public:
    explicit Worker(const Config& config) : config_(config) {}
    ~Worker();
    void start();
    static int child_main(const std::string& document);
    void poll_ready();
    void begin_stream();
    void update(const InferenceInput& input, const uint8_t *y, const uint8_t *uv);
    aiuvc_metadata_status status() const { return status_; }
    const InferenceResult& result() const { return latest_; }

private:
    struct Slots;
    void run(int fd);
    void receive(uint64_t now);
    void fail(const char *reason, bool abort_worker = false);

    const Config& config_;
    Slots *slots_ = nullptr;
    int pidfd_ = -1;
    int fd_ = -1;
    unsigned pending_slot_ = 0;
    bool pending_ = false;
    bool busy_ = false;
    uint64_t deadline_ = 0;
    uint64_t next_sample_ = 0;
    aiuvc_metadata_status status_ = AIUVC_METADATA_DISABLED;
    InferenceResult latest_{};
};

uint64_t monotonic_us();

}  // namespace aiuvc
