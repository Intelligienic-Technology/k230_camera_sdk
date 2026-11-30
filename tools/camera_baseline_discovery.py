"""Enumerate capture devices and resolve the host input after board startup."""

import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time


QUERY_TIMEOUT = 10
FFMPEG_LOG_PREFIX = re.compile(r"^\[([^\]\r\n]+) @ [^\]\r\n]+\][ \t]*")
DSHOW_DEVICE = re.compile(r'^"(?s:(.+))"(?: \(([^()\r\n]+)\))?$')
DSHOW_ALTERNATIVE = re.compile(r'^Alternative name "(.+)"$')
DSHOW_MJPEG = re.compile(r"\bvcodec=mjpeg\b", re.IGNORECASE)
V4L2_FORMAT = re.compile(
    r"^\[(?:video4linux2(?:,v4l2)?|v4l2) @ [^\]]+\]\s+(?:Compressed|Raw)\s*:\s*(\w+)\s*:",
    re.MULTILINE,
)


class DiscoveryError(RuntimeError):
    """The host camera inventory or selection is unavailable."""


def _log(log, message):
    if log is not None:
        print(message, file=log, flush=True)


def _query(command, log, deadline):
    remaining = QUERY_TIMEOUT if deadline is None else deadline - time.monotonic()
    if remaining <= 0:
        raise DiscoveryError("Camera discovery deadline expired")
    _log(log, f"$ {shlex.join(command)}")
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, timeout=min(QUERY_TIMEOUT, remaining),
        )
    except subprocess.TimeoutExpired as exc:
        if exc.output:
            _log(log, exc.output.decode("utf-8", errors="replace").rstrip("\n"))
        _log(log, str(exc))
        raise DiscoveryError(f"Camera inventory query timed out: {command[-1]}") from exc
    except OSError as exc:
        _log(log, str(exc))
        raise DiscoveryError(f"Could not run FFmpeg for camera discovery: {exc}") from exc

    listing = result.stdout.decode("utf-8", errors="replace")
    _log(log, listing.rstrip("\n"))
    _log(log, f"FFmpeg exit status: {result.returncode}")
    return listing


def _dshow_records(listing):
    """Join split device names and retain boundaries at other FFmpeg messages."""
    record = ""
    for line in listing.splitlines(keepends=True):
        prefix = FFMPEG_LOG_PREFIX.match(line)
        if prefix:
            if record:
                yield record.rstrip()
            record = line[prefix.end():] if prefix[1] == "dshow" else ""
            if not record:
                yield ""
        elif record:
            # Friendly names can contain literal line endings inside the quotes.
            record += line
        if record:
            message = record.rstrip()
            if not message.startswith('"') or DSHOW_DEVICE.fullmatch(message):
                yield message
                record = ""
    if record:
        yield record.rstrip()


def _parse_dshow(listing):
    devices = []
    seen_video_listing = False
    section = None
    pending = None
    for line in _dshow_records(listing):
        previous = pending
        pending = None
        if line.startswith("DirectShow video devices"):
            section = "video"
            seen_video_listing = True
        elif line.startswith("DirectShow audio devices"):
            section = "audio"
        elif line == "Could not enumerate video devices (or none found).":
            seen_video_listing = True
        else:
            device = DSHOW_DEVICE.fullmatch(line)
            alternative = DSHOW_ALTERNATIVE.fullmatch(line)
            if device:
                identifier, kind = device.groups()
                kinds = re.split(r"[\s,]+", kind) if kind else [section]
                if "video" in kinds:
                    seen_video_listing = True
                    pending = {
                        "name": " ".join(identifier.split()),
                        "identifier": identifier,
                        "backend": "dshow",
                        "mjpeg": None,
                    }
                    devices.append(pending)
            elif alternative and previous is not None:
                previous["identifier"] = alternative[1]
    if not seen_video_listing:
        raise DiscoveryError("FFmpeg did not return a DirectShow video device listing")
    if len({device["identifier"] for device in devices}) != len(devices):
        raise DiscoveryError("DirectShow returned duplicate device identifiers")
    return devices


def _v4l2_inventory(ffmpeg, log, deadline):
    devices = []
    for node in sorted(Path("/dev").glob("video[0-9]*")):
        if not re.fullmatch(r"video\d+", node.name):
            continue
        name_file = Path("/sys/class/video4linux") / node.name / "name"
        try:
            name = name_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            name = ""
        listing = _query(
            [ffmpeg, "-hide_banner", "-f", "v4l2", "-list_formats", "all", "-i", str(node)],
            log, deadline,
        )
        if "Unknown input format" in listing or "Unrecognized option" in listing:
            raise DiscoveryError(f"FFmpeg could not query V4L2 formats for {node}")
        if "Not a video capture device" in listing or not node.exists():
            continue
        formats = V4L2_FORMAT.findall(listing)
        devices.append({
            "name": name or node.name,
            "identifier": str(node),
            "backend": "v4l2",
            "mjpeg": "mjpeg" in formats if formats else None,
        })
    return devices


