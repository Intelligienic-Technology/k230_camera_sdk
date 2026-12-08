#include <k230_ai/inference.hpp>

#include "../detectors/yolo.hpp"

#include <nncase/functional/ai2d/ai2d_builder.h>
#include <nncase/runtime/interpreter.h>

#include <algorithm>
#include <fstream>
#include <stdexcept>
#include <utility>

namespace k230_ai {
namespace {

using nncase::dims_t;
using nncase::typecode_t;
using nncase::F::k230::ai2d_builder;
using namespace nncase::runtime;
using namespace nncase::runtime::k230;

template<class T>
T checked(nncase::result<T> value, const char* operation)
{
    if (value.is_err())
        throw std::runtime_error(std::string(operation) + ": " + value.unwrap_err().message());
    return std::move(value).unwrap();
}

constexpr unsigned max_frame_dimension = 8192;

void validate_frame(const Nv12Frame& frame)
{
    if (!frame.y || !frame.uv || !frame.width || !frame.height ||
        (frame.width & 1) || (frame.height & 1) ||
        frame.width > max_frame_dimension || frame.height > max_frame_dimension ||
        frame.y_stride < frame.width || frame.uv_stride < frame.width)
        throw std::invalid_argument("invalid NV12 inference frame");
}

std::uint8_t component(int value)
{
    return static_cast<std::uint8_t>(std::clamp((value + 128) / 256, 0, 255));
}

// Convert limited-range YUV into the detector's uint8 planar RGB input.
void nv12_to_rgb(const Nv12Frame& frame, std::uint8_t* data)
{
    const std::size_t plane_size = static_cast<std::size_t>(frame.width) * frame.height;
    auto* red = data;
    auto* green = data + plane_size;
    auto* blue = data + 2 * plane_size;
    for (unsigned row = 0; row < frame.height; ++row) {
        const auto* y = frame.y + static_cast<std::size_t>(row) * frame.y_stride;
        const auto* uv = frame.uv + static_cast<std::size_t>(row / 2) * frame.uv_stride;
        for (unsigned col = 0; col < frame.width; col += 2) {
            const int u = uv[col] - 128;
            const int v = uv[col + 1] - 128;
            const int red_offset = 409 * v;
            const int green_offset = -100 * u - 208 * v;
            const int blue_offset = 516 * u;
            for (unsigned pixel = col; pixel < col + 2; ++pixel) {
                const int luma = 298 * std::max(0, y[pixel] - 16);
                *red++ = component(luma + red_offset);
                *green++ = component(luma + green_offset);
                *blue++ = component(luma + blue_offset);
            }
        }
    }
}

bool has_shape(const dims_t& shape, std::size_t rows, std::size_t columns)
{
    return (shape.size() == 2 && shape[0] == rows && shape[1] == columns) ||
           (shape.size() == 3 && shape[0] == 1 && shape[1] == rows && shape[2] == columns);
}

}  // namespace

class Detector::Impl {
public:
    Impl(const Model& model, float confidence_threshold)
        : decoder_(model, confidence_threshold)
    {
        std::ifstream file(model.kmodel, std::ios::binary);
        if (!file)
            throw std::runtime_error("cannot open kmodel: " + model.kmodel);
        checked(interpreter_.load_model(file), "load kmodel");
        if (interpreter_.inputs_size() != 1 || interpreter_.outputs_size() != 1)
            throw std::runtime_error("expected one detector input and one output tensor");

        model_shape_ = interpreter_.input_shape(0);
        if (model_shape_.size() != 4 || model_shape_[0] != 1 || model_shape_[1] != 3 ||
            model_shape_[2] < 32 || model_shape_[2] > max_frame_dimension || model_shape_[2] % 32 ||
            model_shape_[3] < 32 || model_shape_[3] > max_frame_dimension || model_shape_[3] % 32 ||
            interpreter_.input_desc(0).datatype != typecode_t::dt_uint8)
            throw std::runtime_error("expected a uint8 NCHW RGB detector input");

        output_rows_ = decoder_.rows();
        output_columns_ = decoder_.columns(model_shape_[3], model_shape_[2]);
        if (!has_shape(interpreter_.output_shape(0), output_rows_, output_columns_) ||
            interpreter_.output_desc(0).datatype != typecode_t::dt_float32)
            throw std::runtime_error("detector output does not match catalog decoder and labels");

        model_input_ = checked(hrt::create(typecode_t::dt_uint8, model_shape_, hrt::pool_shared),
                               "allocate detector input");
        checked(interpreter_.input_tensor(0, model_input_), "bind detector input");
    }

