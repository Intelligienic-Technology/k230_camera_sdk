import io
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "aiuvc-metadata.py"
OUTPUTS = ROOT / "buildroot-overlay/package/k230_aiuvc/src/outputs"
HARNESS = ROOT / "tools/tests/fixtures/aiuvc-metadata-harness.c"
sys.path.insert(0, str(ROOT / "tools"))
import aiuvc_metadata as metadata


def segment(marker, payload):
    return bytes((0xFF, marker)) + (len(payload) + 2).to_bytes(2, "big") + payload


def jpeg(*segments):
    return b"\xff\xd8" + b"".join(segments) + b"\xff\xd9"


class MetadataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        harness = Path(temporary.name) / "metadata-harness"
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(OUTPUTS),
                        str(OUTPUTS / "metadata.c"), str(HARNESS), "-o", str(harness)], check=True)
        cls.native_stream = subprocess.check_output([str(harness)])

    def test_native_roundtrip_and_all_states(self):
        frames = list(metadata.iter_metadata(io.BytesIO(self.native_stream)))
        valid, loading, disabled, unavailable, stale, empty = frames
        self.assertEqual([frame["status"] for frame in frames],
                         ["valid", "loading", "disabled", "unavailable", "stale", "valid"])
        self.assertEqual(valid["stream_id"], 500)
        self.assertEqual(valid["frame_id"], 42)
        self.assertEqual(valid["source_frame_id"], 40)
        self.assertEqual(valid["result_age_us"], 66666)
        self.assertTrue(valid["reused"])
        self.assertTrue(valid["overlay_drawn"])
        self.assertTrue(valid["truncated"])
        self.assertEqual(len(valid["detections"]), 32)
        self.assertEqual(valid["detections"][-1],
                         {"class_id": 31, "confidence": 0.875, "bbox": [15, 25, 640, 360]})
        for frame in (loading, disabled, unavailable):
            self.assertIsNone(frame["source_frame_id"])
        self.assertIsNotNone(stale["source_frame_id"])
        self.assertFalse(empty["truncated"])
        for frame in (loading, disabled, unavailable, stale, empty):
            self.assertEqual(frame["detections"], [])
        self.assertTrue(self.native_stream.startswith(b"\xff\xd8\xff\xe0\x00\x07JFIF\x00\xff\xef"))

    def test_single_frame_api(self):
        plain = jpeg()
        self.assertIsNone(metadata.decode_frame(plain))
        first = self.native_stream.split(b"\xff\xd9", 1)[0] + b"\xff\xd9"
        self.assertEqual(metadata.decode_frame(first)["frame_id"], 42)
        for invalid in (b"", plain + plain, first[:-1], first + b"extra"):
            with self.subTest(data=invalid[:10]), self.assertRaises(ValueError):
                metadata.decode_frame(invalid)

    def test_decoder_version_survives_standalone_export(self):
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(metadata.__version__, version)
        bundler = runpy.run_path(str(ROOT / "tools/host-packaging/bundle.py"))
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary)
            bundler["stage_decoder"](destination, version)
            for source in (TOOL, ROOT / "tools/aiuvc-decode-example.py"):
                with self.subTest(cli=source.name):
                    command = shutil.copy2(source, destination)
                    result = subprocess.check_output([sys.executable, command, "--version"],
                                                     cwd=destination, text=True)
                    self.assertEqual(result.strip(), version)
            frame = destination / "frame.jpg"
            frame.write_bytes(self.native_stream.split(b"\xff\xd9", 1)[0] + b"\xff\xd9")
            result = subprocess.check_output([sys.executable, str(destination / "aiuvc-decode-example.py"),
                                              str(frame)], cwd=destination, text=True)
            self.assertIn("Frame 42", result)

    def test_cli_pipes_ndjson_and_reports_truncated_frame(self):
        result = subprocess.run([sys.executable, str(TOOL)], input=self.native_stream,
                                capture_output=True, check=True)
        self.assertEqual([json.loads(line)["frame_id"] for line in result.stdout.splitlines()],
                         list(range(42, 48)))
        result = subprocess.run([sys.executable, str(TOOL), "-"], input=self.native_stream[:-1],
                                capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"JPEG frame 6: truncated", result.stderr)

    def test_unrelated_app15_and_stuffed_markers_are_ignored(self):
        scan = segment(0xDA, b"") + b"\x01\xff\x00\xef\xff\xd2" + b"\x22" * 65536
        stream = jpeg(segment(0xEF, b"EXAMPLE\xff\xd9"), scan) + jpeg(scan)
        self.assertEqual(list(metadata.iter_metadata(io.BytesIO(stream))), [None, None])

    def test_invalid_segments_and_unsupported_version(self):
        def doc(data):
            return jpeg(segment(0xEF, metadata.SIGNATURE + data))

        inputs = (
            (jpeg(b"\xff\xef\x00\x01"), "invalid JPEG segment length"),
            (doc(b" ")[:-6], "truncated JPEG"),
            (doc(b"{}" * 2048), "payload exceeds"),
            (doc(b"{"), "invalid AIUVC JSON"),
            (doc(b'{"version":1,"confidence":NaN}'), "unexpected JSON constant"),
            (doc(b'{"version":1,"version":1}'), "duplicate JSON property"),
            (doc(b'{"version":2}'), "unsupported AIUVC version"),
            (doc(b'{"version":1}'), "invalid AIUVC stream_id"),
        )
        for content, message in inputs:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                list(metadata.iter_metadata(io.BytesIO(content)))


if __name__ == "__main__":
    unittest.main()
