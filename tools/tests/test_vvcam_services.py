"""Host checks for camera ISP readiness and VVCAM boot migration."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
OVERLAY = REPO_ROOT / "buildroot-overlay"
VVCAM_PACKAGE = OVERLAY / "package/vvcam"
CAMERA_DEB = VVCAM_PACKAGE / "deb-camera"
WAIT_FOR_ISP = CAMERA_DEB / "etc/vvcam/wait-for-isp.sh"
SYSTEM_UNITS = Path("etc/systemd/system")
DISTRIBUTION_SCRIPT = REPO_ROOT / "buildroot-overlay/board/canaan/k230-soc/distribution/distribution.sh"
CAMERA_PROFILE = "k230_EC2K230K1AI_MCM5M30M12F3_uvc_defconfig"
GC2093_PROFILE = "k230_EC2K230K1AI_MCM2M60M12F2_uvc_defconfig"


class Gc2093TimingTests(unittest.TestCase):
    def test_mode_1_registers_match_frame_length_and_exposure_limits(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            source = root / "timing.c"
            source.write_text("""\
#include <assert.h>
#include "gc2093.c"

int main(void)
{
    const struct gc2093_mode *mode = &modes[1];
    const struct vvcam_ae_info *ae = &mode->mode.ae_info;
    unsigned int high = 0, low = 0;

    for (size_t i = 0; mode->regs[i].addr || mode->regs[i].value; ++i) {
        if (mode->regs[i].addr == 0x0041)
            high = mode->regs[i].value;
        if (mode->regs[i].addr == 0x0042)
            low = mode->regs[i].value;
    }

    assert(mode->mode.width == 1920 && mode->mode.height == 1080);
    assert(ae->cur_fps == 60);
    assert(((high << 8) | low) == ae->frame_length);
    assert(ae->frame_length == 1218);
    assert(ae->cur_frame_length == ae->frame_length);
    assert(ae->max_integraion_line == ae->frame_length - 1);
    assert(ae->max_long_integraion_line == ae->frame_length - 1);
    double fps = 1.0 / (ae->frame_length * ae->one_line_exp_time);
    assert(fps >= 59.5 && fps <= 60.5);
    return 0;
}
""")
            program = root / "timing"
            build = subprocess.run(
                ["cc", "-I", str(VVCAM_PACKAGE / "include"), "-I", str(VVCAM_PACKAGE / "src"),
                 str(source), "-o", str(program)],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(build.returncode, 0, build.stderr)
            subprocess.run([str(program)], cwd=root, check=True, timeout=10)


class VvcamReadinessTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.video = Path(workspace.name) / "video1"
        self.video.touch()

    def mock_server(self):
        # The first byte opens the video, and a second read keeps it open.
        return subprocess.Popen(
            [sys.executable, "-c",
             "import sys\n"
             "if sys.stdin.buffer.read(1):\n"
             "    with open(sys.argv[1]):\n"
             "        sys.stdin.buffer.read(1)\n",
             str(self.video)],
            stdin=subprocess.PIPE,
        )

    def start_waiter(self, server):
        waiter = subprocess.Popen(
            [str(WAIT_FOR_ISP), str(server.pid), str(self.video)],
            stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(waiter.wait)
        self.addCleanup(waiter.stderr.close)
        self.addCleanup(waiter.kill)
        return waiter

    def test_only_supervised_process_opening_video_signals_readiness(self):
        with self.video.open("rb"), self.mock_server() as server:
            waiter = self.start_waiter(server)
            with self.assertRaises(subprocess.TimeoutExpired):
                waiter.wait(timeout=0.3)
            server.stdin.write(b"o")
            server.stdin.flush()
            self.assertEqual(waiter.wait(timeout=3), 0)
            server.stdin.close()

    def test_reports_server_exit_before_opening_video(self):
        with self.mock_server() as server:
            waiter = self.start_waiter(server)
            server.stdin.close()
            self.assertEqual(server.wait(timeout=3), 0)
            _, stderr = waiter.communicate(timeout=3)
            self.assertEqual(waiter.returncode, 1)
            self.assertIn("exited before opening", stderr)

    def test_service_bounds_readiness_and_starts_after_drivers(self):
        service = (CAMERA_DEB / SYSTEM_UNITS / "vvcam-isp.service").read_text()
        self.assertIn("Requires=vvcam-drivers.service\n", service)
        self.assertIn("After=vvcam-drivers.service\n", service)
        self.assertIn("ExecStart=/usr/bin/isp_media_server_debian\n", service)
        self.assertIn("ExecStartPost=/etc/vvcam/wait-for-isp.sh ${MAINPID}\n", service)
        self.assertIn("TimeoutStartSec=10s\n", service)
        self.assertNotIn("[Install]", service)

    def test_driver_commands_load_in_order_and_propagate_failure(self):
        service = (CAMERA_DEB / SYSTEM_UNITS / "vvcam-drivers.service").read_text()
        self.assertIn("Type=oneshot\n", service)
        self.assertIn("RemainAfterExit=yes\n", service)
        self.assertNotIn("ExecStop=", service)
        self.assertEqual(
            [line for line in service.splitlines() if line.startswith("ExecStart=")],
            [f"ExecStart=/sbin/modprobe {module}" for module in
             ("vvcam_isp", "vvcam_mipi", "vvcam_vb", "vvcam_isp_subdev", "vvcam_video")],
        )


class VvcamBootTests(unittest.TestCase):
    def test_distribution_enables_aiuvc_only_for_camera_profiles(self):
        for distro in ("debian", "ubuntu"):
            for profile in (CAMERA_PROFILE, GC2093_PROFILE, "k230_canmv_defconfig"):
                with self.subTest(distro=distro, profile=profile), tempfile.TemporaryDirectory() as workspace:
                    workspace = Path(workspace)
                    tools = workspace / "tools"
                    tools.mkdir()
                    shutil.copy(REPO_ROOT / "tools/camera-profile.sh", tools)
                    build_dir = workspace / "output" / profile
                    build_dir.mkdir(parents=True)
                    root = workspace / "rootfs"
                    shutil.copytree(CAMERA_DEB / "etc", root / "etc")
                    unit = root / "usr/lib/systemd/system/k230-aiuvc.service"
                    unit.parent.mkdir(parents=True)
                    shutil.copy(OVERLAY / "package/k230_aiuvc/files/k230-aiuvc.service", unit)
                    subprocess.run(
                        ["bash", "-c", r'''
dist_script="$1"
shift
source <(sed '/^# Main execution/,$d' "$dist_script")
configure_vvcam_boot "$3"
configure_vvcam_boot "$3"
''', "test", str(DISTRIBUTION_SCRIPT), distro, str(build_dir), str(root)],
                        check=True, capture_output=True, text=True, timeout=5,
                    )
                    units = root / SYSTEM_UNITS
                    link = units / "multi-user.target.wants/k230-aiuvc.service"
                    if profile in (CAMERA_PROFILE, GC2093_PROFILE):
                        self.assertTrue(link.is_symlink())
                        self.assertEqual(link.resolve(strict=True), unit)
                        self.assertIn("WantedBy=multi-user.target\n", unit.read_text())
                        driver = units / "multi-user.target.wants/vvcam-drivers.service"
                        self.assertEqual(driver.resolve(strict=True), units / "vvcam-drivers.service")
                        self.assertFalse((units / "basic.target.wants/vvcam.service").is_symlink())
                    else:
                        self.assertFalse(link.is_symlink())
                        self.assertEqual(os.readlink(units / "basic.target.wants/vvcam.service"),
                                         "/etc/systemd/system/vvcam.service")

    def test_configure_enables_drivers_and_removes_old_boot_links(self):
        for has_legacy_unit in (False, True):
            with self.subTest(has_legacy_unit=has_legacy_unit), tempfile.TemporaryDirectory() as root:
                root = Path(root)
                units = root / SYSTEM_UNITS
                shutil.copytree(CAMERA_DEB / "etc", root / "etc")
                bin_dir = root / "bin"
                bin_dir.mkdir()
                for utility in ("find", "ln", "mkdir", "rm"):
                    (bin_dir / utility).symlink_to(shutil.which(utility))
                for path in ("basic.target.wants", "multi-user.target.requires"):
                    (units / path).mkdir()
                    (units / path / "vvcam.service").symlink_to("/etc/systemd/system/vvcam.service")
                if has_legacy_unit:
                    (units / "vvcam.service").touch()
                    (root / "etc/vvcam/isp_start.sh").touch()

                result = subprocess.run(
                    [str(CAMERA_DEB / "DEBIAN/postinst"), "configure"],
                    env=dict(os.environ, DPKG_ROOT=str(root), PATH=str(bin_dir)),
                    capture_output=True, text=True, timeout=5,
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((root / "etc/vvcam/isp_start.sh").exists())
                self.assertEqual(
                    [str(path.relative_to(units)) for path in units.rglob("*.service")
                     if path.is_symlink()],
                    ["multi-user.target.wants/vvcam-drivers.service"],
                )
                driver_link = units / "multi-user.target.wants/vvcam-drivers.service"
                self.assertEqual(os.readlink(driver_link), "../vvcam-drivers.service")
                self.assertEqual(driver_link.resolve(), units / "vvcam-drivers.service")
                self.assertFalse((units / "vvcam.service").exists())


@unittest.skipUnless(shutil.which("dpkg") and shutil.which("dpkg-deb"), "dpkg is needed")
class DistributionDebTests(unittest.TestCase):
    def test_vvcam_profile_files_are_installed_and_packaged_only_for_gc2093_uvc(self):
        with tempfile.TemporaryDirectory() as workspace:
            workspace = Path(workspace)
            for filename in (
                "package/isp_media_server_debian",
                "target/etc/vvcam/existing-config.xml",
                "target/usr/lib/libvvcam.so",
                "target/usr/lib/libv4l2-drm.so",
                "target/usr/lib/libdisplay.so",
                "target/usr/lib/libcrypt.so.2",
                "target/usr/bin/v4l2-drm",
                "target/usr/bin/adbd",
                "target/usr/sbin/umtprd",
                "target/lib/modules/6.6.36/updates/vvcam_isp_subdev.ko",
            ):
                path = workspace / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            tuning = "gc2093-1920x1080_auto.json"
            uvc_tuning = "gc2093-1080p60_auto.json"
            original = (VVCAM_PACKAGE / "configs" / tuning).read_bytes()
            (workspace / "target/etc/vvcam" / tuning).write_bytes(original)
            expected = json.loads(original)
            adaptive_ae = next(entry for entry in expected["root"] if entry["classname"] == "AdaptiveAe")
            self.assertEqual(adaptive_ae["antiFlikerMode"], 1)
            adaptive_ae["antiFlikerMode"] = 2
            (workspace / "images/deb").mkdir(parents=True)
            makefile = workspace / "Makefile"
            makefile.write_text(f"""\
