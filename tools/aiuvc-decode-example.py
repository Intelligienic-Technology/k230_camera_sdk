"""Read the detections embedded in one original camera JPEG."""

import argparse
from pathlib import Path

from aiuvc_metadata import __version__, decode_frame


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("jpeg", type=Path)
    args = parser.parse_args()
    try:
        record = decode_frame(args.jpeg.read_bytes())
    except (ValueError, OSError) as exc:
        parser.exit(1, f"{args.jpeg}: {exc}\n")

    if record is None:
        print("This JPEG has no AIUVC metadata.")
        return
    print(f"Frame {record['frame_id']} ({record['width']}x{record['height']}), "
          f"AI status: {record['status']}")
    if record["reused"]:
        print(f"Reusing the result from frame {record['source_frame_id']}.")
    if record["status"] == "valid" and not record["detections"]:
        print("Inference completed with zero detections.")
    for detection in record["detections"]:
        print(f"class {detection['class_id']}, confidence {detection['confidence']:.1%}, "
              f"box {detection['bbox']}")


if __name__ == "__main__":
    main()
