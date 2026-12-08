#include "metadata.h"

#include <inttypes.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>

/* Including the terminating zero, the identifier occupies ten payload bytes. */
static const char signature[] = "K230AIUVC";

static const char *const statuses[] = {
	[AIUVC_METADATA_LOADING] = "loading",
	[AIUVC_METADATA_DISABLED] = "disabled",
	[AIUVC_METADATA_UNAVAILABLE] = "unavailable",
	[AIUVC_METADATA_STALE] = "stale",
	[AIUVC_METADATA_VALID] = "valid",
};

struct json_writer {
	char data[AIUVC_METADATA_MAX_PAYLOAD - sizeof(signature) + 1];
	size_t used;
};

static bool json_append(struct json_writer *writer, const char *format, ...)
{
	size_t space = sizeof(writer->data) - writer->used;
	va_list arguments;
	int length;

	va_start(arguments, format);
	length = vsnprintf(writer->data + writer->used, space, format, arguments);
	va_end(arguments);
	if (length < 0 || (size_t)length >= space)
		return false;
	writer->used += (size_t)length;
	return true;
}

static bool valid_id(const char *id)
{
	size_t i;

	if (!id || !*id)
		return false;
	for (i = 0; i < 64 && id[i]; i++) {
		char c = id[i];

		if ((c < 'a' || c > 'z') && (c < 'A' || c > 'Z') &&
		    (c < '0' || c > '9') && c != '_' && c != '.' && c != '-')
			return false;
	}
	return id[i] == '\0';
}

static const char *json_bool(bool value)
{
	return value ? "true" : "false";
}

static bool write_result(struct json_writer *writer,
			 const struct aiuvc_frame_metadata *frame)
{
	if (!frame->has_result)
		return json_append(writer, ",\"source_frame_id\":null,\"source_capture_time_us\":null"
				   ",\"completed_time_us\":null,\"result_age_us\":null");
	return json_append(writer, ",\"source_frame_id\":%" PRIu64 ",\"source_capture_time_us\":%" PRIu64
			   ",\"completed_time_us\":%" PRIu64 ",\"result_age_us\":%" PRIu64,
			   frame->source_frame_id, frame->source_capture_time_us,
			   frame->completed_time_us, frame->result_age_us);
}

static bool write_detection(struct json_writer *writer,
			    const struct aiuvc_metadata_detection *detection,
			    bool first)
{
	unsigned int confidence;

	if (!(detection->confidence >= 0 && detection->confidence <= 1))
		return false;
	/* An integer fraction preserves the JSON decimal point in every locale. */
	confidence = (unsigned int)(detection->confidence * 1000000.0 + 0.5);
	return json_append(writer, "%s{\"class_id\":%" PRIu32 ",\"confidence\":%u.%06u"
			   ",\"bbox\":[%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 "]}",
			   first ? "" : ",", detection->class_id, confidence / 1000000,
			   confidence % 1000000, detection->left, detection->top,
			   detection->right, detection->bottom);
}

size_t aiuvc_metadata_encode(const struct aiuvc_frame_metadata *frame,
			     uint8_t *segment, size_t capacity)
{
	struct json_writer writer = { .used = 0 };
	const char *ending = "],\"truncated\":false}";
	bool truncated;
	size_t payload_size;
	size_t jpeg_length;
	size_t count;

	if (!frame || !segment || (unsigned int)frame->status >= sizeof(statuses) / sizeof(statuses[0]) ||
	    !valid_id(frame->model_id) || !valid_id(frame->label_set_id))
		return 0;
	if (!json_append(&writer, "{\"version\":1,\"stream_id\":%" PRIu64 ",\"frame_id\":%" PRIu64
			 ",\"capture_time_us\":%" PRIu64 ",\"encode_pts_us\":%" PRIu64
			 ",\"width\":%" PRIu32 ",\"height\":%" PRIu32
			 ",\"model_id\":\"%s\",\"label_set_id\":\"%s\",\"status\":\"%s\""
			 ",\"overlay_drawn\":%s,\"reused\":%s",
			 frame->stream_id, frame->frame_id, frame->capture_time_us, frame->encode_pts_us,
			 frame->width, frame->height, frame->model_id, frame->label_set_id,
			 statuses[frame->status], json_bool(frame->overlay_drawn), json_bool(frame->reused)) ||
	    !write_result(&writer, frame) || !json_append(&writer, ",\"detections\":["))
		return 0;

	count = frame->status == AIUVC_METADATA_VALID ? frame->count : 0;
	truncated = frame->status == AIUVC_METADATA_VALID && frame->truncated;
	if (count > AIUVC_METADATA_MAX_DETECTIONS) {
		count = AIUVC_METADATA_MAX_DETECTIONS;
		truncated = true;
	}
	for (size_t i = 0; i < count; i++) {
		size_t checkpoint = writer.used;

		if (!write_detection(&writer, &frame->detections[i], i == 0) ||
		    sizeof(writer.data) - writer.used <= strlen(ending)) {
			writer.used = checkpoint;
			truncated = true;
			break;
		}
	}
	if (!json_append(&writer, "%s", truncated ? "],\"truncated\":true}" : ending))
		return 0;
	payload_size = sizeof(signature) + writer.used;
	if (capacity < payload_size + 4)
		return 0;
	jpeg_length = payload_size + 2;
	segment[0] = 0xff;
	segment[1] = 0xef;
	segment[2] = (uint8_t)(jpeg_length >> 8);
	segment[3] = (uint8_t)jpeg_length;
	memcpy(segment + 4, signature, sizeof(signature));
	memcpy(segment + 4 + sizeof(signature), writer.data, writer.used);
	return payload_size + 4;
}

size_t aiuvc_metadata_insert(uint8_t *dst, size_t capacity,
			     const uint8_t *jpeg, size_t jpeg_size,
			     const uint8_t *segment, size_t segment_size)
{
	size_t offset = 2;

	if (!dst || !jpeg || !segment || jpeg_size < 4 || jpeg_size > capacity ||
	    segment_size < 4 || segment_size > AIUVC_METADATA_MAX_SEGMENT ||
	    segment_size > capacity - jpeg_size || jpeg[0] != 0xff || jpeg[1] != 0xd8 ||
	    segment[0] != 0xff || segment[1] != 0xef ||
	    (size_t)((segment[2] << 8) | segment[3]) != segment_size - 2)
		return 0;

	/* Preserve APP0/APP1 placement used by JFIF and Exif. */
	for (;;) {
		size_t marker = offset;
		size_t length;

		if (marker == jpeg_size || jpeg[marker] != 0xff)
			return 0;
		while (marker < jpeg_size && jpeg[marker] == 0xff)
			marker++;
		if (marker == jpeg_size || jpeg[marker] == 0)
			return 0;
		if ((jpeg[marker] < 0xe0 || jpeg[marker] > 0xef) && jpeg[marker] != 0xfe)
			break;
		marker++;
		if (jpeg_size - marker < 2)
			return 0;
		length = (size_t)((jpeg[marker] << 8) | jpeg[marker + 1]);
		if (length < 2 || length > jpeg_size - marker)
			return 0;
		offset = marker + length;
	}

	if (dst == jpeg) {
		memmove(dst + offset + segment_size, jpeg + offset, jpeg_size - offset);
	} else {
		memcpy(dst, jpeg, offset);
		memcpy(dst + offset + segment_size, jpeg + offset, jpeg_size - offset);
	}
	memcpy(dst + offset, segment, segment_size);
	return jpeg_size + segment_size;
}
