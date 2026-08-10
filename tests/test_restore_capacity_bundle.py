from __future__ import annotations

import hashlib
import io
import tarfile
from pathlib import Path

import pytest

from scripts.restore_capacity_bundle import restore_archive, sha256_file


def _build_bundle(tmp_path: Path, *, malicious: bool = False) -> Path:
    source = tmp_path / "source"
    data = source / "capacity_inputs_final" / "capacity_manifest.json"
    data.parent.mkdir(parents=True)
    data.write_text('{"schema_version": 1, "settings": []}\n', encoding="utf-8")
    digest = hashlib.sha256(data.read_bytes()).hexdigest()
    checksums = source / "files.sha256"
    checksums.write_text(
        f"{digest}  capacity_inputs_final/capacity_manifest.json\n",
        encoding="utf-8",
    )
    archive = tmp_path / "bundle.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        handle.add(data, arcname="capacity_inputs_final/capacity_manifest.json")
        handle.add(checksums, arcname="files.sha256")
        if malicious:
            member = tarfile.TarInfo("../escape.txt")
            content = b"escape"
            member.size = len(content)
            handle.addfile(member, io.BytesIO(content))
    return archive


def test_restore_archive_verifies_archive_and_every_declared_file(tmp_path: Path) -> None:
    archive = _build_bundle(tmp_path)
    report = restore_archive(archive, sha256_file(archive), tmp_path / "restored")
    assert report["status"] == "pass"
    assert report["verified_files"] == 1
    assert report["capacity_manifests"] == [
        "capacity_inputs_final/capacity_manifest.json"
    ]


def test_restore_archive_rejects_wrong_archive_hash(tmp_path: Path) -> None:
    archive = _build_bundle(tmp_path)
    with pytest.raises(ValueError, match="archive SHA-256 mismatch"):
        restore_archive(archive, "0" * 64, tmp_path / "restored")


def test_restore_archive_rejects_path_traversal(tmp_path: Path) -> None:
    archive = _build_bundle(tmp_path, malicious=True)
    with pytest.raises(ValueError, match="unsafe archive path"):
        restore_archive(archive, sha256_file(archive), tmp_path / "restored")
    assert not (tmp_path / "escape.txt").exists()
