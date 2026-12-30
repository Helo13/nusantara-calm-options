#!/usr/bin/env python3
"""Sandbox entrypoint that copies PREDICTED.json to the output directory."""

import os
from pathlib import Path

SOURCE_NAME = "PREDICTED.json"
DEFAULT_OUTPUT_DIR = "/output"
FILE_MODE = 0o644


def copy_predicted_receipt() -> Path:
    """Copy PREDICTED.json beside this file to $MAKEFUN_OUTPUT_DIR/PREDICTED.json."""
    src = Path(__file__).resolve().parent / SOURCE_NAME
    if not src.is_file():
        raise FileNotFoundError(f"Missing required receipt file: {src}")

    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or DEFAULT_OUTPUT_DIR)
    output_dir.mkdir(parents=True, exist_ok=True)
    dest = output_dir / SOURCE_NAME

    data = src.read_bytes()
    dest.write_bytes(data)
    os.chmod(dest, FILE_MODE)
    return dest


def main() -> int:
    """Run the byte-identical receipt copy."""
    copy_predicted_receipt()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
