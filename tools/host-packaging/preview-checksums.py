"""Write SHA256SUMS for the two archives of the current preview version."""

from hashlib import file_digest
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from bundle import NAME, TOOLS

sys.path.insert(0, str(TOOLS))
from aiuvc_preview.version import APP_VERSION


def main():
    output = Path(os.environ["PREVIEW_OUTPUT"])
    checksums = []
    for suffix in ("ubuntu24.04-x86_64.tar.gz", "windows-x64.zip"):
        archive = output / f"{NAME}-v{APP_VERSION}-{suffix}"
        with archive.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        checksums.append(f"{digest}  {archive.name}\n")

    with NamedTemporaryFile(mode="w", encoding="ascii", dir=output, delete=False) as manifest:
        temporary = Path(manifest.name)
        try:
            manifest.writelines(checksums)
            manifest.close()
            temporary.replace(output / "SHA256SUMS")
        finally:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
