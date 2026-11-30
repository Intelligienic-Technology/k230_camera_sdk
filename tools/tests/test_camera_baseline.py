"""Exercise host capture accounting and reports without a connected camera."""

import contextlib
import errno
import importlib.util
import io
import json
from pathlib import Path
import platform
import queue
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

TOOLS = Path(__file__).resolve().parents[1]
SCRIPT = TOOLS / "camera-baseline.py"
SPEC = importlib.util.spec_from_file_location("camera_baseline", SCRIPT)
BASELINE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BASELINE)

FAKE_FFMPEG = """\
import os
from pathlib import Path
import signal
import sys
import time

args = sys.argv[1:]
if "-version" in args:
    print("ffmpeg version 6.1-test")
    sys.exit()
if "-devices" in args:
    print(" D  video4linux2,v4l2 Video4Linux2 input device")
    sys.exit()
if "-list_devices" in args:
    listing = [
        '[dshow @ 0x1] "k230 linux uvc" (video)',
        '[dshow @ 0x1]   Alternative name "@device_pnp_old-camera"',
    ]
    if Path(__file__).with_name("uart-started").exists():
        listing.extend([
            '[dshow @ 0x1] "k230 linux uvc',
            '" (video)',
            '[dshow @ 0x1]   Alternative name "@device_pnp_new-camera"',
        ])
    sys.stdout.buffer.write("\\r\\r\\n".join(listing).encode())
    sys.exit(1)
if "-list_options" in args:
    if args[args.index("-i") + 1] == "video=@device_pnp_new-camera":
        print("[dshow @ 0x1] vcodec=mjpeg min s=640x360 fps=30 max s=640x360 fps=30")
    sys.exit(1)

mode = args[args.index("-video_size") + 1]
fps = args[args.index("-framerate") + 1]
capture_input = args[args.index("-i") + 1]
device = capture_input.removeprefix("video=")
sampling = args[-1].endswith(".jpg")

if device == "broken" and mode == "640x360":
    print("Device open failed", file=sys.stderr)
    sys.exit(1)

print(f"Input #0, mjpeg, {mode}, {fps} fps, from {capture_input!r}", file=sys.stderr, flush=True)
if device == "no-frames":
    sys.stdin.readline()
    sys.exit()
if sampling and device == "broken-sample":
    print("Sample capture failed", file=sys.stderr)
    sys.exit(1)
if not sampling and device == "decode-errors":
    print("[mjpeg @ 0x1] [warning] warning", file=sys.stderr)
    print("[mjpeg @ 0x1] [error] invalid marker", file=sys.stderr)
    print("[mjpeg @ 0x1] [error] corrupt scan", file=sys.stderr)

size = "320x180" if device == "wrong-dimensions" else mode
frame_total = 30 if device == "reference-fps" else 3
for number in range(frame_total):
    print(f"[Parsed_showinfo_0 @ 0x1] n: {number} pts: {number} s:{size} "
          "fmt:yuvj420p", file=sys.stderr, flush=True)
    if sampling:
        Path(args[-1]).write_bytes(b"sample")
        break
    if device == "interrupt":
        os.kill(os.getppid(), signal.SIGINT)
        break
    if device != "reference-fps":
        time.sleep(0.1)
if not sampling and device != "early-eof":
    sys.stdin.readline()
"""


class CaptureInputTest(unittest.TestCase):
    def test_linux_requests_v4l2_mjpeg(self):
        self.assertEqual(
            BASELINE.capture_input("v4l2", "/dev/video2", BASELINE.CaptureMode("2592x1944", 30)),
            ["-f", "v4l2", "-video_size", "2592x1944", "-framerate", "30",
             "-input_format", "mjpeg", "-i", "/dev/video2"],
        )

    def test_windows_requests_directshow_mjpeg_with_literal_device_name(self):
        self.assertEqual(
            BASELINE.capture_input("dshow", "USB Capture Camera", BASELINE.CaptureMode("640x360", 30)),
            ["-f", "dshow", "-video_size", "640x360", "-framerate", "30",
             "-vcodec", "mjpeg", "-i", "video=USB Capture Camera"],
        )

    def test_both_backends_request_60_fps(self):
        mode = BASELINE.CaptureMode("1920x1080", 60)
        for backend, options in (
            ("v4l2", ["-input_format", "mjpeg", "-i", "camera"]),
            ("dshow", ["-vcodec", "mjpeg", "-i", "video=camera"]),
        ):
            with self.subTest(backend=backend):
                self.assertEqual(
                    BASELINE.capture_input(backend, "camera", mode),
                    ["-f", backend, "-video_size", "1920x1080", "-framerate", "60", *options],
                )


