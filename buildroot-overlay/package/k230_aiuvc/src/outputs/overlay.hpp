#ifndef K230_AIUVC_OVERLAY_HPP
#define K230_AIUVC_OVERLAY_HPP

#include "metadata.h"

#include <string>
#include <vector>

namespace aiuvc {

/* The two planes use a stride of frame.width bytes. */
void draw_overlay(uint8_t *y, uint8_t *uv, const aiuvc_frame_metadata& frame,
		  const std::vector<std::string>& labels) noexcept;

} // namespace aiuvc

#endif
