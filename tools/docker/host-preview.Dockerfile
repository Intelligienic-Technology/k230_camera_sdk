# Build with a context containing ffmpeg-4.4.4.tar.xz, windows/, and notices/.
FROM ubuntu:24.04

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        build-essential ca-certificates fonts-dejavu-core git \
        gcc-mingw-w64-x86-64 g++-mingw-w64-x86-64 \
        libpython3.12t64 python3-tk python3-venv \
        wine wine64 xauth xfonts-base xvfb xz-utils \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/k230-preview/linux \
    && /opt/k230-preview/linux/bin/python -m pip install --no-cache-dir \
        Pillow==13.0.0 PyInstaller==6.22.3 \
    && /opt/k230-preview/linux/bin/python -c 'import tkinter, PIL.ImageTk, PyInstaller' \
    && useradd --create-home --uid 10001 --shell /bin/bash preview

COPY ffmpeg-4.4.4.tar.xz /opt/k230-preview/ffmpeg-4.4.4.tar.xz
COPY windows/ /opt/k230-preview/windows/
COPY notices/ /opt/k230-preview/notices/

RUN printf '%s  %s\n' e80b380d595c809060f66f96a5d849511ef4a76a26b76eacf5778b94c3570309 \
        /opt/k230-preview/ffmpeg-4.4.4.tar.xz | sha256sum -c - \
    && test -n "$(find /opt/k230-preview/notices/linux -type f -print -quit)" \
    && test -n "$(find /opt/k230-preview/notices/windows -type f -print -quit)"

ENV PREVIEW_WINE9_COMPAT=1
USER preview
WORKDIR /home/preview

# Verify PyInstaller can collect the Linux shared library and launch the bundle.
RUN set -eu; \
    smoke_dir="$(mktemp -d)"; \
    trap 'rm -rf "$smoke_dir"' EXIT; \
    cd "$smoke_dir"; \
    export XDG_CACHE_HOME="$smoke_dir/cache"; \
    printf '%s\n' 'import tkinter, PIL.ImageTk' 'tkinter.Tk().destroy()' > smoke.py; \
    /opt/k230-preview/linux/bin/python -m PyInstaller --onedir --windowed --noupx \
        --hidden-import PIL._tkinter_finder smoke.py; \
    xvfb-run -a ./dist/smoke/smoke

# Validate the Windows runtime headlessly as the same user CI will run.
RUN set -eu; \
    export WINEPREFIX="$(mktemp -d)" WINEARCH=win64 WINEDEBUG=-all \
        WINEDLLOVERRIDES="mscoree,mshtml="; \
    trap 'wineserver -k || true; wineserver -w || true; rm -rf "$WINEPREFIX"' EXIT; \
    xvfb-run -a bash -o pipefail -c \
        'wine "$@" </dev/null 2>&1 | cat' bash \
        'Z:\opt\k230-preview\windows\python.exe' \
        -c 'import struct, sys, tkinter, PIL.ImageTk, PyInstaller; tkinter.Tk().destroy(); sys.exit(struct.calcsize("P") != 8)'
