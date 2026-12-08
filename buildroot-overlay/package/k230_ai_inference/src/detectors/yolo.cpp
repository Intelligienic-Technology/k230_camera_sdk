#include "yolo.hpp"

#include <algorithm>
#include <cmath>
#include <stdexcept>

namespace k230_ai {
namespace {

constexpr std::size_t yolo26_rows = 300;
constexpr std::size_t yolo26_columns = 6;
constexpr float nms_threshold = 0.65f;

std::size_t candidate_count(unsigned width, unsigned height)
{
    return (width / 8) * (height / 8) + (width / 16) * (height / 16) +
           (width / 32) * (height / 32);
}

float area(const Detection& box)
{
    return static_cast<float>(box.right - box.left) * (box.bottom - box.top);
}

bool overlaps(const Detection& a, const Detection& b)
{
    const auto left = std::max(a.left, b.left);
    const auto top = std::max(a.top, b.top);
    const auto right = std::min(a.right, b.right);
    const auto bottom = std::min(a.bottom, b.bottom);
    if (right <= left || bottom <= top)
        return false;
    const float intersection = static_cast<float>(right - left) * (bottom - top);
    return intersection > nms_threshold * (area(a) + area(b) - intersection);
}

}  // namespace

YoloDecoder::YoloDecoder(const Model& model, float confidence_threshold)
    : end_to_end_(model.decoder == "yolo_26"), class_count_(model.labels.size()),
      confidence_threshold_(confidence_threshold)
{
    if (!end_to_end_ && model.decoder != "yolo_v8" && model.decoder != "yolo_11")
        throw std::runtime_error("unknown detector decoder: " + model.decoder);
    if (!class_count_ || !std::isfinite(confidence_threshold) || confidence_threshold < 0 ||
        confidence_threshold > 1)
        throw std::invalid_argument("invalid detector labels or confidence threshold");
}

std::size_t YoloDecoder::rows() const
{
    return end_to_end_ ? yolo26_rows : class_count_ + 4;
}

std::size_t YoloDecoder::columns(unsigned width, unsigned height) const
{
    return end_to_end_ ? yolo26_columns : candidate_count(width, height);
}

std::vector<Detection> YoloDecoder::decode(const float* output, unsigned input_width,
                                          unsigned input_height, unsigned frame_width,
                                          unsigned frame_height, float scale_x, float scale_y) const
{
    std::vector<Detection> detections;
    const auto append = [&](unsigned class_id, float confidence, float left, float top,
                            float right, float bottom) {
        if (!std::isfinite(left) || !std::isfinite(top) || !std::isfinite(right) ||
            !std::isfinite(bottom) || right <= left || bottom <= top)
            return;
        const auto x = [&](float value) {
            return std::clamp(value / scale_x, 0.0f, static_cast<float>(frame_width));
        };
        const auto y = [&](float value) {
            return std::clamp(value / scale_y, 0.0f, static_cast<float>(frame_height));
        };
        const Detection detection{class_id, confidence,
                                  static_cast<unsigned>(std::floor(x(left))),
                                  static_cast<unsigned>(std::floor(y(top))),
                                  static_cast<unsigned>(std::ceil(x(right))),
                                  static_cast<unsigned>(std::ceil(y(bottom)))};
        if (detection.left < detection.right && detection.top < detection.bottom)
            detections.push_back(detection);
    };

    if (end_to_end_) {
        for (std::size_t i = 0; i < yolo26_rows; ++i) {
            const auto* row = output + i * yolo26_columns;
            const float score = row[4];
            const float id = row[5];
            if (score >= confidence_threshold_ && score <= 1 &&
                id >= 0 && id < class_count_ && id == std::floor(id))
                append(static_cast<unsigned>(id), score, row[0], row[1], row[2], row[3]);
        }
    } else {
        const std::size_t count = candidate_count(input_width, input_height);
        std::vector<float> scores(count, -1.0f);
        std::vector<unsigned> ids(count);
        for (std::size_t id = 0; id < class_count_; ++id) {
            const auto* channel = output + (4 + id) * count;
            for (std::size_t box = 0; box < count; ++box) {
                if (channel[box] > scores[box] && channel[box] <= 1) {
                    scores[box] = channel[box];
                    ids[box] = id;
                }
            }
        }
        for (std::size_t i = 0; i < count; ++i) {
            if (scores[i] < confidence_threshold_)
                continue;
            const float half_width = output[2 * count + i] * 0.5f;
            const float half_height = output[3 * count + i] * 0.5f;
            append(ids[i], scores[i], output[i] - half_width, output[count + i] - half_height,
                   output[i] + half_width, output[count + i] + half_height);
        }
    }

    std::stable_sort(detections.begin(), detections.end(), [](const auto& a, const auto& b) {
        return a.confidence > b.confidence;
    });
    if (end_to_end_)
        return detections;

    std::vector<Detection> selected;
    for (const auto& candidate : detections) {
        const auto suppressed = std::any_of(selected.begin(), selected.end(), [&](const auto& prior) {
            return prior.class_id == candidate.class_id && overlaps(prior, candidate);
        });
        if (!suppressed)
            selected.push_back(candidate);
    }
    return selected;
}

}  // namespace k230_ai
