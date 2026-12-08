"""Host tests for JPEG transport, frame pairing, and camera control protocol."""
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
from aiuvc_preview.capture import display_frame, packets
from aiuvc_preview.devices import Camera, UnsupportedCamera, XU_GUID, linux_capture_identity, linux_unit
from aiuvc_preview.protocol import (ACTIVE, APPLY, BUSY, CATALOG, HEADER, OK, PAGE, SAVE,
                                    STAGE, STATUS, CameraControl, ControlError,
                                    editable_settings, settings_for_apply)


def multipart(frames):
    boundary = b"--test\r\n"
    stream = bytearray(boundary)
    for frame in frames:
        stream.extend(b"Content-type: image/jpeg\r\nContent-length: " + str(len(frame)).encode() +
                      b"\r\n\r\n" + frame + b"\r\n" + boundary)
    return io.BytesIO(stream)


class Mailbox:
    def __init__(self):
        self.catalog = [{"model": "sample", "classes": ["name" * 5] * 4, "label_set_id": "v1"}]
        self.active = self.saved = {}
        self.staged = bytearray()
        self.pending = None
        self.exchanges = []

    def exchange(self, packet):
        _, op, _, n, tx, offset, total = HEADER.unpack_from(packet)
        self.exchanges.append((op, tx, offset))
        status, data = OK, b""
        if op in (ACTIVE, CATALOG):
            doc = json.dumps(self.active if op == ACTIVE else self.catalog).encode()
            data, total = doc[offset:offset + PAGE], len(doc)
        elif op == STAGE:
            assert offset == len(self.staged)
            self.staged.extend(packet[12:12+n])
        elif op == APPLY:
            self.pending = tx
            status = BUSY
        elif op == STATUS:
            assert self.pending == tx
            self.active = json.loads(self.staged)
        elif op == SAVE:
            self.saved = self.active.copy()
        return HEADER.pack(1, op, status, len(data), tx, offset, total) + data.ljust(PAGE, b"\0")


