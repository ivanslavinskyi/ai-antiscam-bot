"""Create a source release from the explicit build allowlist, never local data."""

import argparse
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import tarfile

from app.v2 import __version__, SCHEMA_REVISION
from app.v2.llm import PROMPT_VERSION


def release_input(root, name):
    relative = PurePosixPath(name)
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or relative.as_posix() != name
        or name == "."
        or "\\" in name
        or ":" in name
        or name == "RELEASE_MANIFEST.json"
    ):
        raise ValueError("Invalid release input path")
    path = root
    for part in relative.parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("Release input must not be a symlink")
    if not path.resolve().is_relative_to(root):
        raise ValueError("Release input escapes source tree")
    return path


def package(root, output):
    root = root.resolve()
    allowlist = release_input(root, "tools/release-files.txt")
    # Directory walks and extension filters admit deployment secrets. Only exact,
    # reviewed paths belong in a release, including when Git is unavailable.
    names = {
        line.strip()
        for line in allowlist.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    if not names:
        raise ValueError("Release allowlist is empty")
    names.add("tools/release-files.txt")
    entries = {name: release_input(root, name).read_bytes() for name in sorted(names)}
    manifest = {
        "version": __version__,
        "schema": SCHEMA_REVISION,
        "prompt": PROMPT_VERSION,
        "files": {
            name: hashlib.sha256(data).hexdigest() for name, data in entries.items()
        },
    }
    entries["RELEASE_MANIFEST.json"] = json.dumps(
        manifest, ensure_ascii=False, indent=2
    ).encode()
    # Exclusive creation prevents replacing a previous reviewable release.
    with (
        output.open("xb") as target,
        tarfile.open(fileobj=target, mode="w:gz") as archive,
    ):
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            archive.addfile(info, io.BytesIO(data))
    return {
        "version": __version__,
        "file_count": len(entries),
        "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(json.dumps(package(Path(__file__).resolve().parents[1], args.output)))


if __name__ == "__main__":
    main()
