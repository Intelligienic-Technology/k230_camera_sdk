#!/usr/bin/env python3
"""Measure decoded MJPEG frame delivery from a selected USB camera."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import platform
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import NamedTuple


FPS_REFERENCE_PERCENT = 97
FIRST_FRAME_TIMEOUT = 30
SAMPLE_TIMEOUT = 30
DISCOVERY_SNAPSHOT_TIMEOUT = 10
FRAME_LINE = re.compile(r"\[Parsed_showinfo_\d+ @ [^\]]+\].*?\bn:\s*\d+.*?\bs:(\d+x\d+)\b")
FFMPEG_ERROR = re.compile(r"\[(?:error|fatal|panic)\]")
FFMPEG_OPTIONS = ("-hide_banner", "-loglevel", "level+info", "-nostats")


class CaptureMode(NamedTuple):
    resolution: str
    requested_fps: int

    @property
    def fps_reference(self):
        return self.requested_fps * FPS_REFERENCE_PERCENT / 100


CAMERA_PROFILES = {
    "imx335": (
        CaptureMode("640x360", 30),
        CaptureMode("1280x720", 30),
        CaptureMode("1920x1080", 30),
        CaptureMode("2592x1944", 30),
    ),
    "gc2093": (
        CaptureMode("1920x1080", 60),
        CaptureMode("1920x1080", 30),
        CaptureMode("1280x720", 60),
        CaptureMode("1280x720", 30),
        CaptureMode("640x360", 60),
        CaptureMode("640x360", 30),
    ),
}


def host_backend():
    system = platform.system()
    if system == "Windows":
        return "dshow"
    if system == "Linux":
        return "v4l2"
    raise RuntimeError(f"Unsupported capture host: {system}")


def list_devices(ffmpeg, backend):
    from camera_baseline_discovery import discover_devices

    devices = discover_devices(ffmpeg, backend)
    if not devices:
        print("No host video capture devices found.")
    for device in devices:
        print(f"{device['name']}  {device['identifier']}")


def capture_input(backend, device, mode):
    options = ["-f", backend, "-video_size", mode.resolution, "-framerate", str(mode.requested_fps)]
    if backend == "v4l2":
        return options + ["-input_format", "mjpeg", "-i", device]
    return options + ["-vcodec", "mjpeg", "-i", f"video={device}"]


def capture_command(ffmpeg, backend, device, mode):
    return [
        ffmpeg, *FFMPEG_OPTIONS, *capture_input(backend, device, mode),
        "-map", "0:v:0", "-vf", "showinfo=checksum=0", "-fps_mode", "passthrough",
    ]


def start_ffmpeg(command, stderr):
    # The host owns Ctrl+C and performs bounded shutdown for the capture process.
    group = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        if platform.system() == "Windows" else {"start_new_session": True}
    )
    return subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr,
        **group,
    )


def stop_ffmpeg(process):
    if process.poll() is not None:
        return "exited"
    try:
        process.stdin.write(b"q\n")
        process.stdin.flush()
    except OSError:
        # Windows can report EINVAL rather than EPIPE when FFmpeg closes stdin.
        # Still reap the process or perform the normal bounded termination.
        pass
    try:
        process.wait(timeout=2)
        return "quit"
    except subprocess.TimeoutExpired:
        process.terminate()
    try:
        process.wait(timeout=2)
        return "terminated"
    except subprocess.TimeoutExpired:
        process.kill()
    process.wait(timeout=2)
    return "killed"


def close_ffmpeg_stdin(process):
    try:
        process.stdin.close()
    except OSError:
        # Closing a buffered pipe can repeat a failed flush after FFmpeg exits.
        # It must not replace the capture result or prevent saving later modes.
        pass


def drain_capture(stream, log, events, diagnostics):
    try:
        with stream, log:
            for raw in stream:
                received_at = time.monotonic()
                line = raw.decode("utf-8", errors="replace")
                frame = FRAME_LINE.search(line)
                if frame:
                    events.put((received_at, frame[1]))
                if FFMPEG_ERROR.search(line):
                    diagnostics["ffmpeg_error_count"] += 1
                log.write(raw)
    except OSError as error:
        diagnostics["log_error"] = str(error)
    finally:
        events.put((time.monotonic(), None))


def count_frames(events, result, duration, first_frame_deadline):
    first_frame = None
    deadline = first_frame_deadline
    last_event = None
    try:
        while True:
            try:
                event_time, size = events.get(timeout=min(1, max(0, deadline - time.monotonic())))
            except queue.Empty:
                if time.monotonic() < deadline:
                    continue
                break
            if event_time >= deadline:
                break
            last_event = event_time
            if size is None:
                result["error"] = "FFmpeg stopped emitting logs before the capture window ended"
                break
            if result["observed_size"] is None:
                result["observed_size"] = size
            if size != result["mode"]:
                result["error"] = f"Decoded frame size {size} differs from requested {result['mode']}"
                break
            if first_frame is None:
                first_frame = event_time
                deadline = first_frame + duration
            else:
                result["frame_count"] += 1
    except KeyboardInterrupt:
        if first_frame is not None:
            result["measured_seconds"] = min(duration, time.monotonic() - first_frame)
        raise
    if result["error"] is not None:
        if first_frame is not None:
            result["measured_seconds"] = last_event - first_frame
    elif first_frame is None:
        result["error"] = f"No decoded frame within {FIRST_FRAME_TIMEOUT} seconds"
    else:
        result["measured_seconds"] = duration
        result["mean_fps"] = result["frame_count"] / duration
        result["status"] = "ok"


def requested_mode_fields(mode):
    return {
        "mode": mode.resolution,
        "requested_fps": mode.requested_fps,
        "fps_reference": mode.fps_reference,
    }


def measure(ffmpeg, backend, device, mode, duration, directory, artifact_name):
    result = {
        **requested_mode_fields(mode),
        "status": "failed",
        "frame_count": 0,
        "measured_seconds": None,
        "mean_fps": None,
        "meets_fps_reference": None,
        "observed_size": None,
        "ffmpeg_log": f"ffmpeg-{artifact_name}.log",
        "ffmpeg_returncode": None,
        "ffmpeg_error_count": 0,
        "sample_log": None,
        "sample_image": None,
        "sample_error": None,
        "error": None,
    }
    log = None
    events = queue.Queue()
    process = None
    reader = None
    diagnostics = {"ffmpeg_error_count": 0}
    try:
        log = (directory / result["ffmpeg_log"]).open("wb")
        startup_deadline = time.monotonic() + FIRST_FRAME_TIMEOUT
        command = capture_command(ffmpeg, backend, device, mode) + ["-f", "null", "-"]
        process = start_ffmpeg(command, subprocess.PIPE)
        drain_thread = threading.Thread(
            target=drain_capture, args=(process.stderr, log, events, diagnostics), daemon=True,
        )
        drain_thread.start()
        reader = drain_thread
        count_frames(events, result, duration, startup_deadline)
    except KeyboardInterrupt:
        result["status"] = "interrupted"
        result["error"] = "Interrupted during capture"
    except OSError as error:
        result["error"] = str(error)
    finally:
        if process is not None:
            try:
                result["ffmpeg_shutdown"] = stop_ffmpeg(process)
            except (OSError, subprocess.TimeoutExpired) as error:
                result["error"] = f"FFmpeg shutdown failed: {error}"
            finally:
                result["ffmpeg_returncode"] = process.poll()
                close_ffmpeg_stdin(process)
        if reader is None and log is not None:
            log.close()
            if process is not None:
                process.stderr.close()
        elif reader is not None:
            reader.join(timeout=2)
            if reader.is_alive():
                result["error"] = "FFmpeg capture log did not finish draining"
        result["ffmpeg_error_count"] = diagnostics["ffmpeg_error_count"]
        if diagnostics.get("log_error"):
            result["error"] = f"FFmpeg capture log could not be saved: {diagnostics['log_error']}"
        if result.get("ffmpeg_shutdown") in ("terminated", "killed"):
            result["error"] = result["error"] or "FFmpeg required forced shutdown"
        if result["ffmpeg_returncode"] not in (0, None):
            result["error"] = result["error"] or f"FFmpeg exited with status {result['ffmpeg_returncode']}"
        if result["error"] and result["status"] == "ok":
            result["status"] = "failed"
        if result["status"] == "ok":
            result["meets_fps_reference"] = result["mean_fps"] >= mode.fps_reference
    return result


def save_sample(ffmpeg, backend, device, mode, directory, result, artifact_name):
    result["sample_log"] = f"ffmpeg-{artifact_name}-sample.log"
    log_path = directory / result["sample_log"]
    image_name = f"sample-{artifact_name}.jpg"
    image_path = directory / image_name
    command = capture_command(ffmpeg, backend, device, mode) + [
        "-frames:v", "1", "-c:v", "mjpeg", "-q:v", "2", "-update", "1", str(image_path),
    ]
    with log_path.open("wb") as log:
        process = start_ffmpeg(command, log)
        try:
            returncode = process.wait(timeout=SAMPLE_TIMEOUT)
        finally:
            try:
                stop_ffmpeg(process)
            finally:
                close_ffmpeg_stdin(process)
    if returncode:
        raise RuntimeError(f"Sample FFmpeg exited with status {returncode}")
    frame = FRAME_LINE.search(log_path.read_text(encoding="utf-8", errors="replace"))
    if not frame or frame[1] != mode.resolution:
        raise RuntimeError(f"Could not verify decoded sample size {mode.resolution}")
    if not image_path.is_file() or not image_path.stat().st_size:
        raise RuntimeError("FFmpeg did not save a sample image")
    result["sample_image"] = image_name


def positive_duration(value):
    try:
        duration = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("duration must be a positive finite number") from error
    if not math.isfinite(duration) or duration <= 0:
        raise argparse.ArgumentTypeError("duration must be a positive finite number")
    return duration


def positive_baud(value):
    try:
        baud = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("baud must be a positive integer") from error
    if baud <= 0:
        raise argparse.ArgumentTypeError("baud must be a positive integer")
    return baud


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list-devices", action="store_true", help="list host capture devices")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="FFmpeg executable (default: ffmpeg on PATH)")
    run_options = parser.add_argument_group("capture run options")
    run_options.add_argument("--device", help="capture identifier or DirectShow display name "
                             "(optional with --start-camera)")
    run_options.add_argument("--runtime-distro", choices=("debian13", "ubuntu24.04"),
                             help="runtime distro on the camera")
    run_options.add_argument("--image-id", help="optional camera image filename, revision, or checksum")
    run_options.add_argument("--camera-profile", choices=CAMERA_PROFILES,
                             help="camera profile that defines capture modes (default: imx335)")
    run_options.add_argument("--mode", metavar="WIDTHxHEIGHT", action="append",
                             help="capture all profile rates for this resolution, repeatable "
                             "(default: full profile)")
    run_options.add_argument("--duration", type=positive_duration,
                             help="measurement seconds per mode (default: 600)")
    run_options.add_argument("--output-dir", type=Path,
                             help="parent directory for a new run folder (default: current directory)")
    run_options.add_argument("--serial-port", help="optional camera serial console port")
    run_options.add_argument("--serial-quiet", action="store_true", default=None,
                             help="suppress live UART output (requires --serial-port)")
    run_options.add_argument("--baud", type=positive_baud,
                             help="serial baud rate (default: 115200)")
    run_options.add_argument("--start-camera", action="store_true", default=None,
                             help="start the camera through UART and discover its capture device")
    run_options.add_argument("--username", help="serial console login user (default: root)")
    args = parser.parse_args(argv)
    if args.list_devices:
        if any(value is not None for key, value in vars(args).items()
               if key not in ("list_devices", "ffmpeg")):
            parser.error("--list-devices cannot be combined with capture run options")
        return args
    if args.device is not None and not args.device.strip():
        parser.error("--device must be nonempty")
    if args.start_camera and (not args.serial_port or not args.serial_port.strip()):
        parser.error("--start-camera requires --serial-port")
    if args.serial_quiet and (not args.serial_port or not args.serial_port.strip()):
        parser.error("--serial-quiet requires --serial-port")
    if args.device is None and not args.start_camera:
        parser.error("--device is required unless --start-camera is used")
    if not args.runtime_distro:
        parser.error("capture runs require --runtime-distro")
    if args.image_id is not None and not args.image_id.strip():
        parser.error("--image-id must be nonempty when provided")
    args.camera_profile = args.camera_profile or "imx335"
    profile_modes = CAMERA_PROFILES[args.camera_profile]
    args.modes = list(profile_modes)
    if args.mode:
        by_resolution = {}
        for mode in profile_modes:
            by_resolution.setdefault(mode.resolution, []).append(mode)
        args.modes = []
        for resolution in dict.fromkeys(args.mode):
            if resolution not in by_resolution:
                parser.error(f"--mode {resolution!r} is not available for camera profile "
                             f"{args.camera_profile}; choose from {', '.join(by_resolution)}")
            args.modes.extend(by_resolution[resolution])
    args.duration = 600 if args.duration is None else args.duration
    args.output_dir = Path.cwd() if args.output_dir is None else args.output_dir
    args.baud = 115200 if args.baud is None else args.baud
    args.start_camera = bool(args.start_camera)
    args.serial_quiet = bool(args.serial_quiet)
    args.username = "root" if args.username is None else args.username
    return args


def ffmpeg_version(ffmpeg):
    result = subprocess.run(
        [ffmpeg, "-version"], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True, timeout=10,
    )
    lines = result.stdout.decode("utf-8", errors="replace").splitlines()
    if not lines:
        raise RuntimeError("FFmpeg did not report a version")
    return lines[0]


def host_metadata(backend, version):
    metadata = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "capture_backend": backend,
        "ffmpeg": version,
    }
    if backend == "v4l2":
        try:
            metadata["distribution"] = platform.freedesktop_os_release().get("PRETTY_NAME")
        except OSError:
            pass
    return metadata


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def mode_summary(mode):
    description = f"{mode['mode']} @ {mode['requested_fps']} fps  {mode['status']}"
    if mode["measured_seconds"] is not None:
        description += f"  {mode['frame_count']} decoded frames / {mode['measured_seconds']:g} s"
    if mode["mean_fps"] is not None:
        description += f" = {mode['mean_fps']:.3f} fps"
    if mode["meets_fps_reference"] is not None:
        comparison = "meets" if mode["meets_fps_reference"] else "below"
        description += f" ({comparison} {mode['fps_reference']:g} fps reference)"
    else:
        description += f" (reference {mode['fps_reference']:g} fps)"
    if mode["ffmpeg_error_count"]:
        description += f"  FFmpeg errors: {mode['ffmpeg_error_count']}"
    if mode["error"]:
        description += f"  {mode['error']}"
    if mode["sample_error"]:
        description += f"  Sample: {mode['sample_error']}"
    return description


def write_reports(directory, report):
    discovery = report["discovery"]
    display_name = discovery["selected_display_name"]
    camera = report["device"] or "unresolved"
    if display_name and display_name != camera:
        camera = f"{display_name} ({camera})"
    lines = [
        "K230 USB camera baseline",
        f"Start UTC: {report['started_at_utc']}",
        f"Host: {report['host']['platform']} ({report['host']['capture_backend']})",
        f"FFmpeg: {report['host']['ffmpeg']}",
        f"Camera: {camera}",
        f"Camera profile: {report['camera_profile']}",
        f"Runtime: {report['runtime_distro']}",
        f"Image: {report['image_id'] or 'not specified'}",
        f"Request: MJPEG, {report['requested_duration_seconds']:g} s per mode",
        f"Reference: {FPS_REFERENCE_PERCENT}% of target fps",
    ]
    if discovery["log"]:
        lines.append(f"Discovery: {discovery['selection_method'] or 'unresolved'}, "
                     f"{discovery['elapsed_seconds']:.2f} s, {discovery['log']}")
    lines.append("")
    lines.extend(mode_summary(mode) for mode in report["modes"])
    if report["interrupted"]:
        lines.append("Run interrupted.")
    if report["error"]:
        lines.append(report["error"])
    serial = report["serial"]
    if serial and serial.get("cleanup_error"):
        lines.append(f"Serial cleanup: {serial['cleanup_error']}")
    (directory / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (directory / "report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8",
    )


def run(args, backend):
    version = ffmpeg_version(args.ffmpeg)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="camera-baseline-", dir=args.output_dir.resolve()))
    print(f"Output: {directory}", flush=True)
    discovery = {
        "requested_device": args.device,
        "selected_display_name": None,
        "selection_method": None,
        "elapsed_seconds": 0.0,
        "log": "discovery.log" if args.start_camera else None,
    }
    report = {
        "schema_version": 2,
        "started_at_utc": utc_now(),
        "finished_at_utc": None,
        "host": host_metadata(backend, version),
        "runtime_distro": args.runtime_distro,
        "image_id": args.image_id,
        "device": None,
        "camera_profile": args.camera_profile,
        "discovery": discovery,
        "requested_format": "mjpeg",
        "requested_duration_seconds": args.duration,
        "requested_modes": [requested_mode_fields(mode) for mode in args.modes],
        "serial": {
            "port": args.serial_port, "baud": args.baud, "start_camera": args.start_camera,
            "quiet": args.serial_quiet,
            "username": args.username if args.start_camera else None,
            "log": "serial.log", "pyserial": None,
        } if args.serial_port else None,
        "modes": [],
        "interrupted": False,
        "error": None,
    }
    serial_capture = None
    try:
        before = []
        if args.start_camera:
            from camera_baseline_discovery import discover_devices, resolve_startup_device

            write_reports(directory, report)
            with (directory / discovery["log"]).open("w", encoding="utf-8") as log:
                if args.device is None:
                    print("Capture devices before serial startup", file=log)
                    before = discover_devices(
                        args.ffmpeg, backend, log=log,
                        deadline=time.monotonic() + DISCOVERY_SNAPSHOT_TIMEOUT,
                    )
                else:
                    print(f"Requested capture device: {args.device}", file=log)
        if args.serial_port:
            try:
                from camera_baseline_serial import SerialCapture
            except ImportError as error:
                raise RuntimeError(f"Serial capture is unavailable: {error}") from error
            serial_capture = SerialCapture(
                args.serial_port, directory / "serial.log",
                baud=args.baud, start_camera=args.start_camera, username=args.username,
                quiet=args.serial_quiet,
            )
            serial_capture.start()
            report["serial"]["pyserial"] = serial_capture.pyserial_version
        if args.start_camera:
            with (directory / discovery["log"]).open("a", encoding="utf-8") as log:
                started = time.monotonic()
                try:
                    print("Waiting for a capture device after serial startup", file=log, flush=True)
                    selected = resolve_startup_device(
                        args.ffmpeg, backend, before=before, requested=args.device, log=log,
                    )
                finally:
                    discovery["elapsed_seconds"] = time.monotonic() - started
            device = selected["identifier"]
            discovery["selected_display_name"] = selected["name"]
            discovery["selection_method"] = selected.get(
                "selection_method", "explicit" if args.device is not None else "automatic",
            )
        else:
            device = args.device
            discovery["selection_method"] = "manual"
        report["device"] = device
        resolution_counts = Counter(mode.resolution for mode in CAMERA_PROFILES[args.camera_profile])
        for mode in args.modes:
            artifact_name = mode.resolution
            if resolution_counts[mode.resolution] > 1:
                artifact_name += f"-{mode.requested_fps}fps"
            print(f"Capturing {mode.resolution} @ {mode.requested_fps} fps", flush=True)
            result = measure(args.ffmpeg, backend, device, mode, args.duration, directory, artifact_name)
            report["modes"].append(result)
            if result["status"] == "interrupted":
                report["interrupted"] = True
                break
            if result["status"] == "ok":
                try:
                    save_sample(args.ffmpeg, backend, device, mode, directory, result, artifact_name)
                except KeyboardInterrupt:
                    result["sample_error"] = "Interrupted while saving the sample"
                    raise
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                    result["sample_error"] = str(error)
            print(mode_summary(result), flush=True)
            write_reports(directory, report)
    except KeyboardInterrupt:
        report["interrupted"] = True
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        report["error"] = str(error)
        print(error, file=sys.stderr, flush=True)
    finally:
        try:
            if serial_capture is not None:
                serial_capture.close()
        except KeyboardInterrupt:
            report["interrupted"] = True
        except (OSError, RuntimeError) as error:
            report["serial"]["cleanup_error"] = str(error)
            print(error, file=sys.stderr, flush=True)
        finally:
            report["finished_at_utc"] = utc_now()
            write_reports(directory, report)
    if report["interrupted"]:
        return 130
    if report["error"] or (report["serial"] or {}).get("cleanup_error"):
        return 1
    return int(any(mode["status"] != "ok" or mode["sample_error"] for mode in report["modes"]))


def main(argv=None):
    args = parse_args(argv)
    try:
        backend = host_backend()
        if args.list_devices:
            list_devices(args.ffmpeg, backend)
            return 0
        return run(args, backend)
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"camera-baseline: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
