"""Enumerate MJPEG capture modes for the exact device used by preview."""
import errno
from fractions import Fraction
import os
import re
import struct
import subprocess

from .devices import linux_capture_identity


DSHOW_MODE = re.compile(r"\bvcodec=mjpeg\s+min s=(\d+x\d+) fps=(\S+)"
                        r"\s+max s=(\d+x\d+) fps=(\S+)", re.IGNORECASE)
MJPEG = int.from_bytes(b"MJPG", "little")
DISCRETE = 1
FRAME_SIZE = struct.Struct("=11I")
FRAME_INTERVAL = struct.Struct("=13I")


def _dshow_modes(ffmpeg, camera):
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-list_options", "true", "-f", "dshow", "-i",
         "video=" + camera.identifier],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    # FFmpeg exits after listing. K230 advertises fixed dimensions; only use
    # rates at the ends of each reported range. Intermediate rates are unknown.
    for min_size, min_rate, max_size, max_rate in DSHOW_MODE.findall(result.stdout):
        if min_size != max_size:
            continue
        for rate in {min_rate, max_rate}:
            try:
                yield min_size, Fraction(rate)
            except (ValueError, ZeroDivisionError):
                continue


def _enumerate_v4l2(fd, number, layout, *fields):
    import fcntl
    # Linux videodev2.h uses fixed-size uint32 fields for these two ioctls.
    request = 0xc0005600 | (layout.size << 16) | number
    header = struct.Struct(f"={len(fields) + 1}I")
    for index in range(256):
        record = bytearray(layout.size)
        header.pack_into(record, 0, index, *fields)
        try:
            fcntl.ioctl(fd, request, record)
        except OSError as exc:
            if exc.errno == errno.EINVAL:
                return
            raise
        yield layout.unpack(record)
    raise ValueError("Too many V4L2 camera modes")


def _v4l2_modes(camera):
    fd = os.open(camera.identifier, os.O_RDWR | os.O_NONBLOCK)
    try:
        linux_capture_identity(camera, fd)
        sizes = list(_enumerate_v4l2(fd, 74, FRAME_SIZE, MJPEG))
        for _, _, kind, width, height, *_ in sizes:
            if kind != DISCRETE or not width or not height:
                continue
            for record in _enumerate_v4l2(fd, 75, FRAME_INTERVAL, MJPEG, width, height):
                _, _, _, _, kind, numerator, denominator, *_ = record
                if kind == DISCRETE and numerator and denominator:
                    yield f"{width}x{height}", Fraction(denominator, numerator)
        linux_capture_identity(camera, fd)
    finally:
        os.close(fd)


def dimensions(size):
    if not re.fullmatch(r"[1-9]\d*x[1-9]\d*", size):
        raise ValueError("Resolution must be WIDTHxHEIGHT")
    return tuple(map(int, size.split("x")))


def _resolution_order(size):
    width, height = dimensions(size)
    return width * height, width, height


def find_modes(ffmpeg, camera):
    modes = {}
    pairs = _dshow_modes(ffmpeg, camera) if camera.backend == "dshow" else _v4l2_modes(camera)
    for size, fps in pairs:
        if fps > 0:
            modes.setdefault(size, set()).add(fps)
    if not modes:
        raise ValueError("Camera did not report discrete MJPEG modes")
    return {size: tuple(sorted(modes[size])) for size in sorted(modes, key=_resolution_order)}


def closest_rate(rates, fps):
    return min(rates, key=lambda rate: (abs(rate - fps), rate))


def closest_mode(modes, size, fps):
    width, height = dimensions(size)

    def order(candidate):
        w, h = dimensions(candidate)
        return (w - width) ** 2 + (h - height) ** 2, _resolution_order(candidate)

    resolution = min(modes, key=order)
    return resolution, closest_rate(modes[resolution], fps)


def rate_label(fps):
    # 30 and 60 fps UVC intervals use whole 100 ns ticks, so the exact
    # fractions differ slightly from these familiar nominal rates.
    return f"{float(fps):.3f}".rstrip("0").rstrip(".")
