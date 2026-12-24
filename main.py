"""Sandbox entrypoint: copy the bind receipt to /output/PREDICTED.json."""
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    src = "/bot/PREDICTED.json"
    if not os.path.isfile(src):
        src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "PREDICTED.json")
    os.makedirs("/output", exist_ok=True)
    shutil.copyfile(src, "/output/PREDICTED.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
