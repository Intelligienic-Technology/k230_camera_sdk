#include "overlay.hpp"

#include <algorithm>
#include <array>
#include <cinttypes>
#include <cstddef>
#include <cstdio>
#include <cstring>

namespace aiuvc {
namespace {

constexpr unsigned glyph_width = 5;
constexpr unsigned glyph_height = 7;
using Glyph = std::array<uint8_t, glyph_height>;

constexpr Glyph letters[] = {
	{14, 17, 17, 31, 17, 17, 17}, // A
	{30, 17, 17, 30, 17, 17, 30},
	{14, 17, 16, 16, 16, 17, 14},
	{30, 17, 17, 17, 17, 17, 30},
	{31, 16, 16, 30, 16, 16, 31},
	{31, 16, 16, 30, 16, 16, 16},
	{14, 17, 16, 23, 17, 17, 15},
	{17, 17, 17, 31, 17, 17, 17},
	{14, 4, 4, 4, 4, 4, 14},
	{7, 2, 2, 2, 18, 18, 12},
	{17, 18, 20, 24, 20, 18, 17},
	{16, 16, 16, 16, 16, 16, 31},
	{17, 27, 21, 21, 17, 17, 17},
	{17, 25, 21, 19, 17, 17, 17},
	{14, 17, 17, 17, 17, 17, 14},
	{30, 17, 17, 30, 16, 16, 16},
	{14, 17, 17, 17, 21, 18, 13},
	{30, 17, 17, 30, 20, 18, 17},
	{15, 16, 16, 14, 1, 1, 30},
	{31, 4, 4, 4, 4, 4, 4},
	{17, 17, 17, 17, 17, 17, 14},
	{17, 17, 17, 17, 17, 10, 4},
	{17, 17, 17, 21, 21, 21, 10},
	{17, 17, 10, 4, 10, 17, 17},
	{17, 17, 10, 4, 4, 4, 4},
	{31, 1, 2, 4, 8, 16, 31}, // Z
};

constexpr Glyph numbers[] = {
	{14, 17, 19, 21, 25, 17, 14}, // 0
	{4, 12, 4, 4, 4, 4, 14},
	{14, 17, 1, 2, 4, 8, 31},
	{30, 1, 1, 14, 1, 1, 30},
	{2, 6, 10, 18, 31, 2, 2},
	{31, 16, 16, 30, 1, 1, 30},
	{14, 16, 16, 30, 17, 17, 14},
	{31, 1, 2, 4, 8, 8, 8},
	{14, 17, 17, 14, 17, 17, 14},
	{14, 17, 17, 15, 1, 1, 14}, // 9
};

constexpr Glyph space{};
constexpr Glyph percent{17, 2, 4, 8, 17, 0, 0};
constexpr Glyph decimal{0, 0, 0, 0, 0, 0, 4};
constexpr Glyph hyphen{0, 0, 0, 31, 0, 0, 0};
constexpr Glyph underscore{0, 0, 0, 0, 0, 0, 31};
constexpr Glyph hash{10, 10, 31, 10, 31, 10, 10};
constexpr Glyph question{14, 17, 1, 2, 4, 0, 4};

const Glyph& glyph(char c)
{
	if (c >= 'a' && c <= 'z')
		return letters[c - 'a'];
	if (c >= 'A' && c <= 'Z')
		return letters[c - 'A'];
	if (c >= '0' && c <= '9')
		return numbers[c - '0'];
	switch (c) {
	case ' ': return space;
	case '%': return percent;
	case '.': return decimal;
	case '-': return hyphen;
	case '_': return underscore;
	case '#': return hash;
	default: return question;
	}
}

struct Rect {
	unsigned left;
	unsigned top;
	unsigned right;
	unsigned bottom;
};

struct Color {
	uint8_t y;
	uint8_t u;
	uint8_t v;
};

constexpr Color outline{205, 65, 29};
constexpr Color background{32, 128, 128};
constexpr uint8_t foreground = 235;

struct Canvas {
	uint8_t *y;
	uint8_t *uv;
	unsigned width;
	unsigned height;

	void fill_luma(Rect rect, uint8_t color) const
	{
		for (unsigned row = rect.top; row < rect.bottom; row++)
			std::memset(y + size_t(row) * width + rect.left,
				    color, rect.right - rect.left);
	}