class CaptureAccountingTest(unittest.TestCase):
    def test_counts_only_frames_received_inside_window_even_if_read_late(self):
        events = queue.Queue()
        for timestamp, size in (
            (100, "640x360"),
            (100.5, "640x360"),
            (101.5, "640x360"),
            (102, "320x180"),
            (103, "320x180"),
        ):
            events.put((timestamp, size))
        result = {
            "mode": "640x360", "observed_size": None, "frame_count": 0, "error": None,
        }
        with patch.object(BASELINE.time, "monotonic", return_value=105):
            BASELINE.count_frames(events, result, 2, 101)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["frame_count"], 2)
        self.assertEqual(result["mean_fps"], 1)

    def test_threshold_compares_unrounded_decoded_fps(self):
        for target, threshold in ((60, 58.2), (30, 29.1)):
            mode = BASELINE.CaptureMode("1920x1080", target)
            for measured, meets_threshold in ((threshold, True), (threshold - 0.0001, False)):
                with self.subTest(target=target, measured=measured), tempfile.TemporaryDirectory() as temporary:
                    process = Mock(stderr=io.BytesIO())
                    process.poll.return_value = 0

                    def count_frames(events, result, duration, first_frame_deadline):
                        result.update(status="ok", mean_fps=measured)

                    with patch.object(BASELINE, "start_ffmpeg", return_value=process):
                        with patch.object(BASELINE, "count_frames", side_effect=count_frames):
                            result = BASELINE.measure(
                                "ffmpeg", "v4l2", "camera", mode, 1, Path(temporary), f"1920x1080-{target}fps",
                            )
                    self.assertEqual(result["fps_reference"], threshold)
                    self.assertEqual(result["meets_fps_reference"], meets_threshold)

    def test_invalid_durations_are_rejected_at_argument_parsing(self):
        for duration in ("nan", "inf", "-inf", "0", "-1"):
            with self.subTest(duration=duration), contextlib.redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as error:
                    BASELINE.parse_args([
                        "--device", "camera", "--runtime-distro", "debian13",
                        "--image-id", "image", f"--duration={duration}",
                    ])
                self.assertEqual(error.exception.code, 2)
                self.assertIn("duration must be a positive finite number", stderr.getvalue())


class CaptureShutdownTest(unittest.TestCase):
    def test_exited_ffmpeg_stdin_error_preserves_failed_mode(self):
        process = Mock()
        process.poll.return_value = 1
        process.stdin.close.side_effect = OSError(errno.EINVAL, "Invalid argument")
        process.stderr = io.BytesIO(b"[dshow @ 0x1] [error] Could not run graph\n")
        mode = BASELINE.CaptureMode("640x360", 30)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(BASELINE, "start_ffmpeg", return_value=process):
                result = BASELINE.measure("ffmpeg", "dshow", "camera", mode, 1, Path(temporary), "640x360")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["ffmpeg_returncode"], 1)
        self.assertEqual(result["ffmpeg_error_count"], 1)
        self.assertTrue(result["error"])

    def test_quit_pipe_errors_still_wait_for_process(self):
        for operation in ("write", "flush"):
            with self.subTest(operation=operation):
                process = Mock()
                process.poll.return_value = None
                getattr(process.stdin, operation).side_effect = OSError(errno.EINVAL, "Invalid argument")
                self.assertEqual(BASELINE.stop_ffmpeg(process), "quit")
                process.wait.assert_called_once_with(timeout=2)


