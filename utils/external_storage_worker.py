"""Private subprocess entry point; no arbitrary file reads or caller-selected code."""

from dataclasses import asdict
import json
import os
from pathlib import Path
import sys


def main():
    if (
        not sys.flags.isolated
        or os.geteuid() == 0
        or os.getegid() == 0
        or set(os.getgroups()) - {os.getegid()}
    ):
        raise PermissionError
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from utils.shared_storage import StorageInventory, StorageLocation
    from utils.storage_diagnostics import measure
    from utils.storage_paths import CONTROLLER

    (src, dst), write = json.loads(sys.stdin.buffer.read(32768))
    inventory = StorageInventory(
        (
            StorageLocation("source", "downloads", "Source", src, ()),
            StorageLocation("destination", "library", "Destination", dst, ()),
        )
    )
    result = measure(inventory, CONTROLLER, "source", "destination", allow_write=write)
    json.dump(asdict(result), sys.stdout)


if __name__ == "__main__":
    main()
