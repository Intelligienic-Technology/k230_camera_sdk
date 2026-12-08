# Build the portable K230 preview

From the repository root on Ubuntu 24.04 x86-64, run `make preview-ubuntu`
for the V4L2 bundle, `make preview-windows` for the DirectShow bundle and
USB helper, or `make preview-release` for both archives and `SHA256SUMS`.
The preview targets run as a normal user and require only host build inputs.

## Prepare the Ubuntu build host

```sh
sudo apt install build-essential xz-utils libpython3.12t64 python3-venv python3-tk \
    gcc-mingw-w64-x86-64 g++-mingw-w64-x86-64 wine wine64 xvfb xauth
python3 -m venv .venv-host-preview
.venv-host-preview/bin/python -m pip install Pillow PyInstaller
```

Supply the SDK's verified FFmpeg 4.4.4 source archive. The capture recipes
check its SHA-256 before extracting it. The Windows target also needs a
prepared 64-bit Windows CPython 3.12 installation with Tcl/Tk, Pillow and
PyInstaller. Prepare it in a separate Wine prefix and point to its
`python.exe` by Unix path. Keep its DLLs, Tcl/Tk and installed packages with
the interpreter so it works from a fresh build prefix.

| Variable | Value |
| --- | --- |
| `PREVIEW_FFMPEG_SOURCE` | Verified SDK FFmpeg source tarball. Defaults to `dl/ffmpeg/ffmpeg-4.4.4.tar.xz`. |
| `PREVIEW_LINUX_PYTHON` | Prepared Linux Python executable. Defaults to `.venv-host-preview/bin/python`. |
| `PREVIEW_WINDOWS_PYTHON` | Unix path to the prepared Windows `python.exe`. Required for Windows. |
| `PREVIEW_LINUX_NOTICES` | Directory of Linux runtime license notices. Required for Ubuntu. |
| `PREVIEW_WINDOWS_NOTICES` | Directory of Windows runtime license notices. Required for Windows. |
| `PREVIEW_OUTPUT` | Archive directory. Defaults to `output/host-preview/`. |
| `PREVIEW_WINE9_COMPAT` | Set to `1` on Wine 9 to use piped logging, CPython's copy fallback, and in-process PyInstaller. Defaults to `0`. |

Supply redistribution notices for the bundled native runtime components,
including CPython and Tcl/Tk, for each platform. The bundler adds the SDK
license, FFmpeg source and build recipe, and Python dependency notices.
The Windows recipe uses Xvfb when `DISPLAY` is unset and creates a fresh
Wine prefix under `TMPDIR` for each build.

```sh
make preview-release \
    PREVIEW_WINDOWS_PYTHON=/path/to/windows/python.exe \
    PREVIEW_LINUX_NOTICES=/path/to/notices/linux \
    PREVIEW_WINDOWS_NOTICES=/path/to/notices/windows
(cd output/host-preview && sha256sum -c SHA256SUMS)
```

## GitLab runner

Approve `build_cameras` once. After it succeeds, both firmware jobs and
`build_host_preview` queue automatically and run as runner slots become
available. The preview job publishes both archives, `SHA256SUMS`, and
`host-preview-build.log`. A preview failure appears as a warning. Firmware
build failures still fail the pipeline.

Build and preload `k230-build:ubuntu24.04-host-preview` on each Docker
daemon that can pick up jobs tagged `k230-build`. The preview job uses
`pull_policy: never`. If the runner reports `No such image` during
`prepare_executor`, it has not started the preview build.

On a machine with Docker, prepare a build context outside the checkout
containing only the preview build inputs:

```text
host-preview-inputs/
  ffmpeg-4.4.4.tar.xz
  windows/
    python.exe
    ... matching DLLs, Tcl/Tk, Pillow and PyInstaller ...
  notices/
    linux/
    windows/
```

Use the verified SDK tarball and the prepared x64 Windows Python
installation described above. From the repository root, build the image:

```sh
docker build --platform linux/amd64 \
    -t k230-build:ubuntu24.04-host-preview \
    -f tools/docker/host-preview.Dockerfile /path/to/host-preview-inputs
docker image inspect k230-build:ubuntu24.04-host-preview
```

The recipe installs `libpython3.12t64`, which supplies the Python shared
library PyInstaller bundles on Ubuntu 24.04. It builds and runs a frozen
Linux Tk app and opens Tk with Windows Python under Wine, both under Xvfb.
If a job reports that `libpython3.12.so.1.0` was not found, rebuild the
runner image under the same tag with the updated Dockerfile. You can reuse
the extracted build context with `-f` as shown above.