    std::vector<Detection> detect(const Nv12Frame& frame)
    {
        validate_frame(frame);
        if (frame.width != frame_width_ || frame.height != frame_height_)
            configure_input(frame.width, frame.height);

        {
            auto mapped = checked(hrt::map(source_, map_access_t::map_write), "map detector source");
            const auto bytes = mapped.buffer();
            if (bytes.size() < static_cast<std::size_t>(frame.width) * frame.height * 3)
                throw std::runtime_error("short detector source buffer");
            nv12_to_rgb(frame, reinterpret_cast<std::uint8_t*>(bytes.data()));
        }
        checked(hrt::sync(source_, sync_op_t::sync_write_back, true), "sync detector source");
        checked(preprocessor_->invoke(source_, model_input_), "run AI2D");
        checked(interpreter_.run(), "run kmodel");

        auto output = checked(interpreter_.output_tensor(0), "get detector output");
        auto host = checked(output.to_host(), "get host detector output");
        if (!host.is_contiguous())
            throw std::runtime_error("expected contiguous detector output");
        auto mapped = checked(hrt::map(host, map_access_t::map_read), "map detector output");
        const auto bytes = mapped.buffer();
        if (bytes.size() < output_rows_ * output_columns_ * sizeof(float))
            throw std::runtime_error("short detector output buffer");
        return decoder_.decode(reinterpret_cast<const float*>(bytes.data()), model_shape_[3], model_shape_[2],
                               frame.width, frame.height, scale_x_, scale_y_);
    }

private:
    void configure_input(unsigned width, unsigned height)
    {
        const float scale = std::min(static_cast<float>(model_shape_[3]) / width,
                                     static_cast<float>(model_shape_[2]) / height);
        const auto resized_width = std::clamp(static_cast<int>(width * scale), 1,
                                              static_cast<int>(model_shape_[3]));
        const auto resized_height = std::clamp(static_cast<int>(height * scale), 1,
                                               static_cast<int>(model_shape_[2]));
        const int right = static_cast<int>(model_shape_[3]) - resized_width;
        const int bottom = static_cast<int>(model_shape_[2]) - resized_height;

        // Match the bundled detectors' top-left letterbox and half-pixel resize.
        dims_t shape{1, 3, height, width};
        const ai2d_datatype_t dtype{ai2d_format::NCHW_FMT, ai2d_format::NCHW_FMT,
                                    typecode_t::dt_uint8, typecode_t::dt_uint8};
        const ai2d_crop_param_t crop{false, 0, 0, 0, 0};
        const ai2d_shift_param_t shift{false, 0};
        const ai2d_pad_param_t pad{true, {{0, 0}, {0, 0}, {0, bottom}, {0, right}},
                                  ai2d_pad_mode::constant, {114, 114, 114}};
        const ai2d_resize_param_t resize{true, ai2d_interp_method::tf_bilinear, ai2d_interp_mode::half_pixel};
        const ai2d_affine_param_t affine{};
        // The K230 driver keeps one device-wide DMA-BUF list. Close the old
        // context before the new builder opens a file descriptor and resets it.
        preprocessor_.reset();
        frame_width_ = frame_height_ = 0;
        auto builder = std::make_unique<ai2d_builder>(shape, model_shape_, dtype, crop, shift, pad,
                                                       resize, affine);
        checked(builder->build_schedule(), "configure AI2D");
        source_ = checked(hrt::create(typecode_t::dt_uint8, shape, hrt::pool_shared), "allocate detector source");
        preprocessor_ = std::move(builder);
        frame_width_ = width;
        frame_height_ = height;
        scale_x_ = static_cast<float>(resized_width) / width;
        scale_y_ = static_cast<float>(resized_height) / height;
    }

    interpreter interpreter_;
    YoloDecoder decoder_;
    dims_t model_shape_;
    std::size_t output_rows_{};
    std::size_t output_columns_{};
    runtime_tensor model_input_;
    runtime_tensor source_;
    std::unique_ptr<ai2d_builder> preprocessor_;
    unsigned frame_width_{};
    unsigned frame_height_{};
    float scale_x_{};
    float scale_y_{};
};

Detector::Detector(const Model& model, float confidence_threshold)
    : impl_(std::make_unique<Impl>(model, confidence_threshold))
{
}

Detector::~Detector() = default;

std::vector<Detection> Detector::detect(const Nv12Frame& frame)
{
    return impl_->detect(frame);
}

}  // namespace k230_ai
