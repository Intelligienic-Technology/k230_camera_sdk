# Sourced by the Ubuntu and Windows preview recipes from the repository root.
preview_error() {
    printf '%s\nSee docs/aiuvc-host-packaging.md for setup.\n' "$*" >&2
    exit 2
}

preview_inputs() {
    local python_var=$1 notices_var=$2
    preview_python=${!python_var:-}
    preview_notices=${!notices_var:-}
    [[ $(uname -m) == x86_64 ]] || preview_error "Build the preview on Ubuntu 24.04 x86-64."
    [[ -r ${PREVIEW_FFMPEG_SOURCE:-} && -f $PREVIEW_FFMPEG_SOURCE ]] ||
        preview_error "Set PREVIEW_FFMPEG_SOURCE to the verified SDK FFmpeg 4.4.4 tarball."
    [[ -f $preview_python && -r $preview_python ]] ||
        preview_error "Set $python_var to the prepared 64-bit Python executable."
    [[ -d $preview_notices && -r $preview_notices && -x $preview_notices ]] ||
        preview_error "Set $notices_var to the runtime license notices directory."
    [[ -n ${PREVIEW_OUTPUT:-} ]] || preview_error "Set PREVIEW_OUTPUT to the archive directory."
    # Preserve a virtual environment's interpreter symlink.
    preview_python=$(realpath -s -- "$preview_python")
    preview_notices=$(realpath -- "$preview_notices")
    preview_source=$(realpath -- "$PREVIEW_FFMPEG_SOURCE")
    preview_output=$(realpath -m -- "$PREVIEW_OUTPUT")
}

preview_tools() {
    local tool
    for tool in "$@"; do
        command -v "$tool" >/dev/null || preview_error "Install the required command: $tool."
    done
}

preview_workdir() {
    preview_work=$(mktemp -d "$(realpath -- "${TMPDIR:-/tmp}")/k230-preview.XXXXXXXX")
    trap 'rm -rf -- "$preview_work"' EXIT
}