If you build on a different Docker daemon, save the image, transfer the
tar archive to the runner host, and load it on the daemon used by the runner:

```sh
# On the Docker build host
docker save -o k230-host-preview-image.tar k230-build:ubuntu24.04-host-preview
# On the runner host after transferring the archive
docker load -i k230-host-preview-image.tar
docker image inspect k230-build:ubuntu24.04-host-preview
```

Retry `build_host_preview` once the exact tag is present. The image
provides these inputs to the job:

| Path | Contents |
| --- | --- |
| `/opt/k230-preview/linux/bin/python` | 64-bit Linux CPython 3.12 virtual environment with Tcl/Tk, Pillow and PyInstaller. |
| `/opt/k230-preview/windows/python.exe` | 64-bit Windows CPython 3.12 installation with Tcl/Tk, Pillow and PyInstaller, usable with a fresh Wine prefix. |
| `/opt/k230-preview/ffmpeg-4.4.4.tar.xz` | Verified SDK FFmpeg source tarball. |
| `/opt/k230-preview/notices/linux` and `/opt/k230-preview/notices/windows` | Platform runtime notices. |

For an image with Wine 9, set `PREVIEW_WINE9_COMPAT=1` in the image
environment or GitLab job variables. The job creates its build directories,
Wine prefix and PyInstaller cache under `.preview-tmp/` in its checkout.
The Windows recipe clears `TMPDIR` for Wine and wineserver because Ubuntu's
Wine 9 can crash when it inherits `TMPDIR` without a login runtime directory.

## Build individual components manually

On native Windows, enable Tcl/Tk in the 64-bit CPython 3.12 installer and
create the build environment from PowerShell.

```powershell
py -3.12 -m venv .venv-host-preview
.\.venv-host-preview\Scripts\python.exe -m pip install Pillow PyInstaller
```

The capture-only FFmpeg recipe uses the SDK's verified FFmpeg 4.4.4
source archive. Build on Ubuntu with GCC, Make and Linux headers.
For the DirectShow binary install the x86-64 MinGW-w64 cross compiler.

```sh
tools/host-packaging/build-ffmpeg.sh linux dl/ffmpeg/ffmpeg-4.4.4.tar.xz /tmp/aiuvc-ffmpeg-linux
tools/host-packaging/build-ffmpeg.sh windows dl/ffmpeg/ffmpeg-4.4.4.tar.xz /tmp/aiuvc-ffmpeg-windows
```

Build the USB helper from an x64 Visual Studio developer prompt.

```cmd
cl /nologo /EHsc /std:c++17 /MT tools\aiuvc_preview\windows_xu.cpp /Fe:aiuvc-xu.exe /link ole32.lib oleaut32.lib strmiids.lib ksuser.lib
```

Run the bundler from the repo root using the target platform's Python.
Supply the native FFmpeg executable, its source tarball and a directory of
license notices for the native runtime components in that build, including
CPython and Tcl/Tk. On Windows also pass `--helper path/to/aiuvc-xu.exe`.
The archive includes the FFmpeg source and recipe, SDK license and Python
dependency notices.

```sh
.venv-host-preview/bin/python tools/host-packaging/bundle.py --ffmpeg /tmp/aiuvc-ffmpeg-linux/ffmpeg --ffmpeg-source dl/ffmpeg/ffmpeg-4.4.4.tar.xz --notices /path/to/runtime-notices
```

```powershell
.\.venv-host-preview\Scripts\python.exe tools\host-packaging\bundle.py --ffmpeg C:\build\ffmpeg.exe --ffmpeg-source dl\ffmpeg\ffmpeg-4.4.4.tar.xz --helper .\aiuvc-xu.exe --notices C:\build\runtime-notices
```

Archives appear in `output/host-preview/` as `K230-Camera-Preview-v<APP_VERSION>-<TARGET>`,
with `.zip` for Windows and `.tar.gz` for Ubuntu. Update `APP_VERSION` in
`tools/aiuvc_preview/version.py` for preview releases. The decoder SDK follows
the repository `VERSION`. Each archive includes a `versions.json` manifest
with both values, and its `examples/` decoder has the SDK version embedded.

Validate each extracted build on a clean target host using the
[live detection test](aiuvc-host.md#run-the-live-detection-test).
