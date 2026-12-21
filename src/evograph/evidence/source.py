from __future__ import annotations

import json
import logging
import os
import stat
import tarfile
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from threading import Event
from uuid import uuid4
from typing import Any

from evograph.claude.installation import python_command
from evograph.domain.base import relative_path
from evograph.evidence.blocking import check_cancelled, run_blocking
from evograph.knowledge.io import (
    atomic_write,
    canonical_bytes,
    digest,
    sync_directory,
    writer_lock,
)
from evograph.runtime.transport import TransferEnvironment

logger = logging.getLogger(__name__)

_CAPTURE = r"""
import hashlib,json,os,pathlib,stat,sys,tarfile
p=json.loads(sys.argv[1]);root=pathlib.Path(p['root']);entries=[]
if root.is_symlink() or not root.is_dir():raise ValueError('source root must be a directory')
with tarfile.open(p['archive'],'w') if p.get('archive') else __import__('contextlib').nullcontext() as archive:
    for directory,dirs,files in os.walk(root,followlinks=False):
        dirs[:]=sorted(d for d in dirs if d not in {'.git','.claude'})
        for name in sorted(dirs+files):
            if name in {'.git','.claude'}:continue
            path=pathlib.Path(directory)/name
            try:mode=path.lstat().st_mode
            except PermissionError:continue
            relative=path.relative_to(root).as_posix()
            if stat.S_ISLNK(mode):
                entries.append({'path':relative,'kind':'symlink','target':os.readlink(path)})
            elif stat.S_ISREG(mode):
                try:
                    with path.open('rb') as stream:sha=hashlib.sha256(stream.read()).hexdigest()
                except PermissionError:continue
                entries.append({'path':relative,'kind':'file','sha256':sha,'size':path.stat().st_size})
                if archive:archive.add(path,arcname=relative,recursive=False)
            elif not stat.S_ISDIR(mode):raise ValueError('unsupported source entry')
if p.get('archive'):os.chmod(p['archive'],0o600)
print(json.dumps({'entries':sorted(entries,key=lambda x:x['path'])}))
"""


@dataclass(frozen=True)
class SourceSnapshot:
    observation_id: str
    root: Path
    entries: tuple[dict[str, Any], ...]
    _entries_by_path: dict[str, dict[str, Any]] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        by_path = {}
        for entry in self.entries:
            by_path.setdefault(entry["path"], entry)
        object.__setattr__(self, "_entries_by_path", by_path)

    def file(self, name: str | PurePosixPath) -> Path:
        path = relative_path(name)
        entry = self._entries_by_path.get(str(path))
        if entry is None or entry["kind"] != "file":
            raise ValueError("source reference is not an authorized snapshot file")
        source = self.root / str(path)
        try:
            _validate_cached_file(source, entry)
        except FileNotFoundError:
            self._restore_missing_file(str(path), entry)
        return source

    def _restore_missing_file(self, name: str, entry: dict[str, Any]) -> None:
        destination = self.root.parent
        source = self.root / name
        with writer_lock(destination):
            try:
                _validate_cached_file(source, entry)
                return
            except FileNotFoundError:
                pass
            event = {
                "at": datetime.now(UTC).isoformat(),
                "path": name,
                "sha256": entry["sha256"],
                "size": entry["size"],
                "reason": "missing_expanded_cache",
            }
            try:
                manifest = json.loads((destination / "manifest.json").read_bytes())
                if manifest["observation_id"] != self.observation_id or manifest[
                    "entries"
                ] != list(self.entries):
                    raise ValueError("source snapshot manifest mismatch")
                archive = destination / "source.tar"
                if archive.is_symlink() or not archive.is_file():
                    raise ValueError("source archive must be a regular file")
                with tarfile.open(archive) as stream:
                    members = [member for member in stream if member.name == name]
                    if len(members) != 1:
                        raise ValueError(
                            "source archive member is missing or ambiguous"
                        )
                    member = members[0]
                    if (
                        str(relative_path(member.name)) != name
                        or not member.isfile()
                        or member.size != entry["size"]
                    ):
                        raise ValueError(
                            "source archive member does not match manifest"
                        )
                    content = stream.extractfile(member)
                    if content is None:
                        raise ValueError("source archive file is missing")
                    data = content.read(entry["size"] + 1)
                if len(data) != entry["size"] or digest(data) != entry["sha256"]:
                    raise ValueError("source archive digest mismatch")
                directory = self.root
                for part in (None, *PurePosixPath(name).parent.parts):
                    if part is not None:
                        directory /= part
                    if not stat.S_ISDIR(directory.lstat().st_mode):
                        raise ValueError("source cache parent must be a directory")
                mode = stat.S_IMODE(directory.stat().st_mode)
                with tempfile.TemporaryDirectory(
                    prefix=".source-restore-", dir=destination
                ) as temporary:
                    staged = Path(temporary) / "member"
                    atomic_write(staged, data)
                    staged.chmod(0o400)
                    try:
                        directory.chmod(mode | stat.S_IWUSR)
                        os.link(staged, source)
                        sync_directory(directory)
                    finally:
                        directory.chmod(mode)
            except Exception as error:
                event.update(status="failed", error_type=type(error).__name__)
                try:
                    self._record_recovery(event)
                except Exception as diagnostic_error:
                    error.add_note(
                        f"source recovery diagnostic failed: {diagnostic_error}"
                    )
                logger.warning("Source cache recovery failed for %s: %s", source, error)
                raise
            event["status"] = "restored"
            self._record_recovery(event)
            logger.warning(
                "Restored missing source cache file %s from sealed source.tar (%s)",
                source,
                self.observation_id,
            )

    def _record_recovery(self, event: dict[str, Any]) -> None:
        path = self.root.parent / "source-recoveries.json"
        record: dict[str, Any] = (
            json.loads(path.read_bytes())
            if path.exists()
            else {"observation_id": self.observation_id, "events": []}
        )
        record["events"].append(event)
        record["restored_count"] = sum(
            item["status"] == "restored" for item in record["events"]
        )
        atomic_write(path, canonical_bytes(record))


