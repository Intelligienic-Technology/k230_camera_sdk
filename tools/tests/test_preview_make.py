"""Check preview Make dispatch without a firmware tree or prepared runtimes."""

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
PACKAGING = Path("tools/host-packaging")


class PreviewMakeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / PACKAGING).mkdir(parents=True)
        (self.root / "tools/aiuvc_preview").symlink_to(ROOT / "tools/aiuvc_preview")
        for path in (Path("Makefile"), PACKAGING / "bundle.py",
                     PACKAGING / "preview-checksums.py"):
            (self.root / path).symlink_to(ROOT / path)
        self.output = self.root / "preview output"
        self.output.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("PREVIEW_")}
        self.env.update(PREVIEW_OUTPUT=str(self.output), PREVIEW_LINUX_PYTHON=sys.executable)
        self.archives = {}
        for platform, suffix in (("ubuntu", "ubuntu24.04-x86_64.tar.gz"), ("windows", "windows-x64.zip")):
            script = self.root / PACKAGING / f"build-preview-{platform}.sh"
            self.archives[platform] = suffix
            script.write_text(
                f'printf "%s\\n" {platform} >> dispatch.log\n'
                f'[[ ${{FAIL_PLATFORM:-}} != {platform} ]] || exit 9\n'
                'version=$("$PREVIEW_LINUX_PYTHON" -c "from tools.aiuvc_preview.version import APP_VERSION; print(APP_VERSION)")\n'
                f'printf "%s" {platform} > "$PREVIEW_OUTPUT/K230-Camera-Preview-v$version-{suffix}"\n',
                encoding="utf-8",
            )
        curl = self.root / "curl"
        curl.write_text("#!/bin/sh\ntouch download-probe\nexit 1\n", encoding="utf-8")
        curl.chmod(0o755)
        self.env["PATH"] = f"{self.root}:{self.env['PATH']}"

    def run_make(self, *goals):
        result = subprocess.run(
            ["make", "-j2", "CONF=k230_canmv_EC2K230K1AI_MCM5M30M12F3_uvc_defconfig", *goals],
            cwd=self.root, env=self.env, text=True, capture_output=True,
        )
        for path in (".last_conf", "output", "download-probe"):
            self.assertFalse((self.root / path).exists(), path)
        return result

    def test_individual_goals(self):
        log = self.root / "dispatch.log"
        for platform in self.archives:
            with self.subTest(platform=platform):
                log.write_text("", encoding="utf-8")
                result = self.run_make(f"preview-{platform}")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(log.read_text().splitlines(), [platform])
                self.assertFalse((self.output / "SHA256SUMS").exists())

    def test_release_checksums_cover_both_archives(self):
        (self.output / "K230-Camera-Preview-v-old-windows-x64.zip").touch()
        result = self.run_make("preview-release")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual((self.root / "dispatch.log").read_text().splitlines(), self.archives)
        lines = (self.output / "SHA256SUMS").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        for (platform, suffix), line in zip(self.archives.items(), lines):
            digest, name = line.split("  ", 1)
            self.assertTrue(name.endswith(suffix))
            self.assertEqual((self.output / name).read_text(), platform)
            self.assertEqual(digest, hashlib.sha256(platform.encode()).hexdigest())

    def test_failed_platform_clears_stale_manifest(self):
        manifest = self.output / "SHA256SUMS"
        manifest.write_text("stale\n", encoding="utf-8")
        self.env["FAIL_PLATFORM"] = "windows"
        result = self.run_make("preview-release")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Error 9", result.stderr)
        self.assertFalse(manifest.exists())
