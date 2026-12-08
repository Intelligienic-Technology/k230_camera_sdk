"""Exercise configuration persistence without installing or building anything."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
PROFILE = "k230_EC2K230K1AI_MCM5M30M12F3_uvc_defconfig"
GC2093_PROFILE = "k230_EC2K230K1AI_MCM2M60M12F2_uvc_defconfig"
CAMERA_PROFILES = (PROFILE, GC2093_PROFILE)


class MakeConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        self.root = Path(self.workspace.name)
        shutil.copyfile(REPO_ROOT / "Makefile", self.root / "Makefile")
        tools = self.root / "tools"
        tools.mkdir()
        installer = tools / "install_toolchain_and_depend.sh"
        installer.write_text('#!/bin/sh\nexit "${INSTALLER_EXIT:-0}"\n')
        installer.chmod(0o755)
        self.config = self.root / ".last_conf"
        (tools / "sync.mk").write_text("sync:\n\t@touch sync-ran\n")

    def run_make(self, *args, installer_exit=0):
        env = os.environ.copy()
        for name in ("MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "CONF"):
            env.pop(name, None)
        env["INSTALLER_EXIT"] = str(installer_exit)
        return subprocess.run(
            ["make", "--no-print-directory", "BR2_PRIMARY_SITE=unused", *args],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_setup_does_not_create_configuration(self):
        for status in (0, 1):
            with self.subTest(installer_exit=status):
                result = self.run_make(
                    "toolchain_and_depend", f"CONF={PROFILE}", installer_exit=status
                )
                self.assertEqual(result.returncode == 0, status == 0, result.stderr)
                self.assertFalse(self.config.exists())

    def test_setup_does_not_read_or_modify_existing_configuration(self):
        # A parse error would stop Make if the setup invocation included this file.
        content = "$(error setup must not include .last_conf)\n"
        self.config.write_text(content)
        self.config.chmod(0o444)
        before = self.config.stat()
        for status in (0, 1):
            with self.subTest(installer_exit=status):
                result = self.run_make("toolchain_and_depend", installer_exit=status)
                self.assertEqual(result.returncode == 0, status == 0, result.stderr)
                self.assertEqual(self.config.read_text(), content)
                after = self.config.stat()
                for field in ("st_uid", "st_gid", "st_mode", "st_mtime_ns"):
                    self.assertEqual(getattr(after, field), getattr(before, field))

    def test_normal_invocation_saves_explicit_configuration(self):
        for profile in CAMERA_PROFILES:
            with self.subTest(profile=profile):
                result = self.run_make(f"CONF={profile}", "list_def")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.config.read_text(), f"CONF={profile}\n")
                for camera_profile in CAMERA_PROFILES:
                    self.assertIn(camera_profile, result.stdout)

    def assert_rename_error(self, result, old, new):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"'{old}' was renamed", result.stderr)
        self.assertIn(f"Run make CONF={new}", result.stderr)
        self.assertFalse((self.root / "sync-ran").exists())

    def test_renamed_camera_profile_is_rejected_before_selection_or_sync(self):
        self.config.write_text("CONF=k230_canmv_defconfig\n")
        for profile in CAMERA_PROFILES:
            old = profile.replace("k230_", "k230_canmv_", 1)
            for args in ((f"CONF={old}", "buildroot"), (old,), (f"CONF={profile}", old)):
                with self.subTest(args=args):
                    self.assert_rename_error(self.run_make(*args), old, profile)
                    self.assertEqual(self.config.read_text(), "CONF=k230_canmv_defconfig\n")

    def test_stale_camera_config_requires_reselection_even_with_existing_build(self):
        for profile in CAMERA_PROFILES:
            with self.subTest(profile=profile):
                old = profile.replace("k230_", "k230_canmv_", 1)
                old_output = self.root / "output" / old
                old_output.mkdir(parents=True)
                (old_output / ".config").touch()
                self.config.write_text(f"CONF={old}\n")

                for target in ("buildroot", "debian", "ubuntu"):
                    self.assert_rename_error(self.run_make(target), old, profile)
                self.assertEqual(self.config.read_text(), f"CONF={old}\n")

                result = self.run_make(f"CONF={profile}", "list_def")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.config.read_text(), f"CONF={profile}\n")
                self.assertTrue((old_output / ".config").is_file())

    def test_direct_camera_defconfig_target_can_replace_stale_selection(self):
        old = PROFILE.replace("k230_", "k230_canmv_", 1)
        self.config.write_text(f"CONF={old}\n")
        buildroot = self.root / "output" / "buildroot-2025.02.1"
        buildroot.mkdir(parents=True)
        (buildroot / "Makefile").write_text(
            "%_defconfig:\n\t@mkdir -p \"$(O)\"\n\t@touch \"$(O)/.config\"\n"
        )

        result = self.run_make(PROFILE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.config.read_text(), f"CONF={PROFILE}\n")
        self.assertTrue((self.root / "output" / PROFILE / ".config").is_file())

    def test_multiple_targets_still_save_configuration(self):
        result = self.run_make(
            f"CONF={PROFILE}", "toolchain_and_depend", "list_def"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.config.read_text(), f"CONF={PROFILE}\n")

    def test_build_runs_with_minimal_source_files(self):
        output = self.root / "output" / PROFILE
        output.mkdir(parents=True)
        (output / "Makefile").write_text("all:\n\t@touch build-ran\n")
        (output / ".config").touch()
        self.config.write_text(f"CONF={PROFILE}\n")
        result = self.run_make("buildroot")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "sync-ran").exists())
        self.assertTrue((output / "build-ran").exists())


if __name__ == "__main__":
    unittest.main()
