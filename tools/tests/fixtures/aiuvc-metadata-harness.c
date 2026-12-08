#include "metadata.h"

#include <assert.h>
#include <stdio.h>
#include <string.h>

static const uint8_t sample_jpeg[] = {
	0xff, 0xd8,
	0xff, 0xe0, 0, 7, 'J', 'F', 'I', 'F', 0,
	0xff, 0xda, 0, 2,
	0xff, 0, 0xef, 0xff, 0xd4,
	0xff, 0xd9,
};

int main(int argc, char **argv)
{
	struct aiuvc_frame_metadata metadata = {
		.stream_id = 500,
		.frame_id = 42,
		.capture_time_us = 200000,
		.encode_pts_us = 180000,
		.width = 640,
		.height = 360,
		.model_id = "yolov8n",
		.label_set_id = "coco80",
		.status = AIUVC_METADATA_VALID,
		.has_result = true,
		.source_frame_id = 40,
		.source_capture_time_us = 133334,
		.completed_time_us = 180000,
		.result_age_us = 66666,
		.reused = true,
		.overlay_drawn = true,
		.count = AIUVC_METADATA_MAX_DETECTIONS + 1,
	};
	uint8_t jpeg[65536];
	uint8_t output[sizeof(jpeg) + AIUVC_METADATA_MAX_SEGMENT];
	uint8_t in_place[sizeof(output)];
	uint8_t segment[AIUVC_METADATA_MAX_SEGMENT];
	size_t jpeg_size;
	size_t segment_size;
	size_t output_size;

	if (argc == 2 && !strcmp(argv[1], "--stdin")) {
		jpeg_size = fread(jpeg, 1, sizeof(jpeg), stdin);
		assert(jpeg_size && !ferror(stdin) && feof(stdin));
	} else {
		memcpy(jpeg, sample_jpeg, sizeof(sample_jpeg));
		jpeg_size = sizeof(sample_jpeg);
	}
	for (size_t i = 0; i < AIUVC_METADATA_MAX_DETECTIONS; i++) {
		metadata.detections[i] = (struct aiuvc_metadata_detection) {
			.class_id = i,
			.confidence = 0.875f,
			.left = 15, .top = 25, .right = 640, .bottom = 360,
		};
	}
	segment_size = aiuvc_metadata_encode(&metadata, segment, sizeof(segment));
	assert(segment_size && segment_size <= AIUVC_METADATA_MAX_SEGMENT);
	output_size = jpeg_size + segment_size;
	memset(output, 0xaa, output_size);
	assert(!aiuvc_metadata_insert(output, output_size - 1, jpeg, jpeg_size, segment, segment_size));
	for (size_t i = 0; i < output_size; i++)
		assert(output[i] == 0xaa);
	assert(aiuvc_metadata_insert(output, output_size, jpeg, jpeg_size, segment, segment_size) == output_size);
	memcpy(in_place, jpeg, jpeg_size);
	assert(aiuvc_metadata_insert(in_place, output_size, in_place, jpeg_size, segment, segment_size) == output_size);
	assert(!memcmp(in_place, output, output_size));
	assert(fwrite(output, 1, output_size, stdout) == output_size);
	if (argc != 2) {
		for (enum aiuvc_metadata_status status = AIUVC_METADATA_LOADING;
		     status <= AIUVC_METADATA_VALID; status++) {
			metadata.frame_id++;
			metadata.status = status;
			metadata.has_result = status == AIUVC_METADATA_STALE || status == AIUVC_METADATA_VALID;
			metadata.count = 0;
			metadata.reused = status == AIUVC_METADATA_VALID;
			metadata.overlay_drawn = false;
			segment_size = aiuvc_metadata_encode(&metadata, segment, sizeof(segment));
			output_size = aiuvc_metadata_insert(output, sizeof(output), jpeg, jpeg_size,
							    segment, segment_size);
			assert(output_size > jpeg_size);
			assert(fwrite(output, 1, output_size, stdout) == output_size);
		}
	}
	return 0;
}
