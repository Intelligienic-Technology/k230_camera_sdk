#!/usr/bin/env bash
set -euo pipefail
source tools/host-packaging/preview-common.sh

preview_inputs PREVIEW_LINUX_PYTHON PREVIEW_LINUX_NOTICES
preview_tools gcc make tar xz sha256sum
"$preview_python" -c 'import struct, sys, tkinter, PIL.ImageTk, PyInstaller; sys.exit(struct.calcsize("P") != 8)' ||
    preview_error "Prepare PREVIEW_LINUX_PYTHON with Tcl/Tk, Pillow, and PyInstaller."

preview_workdir
bash tools/host-packaging/build-ffmpeg.sh linux "$preview_source" "$preview_work/ffmpeg"
"$preview_python" tools/host-packaging/bundle.py \
    --ffmpeg "$preview_work/ffmpeg/ffmpeg" --ffmpeg-source "$preview_source" \
    --notices "$preview_notices" --output "$preview_output"
