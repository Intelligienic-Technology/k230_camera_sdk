#ifndef K230_AIUVC_METADATA_H
#define K230_AIUVC_METADATA_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define AIUVC_METADATA_MAX_PAYLOAD 4096U
#define AIUVC_METADATA_MAX_SEGMENT (AIUVC_METADATA_MAX_PAYLOAD + 4U)
#define AIUVC_METADATA_MAX_DETECTIONS 32U

enum aiuvc_metadata_status {
	AIUVC_METADATA_LOADING,
	AIUVC_METADATA_DISABLED,
	AIUVC_METADATA_UNAVAILABLE,
	AIUVC_METADATA_STALE,
	AIUVC_METADATA_VALID,
};

struct aiuvc_metadata_detection {
	uint32_t class_id;
	float confidence;
	uint32_t left;
	uint32_t top;
	uint32_t right;
	uint32_t bottom;
};

struct aiuvc_frame_metadata {
	uint64_t stream_id;
	uint64_t frame_id;
	uint64_t capture_time_us;
	uint64_t encode_pts_us;
	uint32_t width;
	uint32_t height;
	const char *model_id;
	const char *label_set_id;
	enum aiuvc_metadata_status status;
	bool has_result;
	uint64_t source_frame_id;
	uint64_t source_capture_time_us;
	uint64_t completed_time_us;
	uint64_t result_age_us;
	bool reused;
	bool overlay_drawn;
	bool truncated;
	size_t count;
	struct aiuvc_metadata_detection detections[AIUVC_METADATA_MAX_DETECTIONS];
};

/* Serialize into segment, including the JPEG APP15 marker and length.
 * IDs use 1–64 ASCII letters, digits, underscores, periods, or hyphens.
 * Detections are already in priority order and in output-frame coordinates.
 * Both functions return zero on failure and leave the destination untouched.
 */
size_t aiuvc_metadata_encode(const struct aiuvc_frame_metadata *frame,
			     uint8_t *segment, size_t capacity);

/* Insert after leading APP and COM segments. dst and jpeg may be identical
 * for in-place insertion, or use distinct non-overlapping storage.
 */
size_t aiuvc_metadata_insert(uint8_t *dst, size_t capacity,
			     const uint8_t *jpeg, size_t jpeg_size,
			     const uint8_t *segment, size_t segment_size);

#ifdef __cplusplus
}
#endif

#endif
