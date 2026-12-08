#pragma once

#include <k230_ai/inference.hpp>

#include <cstddef>

namespace k230_ai {

class YoloDecoder {
public:
    YoloDecoder(const Model& model, float confidence_threshold);

    // Dimensions of the last two output tensor axes, excluding the batch axis.
    std::size_t rows() const;
    std::size_t columns(unsigned input_width, unsigned input_height) const;

    std::vector<Detection> decode(const float* output, unsigned input_width, unsigned input_height,
                                  unsigned frame_width, unsigned frame_height,
                                  float scale_x, float scale_y) const;

private:
    bool end_to_end_;
    std::size_t class_count_;
    float confidence_threshold_;
};

}  // namespace k230_ai
