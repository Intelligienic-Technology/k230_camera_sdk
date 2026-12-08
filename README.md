# Intelligienic K230 USB Camera

Intelligienic release: **v0.4.00**.

This application turns the **CM-K230 Base Board with eMMC** into a USB UVC camera, with optional LCD preview. The SDK packages Debian 13 and Ubuntu 24.04 runtime images with sensor-specific VVCAM settings, FFmpeg, and the `k230-camera` application.

| Camera module | Build profile | Default MJPEG mode |
| --- | --- | --- |
| IMX335 (MCM5M30M12F3) | `k230_EC2K230K1AI_MCM5M30M12F3_uvc_defconfig` | 2592×1944 at 30 fps |
| GC2093 (MCM2M60M12F2) | `k230_EC2K230K1AI_MCM2M60M12F2_uvc_defconfig` | 1920×1080 at 60 fps |

## Host Setup
Cross-compilation has been verified on Ubuntu 22.04 and 24.04. Ubuntu 20.04 is unverified.

Install the host build packages:

```bash
sudo apt update
sudo apt install -y \
    git sed make binutils build-essential diffutils gcc g++ bash patch gzip \
    bzip2 perl tar cpio unzip rsync file bc findutils wget libncurses-dev \
    python3 python3-pip libssl-dev gawk cmake bison flex bash-completion \
    parted curl xz-utils
```

The SDK also needs the Python C preprocessor `pcpp` on Ubuntu 24.04:

```bash
sudo apt install -y python3-pcpp
```

Then run the SDK installer to install the remaining dependencies and the Xuantie toolchain under `/opt/toolchain`:

```bash
sudo make toolchain_and_depend
```

See the [installer](tools/install_toolchain_and_depend.sh) for the package list and toolchain download.

## Build the Application Image

```bash
make CONF=k230_EC2K230K1AI_MCM5M30M12F3_uvc_defconfig
make buildroot
```

The example selects IMX335. For GC2093, use the corresponding profile from the table above. `make CONF=...` selects the profile **and builds it**, and `make buildroot` resumes or regenerates its base images. Selection is saved in `.last_conf` for subsequent commands. Run selection and compilation as your normal user. Distribution image generation requires root.

### Upgrading from a `k230_canmv_…_uvc_defconfig` profile

Select and build the profile for your sensor as your normal user:

| Sensor | Build command | Image directory |
| --- | --- | --- |
| IMX335 | `make CONF=k230_EC2K230K1AI_MCM5M30M12F3_uvc_defconfig` | `output/k230_EC2K230K1AI_MCM5M30M12F3_uvc_defconfig/images/` |
| GC2093 | `make CONF=k230_EC2K230K1AI_MCM2M60M12F2_uvc_defconfig` | `output/k230_EC2K230K1AI_MCM2M60M12F2_uvc_defconfig/images/` |

This updates `.last_conf` and builds in the new output directory. Keep any
previous output directories as needed. Update scripts that use the old profile
names, CI artifact paths, or versioned image filenames.

### Package the distribution image

Then choose the operating system to run on the K230 and run its packaging command:

Debian 13:
```bash
sudo make debian
```

Ubuntu 24.04:
```bash
sudo make ubuntu
```

Both commands require the selected profile's existing `sysimage-sdcard.img`. They package built artifacts without compiling changed components. See the [incremental build guide](docs/project-guide.md#incremental-build-commands) before rebuilding individual components; its examples use Debian packaging, so use `sudo make ubuntu` when packaging Ubuntu.

## Hardware Setup

![CM-K230 carrier board showing CSI2, DSI, the Type-C USB device port, BOOT0, and the TX0/RX0/GND serial console header](docs/pic/K230_SoM_CarrierBoard.png)

With board power off, connect the camera module that matches your image to **CSI2**. If using LCD preview, connect the compatible LCD to **DSI** before powering on.

Use these separate connections:

- **USB device port (Type-C):** Use a data-capable Type-C cable for flashing image , and to the viewing host for UVC camera operation.
- **Serial console (TX0/RX0/GND header):** connect a USB-to-UART(TTL) adapter to the header marked **TX0**, **RX0**, and **GND**. Connect board TX0 to adapter RX, board RX0 to adapter TX, and GND to GND. Use an adapter with logic levels compatible with the board's UART; verify compatibility before connecting.

Power the board separately rather than through the adapter's power pin.

The serial console uses the header, not the Type-C USB device port.

## Flash the eMMC Image

The selected distribution's image is under:

```text
output/<build-profile>/images/
```

