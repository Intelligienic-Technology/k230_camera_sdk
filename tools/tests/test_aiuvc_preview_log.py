"""Verify file retention and the records produced by the preview logger."""
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aiuvc_preview.preview_log import PreviewLog, log_directory


def result(frame, source, *, stream=1, status="valid", boxes=None):
    return dict(status=status, model_id="yolov8n", label_set_id="coco", stream_id=stream,
                frame_id=frame, source_frame_id=source, completed_time_us=120,
                width=1280, height=720, reused=source != frame, truncated=False,
                detections=boxes or [])


def entries(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class PreviewLogTests(unittest.TestCase):
    def test_portable_log_is_created_beside_the_launcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for platform, name in (("win32", "Preview.exe"), ("linux", "Preview")):
                with self.subTest(platform=platform):
                    launcher = root / platform / name
                    with (patch.object(sys, "frozen", True, create=True),
                          patch.object(sys, "platform", platform),
                          patch.object(sys, "executable", str(launcher))):
                        log = PreviewLog()
                        try:
                            log.event("startup", "Preview started.")
                        finally:
                            log.close()
                    self.assertEqual(log.path.parent, launcher.parent / "log")
                    self.assertEqual(entries(log.path)[0]["event"], "startup")

    def test_source_log_uses_the_user_state_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = (("win32", "LOCALAPPDATA", root / "K230-Camera-Preview" / "logs"),
                     ("linux", "XDG_STATE_HOME", root / "k230-camera-preview" / "logs"))
            for platform, variable, expected in cases:
                with (self.subTest(platform=platform),
                      patch.object(sys, "frozen", False, create=True),
                      patch.object(sys, "platform", platform),
                      patch.dict(os.environ, {variable: tmp})):
                    self.assertEqual(log_directory(), expected)

    def test_capture_shutdown_diagnostics(self):
        try:
            from aiuvc_preview.app import Preview
        except ImportError:
            self.skipTest("Tk and Pillow are preview dependencies")
        from aiuvc_preview.capture import CaptureStop

        with tempfile.TemporaryDirectory() as tmp:
            preview = Preview.__new__(Preview)
            preview.log = PreviewLog(tmp)
            preview.capture_stops = queue.SimpleQueue()
            try:
                preview.capture_stops.put(("1280x720", "30", CaptureStop("graceful", 175)))
                preview.capture_stops.put(("1920x1080", "30", CaptureStop("forced", 2003)))
                preview.log_capture_stops()
                preview.log_capture_stops()
            finally:
                preview.log.close()
            records = entries(preview.log.path)
            self.assertEqual([(e["event"], e["level"], e["resolution"], e["requested_fps"],
                               e["method"], e["elapsed_ms"]) for e in records],
                             [("capture_stop", "INFO", "1280x720", "30", "graceful", 175),
                              ("capture_stop", "WARNING", "1920x1080", "30", "forced", 2003)])

    def test_detection_opt_in_and_reuse_across_frames(self):
        boxes = [dict(class_id=0, confidence=0.8, bbox=[1, 2, 30, 40])]
        with tempfile.TemporaryDirectory() as tmp:
            log = PreviewLog(tmp)
            try:
                log.frame(result(1, 1, boxes=boxes), 2)
                log.set_detections(True)
                log.frame(result(3, 1, boxes=boxes), 2)  # first seen after opting in
                log.frame(result(4, 4), 2)  # valid empty result
                log.frame(result(5, 1, boxes=boxes), 2)  # same result seen again
                log.frame(result(6, None, status="stale"), 2)
                log.frame(None, 2)
                log.frame(result(1, 1, stream=2), 2)
                log.frame(result(1, 1, stream=2), 3)  # a different camera
                log.set_detections(False)
                log.frame(result(2, 2, stream=2), 3)
            finally:
                log.close()
            recorded = [event for event in entries(log.path) if event["event"] == "ai_result"]
            self.assertEqual([(e["camera_generation"], e["stream_id"], e["frame_id"])
                              for e in recorded], [(2, 1, 3), (2, 1, 4), (2, 2, 1), (3, 2, 1)])
            self.assertEqual(recorded[0]["detections"], boxes)
            self.assertEqual(recorded[1]["detections"], [])

    def test_error_throttle_and_fps_interval(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = PreviewLog(tmp)
            try:
                log.frame_error("Malformed metadata", now=10)
                log.frame_error("Malformed metadata", now=11)
                log.frame_error("Malformed metadata", now=15)
                for _ in range(5):
                    log.fps("1280x720", "30", 30, 25, 1.0)
            finally:
                log.close()
            records = entries(log.path)
            self.assertEqual([(e["event"], e.get("suppressed")) for e in records],
                             [("frame_error", 0), ("frame_error", 1), ("fps", None)])
            self.assertEqual((records[-1]["received_fps"], records[-1]["displayed_fps"]), (30.0, 25.0))

    def test_rotation_and_unwritable_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = PreviewLog(tmp, max_bytes=250)
            try:
                for n in range(12):
                    log.event("test", "café" * 15, number=n)
            finally:
                log.close()
            self.assertFalse(log.file_error)
            self.assertEqual(entries(log.path)[-1]["number"], 11)
            self.assertEqual(len(list(Path(tmp).glob("*.jsonl*"))), 4)
            blocked = Path(tmp) / "log"
            blocked.touch()
            with (patch.object(sys, "frozen", True, create=True),
                  patch.object(sys, "executable", str(Path(tmp) / "Preview"))):
                log = PreviewLog()
                try:
                    log.event("diagnostic", "Still visible.")
                finally:
                    log.close()
            self.assertIn("Cannot write the log file", log.file_error)
            self.assertIn("Still visible.", log.live_since(0)[0][0])

    def test_full_queue_keeps_live_entries_and_records_drops(self):
        writing, release = threading.Event(), threading.Event()
        write = PreviewLog._write_entry

        def slow_write(handler, entry):
            writing.set()
            release.wait(5)
            write(handler, entry)

        with tempfile.TemporaryDirectory() as tmp, patch.object(
                PreviewLog, "_write_entry", staticmethod(slow_write)):
            log = PreviewLog(tmp, queue_size=1)
            try:
                log.event("first", "One")
                self.assertTrue(writing.wait(2))
                log.event("second", "Two")
                log.event("third", "Three")
                live, _ = log.live_since(0)
                self.assertTrue(any("Three" in line for line in live))
                self.assertTrue(any("dropped" in line for line in live))
            finally:
                release.set()
                log.close()
            self.assertEqual([e["event"] for e in entries(log.path)], ["first", "second", "log_overflow"])
