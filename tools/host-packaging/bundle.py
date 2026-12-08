"""Build the portable preview with the current platform's 64-bit Python."""

import argparse
from importlib import metadata
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools"
WINDOWS = sys.platform == "win32"
NAME = "K230-Camera-Preview"


def stage_decoder(directory, sdk_version):
    decoder = TOOLS / "aiuvc_metadata.py"
    source = decoder.read_text(encoding="utf-8")
    assignment = "__version__ = _source_version()"
    if source.count(assignment) != 1:
        raise ValueError("Cannot stamp the decoder SDK version")
    staged = directory / decoder.name
    staged.write_text(source.replace(assignment, f"__version__ = {sdk_version!r}"), encoding="utf-8")
    return staged


def collect_notices(directory, ffmpeg_source):
    directory.mkdir()
    shutil.copyfile(ROOT / "LICENSE", directory / "SDK.txt")
    shutil.copy2(ffmpeg_source, directory)
    shutil.copy2(Path(__file__).with_name("build-ffmpeg.sh"), directory)
    with tarfile.open(ffmpeg_source) as source:
        for name in ("COPYING.LGPLv2.1", "LICENSE.md"):
            with source.extractfile(f"ffmpeg-4.4.4/{name}") as stream:
                (directory / f"FFmpeg-{name}").write_bytes(stream.read())
    for name in ("pillow", "pyinstaller"):
        dist = metadata.distribution(name)
        for item in dist.files or ():
            if "licenses" in item.parts or item.name.upper().startswith(("LICENSE", "COPYING")):
                path = Path(dist.locate_file(item))
                if path.is_file():
                    relative = Path(*item.parts[item.parts.index("licenses") + 1:]) if "licenses" in item.parts else Path(item.name)
                    dest = directory / name / relative
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, dest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ffmpeg", type=Path, required=True)
    parser.add_argument("--ffmpeg-source", type=Path, required=True)
    parser.add_argument("--helper", type=Path, help="Windows x64 aiuvc-xu.exe")
    parser.add_argument("--notices", type=Path, required=True,
                        help="Directory of redistribution notices for native runtime libraries")
    parser.add_argument("--output", type=Path, default=ROOT / "output/host-preview")
    parser.add_argument("--wine9-compat", action="store_true",
                        help="Use the CPython copy fallback and run PyInstaller in-process under Wine 9")
    args = parser.parse_args()
    if platform.machine().lower() not in ("amd64", "x86_64") or sys.platform not in ("win32", "linux"):
        parser.error("Build on Windows x64 or Linux x86-64")
    if WINDOWS and not args.helper:
        parser.error("--helper is required on Windows")
    if args.wine9_compat:
        if not WINDOWS:
            parser.error("--wine9-compat requires Windows Python under Wine")
        import _winapi
        # Wine 9 lacks CopyFile2. Use shutil's fallback throughout the build.
        if hasattr(_winapi, "CopyFile2"):
            del _winapi.CopyFile2
    import tkinter
    from PIL import ImageTk
    import PyInstaller
    args.output.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(TOOLS))
    from aiuvc_preview.version import APP_VERSION

    sdk_version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    target = "windows-x64" if WINDOWS else "ubuntu24.04-x86_64"
    base = f"{NAME}-v{APP_VERSION}-{target}"
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        source = work / "source"
        source.mkdir()
        decoder = stage_decoder(source, sdk_version)
        # PyInstaller searches the entry point directory before --paths.
        entry = shutil.copy2(TOOLS / "aiuvc-preview.py", source)
        ffmpeg = work / ("ffmpeg.exe" if WINDOWS else "ffmpeg")
        shutil.copy2(args.ffmpeg, ffmpeg)
        binaries = [ffmpeg]
        if WINDOWS:
            helper = work / "aiuvc-xu.exe"
            shutil.copy2(args.helper, helper)
            binaries.append(helper)
        command = ["--onedir", "--windowed", "--noupx",
                   "--name", NAME, "--specpath", str(work), "--workpath", str(work / "build"),
                   "--distpath", str(work / "dist"), "--paths", str(TOOLS), "--hidden-import", "PIL._tkinter_finder"]
        for binary in binaries:
            command.extend(["--add-binary", f"{binary}{os.pathsep}."])
        labels = ROOT / "buildroot-overlay/package/yolo/utils/coco_labels.txt"
        command.extend(["--add-data", f"{labels}{os.pathsep}.", str(entry)])
        if args.wine9_compat:
            from PyInstaller.__main__ import run
            run(command)
        else:
            subprocess.run([sys.executable, "-m", "PyInstaller", *command], check=True)
        app = work / "dist" / NAME
        licenses = app / "licenses"
        collect_notices(licenses, args.ffmpeg_source)
        shutil.copytree(args.notices, licenses / "runtime")
        shutil.copy2(ROOT / "docs/aiuvc-host.md", app / "README.md")
        for name in ("project-guide.md", "aiuvc-host-packaging.md", "aiuvc-usb.md"):
            shutil.copy2(ROOT / "docs" / name, app)
        examples = app / "examples"
        examples.mkdir()
        shutil.copy2(decoder, examples)
        for name in ("aiuvc-decode-example.py", "aiuvc-metadata.py"):
            shutil.copy2(TOOLS / name, examples)
        versions = {"app_version": APP_VERSION, "sdk_version": sdk_version}
        (app / "versions.json").write_text(json.dumps(versions, indent=2) + "\n", encoding="utf-8")
        archive = args.output / (base + (".zip" if WINDOWS else ".tar.gz"))
        temporary = work / archive.name
        if WINDOWS:
            with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as bundle:
                for path in sorted(app.rglob("*")):
                    if path.is_file():
                        bundle.write(path, Path(NAME) / path.relative_to(app))
        else:
            with tarfile.open(temporary, "w:gz") as bundle:
                bundle.add(app, arcname=NAME)
        shutil.copy2(temporary, archive)
        print(archive)


if __name__ == "__main__":
    main()