class DiscoveryArgumentsTest(unittest.TestCase):
    def assert_argument_error(self, arguments, message):
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as error:
                BASELINE.parse_args(arguments)
        self.assertEqual(error.exception.code, 2)
        self.assertIn(message, stderr.getvalue())

    def test_device_can_be_omitted_only_for_automated_startup(self):
        identity = ["--runtime-distro", "debian13", "--image-id", "test-image"]
        serial_port = ["--serial-port", "/dev/ttyUSB0"]
        args = BASELINE.parse_args([*identity, *serial_port, "--start-camera"])
        self.assertIsNone(args.device)
        self.assert_argument_error(identity, "--device is required")
        self.assert_argument_error([*identity, *serial_port], "--device is required")
        self.assert_argument_error([*identity, "--start-camera"], "--start-camera requires --serial-port")
        self.assert_argument_error([*serial_port, "--start-camera"], "capture runs require")

    def test_serial_quiet_requires_serial_port_and_defaults_off(self):
        arguments = ["--device", "camera", "--runtime-distro", "debian13"]
        self.assertFalse(BASELINE.parse_args(arguments).serial_quiet)
        self.assertFalse(BASELINE.parse_args([*arguments, "--serial-port", "COM3"]).serial_quiet)
        self.assertTrue(BASELINE.parse_args([
            *arguments, "--serial-port", "COM3", "--serial-quiet",
        ]).serial_quiet)
        self.assert_argument_error([*arguments, "--serial-quiet"], "--serial-quiet requires --serial-port")

    def test_listing_rejects_capture_options_even_when_defaults_are_explicit(self):
        for option in (
            ["--start-camera"], ["--device", "/dev/video0"], ["--serial-port", "/dev/ttyUSB0"],
            ["--serial-quiet"],
            ["--duration", "600"], ["--baud", "115200"], ["--username", "root"],
            ["--runtime-distro", "debian13"], ["--mode", "640x360"], ["--output-dir", "."],
            ["--camera-profile", "imx335"],
        ):
            with self.subTest(option=option):
                self.assert_argument_error(["--list-devices", *option], "cannot be combined")

    def test_listing_prints_structured_capture_identity(self):
        discover = Mock(return_value=[{"name": "USB Camera", "identifier": "/dev/video2"}])
        module = SimpleNamespace(discover_devices=discover)
        with patch.dict(sys.modules, {"camera_baseline_discovery": module}):
            with patch.object(BASELINE, "host_backend", return_value="v4l2"):
                with contextlib.redirect_stdout(io.StringIO()) as stdout:
                    self.assertEqual(BASELINE.main(["--list-devices", "--ffmpeg", "custom-ffmpeg"]), 0)
        self.assertEqual(stdout.getvalue(), "USB Camera  /dev/video2\n")
        discover.assert_called_once_with("custom-ffmpeg", "v4l2")


class CameraProfileTest(unittest.TestCase):
    required_args = ("--device", "camera", "--runtime-distro", "debian13")

    def test_legacy_cli_runs_imx335_modes_in_original_order(self):
        args = BASELINE.parse_args(self.required_args)
        self.assertEqual(args.camera_profile, "imx335")
        self.assertEqual(args.modes, [
            ("640x360", 30), ("1280x720", 30), ("1920x1080", 30), ("2592x1944", 30),
        ])

    def test_gc2093_runs_every_advertised_rate(self):
        args = BASELINE.parse_args([*self.required_args, "--camera-profile", "gc2093"])
        self.assertEqual(args.modes, [
            ("1920x1080", 60), ("1920x1080", 30),
            ("1280x720", 60), ("1280x720", 30),
            ("640x360", 60), ("640x360", 30),
        ])

    def test_repeatable_mode_selects_all_rates_in_requested_resolution_order(self):
        args = BASELINE.parse_args([
            *self.required_args, "--camera-profile", "gc2093",
            "--mode", "640x360", "--mode", "1920x1080", "--mode", "640x360",
        ])
        self.assertEqual(args.modes, [
            ("640x360", 60), ("640x360", 30), ("1920x1080", 60), ("1920x1080", 30),
        ])

    def test_invalid_profile_and_mode_fail_before_running_capture(self):
        for options, invalid_value in (
            (["--camera-profile", "unknown"], "unknown"),
            (["--camera-profile", "gc2093", "--mode", "2592x1944"], "2592x1944"),
            (["--camera-profile", "gc2093", "--mode", "1920x1080@60"], "1920x1080@60"),
        ):
            with self.subTest(options=options), contextlib.redirect_stderr(io.StringIO()) as stderr:
                with patch.object(BASELINE, "run") as run, self.assertRaises(SystemExit) as error:
                    BASELINE.main([*self.required_args, *options])
                run.assert_not_called()
                self.assertEqual(error.exception.code, 2)
                self.assertIn(invalid_value, stderr.getvalue())


