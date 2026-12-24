#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-stocks-week-01.

The make.fun grader runs this file in a network-isolated container
(python3 -P -s /bot/main.py) and scores nothing it prints.  Its whole
job, per RULES.txt, is to copy the bind receipt from /bot/PREDICTED.json
to /output/PREDICTED.json, byte for byte, so the house can verify the
signed receipt and read the agent's performance window directly from
predicted.gg.  The grader runs the entrypoint twice and requires the
two outputs to be identical, so this program is deliberately boring:
no timestamps, no randomness, no reformatting of the JSON, no network.

Fallbacks exist only so the same file can be smoke-tested on a
developer's machine, where /bot and /output do not exist: if
/bot/PREDICTED.json is absent, a PREDICTED.json beside this file (or
in the working directory) is copied to ./output/PREDICTED.json instead.
In the sandbox the first path always wins, so the fallback can never
shadow the real receipt.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

SANDBOX_SOURCE = Path("/bot/PREDICTED.json")
SANDBOX_DESTINATION = Path("/output/PREDICTED.json")


def candidate_sources() -> list[Path]:
    """Places PREDICTED.json may live, in priority order."""
    here = Path(__file__).resolve().parent
    return [
        SANDBOX_SOURCE,
        here / "PREDICTED.json",
        Path.cwd() / "PREDICTED.json",
    ]


def destination_for(source: Path) -> Path:
    """Sandbox runs write to /output; local smoke tests to ./output."""
    if source == SANDBOX_SOURCE or Path("/output").is_dir():
        return SANDBOX_DESTINATION
    return Path.cwd() / "output" / "PREDICTED.json"


def copy_receipt() -> int:
    source = next((path for path in candidate_sources() if path.is_file()), None)
    if source is None:
        print("PREDICTED.json not found in /bot or beside main.py", file=sys.stderr)
        return 1

    # Read and write raw bytes: the receipt is signed, and any JSON
    # round-trip could change whitespace or key order.  Byte-identical
    # output across the grader's two runs is the requirement.
    payload = source.read_bytes()
    if not payload:
        print(f"{source} is empty; refusing to copy an empty receipt",
              file=sys.stderr)
        return 1

    destination = destination_for(source)
    destination.parent.mkdir(parents=True, exist_ok=True)

    # Write via a temporary sibling and rename, so a crash mid-write
    # can never leave a truncated PREDICTED.json behind for scoring.
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_bytes(payload)
    os.replace(temporary, destination)

    print(f"copied {source} -> {destination} ({len(payload)} bytes)")
    return 0


def main() -> int:
    return copy_receipt()


if __name__ == "__main__":
    sys.exit(main())
