"""Host camera inventory and startup selection tests."""

from contextlib import redirect_stderr
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import camera_baseline_discovery as discovery


def device(identifier, *, name="USB Camera", backend="v4l2", mjpeg=True):
    return {"name": name, "identifier": identifier, "backend": backend, "mjpeg": mjpeg}


class DiscoveryInventoryTests(unittest.TestCase):
    def test_dshow_video_devices_with_alternative_names(self):
        log = io.StringIO()
        listing = "\r\n".join([
            '[dshow @ f0] "USB Camera" (video)',
            '[dshow @ f0]   Alternative name "@device_pnp_camera_1"',
            '[dshow @ f0] "USB Camera" (audio, video)',
            '[dshow @ f0]   Alternative name "@device_pnp_camera_2"',
            '[dshow @ f0] "Microphone" (audio)',
            '[dshow @ f0]   Alternative name "@device_cm_audio"',
            'dummy: Immediate exit requested',
        ])
        with patch.object(discovery.subprocess, "run", return_value=subprocess.CompletedProcess(
            [], 1, listing.encode(),
        )):
            devices = discovery.discover_devices("ffmpeg", "dshow", log=log)
        self.assertEqual(devices, [
            device("@device_pnp_camera_1", backend="dshow", mjpeg=None),
            device("@device_pnp_camera_2", backend="dshow", mjpeg=None),
        ])
        self.assertIn('"Microphone" (audio)', log.getvalue())
        self.assertIn("FFmpeg exit status: 1", log.getvalue())

    def test_dshow_multiline_names_keep_their_alternative_identifiers(self):
        # Reproduce the physical lines in the Windows logs using synthetic IDs.
        lines = [
            '[dshow @ f0] "USB2.0 HD UVC WebCam" (video)',
            '[dshow @ f0]   Alternative name "@device_pnp_webcam"',
            '[dshow @ f0] "k230 linux uvc',
            '" (video)',
            '[dshow @ f0]   Alternative name "@device_pnp_k230_1"',
            '[dshow @ f0] "OBS Virtual Camera" (none)',
            '[dshow @ f0]   Alternative name "@device_sw_obs"',
            '[dshow @ f0] "Microphone" (audio)',
            '[dshow @ f0]   Alternative name "@device_cm_audio"',
            '[dshow @ f0] "k230 linux uvc',
            '" (video)',
            '[dshow @ f0]   Alternative name "@device_pnp_k230_2"',
            'dummy: Immediate exit requested',
        ]
        for newline in ("\n", "\r\n", "\r\r\n"):
            with self.subTest(newline=newline):
                listing = subprocess.CompletedProcess([], 1, newline.join(lines).encode())
                with patch.object(discovery.subprocess, "run", return_value=listing):
                    devices = discovery.discover_devices("ffmpeg", "dshow")
                self.assertEqual(devices, [
                    device("@device_pnp_webcam", name="USB2.0 HD UVC WebCam",
                           backend="dshow", mjpeg=None),
                    device("@device_pnp_k230_1", name="k230 linux uvc",
                           backend="dshow", mjpeg=None),
                    device("@device_pnp_k230_2", name="k230 linux uvc",
                           backend="dshow", mjpeg=None),
                ])

    def test_dshow_uses_the_raw_multiline_name_when_alternative_name_is_missing(self):
        for newline in ("\n", "\r\n", "\r\r\n"):
            with self.subTest(newline=newline):
                raw_name = f"  k230{newline}  linux uvc{newline}"
                listing = f'[dshow @ f0] "{raw_name}" (video){newline}'
                self.assertEqual(discovery._parse_dshow(listing), [
                    device(raw_name, name="k230 linux uvc", backend="dshow", mjpeg=None),
                ])

    def test_dshow_unfinished_record_does_not_assign_its_alternative_to_previous_camera(self):
        listing = (
            '[dshow @ f0] "Built-in Webcam" (video)\r\r\n'
            '[dshow @ f0] "Unfinished camera name\r\r\n'
            '[dshow @ f0]   Alternative name "@device_pnp_unfinished"\r\r\n'
            '[dshow @ f0] "k230 linux uvc\r\r\n'
            '" (video)\r\r\n'
            '[dshow @ f0]   Alternative name "@device_pnp_k230"\r\r\n'
        )
        self.assertEqual(discovery._parse_dshow(listing), [
            device("Built-in Webcam", name="Built-in Webcam", backend="dshow", mjpeg=None),
            device("@device_pnp_k230", name="k230 linux uvc", backend="dshow", mjpeg=None),
        ])

    def test_dshow_legacy_headers(self):
        listing = (
            '[dshow @ f0] DirectShow video devices (some may be both video and audio devices)\n'
            '[dshow @ f0] "USB Camera"\n'
            '[dshow @ f0] DirectShow audio devices\n'
            '[dshow @ f0] "Microphone"\n'
        )
        self.assertEqual(discovery._parse_dshow(listing), [
            device("USB Camera", backend="dshow", mjpeg=None),
        ])

    def test_dshow_empty_listing_differs_from_failure(self):
        self.assertEqual(
            discovery._parse_dshow(
                "[dshow @ f0] Could not enumerate video devices (or none found).\n"
                '[dshow @ f0] "Microphone" (audio)\n',
            ),
            [],
        )
        with self.assertRaisesRegex(discovery.DiscoveryError, "device listing"):
            discovery._parse_dshow("[dshow @ f0] Could not create capture graph.\n")

    def test_v4l2_inventory_keeps_non_mjpeg_capture_and_excludes_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            nodes = Path(directory) / "dev"
            sysfs = Path(directory) / "sys"
            nodes.mkdir()
            sysfs.mkdir()
            for number in range(4):
                name = f"video{number}"
                (nodes / name).touch()
                (sysfs / name).mkdir()
                (sysfs / name / "name").write_text(f"Camera {number}\n")
            outputs = [
                "[video4linux2,v4l2 @ f0] Compressed: mjpeg : Motion-JPEG : 1920x1080",
                "[video4linux2 @ f0] Not a video capture device.",
                "[video4linux2 @ f0] Raw       : yuyv422 : YUYV : 640x480",
                "[video4linux2 @ f0] Cannot open video device: Device or resource busy",
            ]
            paths = {"/dev": nodes, "/sys/class/video4linux": sysfs}
            with patch.object(discovery, "Path", side_effect=paths.__getitem__):
                with patch.object(discovery, "_query", side_effect=outputs) as query:
                    devices = discovery.discover_devices("ffmpeg", "v4l2", deadline=42)
            self.assertEqual(devices, [
                device(str(nodes / "video0"), name="Camera 0"),
                device(str(nodes / "video2"), name="Camera 2", mjpeg=False),
                device(str(nodes / "video3"), name="Camera 3", mjpeg=None),
            ])
            for call in query.call_args_list:
                self.assertEqual(call.args[0][2:-1], ["-f", "v4l2", "-list_formats", "all", "-i"])
                self.assertEqual(call.args[2], 42)

    def test_query_timeout_caps_remaining_and_logs_partial_output(self):
        failure = subprocess.TimeoutExpired("ffmpeg", 2, output=b"partial\n")
        log = io.StringIO()
        with patch.object(discovery.time, "monotonic", return_value=100):
            with patch.object(discovery.subprocess, "run", side_effect=failure) as run:
                with self.assertRaisesRegex(discovery.DiscoveryError, "timed out"):
                    discovery.discover_devices("ffmpeg", "dshow", log=log, deadline=102)
        self.assertEqual(run.call_args.kwargs["timeout"], 2)
        self.assertIn("partial", log.getvalue())

    def test_v4l2_unsupported_backend_is_a_failed_query(self):
        with tempfile.TemporaryDirectory() as directory:
            nodes = Path(directory)
            (nodes / "video0").touch()
            with patch.object(discovery, "Path", return_value=nodes):
                with patch.object(discovery, "_query", return_value="Unknown input format: 'v4l2'"):
                    with self.assertRaisesRegex(discovery.DiscoveryError, "could not query V4L2"):
                        discovery.discover_devices("ffmpeg", "v4l2")


class StartupSelectionTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        for name, replacement in (("monotonic", lambda: self.now), ("sleep", self.advance)):
            patcher = patch.object(discovery.time, name, side_effect=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def advance(self, seconds):
        self.now += seconds

    def resolve(self, polls, *, backend="v4l2", before=(), timeout=5, **kwargs):
        with patch.object(discovery, "discover_devices", side_effect=polls):
            return discovery.resolve_startup_device(
                "ffmpeg", backend, before=before, timeout=timeout, **kwargs,
            )

    def test_retries_and_requires_two_consecutive_polls_after_error(self):
        old = device("/dev/video0", mjpeg=False)
        busy_now_mjpeg = dict(old, mjpeg=True)
        new = device("/dev/video2")
        log = io.StringIO()
        selected = self.resolve([
            [],
            [busy_now_mjpeg, new],
            discovery.DiscoveryError("enumeration failed"),
            [busy_now_mjpeg, new],
            [busy_now_mjpeg, new],
        ], before=[old], log=log)
        self.assertEqual(self.now, 4)
        self.assertEqual(selected, dict(new, selection_method="automatic"))
        self.assertIn("enumeration failed", log.getvalue())

    def test_timeout_never_falls_back_to_existing_camera(self):
        old = device("/dev/video0")
        raw = device("/dev/video1", mjpeg=False)
        with self.assertRaisesRegex(discovery.DiscoveryError, "No stable new camera.*--device") as exc:
            self.resolve([[old, raw]] * 3, before=[old], timeout=2.5)
        self.assertEqual(self.now, 2.5)
        self.assertIn("/dev/video0, MJPEG", str(exc.exception))
        self.assertIn("/dev/video1, no MJPEG", str(exc.exception))

    def test_new_second_candidate_delays_selection(self):
        first, second = device("/dev/video0"), device("/dev/video2")
        with self.assertRaisesRegex(discovery.DiscoveryError, "Multiple camera inputs"):
            self.resolve([[first], [first, second], [first, second]], interactive=False)
        self.assertEqual(self.now, 2)

    def test_multiple_stable_devices_require_selection(self):
        first, second = device("/dev/video0"), device("/dev/video2")
        with self.assertRaises(discovery.DiscoveryError) as exc:
            self.resolve([[first, second]] * 2, interactive=False)
        self.assertIn("1. USB Camera (/dev/video0)", str(exc.exception))
        self.assertIn("2. USB Camera (/dev/video2)", str(exc.exception))
        with patch("builtins.input", side_effect=["bad", "2"]), redirect_stderr(io.StringIO()):
            selected = self.resolve([[first, second]] * 2, interactive=True)
        self.assertEqual(selected, dict(second, selection_method="interactive"))

    def test_explicit_duplicate_friendly_names_and_delayed_identifier(self):
        first = device("@camera1", backend="dshow", mjpeg=None)
        second = device("@camera2", backend="dshow", mjpeg=None)
        with self.assertRaisesRegex(discovery.DiscoveryError, "Multiple camera inputs"):
            self.resolve([[first, second]], backend="dshow", requested="USB Camera", interactive=False)
        selected = self.resolve([[first], [first, second]], backend="dshow", requested="@camera2")
        self.assertEqual(selected, dict(second, selection_method="explicit"))
        self.assertEqual(self.now, 1)

    def test_explicit_v4l2_alias_remains_the_capture_input(self):
        with tempfile.TemporaryDirectory() as directory:
            node = Path(directory) / "video0"
            alias = Path(directory) / "alias"
            alias.symlink_to(node)
            match = device(str(node), mjpeg=False)
            selected = self.resolve([[match]], requested=str(alias), before=[match])
            self.assertEqual(selected, dict(match, identifier=str(alias), selection_method="explicit"))

    def test_dshow_requires_mjpeg_advertisement_from_new_input(self):
        old = device("@old", backend="dshow", mjpeg=None)
        raw = device("@raw", backend="dshow", mjpeg=None)
        new = device("@new", backend="dshow", mjpeg=None)
        outputs = [
            "pixel_format=yuyv422", "Cannot open device",
            "pixel_format=yuyv422", "vcodec=mjpeg",
            "pixel_format=yuyv422", "vcodec=mjpeg",
        ]
        with patch.object(discovery, "_query", side_effect=outputs) as query:
            selected = self.resolve([[old, raw, new]] * 3, backend="dshow", before=[old])
        self.assertEqual(selected, dict(new, mjpeg=True, selection_method="automatic"))
        self.assertEqual([call.args[0][-1] for call in query.call_args_list], [
            "video=@raw", "video=@new", "video=@raw", "video=@new", "video=@raw", "video=@new",
        ])

    def test_dshow_probe_failure_appears_in_timeout(self):
        new = device("@new", backend="dshow", mjpeg=None)
        log = io.StringIO()
        with patch.object(discovery, "_query", return_value="Cannot open device"):
            with self.assertRaises(discovery.DiscoveryError) as exc:
                self.resolve([[new]], backend="dshow", timeout=1, log=log)
        self.assertIn("did not return DirectShow video formats for @new", str(exc.exception))
        self.assertIn("USB Camera (@new, MJPEG unknown)", str(exc.exception))
        self.assertIn("did not return DirectShow video formats for @new", log.getvalue())

    def test_interrupt_propagates(self):
        with self.assertRaises(KeyboardInterrupt):
            self.resolve([KeyboardInterrupt()])
        devices = [device("/dev/video0"), device("/dev/video2")]
        with patch("builtins.input", side_effect=KeyboardInterrupt), redirect_stderr(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                self.resolve([devices, devices], interactive=True)


if __name__ == "__main__":
    unittest.main()
