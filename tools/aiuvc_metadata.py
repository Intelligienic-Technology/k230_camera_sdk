"""Extract K230 AIUVC metadata from a JPEG or a raw MJPEG stream."""

import io
import json
from pathlib import Path
import re


def _source_version():
    root = Path(__file__).resolve().parent.parent
    if (root / "buildroot-overlay/package/k230_aiuvc").is_dir():
        try:
            return (root / "VERSION").read_text(encoding="utf-8").strip()
        except OSError:
            pass
    return "unknown"


__version__ = _source_version()


SIGNATURE = b"K230AIUVC\x00"
MAX_PAYLOAD = 4096
MAX_DETECTIONS = 32
IDENTIFIER = re.compile(r"[A-Za-z0-9_.-]{1,64}")
STATUSES = {"loading", "disabled", "unavailable", "stale", "valid"}


class JPEGReader:
    """Buffered JPEG marker reader with bounded memory, even for long scans."""

    def __init__(self, stream):
        self.stream = stream
        self.chunk = b""
        self.offset = 0

    def _refill(self):
        read = getattr(self.stream, "read1", self.stream.read)
        self.chunk = read(65536)
        self.offset = 0
        return bool(self.chunk)

    def take(self, size, allow_eof=False):
        parts = []
        remaining = size
        while remaining:
            if self.offset == len(self.chunk) and not self._refill():
                if allow_eof and not parts:
                    return b""
                raise ValueError("truncated JPEG")
            end = min(len(self.chunk), self.offset + remaining)
            parts.append(self.chunk[self.offset:end])
            remaining -= end - self.offset
            self.offset = end
        return b"".join(parts)

    def byte(self):
        if self.offset == len(self.chunk) and not self._refill():
            raise ValueError("truncated JPEG")
        value = self.chunk[self.offset]
        self.offset += 1
        return value

    def _marker_code(self):
        marker = self.byte()
        while marker == 0xFF:
            marker = self.byte()
        return marker

    def marker(self):
        if self.byte() != 0xFF:
            raise ValueError("expected JPEG marker")
        marker = self._marker_code()
        if marker == 0:
            raise ValueError("unexpected stuffed byte outside a JPEG scan")
        return marker

    def scan_marker(self):
        while True:
            offset = self.chunk.find(b"\xff", self.offset)
            if offset < 0:
                if not self._refill():
                    raise ValueError("truncated JPEG scan")
                continue
            self.offset = offset + 1
            marker = self._marker_code()
            if marker and not 0xD0 <= marker <= 0xD7:
                return marker


def _is_unsigned(value):
    return type(value) is int and 0 <= value <= (1 << 64) - 1


def _unique_properties(properties):
    result = {}
    for key, value in properties:
        if key in result:
            raise ValueError(f"duplicate JSON property {key}")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError(f"unexpected JSON constant {value}")


def _decode_metadata(payload):
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("AIUVC payload exceeds 4096 bytes")
    try:
        record = json.loads(payload[len(SIGNATURE):].decode("utf-8"),
                            object_pairs_hook=_unique_properties, parse_constant=_invalid_constant)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"invalid AIUVC JSON ({exc})") from exc
    if not isinstance(record, dict):
        raise ValueError("AIUVC metadata must be a JSON object")
    version = record.get("version")
    if type(version) is not int or version != 1:
        raise ValueError(f"unsupported AIUVC version {version!r}")

    for field in ("stream_id", "frame_id", "capture_time_us", "encode_pts_us", "width", "height"):
        if not _is_unsigned(record.get(field)):
            raise ValueError(f"invalid AIUVC {field}")
    for field in ("source_frame_id", "source_capture_time_us", "completed_time_us", "result_age_us"):
        if field not in record or (record[field] is not None and not _is_unsigned(record[field])):
            raise ValueError(f"invalid AIUVC {field}")
    for field in ("model_id", "label_set_id"):
        value = record.get(field)
        if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
            raise ValueError(f"invalid AIUVC {field}")
    for field in ("overlay_drawn", "reused", "truncated"):
        if type(record.get(field)) is not bool:
            raise ValueError(f"invalid AIUVC {field}")
    status = record.get("status")
    if not isinstance(status, str) or status not in STATUSES:
        raise ValueError("invalid AIUVC status")
    detections = record.get("detections")
    if (not isinstance(detections, list) or len(detections) > MAX_DETECTIONS or
            (status != "valid" and detections)):
        raise ValueError("invalid AIUVC detection list")
    for detection in detections:
        _validate_detection(detection, record["width"], record["height"])
    return record


def _validate_detection(detection, width, height):
    if not isinstance(detection, dict) or not _is_unsigned(detection.get("class_id")):
        raise ValueError("invalid AIUVC class ID")
    confidence = detection.get("confidence")
    if type(confidence) not in (float, int) or not 0 <= confidence <= 1:
        raise ValueError("invalid AIUVC confidence")
    box = detection.get("bbox")
    if not isinstance(box, list) or len(box) != 4 or not all(_is_unsigned(v) for v in box):
        raise ValueError("invalid AIUVC bounding box")
    left, top, right, bottom = box
    if not (left < right <= width and top < bottom <= height):
        raise ValueError("AIUVC bounding box outside the output frame")


def iter_metadata(stream):
    """Yield one metadata record or None per JPEG in a raw concatenated stream."""
    reader = JPEGReader(stream)
    frame = 0
    while True:
        frame += 1
        try:
            start = reader.take(2, allow_eof=True)
            if not start:
                return
            if start != b"\xff\xd8":
                raise ValueError("expected JPEG start of image (capture raw MJPEG or JPEG)")
            metadata = None
            scanning = False
            while True:
                marker = reader.scan_marker() if scanning else reader.marker()
                if marker == 0xD9:  # EOI
                    break
                if 0xD0 <= marker <= 0xD8:
                    raise ValueError("unexpected standalone JPEG marker")
                if marker == 0x01:  # TEM is a standalone marker.
                    continue
                length = int.from_bytes(reader.take(2), "big")
                if length < 2:
                    raise ValueError("invalid JPEG segment length")
                payload = reader.take(length - 2)
                if marker == 0xEF and payload.startswith(SIGNATURE):
                    if metadata is not None:
                        raise ValueError("duplicate AIUVC APP15 segment")
                    metadata = _decode_metadata(payload)
                scanning = marker == 0xDA or (scanning and marker == 0xDC)
        except ValueError as exc:
            raise ValueError(f"JPEG frame {frame}: {exc}") from exc
        yield metadata


def decode_frame(jpeg_bytes):
    """Read metadata from exactly one compressed JPEG.

    Return the validated version-1 dict, or None if the JPEG has no AIUVC
    marker. Empty input, malformed framing or metadata, and extra frames
    raise ValueError. Coordinates are in pixels of this JPEG.
    """
    frames = iter_metadata(io.BytesIO(jpeg_bytes))
    end = object()
    record = next(frames, end)
    if record is end or next(frames, end) is not end:
        raise ValueError("expected exactly one JPEG frame")
    return record