class PreviewTests(unittest.TestCase):
    def test_multipart_roundtrip(self):
        frames = [b"\xff\xd8\xff\xd9--test\r\n\xff\xd9", b"\xff\xd8\xff\xd9"]
        self.assertEqual(list(packets(multipart(frames))), frames)
        cut = multipart(frames).getvalue()[:-2]
        with self.assertRaises(ValueError):
            list(packets(io.BytesIO(cut)))

    def test_multipart_oversized_frame(self):
        with self.assertRaisesRegex(ValueError, "length"):
            list(packets(io.BytesIO(b"--B\r\nContent-type: image/jpeg\r\nContent-length: 33554433\r\n\r\n")))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux video device identity")
    def test_reject_same_port_video_registration_reuse(self):
        usb_parent = Path("/sys/devices/usb1/1-1")
        node = Mock(name="video node")
        node.name = "video0"
        node.stat.return_value = SimpleNamespace(st_dev=9, st_ino=44, st_rdev=os.makedev(81, 0))
        entry = MagicMock(name="sysfs video registration")
        entry.__truediv__.return_value.read_text.return_value = "81:0\n"
        entry.stat.return_value = SimpleNamespace(st_ino=99)
        camera = Camera("camera", "/dev/video0", "v4l2", usb_parent, (9, 44, os.makedev(81, 0), 99))
        with (patch("aiuvc_preview.devices.Path", side_effect=lambda *parts: node if len(parts) == 1 else entry),
              patch("aiuvc_preview.devices.linux_usb_device", return_value=usb_parent),
              patch("aiuvc_preview.devices.os.fstat", return_value=node.stat.return_value)):
            self.assertEqual(linux_capture_identity(camera), camera.video_identity)
            self.assertEqual(linux_capture_identity(camera, fd=5), camera.video_identity)
            entry.stat.return_value = SimpleNamespace(st_ino=100)
            with self.assertRaisesRegex(ValueError, "Selected camera changed"):
                linux_capture_identity(camera)
            with self.assertRaisesRegex(ValueError, "Selected camera changed"):
                linux_capture_identity(camera, fd=5)

    def test_xu_descriptor_identity(self):
        interface = bytes((9, 4, 0, 0, 0, 14, 1, 0, 0))
        xu = bytes((24, 36, 6, 17)) + XU_GUID.bytes_le + bytes(4)
        self.assertEqual(linux_unit(interface + xu), 17)
        for unsupported in [xu, interface + xu.replace(XU_GUID.bytes_le, bytes(16))]:
            with self.assertRaises(UnsupportedCamera):
                linux_unit(unsupported)
        with self.assertRaisesRegex(ControlError, "Malformed"):
            linux_unit(b"\x00\x04")

    @patch("aiuvc_preview.protocol.time.sleep")
    def test_pages_and_explicit_save(self, _):
        mailbox = Mailbox()
        client = CameraControl(mailbox)
        self.assertEqual(client.read(CATALOG), mailbox.catalog)
        settings = {"model": "sample", "classes": ["long class name"] * 8}
        client.apply(settings)
        self.assertEqual(client.read(ACTIVE), settings)
        self.assertEqual(mailbox.saved, {})
        client.save()
        self.assertEqual(mailbox.saved, settings)
        operations = [item for item in mailbox.exchanges if item[0] in (STAGE, APPLY, STATUS)]
        self.assertGreater(len(operations), 3)
        self.assertEqual(len({tx for _, tx, _ in operations}), 1)

    def test_wrong_transaction(self):
        class Stale:
            def exchange(self, packet):
                return packet[:4] + bytes(4) + packet[8:]
        with self.assertRaisesRegex(ControlError, "does not match"):
            CameraControl(Stale()).read(ACTIVE)

    def test_schema_negotiation_preserves_legacy_settings_contract(self):
        settings = {"model": "sample", "schema_version": 1}
        self.assertEqual(editable_settings(settings), {"model": "sample"})
        self.assertEqual(settings_for_apply(settings, {"version": 1}), {"model": "sample"})
        self.assertEqual(settings_for_apply(settings, {"config_schema_version": 1}), settings)
        for schema in (True, "1", 2):
            with self.subTest(schema=schema), self.assertRaisesRegex(ControlError, "schema"):
                settings_for_apply(settings, {"config_schema_version": schema})

    def test_preview_applies_and_saves_with_either_schema_contract(self):
        try:
            from aiuvc_preview.app import Preview
        except ImportError:
            self.skipTest("Tk and Pillow are preview dependencies")
        settings = {"model": "sample", "classes": "all", "confidence_threshold": 0.35,
                    "ai_enabled": True, "overlay_enabled": False, "metadata_enabled": True}
        for schema in (None, 1):
            with self.subTest(schema=schema):
                caps = {"version": 1, "confirmed": True}
                active = settings.copy()
                if schema is not None:
                    caps["config_schema_version"] = schema
                    active["schema_version"] = schema
                preview = Preview.__new__(Preview)
                preview.active = settings
                preview.control = Mock()
                preview.control.read.side_effect = lambda op: active if op == ACTIVE else caps
                preview.draft = Mock(return_value=settings)
                preview.populate = Mock()
                preview.message = Mock()
                preview.update_buttons = Mock()
                preview.submit = lambda job, callback: callback(job(), None)

                preview.change(save=False)
                preview.control.apply.assert_called_once_with(active)
                preview.populate.assert_called_once_with(settings)
                preview.change(save=True)
                preview.control.save.assert_called_once_with()

    def test_reconnect_requires_one_matching_session(self):
        try:
            from aiuvc_preview.app import matching_session
        except ImportError:
            self.skipTest("Tk and Pillow are preview dependencies")
        cameras = ["camera A", "camera B", "older firmware"]
        closed = Mock()
        def probe(device):
            if device == "older firmware":
                raise UnsupportedCamera("No setting controls")
            return Mock(transport=Mock(close=closed)), {"session": device}
        with patch("aiuvc_preview.app.probe", side_effect=probe):
            self.assertEqual(matching_session(cameras, "camera B"), "camera B")
            self.assertIsNone(matching_session(cameras, "disconnected"))
            self.assertIsNone(matching_session(["camera A", "camera A"], "camera A"))
        self.assertEqual(closed.call_count, 6)

    def test_unconfirmed_camera_disables_save_and_allows_reapply(self):
        try:
            from aiuvc_preview.app import Preview
        except ImportError:
            self.skipTest("Tk and Pillow are preview dependencies")
        preview = Preview.__new__(Preview)
        preview.active = {"model": "sample"}
        preview.control = Mock()
        preview.busy = preview.restoring = preview.confirmed = preview.checking_confirmation = False
        preview.modes = {}
        preview.confirmation_check_due = 0
        preview.draft = Mock(return_value=preview.active.copy())
        preview.all_classes = Mock()
        preview.toggles = []
        for name in ("model", "threshold_entry", "all_button", "classes", "apply", "save",
                     "picker", "refresh", "message", "resolution_picker", "fps_picker"):
            setattr(preview, name, Mock())
        preview.update_buttons()
        preview.apply.configure.assert_called_with(state="normal")
        preview.save.configure.assert_called_with(state="disabled")

        preview.submit = lambda job, callback: callback(job(), None)
        preview.control.read.side_effect = [{"version": 1, "confirmed": True}, preview.active]
        preview.refresh_confirmation(1)
        self.assertTrue(preview.confirmed)
        preview.apply.configure.assert_called_with(state="disabled")
        preview.save.configure.assert_called_with(state="normal")

    def test_discovery_retries_missing_session_with_another_camera_present(self):
        try:
            from aiuvc_preview.app import Preview
        except ImportError:
            self.skipTest("Tk and Pillow are preview dependencies")
        preview = Preview.__new__(Preview)
        preview.generation = 1
        preview.ffmpeg = "ffmpeg"
        preview.release = Mock()
        preview.update_buttons = Mock()
        preview.picker = Mock()
        preview.root = Mock()
        preview.message = Mock()
        preview.select = Mock()
        preview.submit = lambda job, callback: callback(job(), None)
        other_camera = SimpleNamespace(display="Another camera")
        with (patch("aiuvc_preview.app.find_cameras", return_value=[other_camera]),
              patch("aiuvc_preview.app.matching_session", return_value=None)):
            preview.discover(expected="selected session")
            preview.root.after.assert_called_once()
            preview.select.assert_not_called()

            preview.root.after.reset_mock()
            preview.discover(expected="selected session", attempts=4)
            preview.root.after.assert_not_called()
            preview.select.assert_not_called()
            preview.message.set.assert_called_with("Select a camera to open it.")

    def test_overlay_on_exact_source_frame(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is a preview dependency")
        raw = io.BytesIO()
        Image.new("RGB", (64, 48)).save(raw, "JPEG")
        jpeg = raw.getvalue()
        record = dict(version=1, stream_id=1, frame_id=1, capture_time_us=100,
                      encode_pts_us=100, source_frame_id=1, source_capture_time_us=100,
                      completed_time_us=120, result_age_us=0, model_id="yolov8n",
                      label_set_id="coco", width=64, height=48, status="valid",
                      overlay_drawn=False, reused=False, truncated=False,
                      detections=[dict(class_id=0, confidence=0.9, bbox=[4, 5, 40, 40])])
        payload = b"K230AIUVC\0" + json.dumps(record).encode()
        frame = jpeg[:2] + b"\xff\xef" + (2+len(payload)).to_bytes(2, "big") + payload + jpeg[2:]
        expected_pixel = (0, 255, 255)
        tagged, parsed = display_frame(frame, True, {}, ["person"], (64, 48))
        self.assertEqual(parsed, record)
        self.assertEqual(tagged.getpixel((39, 39)), expected_pixel)
        self.assertNotEqual(tagged.getpixel((40, 40)), expected_pixel)
        plain, missing = display_frame(jpeg, True, {}, [], (64, 48))
        self.assertIsNone(missing)
        self.assertNotEqual(plain.getpixel((39, 39)), expected_pixel)
        hidden, _ = display_frame(frame, False, {}, [], (64, 48))
        self.assertEqual(plain.tobytes(), hidden.tobytes())


if __name__ == "__main__":
    unittest.main()

