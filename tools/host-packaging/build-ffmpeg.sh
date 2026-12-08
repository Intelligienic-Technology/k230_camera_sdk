#!/usr/bin/env bash
# Build a small capture-only FFmpeg from the SDK's verified source tarball.
set -eu
target=${1:?Usage: build-ffmpeg.sh linux-or-windows source.tar.xz empty-build-directory}
source_tar=$(realpath "${2:?FFmpeg source archive required}")
mkdir "${3:?New build directory required}"
cd "$3"
printf '%s  %s\n' e80b380d595c809060f66f96a5d849511ef4a76a26b76eacf5778b94c3570309 "$source_tar" | sha256sum --check
tar -xf "$source_tar" --strip-components=1
case "$target" in
    linux) device=v4l2; platform=(--enable-v4l2-m2m) ;;
    windows) device=dshow; platform=(--enable-cross-compile --target-os=mingw32 --arch=x86_64 --cross-prefix=x86_64-w64-mingw32- --extra-ldflags=-static) ;;
    *) echo "Target must be linux or windows" >&2; exit 2 ;;
esac
./configure --disable-autodetect --disable-everything "${platform[@]}" --disable-doc \
    --disable-debug --disable-asm --disable-network --disable-ffplay --disable-ffprobe \
    --enable-ffmpeg --enable-indev="$device" --enable-demuxer=mjpeg --enable-parser=mjpeg \
    --enable-decoder=mjpeg --enable-muxer=mpjpeg,mjpeg,null --enable-protocol=file,pipe
grep -qx "#define CONFIG_${device^^}_INDEV 1" config.h
make -j"${JOBS:-4}"
