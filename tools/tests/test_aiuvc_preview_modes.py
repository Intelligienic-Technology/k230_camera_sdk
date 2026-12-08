"""Regression tests for enumerated capture modes and confidence editing."""
import errno
from fractions import Fraction
import io
from pathlib import Path
import queue
import subprocess
import sys
import threading
import unittest
from unittest.mock import ANY, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aiuvc_preview.capture import Capture
from aiuvc_preview.devices import Camera, UnsupportedCamera
from aiuvc_preview.modes import (FRAME_INTERVAL, FRAME_SIZE, MJPEG, closest_mode,
                                 find_modes, rate_label)


class ModeDiscoveryTests(unittest.TestCase):
    @patch("aiuvc_preview.modes.subprocess.run")
    def test_dshow_lists_mjpeg_rates_for_exact_moniker(self, run):
        run.return_value = Mock(returncode=1, stdout="""
[dshow @ 0x1]   pixel_format=yuyv422 min s=640x360 fps=15 max s=640x360 fps=30
[dshow @ 0x1]   vcodec=mjpeg min s=1920x1080 fps=30 max s=1920x1080 fps=30
[dshow @ 0x1]   vcodec=mjpeg min s=1280x720 fps=30 max s=1280x720 fps=60.0002
[dshow @ 0x1]   vcodec=mjpeg min s=1280x720 fps=30 max s=1280x720 fps=30
[dshow @ 0x1]   vcodec=mjpeg min s=640x360 fps=15 max s=1920x1080 fps=30
Error opening input: Immediate exit requested
""")
        camera = Camera("USB camera", "@device_pnp_camera", "dshow")
        self.assertEqual(find_modes("ffmpeg.exe", camera), {
            "1280x720": (30, Fraction("60.0002")), "1920x1080": (30,),
        })
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][-1], "video=@device_pnp_camera")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux V4L2 ioctls")
    def test_v4l2_mode_pairing_and_device_identity(self):
        camera = Camera("USB camera", "/dev/video0", "v4l2")

        def ioctl(fd, request, data):
            self.assertEqual(fd, 7)
            if request == 0xc02c564a:
                index, pixel_format, *_ = FRAME_SIZE.unpack(data)
                self.assertEqual(pixel_format, MJPEG)
                sizes = [(640, 360), (1280, 720)]
                if index < len(sizes):
                    FRAME_SIZE.pack_into(data, 0, index, pixel_format, 1, *sizes[index], *([0] * 6))
                    return
            elif request == 0xc034564b:
                index, pixel_format, width, height, *_ = FRAME_INTERVAL.unpack(data)
                self.assertEqual(pixel_format, MJPEG)
                expected = {(640, 360): [333333], (1280, 720): [333333, 166666]}[width, height]
                if index < len(expected):
                    FRAME_INTERVAL.pack_into(data, 0, index, pixel_format, width, height,
                                             1, expected[index], 10_000_000, *([0] * 6))
                    return
            else:
                self.fail(f"Unexpected ioctl {request:#x}")
            raise OSError(errno.EINVAL, "End of enumeration")

        with (patch("aiuvc_preview.modes.os.open", return_value=7) as open_device,
              patch("aiuvc_preview.modes.os.close") as close_device,
              patch("aiuvc_preview.modes.linux_capture_identity") as identity,
              patch("fcntl.ioctl", side_effect=ioctl)):
            slow = Fraction(10_000_000, 333333)
            fast = Fraction(10_000_000, 166666)
            self.assertEqual(find_modes("ffmpeg", camera), {"640x360": (slow,), "1280x720": (slow, fast)})
            self.assertEqual([call.args for call in identity.call_args_list], [(camera, 7)] * 2)
            open_device.assert_called_once()
            close_device.assert_called_once_with(7)

            identity.side_effect = [None, ValueError("Selected camera changed")]
            with self.assertRaisesRegex(ValueError, "Selected camera changed"):
                find_modes("ffmpeg", camera)
            self.assertEqual(close_device.call_count, 2)

    def test_preference_and_tie_break_keep_advertised_pairs(self):
        modes = {"800x500": (25, 35), "1600x500": (60,)}
        self.assertEqual(closest_mode(modes, "1200x500", 30), ("800x500", 25))
        self.assertEqual(closest_mode(modes, "1600x500", 30), ("1600x500", 60))
        self.assertEqual(rate_label(Fraction(10_000_000, 166666)), "60")
        self.assertEqual(rate_label(Fraction(30000, 1001)), "29.97")


