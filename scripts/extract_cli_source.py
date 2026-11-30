"""Extract a GitHub source ZIP without depending on its repository folder name.

Used by the image builder. The cli_debrid -> clyde rename changed that folder
even for historical tags. Runtime updates use Download's staged extractor.
"""

import argparse
from pathlib import Path, PurePosixPath
import shutil
import stat
import tempfile
import zipfile


def extract_source(archive, destination):
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise ValueError("Source destination must not already exist.")
    with zipfile.ZipFile(archive) as source:
        entries = source.infolist()
        if len(entries) > 20000 or sum(e.file_size for e in entries) > 512 * 1024**2:
            raise ValueError("Source archive exceeds extraction limits.")
        roots = set()
        checked = []
        for entry in entries:
            path = PurePosixPath(entry.filename)
            if (
                path.is_absolute()
                or ".." in path.parts
                or "\\" in entry.filename
                or not path.parts
                or stat.S_ISLNK(entry.external_attr >> 16)
            ):
                raise ValueError("Source archive contains an unsafe entry.")
            roots.add(path.parts[0])
            if len(path.parts) > 1:
                checked.append((entry, path.parts[1:]))
        if len(roots) != 1 or not checked:
            raise ValueError("Expected one GitHub source archive root.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent) as scratch:
            tree = Path(scratch) / "source"
            tree.mkdir()
            for entry, parts in checked:
                target = tree.joinpath(*parts)
                if entry.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with source.open(entry) as reader, target.open("xb") as writer:
                    shutil.copyfileobj(reader, writer)
                target.chmod(0o755 if (entry.external_attr >> 16) & 0o111 else 0o644)
            if not all(
                (tree / required).is_file()
                for required in ("main.py", "requirements-linux.txt")
            ):
                raise ValueError(
                    "Archive does not contain the CLI/Clyde source contract."
                )
            tree.rename(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("destination")
    args = parser.parse_args()
    extract_source(args.archive, args.destination)