include $(PROFILE)
include {OVERLAY}/package/helloworld_cmake/helloworldcmake.mk
include {VVCAM_PACKAGE}/vvcam.mk
VVCAM_PKGDIR = {VVCAM_PACKAGE}
TARGET_DIR = target
BINARIES_DIR = images
PKG = vvcam
INSTALL = install
LOWERCASE = $(strip $(1))

define sep


endef

.PHONY: package/install
package/install:
\t$(foreach hook,$(VVCAM_POST_INSTALL_TARGET_HOOKS),$(call $(hook))$(sep))
""")
            for profile, has_marker in ((GC2093_PROFILE, True), (CAMERA_PROFILE, False),
                                        ("k230_canmv_01studio_emmc_defconfig", False)):
                with self.subTest(profile=profile):
                    subprocess.run(
                        ["make", "--no-print-directory", "package/install",
                         f"PROFILE={OVERLAY / 'configs' / profile}",
                         f"BR2_ROOTFS_OVERLAY={OVERLAY / 'board/canaan/k230-soc/rootfs_overlay'}"],
                        cwd=workspace, check=True, capture_output=True, text=True, timeout=10,
                    )
                    extracted = workspace / profile
                    subprocess.run(
                        ["dpkg-deb", "-x", "images/deb/k230-vvcam.deb", str(extracted)],
                        cwd=workspace, check=True, capture_output=True, timeout=10,
                    )
                    for root in (workspace / "target", extracted):
                        configs = root / "etc/vvcam"
                        marker = configs / "uvc-profile"
                        self.assertEqual((configs / tuning).read_bytes(), original)
                        if has_marker:
                            self.assertEqual(marker.read_bytes(), b"gc2093\n")
                            self.assertEqual(json.loads((configs / uvc_tuning).read_text()), expected)
                        else:
                            self.assertFalse(marker.exists())
                            self.assertFalse((configs / uvc_tuning).exists())
                    control = workspace / f"{profile}-control"
                    subprocess.run(
                        ["dpkg-deb", "-e", "images/deb/k230-vvcam.deb", str(control)],
                        cwd=workspace, check=True, capture_output=True, timeout=10,
                    )
                    conffiles = control / "conffiles"
                    if has_marker:
                        self.assertEqual(conffiles.read_text(), f"/etc/vvcam/{uvc_tuning}\n")
                    else:
                        self.assertFalse(conffiles.exists())

    def test_camera_packages_extract_once_with_local_precedence(self):
        with tempfile.TemporaryDirectory() as workspace:
            workspace = Path(workspace)
            tools = workspace / "tools"
            tools.mkdir()
            shutil.copy(REPO_ROOT / "tools/camera-profile.sh", tools)
            archives = workspace / "archives"
            remote_archives = archives / "remote_deb"
            remote_archives.mkdir(parents=True)
            camera_packages = ("k230-vvcam", "k230-camera", "k230-uvc-gadtet", "k230-ai-models", "k230-aiuvc")
            for package in (*camera_packages, "k230-opencv4", "test-unrelated"):
                for source, version, parent in (("local", "2", archives), ("remote", "1", remote_archives)):
                    tree = workspace / f"{package}-{source}"
                    (tree / "DEBIAN").mkdir(parents=True)
                    (tree / "DEBIAN/control").write_text(
                        f"Package: {package}\nVersion: {version}\nArchitecture: all\n"
                        "Maintainer: SDK tests <tests@example.com>\nDescription: Test archive\n"
                    )
                    (tree / "test").mkdir()
                    (tree / "test" / package).write_text(source)
                    local_name = "k230-uvc-gadget" if package == "k230-uvc-gadtet" else package
                    filename = f"{local_name}.deb" if source == "local" else f"{package}_{version}_all.deb"
                    subprocess.run(["dpkg-deb", "--build", str(tree), str(parent / filename)],
                                   check=True, capture_output=True)

            scenarios = (
                ("debian", CAMERA_PROFILE, ("local", "remote"), 8),
                ("ubuntu", CAMERA_PROFILE, ("local", "local"), 7),
                ("debian", GC2093_PROFILE, ("local", "remote"), 8),
                ("ubuntu", GC2093_PROFILE, ("local", "local"), 7),
                ("debian", "k230_canmv_defconfig", ("remote", "remote"), 13),
            )
            for distro, profile, expected, extraction_count in scenarios:
                with self.subTest(distro=distro, profile=profile):
                    build_dir = workspace / "output" / profile
                    (build_dir / "images").mkdir(parents=True, exist_ok=True)
                    deb_dir = build_dir / "images/deb"
                    if not deb_dir.is_symlink():
                        deb_dir.symlink_to(archives, target_is_directory=True)
                    rootfs = workspace / f"{distro}-{profile}"
                    rootfs.mkdir()
                    log = rootfs / "extracted.log"
                    subprocess.run(
                        ["bash", "-c", r'''
dist_script="$1"
shift
source <(sed '/^# Main execution/,$d' "$dist_script")
wget() { return 0; }
extract_log="$4"
dpkg() { printf '%s\n' "${2##*/}" >> "$extract_log"; command dpkg "$@"; }
DISTR_DOWN_URI=https://example.com
extract_distribution_debs "$1" "$3"
''', "test", str(DISTRIBUTION_SCRIPT), distro, str(build_dir), str(rootfs), str(log)],
                        check=True, capture_output=True, text=True,
                    )
                    installed = rootfs / "test"
                    for package in camera_packages:
                        self.assertEqual((installed / package).read_text(), expected[0])
                    for package in ("k230-opencv4", "test-unrelated"):
                        self.assertEqual((installed / package).read_text(), expected[1])
                    extracted = log.read_text().splitlines()
                    self.assertEqual(len(extracted), extraction_count, extracted)
                    self.assertEqual(len(extracted), len(set(extracted)), extracted)
                    self.assertTrue((archives / "k230-opencv4.deb").exists())


if __name__ == "__main__":
    unittest.main()
