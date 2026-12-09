import hashlib
import json
from pathlib import Path
import shutil
import tarfile

import pytest

from tools.package_release import package


@pytest.fixture
def source(tmp_path):
    repository = Path(__file__).resolve().parents[1]
    root = tmp_path / "source"
    # Use real release inputs, without copying local configuration or databases.
    for name in (repository / "tools/release-files.txt").read_text().splitlines():
        if not name or name.startswith("#"):
            continue
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repository / name, target)
    return root


def test_release_excludes_local_files_and_preserves_required_inputs(source, tmp_path):
    unwanted = {
        "ops/bot.env",
        "ops/database-credentials.json",
        "ops/private-key.pem",
        "ops/container/service-config/runtime-db.env",
        "ops/container/service-config/pgpass",
        "ops/local_credentials.py",
        "app/v2/database-credentials.json",
        "app/v2/.env.production",
        "migrations/database.dump",
        "tests/fixtures/private-data.json",
        "tools/local-report.txt",
    }
    marker = b"SYNTHETIC-" + b"SECRET-MUST-NOT-BE-RELEASED"
    for name in unwanted:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(marker)

    output = tmp_path / "release.tar.gz"
    result = package(source, output)

    with tarfile.open(output, "r:gz") as archive:
        names = set(archive.getnames())
        assert names.isdisjoint(unwanted), names & unwanted
        assert {
            "app/main.py",
            "app/v2/runtime.py",
            "migrations/script.py.mako",
            "migrations/versions/0008_community_policy.py",
            "ops/backup.env.example",
            "ops/container/Dockerfile",
            "ops/container/Dockerfile.dockerignore",
            "ops/container/compose.runtime.yaml",
            "ops/container/antiscam-v2.service",
            "tests/fixtures/community_policy.json",
            "tests/test_package_release.py",
            "tools/package_release.py",
            "tools/release-files.txt",
            "docs/DEVELOPMENT.md",
            "RELEASE_MANIFEST.json",
        } <= names
        manifest = json.load(archive.extractfile("RELEASE_MANIFEST.json"))
        assert set(manifest["files"]) == names - {"RELEASE_MANIFEST.json"}
        for member in archive.getmembers():
            assert member.isfile()
            data = archive.extractfile(member).read()
            assert marker not in data
            if member.name != "RELEASE_MANIFEST.json":
                assert data == (source / member.name).read_bytes()
                assert (
                    manifest["files"][member.name] == hashlib.sha256(data).hexdigest()
                )

    assert result["file_count"] == len(names)
    assert result["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()


def test_missing_release_input_fails_before_creating_archive(source, tmp_path):
    (source / "app/main.py").unlink()
    output = tmp_path / "release.tar.gz"
    with pytest.raises(FileNotFoundError):
        package(source, output)
    assert not output.exists()


@pytest.mark.parametrize("directory", [False, True])
def test_release_rejects_symlink_inputs(source, tmp_path, directory):
    original = source / ("app/v2" if directory else "app/main.py")
    outside = tmp_path / original.name
    original.rename(outside)
    try:
        original.symlink_to(outside, target_is_directory=directory)
    except OSError as error:
        pytest.skip(f"Symlink creation unavailable: {error}")
    output = tmp_path / "release.tar.gz"
    with pytest.raises(ValueError):
        package(source, output)
    assert not output.exists()


@pytest.mark.parametrize(
    "name",
    [
        "../outside.txt",
        "/absolute/path",
        "C:/private.txt",
        "ops\\bot.env",
        "app/../ops/backup.py",
        "ops/backup.py:secret",
        "RELEASE_MANIFEST.json",
    ],
)
def test_invalid_allowlist_paths_fail_before_creating_archive(source, tmp_path, name):
    (source / "tools/release-files.txt").write_text(name + "\n", encoding="utf-8")
    output = tmp_path / "release.tar.gz"
    with pytest.raises(ValueError, match="Invalid release input path"):
        package(source, output)
    assert not output.exists()


def test_release_requires_nonempty_allowlist(source, tmp_path):
    allowlist = source / "tools/release-files.txt"
    output = tmp_path / "release.tar.gz"
    allowlist.write_text("# No release inputs\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Release allowlist is empty"):
        package(source, output)
    allowlist.unlink()
    with pytest.raises(FileNotFoundError):
        package(source, output)
    assert not output.exists()