def discover_devices(ffmpeg, backend, *, log=None, deadline=None):
    """Return the available capture identities, including non-MJPEG inputs."""
    if backend == "v4l2":
        devices = _v4l2_inventory(ffmpeg, log, deadline)
    elif backend == "dshow":
        listing = _query(
            [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            log, deadline,
        )
        devices = _parse_dshow(listing)
    else:
        raise DiscoveryError(f"Unsupported camera backend: {backend}")
    _log(log, f"Camera inventory: {json.dumps(devices, ensure_ascii=False)}")
    return devices


def _choose_device(devices, interactive, log):
    if len(devices) == 1:
        return devices[0]
    choices = "\n".join(
        f"  {number}. {device['name']} ({device['identifier']})"
        for number, device in enumerate(devices, 1)
    )
    message = f"Multiple camera inputs matched. Choose one with --device IDENTIFIER:\n{choices}"
    _log(log, message)
    if not interactive:
        raise DiscoveryError(message)

    print(f"Choose a camera input:\n{choices}", file=sys.stderr)
    while True:
        print("Camera number: ", end="", file=sys.stderr, flush=True)
        try:
            response = input().strip()
        except EOFError as exc:
            raise DiscoveryError(message) from exc
        if response.isascii() and response.isdecimal() and len(response) <= len(str(len(devices))):
            number = int(response)
            if 1 <= number <= len(devices):
                return devices[number - 1]
        print("Enter one of the listed camera numbers.", file=sys.stderr)


def _explicit_matches(devices, backend, requested):
    identifier = requested
    if backend == "v4l2" and requested.startswith("/"):
        # Keep a persistent /dev/v4l/by-id alias in the capture command.
        identifier = str(Path(requested).resolve())
    names = [device for device in devices if device["name"] == requested]
    if backend == "dshow" and len(names) > 1:
        return names
    matches = [device for device in devices if device["identifier"] == identifier]
    if matches:
        if identifier != requested:
            return [dict(device, identifier=requested) for device in matches]
        return matches
    return names


def _probe_dshow(ffmpeg, device, log, deadline):
    listing = _query(
        [
            ffmpeg, "-hide_banner", "-list_options", "true", "-f", "dshow",
            "-i", f"video={device['identifier']}",
        ],
        log, deadline,
    )
    if DSHOW_MJPEG.search(listing):
        return dict(device, mjpeg=True)
    if re.search(r"\b(?:vcodec|pixel_format)=", listing):
        return dict(device, mjpeg=False)
    raise DiscoveryError(f"FFmpeg did not return DirectShow video formats for {device['identifier']}")


def resolve_startup_device(
    ffmpeg, backend, *, before, requested=None, log=None, timeout=30, interval=1, interactive=None,
):
    """Wait for the requested camera or a stable new capture device."""
    if interactive is None:
        interactive = sys.stdin.isatty()
    existing = {device["identifier"] for device in before}
    previous = set()
    deadline = time.monotonic() + timeout
    last_error = None
    observed = None
    while time.monotonic() < deadline:
        try:
            devices = discover_devices(ffmpeg, backend, log=log, deadline=deadline)
        except DiscoveryError as exc:
            _log(log, str(exc))
            last_error = str(exc)
            previous.clear()
        else:
            observed = devices
            if requested is not None:
                candidates = _explicit_matches(devices, backend, requested)
            else:
                new = [
                    device for device in devices
                    if device["identifier"] not in existing
                ]
                if backend == "dshow":
                    probed = []
                    for device in new:
                        try:
                            probed.append(_probe_dshow(ffmpeg, device, log, deadline))
                        except DiscoveryError as exc:
                            _log(log, str(exc))
                            last_error = str(exc)
                            probed.append(device)
                    new = probed
                    by_identifier = {device["identifier"]: device for device in new}
                    observed = [by_identifier.get(device["identifier"], device) for device in devices]
                    _log(log, f"DirectShow format checks: {json.dumps(new, ensure_ascii=False)}")
                eligible = [device for device in new if device["mjpeg"] is True]
                current = {device["identifier"] for device in eligible}
                candidates = eligible if current == previous else []
                previous = current
            if candidates and time.monotonic() < deadline:
                selection_method = "explicit" if requested is not None else "automatic"
                if len(candidates) > 1:
                    selection_method = "interactive"
                selected = dict(
                    _choose_device(candidates, interactive, log),
                    selection_method=selection_method,
                )
                _log(log, f"Selected camera: {json.dumps(selected, ensure_ascii=False)}")
                return selected
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(interval, remaining))

    if requested is not None:
        message = f"Camera {requested!r} did not appear within {timeout:g} seconds"
    else:
        message = (
            f"No stable new camera appeared within {timeout:g} seconds. "
            "Check the camera's USB data connection or use --list-devices and --device IDENTIFIER."
        )
    if last_error:
        message += f" Last discovery error: {last_error}."
    if observed is not None:
        details = []
        for device in observed:
            capability = {True: "MJPEG", False: "no MJPEG", None: "MJPEG unknown"}[device["mjpeg"]]
            details.append(f"{device['name']} ({device['identifier']}, {capability})")
        message += " Last observed inputs: " + (", ".join(details) if details else "none") + "."
    _log(log, message)
    raise DiscoveryError(message)