@unittest.skipUnless(platform.system() == "Linux", "fake FFmpeg executable uses a Unix shebang")
class BaselineReportTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.ffmpeg = self.directory / "ffmpeg"
        self.ffmpeg.write_text(
            f"#!{sys.executable}\n" + FAKE_FFMPEG,
            encoding="utf-8",
        )
        self.ffmpeg.chmod(0o755)

    def baseline_args(self, device, *modes):
        args = [
            "--ffmpeg", str(self.ffmpeg),
            "--runtime-distro", "debian13",
            "--image-id", "test-image",
            "--duration", "1",
            "--output-dir", str(self.directory),
        ]
        if device is not None:
            args.extend(("--device", device))
        for mode in modes:
            args.extend(("--mode", mode))
        return args

    def read_reports(self):
        directories = list(self.directory.glob("camera-baseline-*"))
        self.assertEqual(len(directories), 1)
        output = directories[0]
        self.assertTrue((output / "summary.txt").is_file())
        report = json.loads((output / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["runtime_distro"], "debian13")
        self.assertEqual(report["image_id"], "test-image")
        return report, output

    def run_baseline(self, device, *modes):
        command = [sys.executable, str(SCRIPT), *self.baseline_args(device, *modes)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        report, output = self.read_reports()
        return result, report, output

    def test_decoded_count_and_elapsed_time_determine_fps(self):
        result, report, directory = self.run_baseline("test-camera", "640x360")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        mode, = report["modes"]
        self.assertEqual(mode["frame_count"], 2)
        self.assertEqual(mode["observed_size"], "640x360")
        self.assertEqual(mode["measured_seconds"], 1)
        self.assertEqual(mode["mean_fps"], 2)
        self.assertEqual(mode["fps_reference"], 29.1)
        self.assertFalse(mode["meets_fps_reference"])
        self.assertTrue((directory / "sample-640x360.jpg").is_file())
        self.assertIn("30 fps", (directory / "ffmpeg-640x360.log").read_text())

    def test_below_reference_preserves_successful_capture_exit_status(self):
        result, report, directory = self.run_baseline("reference-fps", "640x360")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        mode, = report["modes"]
        self.assertEqual(mode["mean_fps"], 29)
        self.assertFalse(mode["meets_fps_reference"])
        self.assertIn("below 29.1 fps reference", (directory / "summary.txt").read_text())

    def test_gc2093_keeps_separate_reports_and_artifacts_for_both_1080p_rates(self):
        for backend in ("v4l2", "dshow"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory(dir=self.directory) as output:
                args = [*self.baseline_args("test-camera", "1920x1080"),
                        "--camera-profile", "gc2093", "--output-dir", output]
                with patch.object(BASELINE, "host_backend", return_value=backend):
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(BASELINE.main(args), 0)

                directory, = Path(output).glob("camera-baseline-*")
                report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
                expected = [
                    {"mode": "1920x1080", "requested_fps": 60, "fps_reference": 58.2},
                    {"mode": "1920x1080", "requested_fps": 30, "fps_reference": 29.1},
                ]
                self.assertEqual(report["schema_version"], 2)
                self.assertEqual(report["camera_profile"], "gc2093")
                self.assertEqual(report["requested_modes"], expected)
                self.assertEqual([{key: result[key] for key in expected[0]} for result in report["modes"]],
                                 expected)

                summary = (directory / "summary.txt").read_text(encoding="utf-8")
                self.assertIn("gc2093", summary)
                for result in report["modes"]:
                    rate = result["requested_fps"]
                    self.assertEqual(result["sample_image"], f"sample-1920x1080-{rate}fps.jpg")
                    self.assertTrue((directory / result["sample_image"]).is_file())
                    self.assertIn(f"1920x1080 @ {rate} fps", summary)
                    self.assertIn(f"{result['fps_reference']:g} fps reference", summary)
                    for log in ("ffmpeg_log", "sample_log"):
                        with self.subTest(rate=rate, log=log):
                            self.assertIn(f"1920x1080-{rate}fps", result[log])
                            self.assertIn(f"{rate} fps", (directory / result[log]).read_text())

    def test_wrong_decoded_dimensions_fail_even_with_nominal_fps(self):
        result, report, _ = self.run_baseline("wrong-dimensions", "640x360")
        self.assertNotEqual(result.returncode, 0)
        mode, = report["modes"]
        self.assertEqual(mode["observed_size"], "320x180")
        self.assertTrue(mode["error"])

    def test_device_failure_preserves_report_and_continues_other_modes(self):
        result, report, directory = self.run_baseline("broken", "640x360", "1280x720")
        self.assertNotEqual(result.returncode, 0)
        failed, measured = report["modes"]
        self.assertEqual(failed["frame_count"], 0)
        self.assertTrue(failed["error"])
        self.assertEqual(measured["frame_count"], 2)
        self.assertIn("Device open failed", (directory / "ffmpeg-640x360.log").read_text())

    def test_windows_stdin_close_errors_do_not_abort_the_report_or_later_modes(self):
        start = BASELINE.start_ffmpeg

        def start_with_closed_pipe_error(command, stderr):
            process = start(command, stderr)
            stream = process.stdin

            def close():
                stream.close()
                raise OSError(errno.EINVAL, "Invalid argument")

            process.stdin = Mock(wraps=stream)
            process.stdin.close.side_effect = close
            return process

        with patch.object(BASELINE, "start_ffmpeg", side_effect=start_with_closed_pipe_error):
            with contextlib.redirect_stdout(io.StringIO()):
                status = BASELINE.main(self.baseline_args("broken", "640x360", "1280x720"))
        self.assertEqual(status, 1)
        report, directory = self.read_reports()
        self.assertIsNone(report["error"])
        failed, measured = report["modes"]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["ffmpeg_returncode"], 1)
        self.assertNotIn("Invalid argument", failed["error"])
        self.assertEqual(measured["status"], "ok")
        self.assertTrue((directory / measured["sample_image"]).is_file())

    def test_interruption_preserves_report(self):
        result, report, _ = self.run_baseline("interrupt", "640x360")
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertTrue(report["interrupted"])
        mode, = report["modes"]
        self.assertEqual(mode["status"], "interrupted")

    def test_early_eof_preserves_partial_count_without_reporting_fps(self):
        result, report, _ = self.run_baseline("early-eof", "640x360")
        self.assertNotEqual(result.returncode, 0)
        mode, = report["modes"]
        self.assertEqual(mode["status"], "failed")
        self.assertEqual(mode["frame_count"], 2)
        self.assertIsNone(mode["mean_fps"])
        self.assertIsNone(mode["meets_fps_reference"])
        self.assertTrue(mode["error"])

    def test_ffmpeg_errors_are_counted_in_timed_capture(self):
        _, report, _ = self.run_baseline("decode-errors", "640x360")
        mode, = report["modes"]
        self.assertEqual(mode["ffmpeg_error_count"], 2)
        self.assertEqual(mode["frame_count"], 2)

    def test_sample_failure_preserves_completed_measurement(self):
        result, report, directory = self.run_baseline("broken-sample", "640x360")
        self.assertNotEqual(result.returncode, 0)
        mode, = report["modes"]
        self.assertEqual(mode["mean_fps"], 2)
        self.assertIsNone(mode["error"])
        self.assertTrue(mode["sample_error"])
        self.assertIsNone(mode["sample_image"])
        self.assertIn("Sample capture failed", (directory / mode["sample_log"]).read_text())

    def test_no_decoded_frame_times_out_and_preserves_report(self):
        with patch.object(BASELINE, "FIRST_FRAME_TIMEOUT", 0.25):
            with patch("builtins.print"):
                exit_code = BASELINE.main(self.baseline_args("no-frames", "640x360"))
        self.assertEqual(exit_code, 1)
        report, _ = self.read_reports()
        mode, = report["modes"]
        self.assertEqual(mode["frame_count"], 0)
        self.assertIsNone(mode["observed_size"])
        self.assertIsNone(mode["mean_fps"])
        self.assertIn("No decoded frame within", mode["error"])

    def test_configured_login_user_reaches_serial_session(self):
        serial_session = Mock(pyserial_version="test")
        serial_capture = Mock(return_value=serial_session)
        serial_module = SimpleNamespace(SerialCapture=serial_capture)
        args = [
            *self.baseline_args("test-camera", "640x360"),
            "--serial-port", "/dev/ttyUSB0", "--start-camera",
            "--username", "board-admin",
        ]
        discover = Mock()
        resolve = Mock(return_value={"identifier": "resolved-camera", "name": "USB Camera"})
        discovery_module = SimpleNamespace(discover_devices=discover, resolve_startup_device=resolve)
        with patch.dict(sys.modules, {
            "camera_baseline_serial": serial_module, "camera_baseline_discovery": discovery_module,
        }):
            with patch("builtins.print"):
                exit_code = BASELINE.main(args)
        self.assertEqual(exit_code, 0)
        report, directory = self.read_reports()
        self.assertEqual(report["device"], "resolved-camera")
        self.assertEqual(report["discovery"]["requested_device"], "test-camera")
        self.assertEqual(report["discovery"]["selection_method"], "explicit")
        discover.assert_not_called()
        self.assertEqual(resolve.call_args.kwargs["requested"], "test-camera")
        self.assertEqual(resolve.call_args.kwargs["before"], [])
        serial_capture.assert_called_once_with(
            "/dev/ttyUSB0", directory / "serial.log", baud=115200,
            start_camera=True, username="board-admin", quiet=False,
        )
        serial_session.start.assert_called_once()
        serial_session.close.assert_called_once()

    def test_automatic_discovery_snapshots_before_start_and_passes_resolved_id_to_capture(self):
        calls = Mock()
        before = [{"identifier": "existing-camera", "name": "Built-in Camera"}]
        calls.discover.return_value = before
        calls.resolve.return_value = {"identifier": "new-camera", "name": "K230 Camera"}
        calls.serial.pyserial_version = "test"
        serial_module = SimpleNamespace(SerialCapture=Mock(return_value=calls.serial))
        discovery_module = SimpleNamespace(
            discover_devices=calls.discover, resolve_startup_device=calls.resolve,
        )
        args = [*self.baseline_args(None, "640x360"), "--serial-port", "UART", "--start-camera"]
        with patch.dict(sys.modules, {
            "camera_baseline_serial": serial_module, "camera_baseline_discovery": discovery_module,
        }):
            with patch.object(BASELINE, "measure", wraps=BASELINE.measure) as measure:
                with patch.object(BASELINE, "save_sample", wraps=BASELINE.save_sample) as sample:
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(BASELINE.main(args), 0)
        self.assertEqual([call[0] for call in calls.mock_calls],
                         ["discover", "serial.start", "resolve", "serial.close"])
        self.assertIs(calls.resolve.call_args.kwargs["before"], before)
        self.assertIsNone(calls.resolve.call_args.kwargs["requested"])
        self.assertEqual(measure.call_args.args[2], "new-camera")
        self.assertEqual(sample.call_args.args[2], "new-camera")
        report, directory = self.read_reports()
        self.assertEqual(report["device"], "new-camera")
        discovery = report["discovery"]
        self.assertEqual(discovery["selected_display_name"], "K230 Camera")
        self.assertEqual(discovery["selection_method"], "automatic")
        self.assertGreaterEqual(discovery["elapsed_seconds"], 0)
        diagnostics = (directory / discovery["log"]).read_text(encoding="utf-8")
        self.assertIn("before serial startup", diagnostics)
        self.assertIn("after serial startup", diagnostics)

    def test_directshow_startup_resolves_new_alternative_identifier_end_to_end(self):
        serial_session = Mock(pyserial_version="test")
        serial_session.start.side_effect = (self.directory / "uart-started").touch
        serial_module = SimpleNamespace(SerialCapture=Mock(return_value=serial_session))
        args = BASELINE.parse_args([
            *self.baseline_args(None, "640x360"), "--serial-port", "UART", "--start-camera",
        ])
        with patch.dict(sys.modules, {"camera_baseline_serial": serial_module}):
            with patch.object(sys, "path", [str(TOOLS), *sys.path]):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(BASELINE.run(args, "dshow"), 0)

        serial_session.close.assert_called_once()
        report, directory = self.read_reports()
        self.assertEqual(report["device"], "@device_pnp_new-camera")
        self.assertEqual(report["discovery"]["selected_display_name"], "k230 linux uvc")
        self.assertEqual(report["discovery"]["selection_method"], "automatic")
        diagnostics = (directory / "discovery.log").read_text(encoding="utf-8")
        before, after = diagnostics.split("Waiting for a capture device after serial startup")
        self.assertIn("@device_pnp_old-camera", before)
        self.assertNotIn("@device_pnp_new-camera", before)
        self.assertEqual(after.count("-list_devices"), 2)
        self.assertEqual(after.count("-list_options"), 2)
        self.assertEqual(after.count("vcodec=mjpeg"), 2)
        probes = [line for line in after.splitlines() if "-list_options" in line]
        for probe in probes:
            self.assertIn("video=@device_pnp_new-camera", probe)
        mode, = report["modes"]
        for log in (mode["ffmpeg_log"], mode["sample_log"]):
            self.assertIn("video=@device_pnp_new-camera", (directory / log).read_text(encoding="utf-8"))

    def test_discovery_and_startup_failures_preserve_reports_and_close_owned_uart(self):
        for phase, failure, status in (
            ("discover", subprocess.TimeoutExpired("query", 10), 1),
            ("start", RuntimeError("UART startup failed"), 1),
            ("resolve", RuntimeError("No capture candidate"), 1),
            ("resolve", KeyboardInterrupt(), 130),
        ):
            with self.subTest(phase=phase, failure=type(failure).__name__):
                serial_session = Mock(pyserial_version="test")
                serial_module = SimpleNamespace(SerialCapture=Mock(return_value=serial_session))
                discover = Mock(return_value=[])
                resolve = Mock()
                discovery_module = SimpleNamespace(
                    discover_devices=discover, resolve_startup_device=resolve,
                )
                action = {"discover": discover, "start": serial_session.start, "resolve": resolve}
                action[phase].side_effect = failure
                with tempfile.TemporaryDirectory(dir=self.directory) as output:
                    args = [
                        *self.baseline_args(None, "640x360"), "--serial-port", "UART", "--start-camera",
                        "--output-dir", output,
                    ]
                    with patch.dict(sys.modules, {
                        "camera_baseline_serial": serial_module, "camera_baseline_discovery": discovery_module,
                    }):
                        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                            self.assertEqual(BASELINE.main(args), status)
                    directory, = Path(output).glob("camera-baseline-*")
                    report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
                    self.assertIsNone(report["device"])
                    self.assertEqual(report["modes"], [])
                    self.assertTrue(report["finished_at_utc"])
                    self.assertEqual(report["interrupted"], status == 130)
                    self.assertTrue((directory / report["discovery"]["log"]).is_file())
                    self.assertTrue((directory / "summary.txt").is_file())
                    if status == 1:
                        self.assertEqual(report["error"], str(failure))
                if phase == "discover":
                    serial_module.SerialCapture.assert_not_called()
                    serial_session.close.assert_not_called()
                else:
                    serial_session.close.assert_called_once()
