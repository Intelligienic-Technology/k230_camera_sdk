import pathlib
import shutil
import subprocess
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "buildroot-overlay/package"
INFERENCE = PACKAGE / "k230_ai_inference"
HARNESS = ROOT / "tools/tests/fixtures/aiuvc-inference-harness.cpp"


@unittest.skipUnless(shutil.which("c++"), "host C++ compiler is required")
class AiuvcInferenceTests(unittest.TestCase):
    def test_catalog_and_yolo_output_layouts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            shutil.copytree(PACKAGE / "k230_ai_models/catalog", root / "catalog")
            (root / "labels").mkdir()
            shutil.copy(PACKAGE / "yolo/utils/coco_labels.txt", root / "labels/coco.txt")
            binary = root / "test-inference"
            subprocess.run([
                "c++", "-std=c++17", "-Wall", "-Wextra", "-Werror",
                "-I", INFERENCE / "include", "-I", INFERENCE / "src/detectors",
                HARNESS, INFERENCE / "src/catalog.cpp", INFERENCE / "src/detectors/yolo.cpp",
                "-o", binary,
            ], check=True)
            subprocess.run([binary, root], check=True)
