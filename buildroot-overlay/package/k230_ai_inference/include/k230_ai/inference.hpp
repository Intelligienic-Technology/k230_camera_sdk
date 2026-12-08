#pragma once

#include <cstdint>
#include <memory>
#include <string>
#include <vector>

namespace k230_ai {

// Two borrowed planes. Width and height must be even. Each stride is in bytes.
struct Nv12Frame {
    const std::uint8_t *y;
    const std::uint8_t *uv;
    unsigned width;
    unsigned height;
    unsigned y_stride;
    unsigned uv_stride;
};

// Half-open pixel coordinates in the supplied frame. Class IDs index Model::labels.
struct Detection {
    unsigned class_id;
    float confidence;
    unsigned left;
    unsigned top;
    unsigned right;
    unsigned bottom;
};

struct Model {
    std::string id;
    std::string decoder;
    std::string kmodel;
    std::string labels_id;
    std::vector<std::string> labels;
};

// Read the catalog entry and labels. The model file is opened by Detector.
Model load_model(const std::string& catalog_root, const std::string& id);

class Detector {
public:
    Detector(const Model& model, float confidence_threshold);
    ~Detector();

    // Run synchronously on the calling thread with exclusive access to this instance.
    // Results are sorted by decreasing confidence. Configuration and runtime errors throw.
    std::vector<Detection> detect(const Nv12Frame& frame);

private:
    class Impl;
    std::unique_ptr<Impl> impl_;
};

}  // namespace k230_ai