Flash `debian.img.gz` for Debian or `ubuntu.img.gz` for Ubuntu. The same directory contains a versioned `*_debian_*.img.gz` or `*_ubuntu_*.img.gz` symlink for each packaged distribution, base `sysimage-sdcard.img` artifacts, kernel and device trees, and DEB packages under `deb/`.

Use the Windows Kendryte K230BurningTool over USB:

1. With the board powered off, connect its Type-C USB device port to the Windows PC using a data-capable cable.
2. Hold **BOOT** (marked **BOOT0** on this carrier board) while powering on to enter USB burning mode.
3. On first use, download Zadig and K230BurningTool. Confirm the K230 USB device appears in Windows Device Manager, select that device in Zadig, and install its driver. Confirm Device Manager no longer shows a warning icon for it.
4. Open K230BurningTool, select `debian.img.gz` or `ubuntu.img.gz` from the directory above, and flash **eMMC**. Wait for the tool to report completion.
5. Power-cycle the board with BOOT released to boot the installed system normally.

See the [flashing guide](docs/project-guide.md#flash-the-emmc-board) for one-time Windows driver setup and detailed steps.

## System Login

Connect the USB-to-UART adapter wired to **TX0/RX0/GND** to your computer. Identify the adapter's serial port in Windows Device Manager under **Ports (COM & LPT)**, or on Linux by checking the kernel messages after connecting it (for example, with `dmesg`) or listing `/dev/serial/by-id/` when available. The COM number or Linux device name depends on the adapter and computer.

Open that serial port in Teraterm or another serial terminal with **115200 baud, 8 data bits, no parity, 1 stop bit, and no flow control**. Open the terminal before the normal power-on to observe boot messages. Wait for the login prompt, then log in to either the K230 Debian or Ubuntu system with these credentials:

- Account: `root`
- Password: `root`

## AIUVC applications

- **AIUVC on the K230** (`k230_aiuvc`) runs object detection on the board and streams MJPEG over USB. It starts automatically on fresh Debian and Ubuntu camera images. [Run the USB camera with object detection](#usb-camera-with-object-detection).
- **K230 Camera Preview** displays live video and draws detection boxes from embedded metadata on Windows 11 and Ubuntu 24.04 Desktop. It can also adjust AI settings over USB on compatible firmware. [Open the host preview](docs/aiuvc-host.md#open-the-preview).

## Run the USB Camera

Connect the board's Type-C USB device port to the viewing computer with a
data-capable cable. Close any other camera apps on the board, then run the
camera as root from the serial console or a network session. Fresh Debian
and Ubuntu camera images start AIUVC automatically. Stop that service before
running the manual camera. Starting the camera can disconnect a USB shell.

```bash
systemctl stop k230-aiuvc.service
k230-camera           # USB camera with LCD preview
k230-camera --no-lcd  # USB camera only
```

On the USB host, select the camera and MJPEG mode in a UVC-compatible viewer. Both profiles offer 640×360, 1280×720, and 1920×1080 at 30 fps. GC2093 also offers 60 fps at all three resolutions, with 1920×1080 at 60 fps as the camera default. Actual throughput depends on scene complexity and host behavior. Use `--no-lcd` to qualify the GC2093 60 fps modes. Optional LCD preview uses an 800×480 output.

Press Ctrl+C to stop the camera. For troubleshooting and advanced operation,
see the [camera guide](docs/project-guide.md#manual-usb-camera).

The UVC gadget uses test VID `0x1209` and PID `0x0001`; replace these IDs before production use.

### USB Camera With Object Detection

On fresh Debian and Ubuntu images for the IMX335 and GC2093 UVC profiles,
`k230-aiuvc.service` starts the AI camera automatically at boot. Connect USB
and open the host preview. To restart it manually, stop any `k230-camera`
instance first and run as root from serial or a network session:

```bash
systemctl restart k230-aiuvc.service
```

The default configuration uses YOLOv8n and draws boxes, class labels, and
confidence scores in standard MJPEG video. Select YOLO11n, YOLO26n, or
specific COCO classes in the configuration file and restart the camera
to apply changes. The host can also read detection metadata from raw MJPEG.
For host decoding, live detection preview, and USB settings, see the
[host quickstart](docs/aiuvc-host.md).

See the [AIUVC guide](docs/project-guide.md#usb-camera-with-object-detection)
for service setup, capture instructions, and model packaging.

## Further Documentation

- [Project guide](docs/project-guide.md): hardware assumptions, incremental builds, and camera details.
- [Linux SDK README](docs/README.md): broader SDK documentation and other board configurations.

