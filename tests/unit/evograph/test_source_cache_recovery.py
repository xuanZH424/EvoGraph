import getpass
import io
import json
from pathlib import PurePosixPath
import stat
import tarfile
from typing import cast

import pytest

from evograph.evidence.source import capture_sources
from evograph.runtime.transport import TransferEnvironment
from tests.unit.evograph.test_source_handoff import LocalTransport

pytestmark = pytest.mark.unit


async def snapshot_fixture(tmp_path):
    repository = tmp_path / "repository"
    (repository / "ignored").mkdir(parents=True)
    (repository / "ignored/toobig.jpg").write_bytes(b"\x00frozen solver bytes\xff")
    return await capture_sources(
        cast(TransferEnvironment, LocalTransport()),
        PurePosixPath(repository),
        tmp_path / "snapshot",
        reader_user=getpass.getuser(),
    )


def remove_cache_file(snapshot):
    path = snapshot.root / "ignored/toobig.jpg"
    mode = stat.S_IMODE(path.parent.stat().st_mode)
    path.parent.chmod(mode | stat.S_IWUSR)
    try:
        path.unlink()
    finally:
        path.parent.chmod(mode)
    return path


async def test_missing_cache_recovers_exact_solver_bytes_and_records_recovery(tmp_path):
    snapshot = await snapshot_fixture(tmp_path)
    original_manifest = (snapshot.root.parent / "manifest.json").read_bytes()
    original_archive = (snapshot.root.parent / "source.tar").read_bytes()
    observation = snapshot.observation_id
    path = remove_cache_file(snapshot)
    (tmp_path / "repository/ignored/toobig.jpg").write_bytes(b"verifier replacement")

    assert snapshot.file("ignored/toobig.jpg") == path
    assert path.read_bytes() == b"\x00frozen solver bytes\xff"
    assert snapshot.observation_id == observation
    assert (snapshot.root.parent / "manifest.json").read_bytes() == original_manifest
    assert (snapshot.root.parent / "source.tar").read_bytes() == original_archive
    assert not path.stat().st_mode & 0o222
    assert not path.stat().st_mode & 0o077
    assert not (snapshot.root.parent / "source.tar").stat().st_mode & 0o077
    assert not (snapshot.root.parent / "manifest.json").stat().st_mode & 0o077
    assert not path.parent.stat().st_mode & 0o222
    assert not snapshot.root.stat().st_mode & 0o222
    assert snapshot.file("ignored/toobig.jpg") == path
    diagnostic = json.loads(
        (snapshot.root.parent / "source-recoveries.json").read_bytes()
    )
    assert diagnostic["observation_id"] == observation
    assert diagnostic["restored_count"] == 1
    assert [(event["path"], event["status"]) for event in diagnostic["events"]] == [
        ("ignored/toobig.jpg", "restored")
    ]


@pytest.mark.parametrize("fault", ["broken_tar", "content", "size", "symlink"])
async def test_missing_cache_rejects_invalid_archive_and_preserves_readonly_parent(
    tmp_path, fault
):
    snapshot = await snapshot_fixture(tmp_path)
    path = remove_cache_file(snapshot)
    archive = snapshot.root.parent / "source.tar"
    archive.chmod(0o600)
    if fault == "broken_tar":
        archive.write_bytes(b"not a tar archive")
    else:
        with tarfile.open(archive, "w") as stream:
            member = tarfile.TarInfo("ignored/toobig.jpg")
            content = b"\x00frozen solver bytes\xff"
            if fault == "content":
                content = b"x" * len(content)
            if fault == "size":
                content += b"x"
            if fault == "symlink":
                member.type = tarfile.SYMTYPE
                member.linkname = "/private"
            else:
                member.size = len(content)
            stream.addfile(member, io.BytesIO(content))
    archive.chmod(0o444)

    with pytest.raises((ValueError, tarfile.ReadError)):
        snapshot.file("ignored/toobig.jpg")
    assert not path.exists()
    assert not path.parent.stat().st_mode & 0o222
    diagnostic = json.loads(
        (snapshot.root.parent / "source-recoveries.json").read_bytes()
    )
    assert diagnostic["restored_count"] == 0
    assert diagnostic["events"][0]["status"] == "failed"


async def test_existing_tampered_cache_is_rejected_without_restoration(tmp_path):
    snapshot = await snapshot_fixture(tmp_path)
    path = snapshot.root / "ignored/toobig.jpg"
    path.chmod(0o600)
    path.write_bytes(b"modified existing cache")
    with pytest.raises(ValueError, match="digest mismatch"):
        snapshot.file("ignored/toobig.jpg")
    assert path.read_bytes() == b"modified existing cache"
    assert not (snapshot.root.parent / "source-recoveries.json").exists()
