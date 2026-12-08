#!/usr/bin/env python3
"""Extract K230 AIUVC metadata from a JPEG or a raw MJPEG stream."""

import argparse
import json
import sys

from aiuvc_metadata import __version__, iter_metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("input", nargs="?", default="-", type=argparse.FileType("rb"),
                        help="JPEG or raw MJPEG file (default: standard input)")
    args = parser.parse_args()
    try:
        for record in iter_metadata(args.input):
            if record is not None:
                print(json.dumps(record, separators=(",", ":"), ensure_ascii=True, allow_nan=False))
    except BrokenPipeError:
        return 1
    except (OSError, ValueError) as exc:
        print(f"aiuvc-metadata: {exc}", file=sys.stderr)
        return 1
    finally:
        if args.input is not sys.stdin.buffer:
            args.input.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
