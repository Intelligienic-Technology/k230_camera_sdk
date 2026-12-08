"""Bind compressed capture and USB commands to one enumerated camera."""
import ctypes
from dataclasses import dataclass, replace
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import uuid

from camera_baseline_discovery import discover_devices
from .protocol import ControlError, SIZE

XU_GUID = uuid.UUID("3cb7b1a4-2f78-4e6c-9b8c-54aa8371ce20")
UVC_IDS = {("1209", "0001")}


class UnsupportedCamera(ControlError):
    pass


def asset(name):
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    path = base / name
    if path.is_file():
        return str(path)
    if name == "coco_labels.txt" and not getattr(sys, "frozen", False):
        return str(base.parents[1] / "buildroot-overlay/package/yolo/utils" / name)
    return shutil.which(name) or name


@dataclass(frozen=True)
class Camera:
    name: str
    identifier: str
    backend: str
    usb_path: Path | None = None
    video_identity: tuple[int, int, int, int] | None = None

    @property
    def display(self):
        return f"{self.name}  ({self.identifier})"


def linux_usb_device(node):
    device = Path("/sys/class/video4linux", Path(node).name, "device").resolve()
    for parent in device.parents:
        if (parent / "idVendor").exists():
            return parent
    return None


def linux_capture_identity(camera, fd=None):
    node = Path(camera.identifier)
    entry = Path("/sys/class/video4linux", node.name)
    try:
        if camera.usb_path is not None and linux_usb_device(node) == camera.usb_path:
            device = os.fstat(fd) if fd is not None else node.stat()
            video = entry.stat()
            number = f"{os.major(device.st_rdev)}:{os.minor(device.st_rdev)}"
            identity = device.st_dev, device.st_ino, device.st_rdev, video.st_ino
            if ((entry / "dev").read_text().strip() == number and
                    camera.video_identity in (None, identity)):
                return identity
    except OSError as exc:
        raise ValueError("Selected camera changed since discovery") from exc
    raise ValueError("Selected camera changed since discovery")


def find_cameras(ffmpeg):
    backend = "dshow" if sys.platform == "win32" else "v4l2"
    devices = []
    for record in discover_devices(ffmpeg, backend):
        identifier = record["identifier"]
        parent = None
        if backend == "dshow":
            match = re.search(r"vid_([0-9a-f]{4})&pid_([0-9a-f]{4})", identifier.lower())
            ids = match.groups() if match else ()
        else:
            parent = linux_usb_device(identifier)
            if not parent or record["mjpeg"] is not True:
                continue
            try:
                ids = tuple((parent / key).read_text().strip().lower() for key in ("idVendor", "idProduct"))
            except FileNotFoundError:
                continue
        if ids in UVC_IDS:
            camera = Camera(record["name"], identifier, backend, parent)
            if backend == "v4l2":
                try:
                    camera = replace(camera, video_identity=linux_capture_identity(camera))
                except ValueError:
                    continue
            devices.append(camera)
    return devices


def linux_unit(descriptors):
    offset = 0
    video_control = False
    while offset < len(descriptors):
        length = descriptors[offset]
        if length < 2 or length > len(descriptors) - offset:
            raise ControlError("Malformed USB descriptors")
        descriptor = descriptors[offset:offset + length]
        if descriptor[1] == 4:
            video_control = len(descriptor) >= 9 and descriptor[5:7] == bytes((14, 1))
        elif (video_control and len(descriptor) >= 21 and descriptor[1:3] == bytes((36, 6))
              and descriptor[4:20] == XU_GUID.bytes_le):
            return descriptor[3]
        offset += length
    raise UnsupportedCamera("Camera firmware does not support configuration over USB")


class _Query(ctypes.Structure):
    _fields_ = [("unit", ctypes.c_ubyte), ("selector", ctypes.c_ubyte),
                ("request", ctypes.c_ubyte), ("size", ctypes.c_ushort),
                ("data", ctypes.POINTER(ctypes.c_ubyte))]


class LinuxTransport:
    def __init__(self, camera):
        self.fd = os.open(camera.identifier, os.O_RDWR | os.O_NONBLOCK)
        try:
            linux_capture_identity(camera, self.fd)
            self.unit = linux_unit((camera.usb_path / "descriptors").read_bytes())
            linux_capture_identity(camera, self.fd)
        except BaseException:
            self.close()
            raise

    def exchange(self, request):
        import fcntl
        buffer = (ctypes.c_ubyte * SIZE).from_buffer_copy(request)
        query = _Query(self.unit, 1, 1, SIZE, buffer)
        # _IOWR('u', 0x21, struct uvc_xu_control_query) on Linux x86-64.
        ioctl = 0xc0007521 | (ctypes.sizeof(_Query) << 16)
        fcntl.ioctl(self.fd, ioctl, query)
        query.request = 0x81
        fcntl.ioctl(self.fd, ioctl, query)
        return bytes(buffer)

    def close(self):
        os.close(self.fd)


class WindowsTransport:
    def __init__(self, camera):
        self.process = subprocess.Popen([asset("aiuvc-xu.exe"), camera.identifier],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, encoding="ascii",
                                        creationflags=subprocess.CREATE_NO_WINDOW)
        self.lines = queue.SimpleQueue()
        threading.Thread(target=self._reader, daemon=True).start()
        try:
            line = self._line()
            if line == "UNSUPPORTED":
                raise UnsupportedCamera("Camera firmware does not support configuration over USB")
            if line != "READY":
                raise ControlError(line or "Could not open camera controls")
        except BaseException:
            self.close()
            raise

    def _reader(self):
        for line in self.process.stdout:
            self.lines.put(line.strip())
        self.lines.put("")

    def _line(self):
        try:
            return self.lines.get(timeout=8)
        except queue.Empty as exc:
            self.process.kill()
            raise ControlError("Camera USB control timed out") from exc

    def exchange(self, request):
        self.process.stdin.write(request.hex() + "\n")
        self.process.stdin.flush()
        line = self._line()
        if not re.fullmatch("[a-fA-F0-9]{120}", line):
            raise ControlError(line or "Camera USB control disconnected")
        return bytes.fromhex(line)

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def open_control(camera):
    return WindowsTransport(camera) if camera.backend == "dshow" else LinuxTransport(camera)

