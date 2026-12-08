import json
import pathlib
import subprocess
import sys
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from aiuvc_preview.protocol import ACTIVE, CAPABILITIES, CATALOG, CameraControl, ControlError


class ProcessTransport:
    def __init__(self, firmware):
        self.firmware = firmware

    def exchange(self, packet):
        self.firmware.stdin.write(packet)
        self.firmware.stdin.flush()
        return self.firmware.stdout.read(len(packet))


class CameraControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        src = ROOT / "buildroot-overlay/package/k230_aiuvc/src"
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.executable = pathlib.Path(tmp.name) / "aiuvc-controls"
        cls.firmware_version = (ROOT / "VERSION").read_text().strip()
        subprocess.run([
            "c++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-I", str(src),
            f'-DAIUVC_BUILD_ID="{cls.firmware_version}"',
            str(src / "settings/control.cpp"),
            str(ROOT / "tools/tests/fixtures/aiuvc-control-harness.cpp"),
            "-o", str(cls.executable),
        ], check=True)

    def test_paging_transactions_save_and_rollback(self):
        subprocess.run([str(self.executable)], check=True)

    def test_python_client_talks_to_firmware(self):
        with tempfile.TemporaryDirectory() as directory:
            startup = pathlib.Path(directory) / "aiuvc.json"
            with subprocess.Popen([str(self.executable), str(startup)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as firmware:
                control = CameraControl(ProcessTransport(firmware))
                try:
                    self.assertEqual(control.read(CAPABILITIES), {
                        "version": 1, "session": "12345678-1234-1234-1234-123456789abc", "confirmed": True,
                        "firmware_version": self.firmware_version, "config_schema_version": 1,
                    })
                    self.assertEqual(control.read(CATALOG)[0]["classes"], ["person", "bike", "cat"])
                    self.assertEqual(control.read(ACTIVE), {"model": "original"})
                    chosen = {"model": "next", "classes": ["person", "bicycle"],
                              "confidence_threshold": 0.45, "ai_enabled": True,
                              "overlay_enabled": False, "metadata_enabled": True}
                    control.apply(chosen)
                    self.assertEqual(control.read(ACTIVE), chosen)
                    self.assertFalse(startup.exists())
                    control.save()
                    self.assertEqual(json.loads(startup.read_text()), chosen)
                    with self.assertRaises(ControlError):
                        control.apply(dict(chosen, model="broken"))
                    self.assertEqual(control.read(ACTIVE), chosen)
                    self.assertEqual(json.loads(startup.read_text()), chosen)
                finally:
                    firmware.stdin.close()
                self.assertEqual(firmware.wait(timeout=3), 0)

    def test_config_schema_and_atomic_save(self):
        package = ROOT / "buildroot-overlay/package/k230_aiuvc"
        include = package.parent / "k230_ai_inference/include"
        with tempfile.TemporaryDirectory() as directory:
            probe = subprocess.run(
                ["c++", "-x", "c++", "-", "-ljson-c", "-o", str(pathlib.Path(directory) / "probe")],
                input=b"#include <json-c/json.h>\nint main() { json_object_put(json_object_new_object()); }\n",
                capture_output=True,
            )
            if probe.returncode:
                self.skipTest("host json-c development headers and library are required")
            harness = pathlib.Path(directory) / "aiuvc-config"
            subprocess.run([
                "c++", "-std=c++17", "-Wall", "-Wextra", "-Werror",
                "-I", str(package / "src"), "-I", str(include),
                str(package / "src/settings/config.cpp"),
                str(ROOT / "tools/tests/fixtures/aiuvc-config-harness.cpp"),
                "-ljson-c", "-o", str(harness),
            ], check=True)
            settings = pathlib.Path(directory) / "settings"
            settings.mkdir()
            subprocess.run([str(harness), str(package / "files/aiuvc.json"), str(settings)], check=True)
