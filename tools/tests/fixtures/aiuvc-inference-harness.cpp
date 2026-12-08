#include <k230_ai/inference.hpp>

#include "yolo.hpp"

#include <cassert>
#include <limits>
#include <stdexcept>

int main(int argc, char** argv)
{
    assert(argc == 2);
    const auto v8 = k230_ai::load_model(argv[1], "yolov8n");
    const auto y11 = k230_ai::load_model(argv[1], "yolo11n");
    const auto y26 = k230_ai::load_model(argv[1], "yolo26n");
    assert(v8.kmodel == std::string(argv[1]) + "/models/yolov8n.kmodel");
    assert(v8.labels_id == "coco" && v8.labels.size() == 80 && v8.labels[0] == "person");

    bool rejected = false;
    try {
        k230_ai::load_model(argv[1], "../yolov8n");
    } catch (const std::runtime_error&) {
        rejected = true;
    }
    assert(rejected);

    // Three coincident candidates, two from class 0 and one from class 1.
    // Suppress the lower confidence candidate only within its class.
    constexpr std::size_t columns = 21;  // 32 x 32 input
    std::vector<float> output((4 + v8.labels.size()) * columns, 0);
    for (std::size_t i = 0; i < 3; ++i) {
        output[i] = 4;
        output[columns + i] = 16;
        output[2 * columns + i] = 10;
        output[3 * columns + i] = 12;
    }
    output[4 * columns] = 0.80f;
    output[4 * columns + 1] = 0.90f;
    output[5 * columns + 2] = 0.70f;

    for (const auto* model : {&v8, &y11}) {
        const k230_ai::YoloDecoder decoder(*model, 0.35f);
        assert(decoder.rows() == 84 && decoder.columns(32, 32) == columns);
        const auto results = decoder.decode(output.data(), 32, 32, 64, 64, 0.5f, 0.5f);
        assert(results.size() == 2);
        assert(results[0].class_id == 0 && results[0].confidence == 0.90f);
        assert(results[0].left == 0 && results[0].top == 20);
        assert(results[0].right == 18 && results[0].bottom == 44);
        assert(results[1].class_id == 1 && results[1].confidence == 0.70f);
    }

    const k230_ai::YoloDecoder decoder(y26, 0.35f);
    assert(decoder.rows() == 300 && decoder.columns(32, 32) == 6);
    const auto nan = std::numeric_limits<float>::quiet_NaN();
    std::vector<float> final_rows{
        2, 4, 10, 12, 0.70f, 0,
        2, 4, 10, 12, 0.90f, 0,
        2, 4, 10, 12, 0.99f, 80,  // Class outside the label set.
        2, 4, 10, 12, 0.99f, 1.5f,
        2, 4, nan, 12, 0.99f, 1,
        2, 22, 10, 28, 0.99f, 1,  // Entirely within letterbox padding.
    };
    final_rows.resize(300 * 6);
    const auto results = decoder.decode(final_rows.data(), 32, 32, 64, 32, 0.5f, 0.5f);
    assert(results.size() == 2 && results[0].confidence == 0.90f && results[1].confidence == 0.70f);
    assert(results[0].left == 4 && results[0].top == 8);
    assert(results[0].right == 20 && results[0].bottom == 24);
}
