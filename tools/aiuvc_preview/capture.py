"""Read complete stream-copied JPEGs without blocking Tk or retaining stale frames."""
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
import io
import subprocess
import sys
import threading
import time

from .devices import linux_capture_identity

MAX_JPEG = 32 * 1024 * 1024
CAPTURE_STOP_TIMEOUT = 2.0


@dataclass(frozen=True)
class CaptureStop:
    method: str
    elapsed_ms: int


def packets(stream):
    boundary = stream.readline(256)
    if not boundary.startswith(b"--") or not boundary.endswith(b"\r\n"):
        raise ValueError("FFmpeg did not return multipart JPEG")
    while True:
        headers = {}
        for _ in range(12):
            line = stream.readline(512)
            if not line and not headers:
                return
            if line == b"\r\n":
                break
            name, sep, value = line.partition(b":")
            if not sep or not line.endswith(b"\r\n"):
                raise ValueError("Invalid multipart JPEG header")
            headers[name.lower()] = value.strip()
        else:
            raise ValueError("Too many multipart JPEG headers")
        length = int(headers.get(b"content-length", b"0"))
        if not 0 < length <= MAX_JPEG or headers.get(b"content-type") != b"image/jpeg":
            raise ValueError("Unexpected multipart JPEG type or length")
        jpeg = stream.read(length)
        if len(jpeg) != length or stream.read(2) != b"\r\n" or stream.readline(256) != boundary:
            raise ValueError("Truncated multipart JPEG")
        yield jpeg


class Capture:
    def __init__(self, ffmpeg, camera, size, fps, on_exit, previous=None, expected_size=None,
                 *, on_stop=None):
        self.lock = threading.Lock()
        self.latest = None
        self.received = 0
        self.stopped = False
        self.process = None
        self.stop_worker = None
        self.stop_outcome = None
        self.errors = deque(maxlen=3)
        opts = ["-f", camera.backend, "-video_size", size, "-framerate", str(fps)]
        if camera.backend == "v4l2":
            opts += ["-input_format", "mjpeg", "-i", camera.identifier]
        else:
            opts += ["-vcodec", "mjpeg", "-i", "video=" + camera.identifier]
        command = [ffmpeg, "-stdin", "-hide_banner", "-loglevel", "error", *opts,
                   "-map", "0:v:0", "-c:v", "copy", "-f", "mpjpeg", "pipe:1"]
        self.worker = threading.Thread(target=self._run,
                                       args=(command, camera, on_exit, previous, expected_size, on_stop),
                                       daemon=True)
        self.worker.start()

    def _stderr(self, stream):
        with stream:
            for line in stream:
                self.errors.append(line.decode(errors="replace").strip()[:400])

    def _run(self, command, camera, on_exit, previous, expected_size, on_stop):
        if previous is not None:
            previous.wait_closed()
        with self.lock:
            if self.stopped:
                return
        error = "Camera stream ended"
        try:
            identity = linux_capture_identity(camera) if camera.backend == "v4l2" else None
            flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, creationflags=flags)
            log = threading.Thread(target=self._stderr, args=(process.stderr,), daemon=True)
            log.start()
            with self.lock:
                self.process = process
                if self.stopped:
                    self._start_stop(process)
            starting = True
            try:
                for jpeg in packets(process.stdout):
                    if self.stopped:
                        break
                    if identity is not None:
                        if linux_capture_identity(camera) != identity:
                            raise ValueError("Selected camera changed before capture")
                        identity = None
                    if starting:
                        from PIL import Image
                        try:
                            with Image.open(io.BytesIO(jpeg)) as image:
                                if expected_size and image.size != expected_size:
                                    raise ValueError(f"Camera returned {image.width}x{image.height} "
                                                     "instead of the selected resolution")
                                image.load()
                        except OSError as exc:
                            self.errors.append(f"Could not decode the first JPEG ({exc})")
                            continue
                        starting = False
                    with self.lock:
                        if not self.stopped:
                            self.latest = jpeg
                            self.received += 1
            finally:
                self._finish(process, log)
        except (OSError, ValueError) as exc:
            error = str(exc)
        if self.stop_outcome is not None and on_stop is not None:
            on_stop(self.stop_outcome)
        if not self.stopped:
            on_exit(" · ".join(self.errors) or error)

    def _finish(self, process, log):
        with self.lock:
            stop_worker = self.stop_worker
            self.process = None
        try:
            if stop_worker is not None:
                # Let FFmpeg finish writing even if the JPEG parser has stopped.
                while process.stdout.read(64 * 1024):
                    pass
            elif process.poll() is None:
                process.kill()
        finally:
            process.stdout.close()
            if stop_worker is not None:
                stop_worker.join()
            else:
                process.wait()
            with suppress(OSError):
                process.stdin.close()
            log.join()

    def _start_stop(self, process):
        # Call with self.lock held so exactly one thread requests shutdown.
        self.stop_worker = threading.Thread(target=self._stop, args=(process,), daemon=True)
        self.stop_worker.start()

    def _stop(self, process):
        if process.poll() is not None:
            return
        started = time.monotonic()
        with suppress(OSError):
            process.stdin.write(b"q")
            process.stdin.flush()
        method = "graceful"
        try:
            process.wait(timeout=CAPTURE_STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            method = "forced"
            process.kill()
            process.wait()
        self.stop_outcome = CaptureStop(method, round((time.monotonic() - started) * 1000))

    def take(self):
        with self.lock:
            jpeg, self.latest = self.latest, None
            return jpeg, self.received

    def close(self):
        with self.lock:
            if self.stopped:
                return
            self.stopped = True
            self.latest = None
            if self.process is not None:
                self._start_stop(self.process)

    def wait_closed(self):
        self.worker.join()
        return self.stop_outcome


def display_frame(jpeg, draw_host, labels, fallback, bounds):
    from PIL import Image, ImageDraw
    from aiuvc_metadata import decode_frame
    record = decode_frame(jpeg)
    with Image.open(io.BytesIO(jpeg)) as source:
        image = source.convert("RGB")
    if record and (record["width"], record["height"]) != image.size:
        raise ValueError("JPEG dimensions disagree with the camera metadata")
    if draw_host and record and record["status"] == "valid":
        draw = ImageDraw.Draw(image)
        names = labels.get((record["model_id"], record["label_set_id"]))
        if names is None and record["label_set_id"] == "coco":
            names = fallback
        for detection in record["detections"]:
            left, top, right, bottom = detection["bbox"]
            cls = detection["class_id"]
            name = names[cls] if names and cls < len(names) else f"class {cls}"
            draw.rectangle((left, top, right - 1, bottom - 1), outline="#00ffff", width=3)
            label = f"{name} {detection['confidence']:.0%}"
            box = draw.textbbox((left, top), label)
            draw.rectangle(box, fill="black")
            draw.text((left, top), label, fill="#00ffff")
    image.thumbnail(bounds)
    return image, record

