#!/usr/bin/env bash
set -euo pipefail
source tools/host-packaging/preview-common.sh

preview_inputs PREVIEW_WINDOWS_PYTHON PREVIEW_WINDOWS_NOTICES
preview_tools wine wineserver make tar xz sha256sum x86_64-w64-mingw32-gcc x86_64-w64-mingw32-g++
display=()
if [[ -z ${DISPLAY:-} ]]; then
    preview_tools xvfb-run xauth
    display=(xvfb-run -a)
fi
compat=()
case ${PREVIEW_WINE9_COMPAT:-0} in
    0) ;;
    1) compat=(--wine9-compat) ;;
    *) preview_error "Set PREVIEW_WINE9_COMPAT to 0 or 1." ;;
esac

preview_workdir
export WINEPREFIX="$preview_work/wine"
export WINEARCH=win64
export WINEDLLOVERRIDES="${WINEDLLOVERRIDES:-mscoree,mshtml=}"
trap 'env -u TMPDIR wineserver -w || true; rm -rf -- "$preview_work"' EXIT

# A fresh Wine prefix maps the Unix filesystem as Z:.
windows_path() {
    printf 'Z:%s' "${1//\//\\}"
}

run_python() (
    # Wine 9 can abort with TMPDIR set when /run/user/<uid> is unavailable.
    unset TMPDIR
    # Keep the host Python and Tcl/Tk overrides out of the Windows runtime.
    unset PYTHONHOME PYTHONPATH TCL_LIBRARY TK_LIBRARY
    local command=("${display[@]}" wine "$(windows_path "$preview_python")" "$@")
    if (( ${#compat[@]} )); then
        # Wine 9 can give CPython invalid handles when CI redirects to a file.
        "${command[@]}" </dev/null 2>&1 | cat
    else
        "${command[@]}" </dev/null
    fi
)

run_python -c 'import struct, sys, tkinter, PIL.ImageTk, PyInstaller; tkinter.Tk().destroy(); sys.exit(struct.calcsize("P") != 8)' ||
    preview_error "Prepare PREVIEW_WINDOWS_PYTHON with 64-bit CPython, Tcl/Tk, Pillow, and PyInstaller."

bash tools/host-packaging/build-ffmpeg.sh windows "$preview_source" "$preview_work/ffmpeg"
x86_64-w64-mingw32-g++ -std=c++17 -O2 -static -municode tools/aiuvc_preview/windows_xu.cpp \
    -o "$preview_work/aiuvc-xu.exe" -lole32 -loleaut32 -lstrmiids -lksuser -luuid
run_python tools/host-packaging/bundle.py \
    --ffmpeg "$(windows_path "$preview_work/ffmpeg/ffmpeg.exe")" \
    --ffmpeg-source "$(windows_path "$preview_source")" \
    --helper "$(windows_path "$preview_work/aiuvc-xu.exe")" \
    --notices "$(windows_path "$preview_notices")" --output "$(windows_path "$preview_output")" \
    "${compat[@]}"
