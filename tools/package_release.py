"""Create a source release from the explicit build allowlist, never local data."""

import argparse
import hashlib
import io
import json
from pathlib import Path
import tarfile

from app.v2 import __version__, SCHEMA_REVISION
from app.v2.llm import PROMPT_VERSION


def package(root, output):
    names = {
        "LICENSE",
        "requirements.txt",
        "requirements-dev.txt",
        "constraints.txt",
        "alembic.ini",
        "pytest.ini",
    }
    for directory in ("app", "migrations", "ops", "tests", "tools"):
        for path in (root / directory).rglob("*"):
            if (
                path.is_file()
                and not path.is_symlink()
                and "__pycache__" not in path.parts
                and path.suffix != ".pyc"
                and not path.name.startswith(".env")
                and path.suffix not in {".log", ".sqlite", ".dump"}
            ):
                names.add(path.relative_to(root).as_posix())
    names.update(
        {"docs/RELEASE_V210.md", "docs/MODERATOR_GUIDE.md", "docs/DEVELOPMENT.md"}
    )
    entries = {}
    for name in sorted(names):
        path = root / name
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("Release input escapes source tree")
        entries[name] = path.read_bytes()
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