class CaptureStartupTests(unittest.TestCase):
    @patch("aiuvc_preview.capture.subprocess.Popen")
    def test_wrong_resolution_does_not_confirm_capture(self, popen):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is a preview dependency")

        output = io.BytesIO()
        Image.new("RGB", (64, 48)).save(output, "JPEG")
        jpeg = output.getvalue()
        stream = (b"--test\r\nContent-type: image/jpeg\r\nContent-length: " +
                  str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n--test\r\n")
        camera = Camera("USB camera", "@device_pnp_camera", "dshow")
        lost = Mock()
        popen.return_value = Mock(stdout=io.BytesIO(stream), stderr=io.BytesIO(), poll=Mock(return_value=0))
        capture = Capture("ffmpeg.exe", camera, "640x360", 30, lost, expected_size=(640, 360))
        capture.wait_closed()
        self.assertEqual(capture.take(), (None, 0))
        lost.assert_called_once_with("Camera returned 64x48 instead of the selected resolution")

        lost.reset_mock()
        popen.return_value.stdout = io.BytesIO(stream)
        popen.return_value.stderr = io.BytesIO()
        capture = Capture("ffmpeg.exe", camera, "64x48", 30, lost, expected_size=(64, 48))
        capture.wait_closed()
        self.assertEqual(capture.take(), (jpeg, 1))


class CaptureShutdownTests(unittest.TestCase):
    """Exercise the pipe and process lifecycle with a stand-in for FFmpeg."""

    CHILD_CODE = (
        "import sys, threading\n"
        "sys.stdout.buffer.write(b'--test\\r\\n')\n"
        "sys.stdout.buffer.flush()\n"
        "if sys.stdin.buffer.read(1) != b'q':\n"
        "    sys.exit(3)\n"
        "print('received q', file=sys.stderr, flush=True)\n"
        "if sys.argv[1] == 'drain':\n"
        "    sys.stdout.buffer.write(b'x' * (256 * 1024))\n"
        "if sys.argv[1] == 'hang':\n"
        "    threading.Event().wait()\n"
    )

    def setUp(self):
        self.camera = Camera("USB camera", "@device_pnp_camera", "dshow")
        self.lost = Mock()
        self.popen = subprocess.Popen
        self.processes = queue.SimpleQueue()
        self.spawn_gate = None
        self.handoff = None
        self.handoff_state = None
        self.child_mode = "quit"
        patcher = patch("aiuvc_preview.capture.subprocess.Popen", side_effect=self.spawn)
        self.launch = patcher.start()
        self.addCleanup(patcher.stop)

    def spawn(self, command, **options):
        if self.handoff is not None:
            prior = self.handoff
            self.handoff_state = (prior.poll(), prior.stdin is not None and prior.stdin.closed,
                                  prior.stdout.closed, prior.stderr.closed)
        child = self.popen([sys.executable, "-c", self.CHILD_CODE, self.child_mode], **options)
        self.processes.put(child)
        if self.spawn_gate is not None:
            self.spawn_gate.wait(timeout=5)
        return child

    def start_capture(self, previous=None):
        capture = Capture("ffmpeg.exe", self.camera, "1280x720", 30, self.lost, previous=previous)
        child = self.processes.get(timeout=5)
        self.addCleanup(self.cleanup_capture, capture, child)
        return capture, child

    def cleanup_capture(self, capture, child):
        if self.spawn_gate is not None:
            self.spawn_gate.set()
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        capture.worker.join(timeout=5)

    def wait_closed(self, capture):
        capture.worker.join(timeout=5)
        self.assertFalse(capture.worker.is_alive(), "FFmpeg capture worker remained blocked")
        return capture.wait_closed()

    def test_stop_flushes_quit_and_reaps_before_starting_successor(self):
        self.child_mode = "drain"
        previous, child = self.start_capture()
        self.handoff = child
        previous.close()
        previous.close()
        successor, _ = self.start_capture(previous)
        stopped = self.wait_closed(previous)
        successor.close()
        self.wait_closed(successor)

        self.assertEqual(self.handoff_state, (0, True, True, True))
        self.assertIn("received q", previous.errors)
        self.assertEqual(self.launch.call_args_list[0].kwargs["stdin"], subprocess.PIPE)
        self.assertNotIn("-nostdin", self.launch.call_args_list[0].args[0])
        self.assertIsNotNone(stopped)
        self.assertEqual(stopped.method, "graceful")
        self.lost.assert_not_called()

    def test_stop_kills_and_reaps_an_unresponsive_child(self):
        self.child_mode = "hang"
        capture, child = self.start_capture()
        capture.close()
        self.assertIsNone(child.poll(), "close waited for an unresponsive child")
        stopped = self.wait_closed(capture)

        self.assertNotIn(child.returncode, (None, 0))
        self.assertIn("received q", capture.errors)
        self.assertIsNotNone(stopped)
        self.assertEqual(stopped.method, "forced")
        self.assertTrue(child.stdin.closed and child.stdout.closed and child.stderr.closed)
        self.lost.assert_not_called()

    def test_stop_during_launch_waits_for_graceful_exit(self):
        self.spawn_gate = threading.Event()
        capture, child = self.start_capture()
        capture.close()
        self.spawn_gate.set()
        stopped = self.wait_closed(capture)

        self.assertEqual(child.returncode, 0)
        self.assertIsNotNone(stopped)
        self.assertEqual(stopped.method, "graceful")
        self.lost.assert_not_called()

    def test_cancel_waiting_successor_skips_subprocess_launch(self):
        waiting, finished = threading.Event(), threading.Event()

        def wait_for_previous_capture():
            waiting.set()
            finished.wait(timeout=5)

        previous = Mock(wait_closed=wait_for_previous_capture)
        capture = Capture("ffmpeg.exe", self.camera, "1920x1080", 30, self.lost, previous=previous)
        self.addCleanup(finished.set)
        self.assertTrue(waiting.wait(timeout=5))
        capture.close()
        finished.set()

        self.assertIsNone(self.wait_closed(capture))
        self.launch.assert_not_called()
        self.lost.assert_not_called()


class PreviewEditorTests(unittest.TestCase):
    def setUp(self):
        try:
            from aiuvc_preview import app
        except ImportError:
            self.skipTest("Tk and Pillow are preview dependencies")
        self.app = app

    def test_confidence_edit_rounding_and_bounds(self):
        for typed, formatted in [("0", "0.0"), ("100", "100.0"), (" 37.55% ", "37.6"), ("10.94", "10.9")]:
            with self.subTest(typed=typed):
                self.assertEqual(str(self.app.confidence_percent(typed)), formatted)
        for invalid in ("", "nan", "inf", "-0.01", "100.01", "not a percentage"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.app.confidence_percent(invalid)

    def test_readback_rounding_preserves_exact_draft_until_edited(self):
        preview = self.app.Preview.__new__(self.app.Preview)
        preview.catalog = [{"model": "sample"}]
        preview.model = Mock(get=Mock(return_value="sample"))
        preview.set_classes = Mock()
        preview.all_classes = Mock(get=Mock(return_value=True))
        preview.flags = {"ai_enabled": Mock(get=Mock(return_value=True))}
        preview.threshold = Mock(get=Mock(return_value="30.0"))
        preview.update_buttons = Mock()

        active = {"model": "sample", "classes": "all", "confidence_threshold": 0.300000011920929,
                  "ai_enabled": True}
        preview.populate(active)
        preview.threshold.set.assert_called_once_with("30.0")
        self.assertEqual(preview.draft(), active)
        preview.threshold.get.return_value = "37.55%"
        preview.edit_threshold()
        self.assertEqual(preview.draft()["confidence_threshold"], 0.376)
        preview.format_threshold(None)
        preview.threshold.set.assert_called_with("37.6")

    def mode_preview(self):
        preview = self.app.Preview.__new__(self.app.Preview)
        preview.busy = False
        preview.ffmpeg = "ffmpeg"
        preview.camera = Camera("USB camera", "/dev/video0", "v4l2")
        preview.size, preview.fps = preview.requested_mode = "1280x720", 30
        preview.modes = {"640x360": (60,), "1280x720": (30,), "1920x1080": (30,)}
        preview.last_working_mode = preview.size, preview.fps
        preview.generation = 7
        preview.events = queue.SimpleQueue()
        preview.active = {"ai_enabled": False}
        preview.threshold_edited = True
        preview.capture, preview.control = Mock(), Mock()
        for name in ("resolution_picker", "fps_picker", "update_buttons", "canvas", "info",
                     "message", "disconnected"):
            setattr(preview, name, Mock())
        return preview

    def test_resolution_switch_uses_paired_rate_and_preserves_settings(self):
        preview = self.mode_preview()
        prior, control = preview.capture, preview.control
        preview.resolution_picker.get.return_value = "640x360"
        with patch.object(self.app, "Capture") as capture:
            preview.select_resolution(None)
            prior.close.assert_called_once()
            self.assertEqual(capture.call_args.args[:4], ("ffmpeg", preview.camera, "640x360", 60))
            self.assertEqual(capture.call_args.kwargs, {"previous": prior, "expected_size": (640, 360),
                                                        "on_stop": ANY})
            preview.fps_picker.configure.assert_called_with(values=("60",))
            self.assertTrue(preview.busy)
            preview.capture_ready()
        self.assertFalse(preview.busy)
        self.assertEqual(preview.last_working_mode, ("640x360", 60))
        self.assertIs(preview.control, control)
        self.assertEqual(preview.active, {"ai_enabled": False})
        self.assertTrue(preview.threshold_edited)

    def test_failed_switch_restores_and_ignores_replaced_capture_callback(self):
        preview = self.mode_preview()
        with patch.object(self.app, "Capture", side_effect=[Mock(), Mock()]):
            preview.start_capture("1920x1080", 30)
            replaced = preview.capture_token
            preview.capture_lost((replaced, "Device rejected mode"), None)
            self.assertEqual((preview.size, preview.fps), ("1280x720", 30))
            preview.capture_lost((replaced, "Late exit from rejected mode"), None)
            preview.disconnected.assert_not_called()
            preview.capture_ready()
        self.assertIn("Device rejected mode", preview.message.set.call_args.args[0])
        self.assertIn("Restored 1280x720 at 30 FPS", preview.message.set.call_args.args[0])

    def test_switch_timeout_and_failed_restore_report_both_failures(self):
        preview = self.mode_preview()
        preview.refresh_confirmation = Mock()
        preview.root = Mock()
        with patch.object(self.app, "Capture", side_effect=[Mock(), Mock()]):
            preview.start_capture("1920x1080", 30)
            preview.capture_deadline = 0
            preview.capture.take.return_value = None, 0
            preview.tick()
            self.assertEqual((preview.size, preview.fps), ("1280x720", 30))
            preview.capture_lost((preview.capture_token, "Restore rejected"), None)
        reason, = preview.disconnected.call_args.args
        self.assertIn("1920x1080 at 30 FPS (No JPEG frames arrived)", reason)
        self.assertIn("1280x720 at 30 FPS (Restore rejected)", reason)
        self.assertEqual(preview.disconnected.call_args.kwargs, {"restoring": True})

    def test_probe_failure_uses_requested_mode_on_older_firmware(self):
        preview = self.mode_preview()
        preview.release = Mock()
        preview.picker = Mock()
        preview.start_capture = Mock()
        preview.submit = lambda job, done, stale: done(job(), None)
        with (patch.object(self.app, "find_modes", side_effect=OSError("Query rejected")),
              patch.object(self.app, "probe", side_effect=UnsupportedCamera("USB settings unavailable"))):
            preview.select(preview.camera)
        self.assertEqual(preview.start_capture.call_args.args, ("1280x720", 30))
        self.assertIn("USB settings unavailable", preview.start_capture.call_args.kwargs["ready"])
        self.assertIn("Query rejected", preview.start_capture.call_args.kwargs["ready"])
        self.assertEqual(preview.modes, {})
        self.assertIsNone(preview.control)


if __name__ == "__main__":
    unittest.main()
