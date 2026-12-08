"""Bounded live and file logs for the desktop preview."""
from collections import OrderedDict, deque
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import sys
import threading
import time


def log_directory():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "log"
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        return base / "K230-Camera-Preview" / "logs"
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "k230-camera-preview" / "logs"


class FileHandler(RotatingFileHandler):
    def handleError(self, record):
        # Forward writer failures to the preview even in a windowed executable.
        raise


class PreviewLog:
    LIVE_LIMIT = 500

    def __init__(self, directory=None, *, max_bytes=5 * 1024 * 1024, queue_size=1024):
        name = datetime.now(timezone.utc).strftime("preview-%Y%m%dT%H%M%S-%f")
        self.path = Path(directory if directory is not None else log_directory()) / f"{name}-{os.getpid()}.jsonl"
        self.file_error = ""
        self.detections_enabled = False
        self._live = deque(maxlen=self.LIVE_LIMIT)
        self._sequence = 0
        self._pending = queue.Queue(maxsize=queue_size)
        self._dropped = 0
        self._stop = threading.Event()
        self._results = OrderedDict()
        self.reset_capture()
        self._worker = threading.Thread(target=self._write_file, args=(max_bytes,),
                                        name="preview-log", daemon=True)
        self._worker.start()

    def _append(self, event, message, level, fields):
        stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        message = str(message)[:2048].replace("\r", " ").replace("\n", " ")
        self._sequence += 1
        self._live.append(f"{stamp[11:23]} UTC  {level:<7} {message}")
        return dict(timestamp=stamp, level=level, event=event, message=message, **fields)

    def event(self, event, message, *, level="INFO", **fields):
        entry = self._append(event, message, level, fields)
        if self._stop.is_set() or self.file_error:
            return
        self._report_drops()
        try:
            self._pending.put_nowait(entry)
        except queue.Full:
            self._dropped += 1
            if self._dropped == 1:
                self._append("log_overflow", "Log writer is behind. Some file entries were dropped.",
                             "WARNING", {})

    def _report_drops(self):
        if not self._dropped:
            return
        count = self._dropped
        entry = dict(timestamp=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                     level="WARNING", event="log_overflow", message=f"Dropped {count} log entries.",
                     dropped=count)
        try:
            self._pending.put_nowait(entry)
        except queue.Full:
            return
        self._dropped = 0

    def live_since(self, cursor):
        """Return the new lines and next cursor. Only the Tk thread calls this."""
        count = self._sequence - cursor
        return (list(self._live)[-count:] if count else []), self._sequence

    def set_detections(self, enabled):
        self.detections_enabled = enabled
        self.event("detection_logging", f"AI result logging {'enabled' if enabled else 'disabled'}.",
                   enabled=enabled)

    def reset_capture(self):
        self._status = None
        self._next_frame_error = 0
        self._suppressed_errors = 0
        self._sample = [0, 0, 0.0]

    def frame(self, record, camera_generation):
        status = record["status"] if record else "no_metadata"
        if status != self._status:
            self._status = status
            self.event("metadata_status", f"JPEG metadata status: {status}.", status=status)
        if not self.detections_enabled or status != "valid":
            return
        source = record["source_frame_id"]
        if source is None:
            if record["reused"]:
                return
            source = record["frame_id"]
        key = camera_generation, record["stream_id"], source
        if key in self._results:
            return
        self._results[key] = None
        if len(self._results) > 512:
            self._results.popitem(last=False)
        fields = {name: record[name] for name in ("model_id", "label_set_id", "frame_id", "stream_id",
                  "source_frame_id", "completed_time_us", "width", "height", "reused", "truncated")}
        boxes = [{name: box[name] for name in ("class_id", "confidence", "bbox")}
                 for box in record["detections"]]
        self.event("ai_result", f"{record['model_id']} · source frame {source} · {len(boxes)} detections",
                   camera_generation=camera_generation, detections=boxes, **fields)

    def frame_error(self, error, now=None):
        now = time.monotonic() if now is None else now
        if now < self._next_frame_error:
            self._suppressed_errors += 1
            return
        self.event("frame_error", error, level="WARNING", suppressed=self._suppressed_errors)
        self._next_frame_error = now + 5
        self._suppressed_errors = 0

    def fps(self, size, requested, received, displayed, elapsed):
        totals = self._sample
        totals[0] += received
        totals[1] += displayed
        totals[2] += elapsed
        if totals[2] < 5:
            return
        received_fps, displayed_fps = (round(count / totals[2], 1) for count in totals[:2])
        self.event("fps", f"{size} @ {requested} · received {received_fps:.1f} fps · "
                   f"displayed {displayed_fps:.1f} fps", resolution=size, requested_fps=requested,
                   received_fps=received_fps, displayed_fps=displayed_fps)
        self._sample = [0, 0, 0.0]

    def _write_file(self, max_bytes):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handler = FileHandler(self.path, maxBytes=max_bytes, backupCount=3, encoding="utf-8")
            try:
                while not self._stop.is_set() or not self._pending.empty():
                    try:
                        entry = self._pending.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    self._write_entry(handler, entry)
                if self._dropped:
                    self._write_entry(handler, dict(
                        timestamp=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                        level="WARNING", event="log_overflow",
                        message=f"Dropped {self._dropped} log entries.", dropped=self._dropped))
            finally:
                handler.close()
        except OSError as exc:
            self.file_error = f"Cannot write the log file: {exc}"

    @staticmethod
    def _write_entry(handler, entry):
        line = json.dumps(entry, separators=(",", ":"), allow_nan=False)
        handler.emit(logging.LogRecord("preview", logging.INFO, "", 0, line, (), None))

    def close(self):
        self._stop.set()
        self._worker.join(timeout=1)