	void fill(Rect rect, Color color) const
	{
		fill_luma(rect, color.y);
		// One interleaved chroma pair covers a 2 × 2 luma area.
		for (unsigned row = rect.top / 2; row < (rect.bottom + 1) / 2; row++) {
			uint8_t *line = uv + size_t(row) * width;
			for (unsigned x = rect.left & ~1U; x < rect.right; x += 2) {
				line[x] = color.u;
				line[x + 1] = color.v;
			}
		}
	}

	void box(Rect rect, unsigned thickness) const
	{
		const unsigned tx = std::min(thickness, rect.right - rect.left);
		const unsigned ty = std::min(thickness, rect.bottom - rect.top);

		fill({rect.left, rect.top, rect.right, rect.top + ty}, outline);
		fill({rect.left, rect.bottom - ty, rect.right, rect.bottom}, outline);
		fill({rect.left, rect.top, rect.left + tx, rect.bottom}, outline);
		fill({rect.right - tx, rect.top, rect.right, rect.bottom}, outline);
	}

	void caption(Rect rect, const aiuvc_metadata_detection& detection,
		     const std::vector<std::string>& labels, unsigned scale) const
	{
		constexpr unsigned max_caption = 80;
		const unsigned advance = (glyph_width + 1) * scale;
		const unsigned label_height = (glyph_height + 2) * scale;
		const unsigned max_chars = std::min(max_caption, (width - scale) / advance);
		if (height < label_height || max_chars < 8)
			return;

		char fallback[16];
		const char *label;
		if (detection.class_id < labels.size()) {
			label = labels[detection.class_id].c_str();
		} else {
			std::snprintf(fallback, sizeof(fallback), "#%" PRIu32, detection.class_id);
			label = fallback;
		}
		// Reserve six columns for the separator and a confidence up to 100%.
		char caption[max_caption + 1];
		const unsigned percentage = static_cast<unsigned>(detection.confidence * 100.0f + 0.5f);
		const int length = std::snprintf(caption, sizeof(caption), "%.*s %u%%",
						static_cast<int>(max_chars - 6), label, percentage);
		if (length <= 0 || static_cast<unsigned>(length) > max_chars)
			return;

		const unsigned label_width = static_cast<unsigned>(length) * advance + scale;
		const unsigned left = std::min(rect.left, width - label_width);
		const unsigned top = rect.top >= label_height ? rect.top - label_height :
				     std::min(rect.bottom, height - label_height);
		fill({left, top, left + label_width, top + label_height}, background);

		for (int i = 0; i < length; i++) {
			const Glyph& letter = glyph(caption[i]);
			for (unsigned row = 0; row < glyph_height; row++) {
				for (unsigned column = 0; column < glyph_width; column++) {
					if (!(letter[row] & (1U << (glyph_width - column - 1))))
						continue;
					unsigned x = left + scale + i * advance + column * scale;
					unsigned y = top + scale + row * scale;
					fill_luma({x, y, x + scale, y + scale}, foreground);
				}
			}
		}
	}
};

} // namespace

void draw_overlay(uint8_t *y, uint8_t *uv, const aiuvc_frame_metadata& frame,
		  const std::vector<std::string>& labels) noexcept
{
	if (!y || !uv || !frame.width || !frame.height || ((frame.width | frame.height) & 1U) ||
	    frame.status != AIUVC_METADATA_VALID)
		return;
	const Canvas canvas{y, uv, frame.width, frame.height};
	const unsigned scale = std::clamp(frame.width / 640 + 1, 2U, 4U);
	const size_t count = std::min(frame.count, size_t(AIUVC_METADATA_MAX_DETECTIONS));
	std::array<Rect, AIUVC_METADATA_MAX_DETECTIONS> boxes{};
	for (size_t i = 0; i < count; i++) {
		const auto& detection = frame.detections[i];
		if (detection.left >= detection.right || detection.top >= detection.bottom ||
		    detection.right > frame.width || detection.bottom > frame.height)
			continue;
		boxes[i] = {detection.left, detection.top, detection.right, detection.bottom};
		canvas.box(boxes[i], scale);
	}
	for (size_t i = count; i > 0; i--) {
		const auto& detection = frame.detections[i - 1];
		if (boxes[i - 1].right && detection.confidence >= 0 && detection.confidence <= 1)
			canvas.caption(boxes[i - 1], detection, labels, scale);
	}
}

} // namespace aiuvc