def _validate_cached_file(path: Path, entry: dict[str, Any]) -> None:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("source snapshot cache must be a regular file")
    data = path.read_bytes()
    if len(data) != entry["size"] or digest(data) != entry["sha256"]:
        raise ValueError("source snapshot digest mismatch")


async def observe_sources(
    environment: TransferEnvironment,
    repository: PurePosixPath,
    *,
    archive: str | None = None,
    reader_user: str = "root",
) -> tuple[dict[str, Any], ...]:
    result = await environment.exec(
        python_command(_CAPTURE, {"root": str(repository), "archive": archive}),
        user=reader_user,
        timeout_sec=300,
    )
    if result.return_code:
        raise RuntimeError("source observation failed")
    return tuple(json.loads(result.stdout or "{}")["entries"])


def _materialize_sources(
    destination: Path,
    entries: tuple[dict[str, Any], ...],
    stop: Event,
) -> SourceSnapshot:
    check_cancelled(stop)
    archive = destination / "source.tar"
    root = destination / "files"
    root.mkdir()
    with tarfile.open(archive) as stream:
        members = {}
        for member in stream:
            check_cancelled(stop)
            members[member.name] = member
        for entry in entries:
            check_cancelled(stop)
            name = str(relative_path(entry["path"]))
            if entry["kind"] != "file":
                continue
            member = members[name]
            if not member.isfile():
                raise ValueError("source archive contains a non-file")
            content = stream.extractfile(member)
            if content is None:
                raise ValueError("source archive file is missing")
            data = content.read()
            if digest(data) != entry["sha256"] or len(data) != entry["size"]:
                raise ValueError("source archive digest mismatch")
            atomic_write(root / name, data)
            (root / name).chmod(0o400)
    check_cancelled(stop)
    snapshot = SourceSnapshot("source-" + digest({"entries": entries}), root, entries)
    atomic_write(
        destination / "manifest.json",
        canonical_bytes(
            {
                "observation_id": snapshot.observation_id,
                "origin": "solver_before_verifier",
                "entries": entries,
            }
        ),
    )
    archive.chmod(0o400)
    with archive.open("rb") as sealed_archive:
        os.fsync(sealed_archive.fileno())
    (destination / "manifest.json").chmod(0o400)
    for directory, _, _ in os.walk(root, topdown=False):
        check_cancelled(stop)
        Path(directory).chmod(0o555)
    return snapshot


async def capture_sources(
    environment: TransferEnvironment,
    repository: PurePosixPath,
    destination: Path,
    *,
    reader_user: str,
) -> SourceSnapshot:
    destination.mkdir(parents=True, exist_ok=False)
    remote = "/tmp/evograph-source-" + uuid4().hex + ".tar"
    entries = await observe_sources(
        environment, repository, archive=remote, reader_user=reader_user
    )
    await environment.download_file(remote, destination / "source.tar")
    snapshot = await run_blocking(
        lambda stop: _materialize_sources(destination, entries, stop)
    )
    removed = await environment.exec(
        python_command(
            "import json,pathlib,sys; pathlib.Path(json.loads(sys.argv[1])['path']).unlink()",
            {"path": remote},
        ),
        user="root",
        timeout_sec=30,
    )
    if removed.return_code:
        raise RuntimeError("source transfer cleanup failed")
    return snapshot


def source_changes(
    snapshot: SourceSnapshot, after: tuple[dict[str, Any], ...]
) -> dict[str, Any]:
    before = {e["path"]: e for e in snapshot.entries}
    current = {e["path"]: e for e in after}
    return {
        "origin": "verifier_after_solver",
        "solver_observation_id": snapshot.observation_id,
        "changes": [
            {"path": name, "before": before.get(name), "after": current.get(name)}
            for name in sorted(before.keys() | current.keys())
            if before.get(name) != current.get(name)
        ],
    }
