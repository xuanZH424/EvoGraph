from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shlex
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from threading import Event
from typing import Any, Protocol
from uuid import uuid4

from evograph.claude.session import SessionSpec
from evograph.domain.base import environment_path
from evograph.domain.evidence import ArtifactEntry, ArtifactManifest
from evograph.evidence.blocking import check_cancelled, run_blocking
from evograph.evidence.paths import PathRegistry

logger = logging.getLogger(__name__)


class EnvironmentResult(Protocol):
    return_code: int
    stdout: str | None
    stderr: str | None


class TransferEnvironment(Protocol):
    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> EnvironmentResult: ...

    async def upload_file(self, source_path: Path | str, target_path: str) -> Any: ...

    async def download_file(self, source_path: str, target_path: Path | str) -> Any: ...

    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> Any: ...

    async def download_dir(self, source_dir: str, target_dir: Path | str) -> Any: ...


class TransportError(RuntimeError):
    pass


@dataclass(frozen=True)
class AccessProbeResult:
    session_id: str
    role: str
    effective_uid: int
    effective_gid: int
    checked_artifact_ids: tuple[str, ...]
    readonly_paths: tuple[str, ...]
    writable_paths: tuple[str, ...]


def _file_digest(path: Path, *, stop_event: Event | None = None) -> tuple[str, int]:
    check_cancelled(stop_event)
    digest = hashlib.sha256()
    byte_count = 0
    with path.open("rb") as stream:
        while True:
            check_cancelled(stop_event)
            block = stream.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
            byte_count += len(block)
    check_cancelled(stop_event)
    return digest.hexdigest(), byte_count


def _tree_manifest(
    root: Path, *, stop_event: Event | None = None
) -> list[dict[str, Any]]:
    check_cancelled(stop_event)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("tree source must be a real directory")
    root = root.resolve()
    result: list[dict[str, Any]] = []
    for folder, directories, files in os.walk(root, followlinks=False):
        check_cancelled(stop_event)
        for name in sorted([*directories, *files]):
            check_cancelled(stop_event)
            path = Path(folder) / name
            mode = path.lstat().st_mode
            entry: dict[str, Any] = {"path": path.relative_to(root).as_posix()}
            if stat.S_ISLNK(mode):
                try:
                    resolved = path.resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise ValueError(f"broken or cyclic tree link: {path}") from error
                target = os.readlink(path)
                if Path(target).is_absolute() or not resolved.is_relative_to(root):
                    raise ValueError(f"tree link leaves package: {path}")
                if resolved.is_dir() and path.parent.is_relative_to(resolved):
                    raise ValueError(f"cyclic tree directory link: {path}")
                entry.update(kind="symlink", target=target)
            elif stat.S_ISDIR(mode):
                entry.update(kind="directory")
            elif stat.S_ISREG(mode):
                digest, size = _file_digest(path, stop_event=stop_event)
                entry.update(
                    kind="file", digest=digest, size=size, executable=bool(mode & 0o111)
                )
            else:
                raise ValueError(f"unsupported tree entry: {path}")
            result.append(entry)
    result.sort(key=lambda item: item["path"])
    check_cancelled(stop_event)
    return result


def _write_bytes(path: Path, data: bytes, stop_event: Event) -> None:
    check_cancelled(stop_event)
    path.write_bytes(data)
    check_cancelled(stop_event)


@dataclass(frozen=True)
class _ProbeInputs:
    entries: tuple[ArtifactEntry, ...]
    readonly_paths: tuple[str, ...]
    writable_paths: tuple[str, ...]
    artifact_bytes: bytes
    list_entry: ArtifactEntry


_COMMON = r"""
import hashlib, json, os, pathlib, stat, sys, tempfile, shutil, pwd, grp, subprocess
p = json.loads(sys.argv[1])
root = pathlib.Path(p["root"])
def within(path, boundary):
    try:
        path.relative_to(boundary)
        return True
    except ValueError:
        return False
def safe(value, allow_leaf_link=False):
    path = pathlib.Path(value)
    if not path.is_absolute() or not within(path, root):
        raise ValueError("path is outside artifact root: " + str(path))
    for parent in reversed((path, *path.parents)):
        if parent.is_symlink() and not (allow_leaf_link and parent == path):
            raise ValueError("symlink in artifact path: " + str(parent))
    return path
def fingerprint(path):
    h, n = hashlib.sha256(), 0
    with open(path, "rb") as stream:
        while True:
            block = stream.read(1024 * 1024)
            if not block: break
            h.update(block); n += len(block)
    return h.hexdigest(), n
def verify(path, expected_digest, expected_size):
    if not path.is_file() or path.is_symlink():
        raise ValueError("artifact is not a regular file: " + str(path))
    if fingerprint(path) != (expected_digest, expected_size):
        raise ValueError("artifact digest or size mismatch: " + str(path))
def syncdir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)
def own(path):
    if p.get("owner") is not None or p.get("group") is not None:
        owner, group = p.get("owner"), p.get("group")
        if isinstance(owner, str) and owner.isdigit(): owner = int(owner)
        if isinstance(group, str) and group.isdigit(): group = int(group)
        shutil.chown(path, user=owner, group=group)
"""

_PREPARE = r"""
target = safe(p["target"])
if p.get("tree") and target.exists():
    raise ValueError("tree destination already exists: " + str(target))
target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
safe(p["temporary"])
"""

_PUBLISH_FILE = r"""
target, temporary = safe(p["target"]), safe(p["temporary"])
verify(temporary, p["digest"], p["size"])
if target.exists() and not target.is_file():
    raise ValueError("artifact destination is not a file: " + str(target))
own(temporary)
os.chmod(temporary, 0o444 if p["readonly"] else 0o644)
with open(temporary, "rb") as stream: os.fsync(stream.fileno())
os.replace(temporary, target)
syncdir(target.parent)
print(json.dumps({"ok": True}))
"""

_PUBLISH_TREE = r"""
target, temporary = safe(p["target"]), safe(p["temporary"])
if target.exists(): raise ValueError("tree destination already exists: " + str(target))
if not temporary.is_dir(): raise ValueError("uploaded tree is missing")
actual = []
for folder, directories, files in os.walk(temporary, followlinks=False):
    for name in sorted(directories + files):
        path = pathlib.Path(folder) / name
        mode = path.lstat().st_mode
        item = {"path": path.relative_to(temporary).as_posix()}
        if stat.S_ISLNK(mode):
            link = os.readlink(path)
            if pathlib.Path(link).is_absolute() or not within(path.resolve(strict=True), temporary):
                raise ValueError("uploaded link leaves tree: " + str(path))
            item.update(kind="symlink", target=link)
        elif stat.S_ISDIR(mode): item.update(kind="directory")
        elif stat.S_ISREG(mode):
            digest, size = fingerprint(path)
            item.update(kind="file", digest=digest, size=size, executable=bool(mode & 0o111))
        else: raise ValueError("unsupported uploaded entry: " + str(path))
        actual.append(item)
manifest_path = safe(p["manifest_path"])
verify(manifest_path, p["manifest_digest"], p["manifest_size"])
with open(manifest_path, encoding="utf-8") as stream: expected = json.load(stream)
if sorted(actual, key=lambda item: item["path"]) != expected:
    raise ValueError("uploaded tree differs from source manifest")
for item in actual:
    path = temporary / item["path"]
    if item["kind"] == "symlink": continue
    own(path)
    executable = item["kind"] == "directory" or item.get("executable", False)
    os.chmod(path, (0o555 if executable else 0o444) if p["readonly"] else (0o755 if executable else 0o644))
own(temporary)
os.chmod(temporary, 0o555 if p["readonly"] else 0o755)
os.rename(temporary, target)
syncdir(target.parent)
print(json.dumps({"ok": True}))
"""

_CLEANUP = r"""
for value in p["temporary_paths"]:
    path = safe(value)
    if path.is_dir():
        for folder, directories, files in os.walk(path, followlinks=False):
            os.chmod(folder, 0o700)
        shutil.rmtree(path)
    else: path.unlink(missing_ok=True)
"""

_PROBE = r"""
uid = int(subprocess.check_output(["id", "-u"], text=True))
gid = int(subprocess.check_output(["id", "-g"], text=True))
requested_user = p["user"]
expected_uid = int(requested_user) if requested_user.isdigit() else pwd.getpwnam(requested_user).pw_uid
requested_group = p["group"]
expected_gid = int(requested_group) if requested_group.isdigit() else grp.getgrnam(requested_group).gr_gid
if uid != expected_uid:
    raise PermissionError("environment did not execute as requested session user")
if p["role"] in ("extract", "edit") and (uid == 0 or os.geteuid() == 0):
    raise PermissionError("learning sessions require a non-root user")
if expected_gid not in {gid, *os.getgroups()}:
    raise PermissionError("session group is not available to requested user")
def traverse(path):
    for parent in path.parents:
        if not os.access(parent, os.X_OK):
            raise PermissionError("parent directory is not traversable: " + str(parent))
def readable(path):
    traverse(path)
    if path.is_dir():
        if not os.access(path, os.R_OK | os.X_OK):
            raise PermissionError("directory is not readable: " + str(path))
        with os.scandir(path) as entries:
            next(entries, None)
    elif path.is_file():
        with open(path, "rb") as stream: stream.read(1)
    else: raise FileNotFoundError("required read path is missing: " + str(path))
for value in p["read_paths"]:
    readable(pathlib.Path(value))
artifact_list = safe(p["artifact_list"])
verify(artifact_list, p["artifact_list_digest"], p["artifact_list_size"])
for item in json.loads(artifact_list.read_text()):
    path = safe(item["path"])
    traverse(path)
    verify(path, item["digest"], item["size"])
for value in p["readonly_paths"]:
    path = safe(value)
    readable(path)
    if os.access(path.parent, os.W_OK):
        raise PermissionError("readonly input can be replaced via writable parent: " + str(path))
    pending = [path]
    if path.is_dir():
        for folder, directories, files in os.walk(path, followlinks=False):
            pending.extend(pathlib.Path(folder) / name for name in directories + files)
    for item in pending:
        if item.is_symlink():
            if not within(item.resolve(strict=True), path):
                raise PermissionError("readonly link leaves input tree: " + str(item))
        readable(item)
        if os.access(item, os.W_OK):
            raise PermissionError("readonly input is writable by session user: " + str(item))
def writable(path, boundary):
    if path.is_symlink():
        if not within(path.resolve(strict=True), boundary):
            raise PermissionError("write target link leaves output: " + str(path))
    traverse(path)
    if path.exists() and path.is_file():
        descriptor = os.open(path, os.O_WRONLY)
        os.close(descriptor)
    else:
        parent = path if path.is_dir() else path.parent
        while not parent.exists(): parent = parent.parent
        if not parent.is_dir(): raise NotADirectoryError(str(parent))
        descriptor, probe = tempfile.mkstemp(prefix=".evograph-access-", dir=parent)
        os.close(descriptor)
        os.unlink(probe)
for value in p["writable_paths"]:
    path = pathlib.Path(value)
    if within(path, root): safe(value)
    if path.is_symlink(): raise PermissionError("write root is a symlink: " + str(path))
    writable(path, path)
    if path.is_dir():
        for folder, directories, files in os.walk(path, followlinks=False):
            for name in directories + files:
                writable(pathlib.Path(folder) / name, path)
print(json.dumps({"uid": uid, "gid": gid}))
"""


_OUTPUT_METADATA = r"""
uid = int(subprocess.check_output(["id", "-u"], text=True))
requested_user = p["user"]
expected_uid = int(requested_user) if requested_user.isdigit() else pwd.getpwnam(requested_user).pw_uid
if uid != expected_uid:
    raise PermissionError("environment did not execute as requested session user")
if p["role"] in ("extract", "edit") and (uid == 0 or os.geteuid() == 0):
    raise PermissionError("learning sessions require a non-root user")
path = safe(p["path"])
try:
    mode = path.lstat().st_mode
except FileNotFoundError:
    if not p.get("missing_ok", False):
        raise
    print(json.dumps({"missing": True}))
    sys.exit(0)
if not stat.S_ISREG(mode):
    raise ValueError("session output must be a regular file")
digest, size = fingerprint(path)
print(json.dumps({"digest": digest, "size": size}))
"""


class ArtifactTransport:
    def __init__(
        self,
        environment: TransferEnvironment,
        paths: PathRegistry,
        *,
        admin_user: str = "root",
        python_executable: str = "python3",
        timeout_sec: int = 60,
    ) -> None:
        if not admin_user or not python_executable or timeout_sec <= 0:
            raise ValueError(
                "admin user, Python executable and positive timeout required"
            )
        self.environment = environment
        self.paths = paths
        self.admin_user = admin_user
        self.python_executable = python_executable
        self.timeout_sec = timeout_sec

    def _path(self, path: str | PurePosixPath) -> str:
        normalized = environment_path(path)
        if normalized == self.paths.artifact_root or not normalized.is_relative_to(
            self.paths.artifact_root
        ):
            raise ValueError("artifact path must be strictly below artifact_root")
        return str(normalized)

    async def _execute(
        self,
        script: str,
        payload: dict[str, Any],
        *,
        user: str | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        data = {"root": str(self.paths.artifact_root), **payload}
        command = shlex.join(
            [self.python_executable, "-c", _COMMON + script, json.dumps(data)]
        )
        try:
            result = await asyncio.wait_for(
                self.environment.exec(
                    command,
                    cwd=cwd,
                    env=env,
                    timeout_sec=self.timeout_sec,
                    user=user if user is not None else self.admin_user,
                ),
                self.timeout_sec,
            )
        except Exception as error:
            raise TransportError(
                f"environment transfer command failed ({type(error).__name__}): {error}"
            ) from error
        if result.return_code != 0:
            detail = (result.stderr or result.stdout or "no command output")[-4000:]
            raise TransportError(f"environment access/transfer failed: {detail}")
        if not result.stdout or not result.stdout.strip():
            return {}
        try:
            value = json.loads(result.stdout)
        except (TypeError, ValueError) as error:
            raise TransportError(
                "environment returned an invalid probe result"
            ) from error
        if not isinstance(value, dict):
            raise TransportError("environment returned a non-object probe result")
        return value

    async def _cleanup(self, *paths: str) -> None:
        try:
            await self._execute(_CLEANUP, {"temporary_paths": list(paths)})
        except TransportError:
            logger.debug(
                "Could not remove unpublished transfer staging files", exc_info=True
            )

    async def upload_file(
        self,
        source: Path,
        entry: ArtifactEntry,
        *,
        owner: str | None = None,
        group: str | None = None,
        readonly: bool = True,
    ) -> None:
        target = self._path(entry.environment_path)
        if source.is_symlink() or not source.is_file():
            raise ValueError("artifact upload source must be a regular file")
        fingerprint = await run_blocking(
            lambda stop: _file_digest(source, stop_event=stop)
        )
        if fingerprint != (entry.sha256, entry.byte_count):
            raise ValueError("artifact upload source digest or size mismatch")
        payload = {
            "target": target,
            "temporary": str(PurePosixPath(target).with_name(f".upload-{uuid4().hex}")),
            "digest": entry.sha256,
            "size": entry.byte_count,
            "readonly": readonly,
            "owner": self.admin_user if readonly else owner,
            "group": None if readonly else group,
        }
        await self._execute(_PREPARE, payload)
        try:
            await asyncio.wait_for(
                self.environment.upload_file(source, payload["temporary"]),
                self.timeout_sec,
            )
            await self._execute(_PUBLISH_FILE, payload)
        except Exception as error:
            if isinstance(error, TransportError):
                raise
            raise TransportError(
                f"artifact upload failed ({type(error).__name__}): {error}"
            ) from error
        finally:
            await self._cleanup(str(payload["temporary"]))

    async def download_file(
        self,
        entry: ArtifactEntry,
        destination: Path,
        *,
        user: str | None = None,
    ) -> Path:
        source = self._path(entry.environment_path)
        await self._execute(
            'verify(safe(p["path"]), p["digest"], p["size"])',
            {"path": source, "digest": entry.sha256, "size": entry.byte_count},
            user=user,
        )
        if destination.is_symlink():
            raise ValueError("download destination must not be a symlink")
        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".download-", dir=destination.parent
        )
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            await asyncio.wait_for(
                self.environment.download_file(source, temporary), self.timeout_sec
            )
            if temporary.is_symlink():
                raise TransportError("downloaded artifact digest or size mismatch")
            fingerprint = await run_blocking(
                lambda stop: _file_digest(temporary, stop_event=stop)
            )
            if fingerprint != (entry.sha256, entry.byte_count):
                raise TransportError("downloaded artifact digest or size mismatch")
            os.replace(temporary, destination)
        except Exception as error:
            if isinstance(error, TransportError):
                raise
            raise TransportError(
                f"artifact download failed ({type(error).__name__}): {error}"
            ) from error
        finally:
            temporary.unlink(missing_ok=True)
        return destination

    async def upload_tree(
        self,
        source: Path,
        destination: str | PurePosixPath,
        *,
        owner: str | None = None,
        group: str | None = None,
        readonly: bool = True,
    ) -> None:
        target = self._path(destination)

        def prepare_manifest(stop_event: Event) -> tuple[bytes, str]:
            manifest = _tree_manifest(source, stop_event=stop_event)
            manifest_bytes = json.dumps(manifest, sort_keys=True).encode()
            check_cancelled(stop_event)
            manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
            check_cancelled(stop_event)
            return manifest_bytes, manifest_digest

        manifest_bytes, manifest_digest = await run_blocking(prepare_manifest)
        payload = {
            "target": target,
            "temporary": str(PurePosixPath(target).with_name(f".tree-{uuid4().hex}")),
            "tree": True,
            "manifest_path": str(
                PurePosixPath(target).with_name(f".tree-manifest-{uuid4().hex}")
            ),
            "manifest_digest": manifest_digest,
            "manifest_size": len(manifest_bytes),
            "readonly": readonly,
            "owner": self.admin_user if readonly else owner,
            "group": None if readonly else group,
        }
        await self._execute(_PREPARE, payload)
        try:
            with tempfile.TemporaryDirectory(
                prefix="evograph-tree-manifest-"
            ) as folder:
                manifest_path = Path(folder) / "manifest.json"
                await run_blocking(
                    lambda stop: _write_bytes(manifest_path, manifest_bytes, stop)
                )
                await asyncio.wait_for(
                    self.environment.upload_file(
                        manifest_path, payload["manifest_path"]
                    ),
                    self.timeout_sec,
                )
                await asyncio.wait_for(
                    self.environment.upload_dir(source, payload["temporary"]),
                    self.timeout_sec,
                )
                await self._execute(_PUBLISH_TREE, payload)
        except Exception as error:
            if isinstance(error, TransportError):
                raise
            raise TransportError(
                f"tree upload failed ({type(error).__name__}): {error}"
            ) from error
        finally:
            await self._cleanup(
                str(payload["temporary"]), str(payload["manifest_path"])
            )

    async def download_output(
        self,
        path: str | PurePosixPath,
        destination: Path,
        *,
        spec: SessionSpec,
        artifact_id: str = "recorded-output",
        missing_ok: bool = False,
    ) -> ArtifactEntry | None:
        source = environment_path(self._path(path))
        if source not in spec.expected_outputs:
            raise ValueError("output path was not declared in the session contract")
        if not any(
            source.is_relative_to(root) for root in spec.access_manifest.write_paths
        ) or any(
            source.is_relative_to(root) for root in spec.access_manifest.denied_paths
        ):
            raise ValueError("output path is not permitted by the session write policy")
        metadata = await self._execute(
            _OUTPUT_METADATA,
            {
                "path": str(source),
                "user": spec.user,
                "role": spec.role,
                "missing_ok": missing_ok,
            },
            user=spec.user,
            cwd=spec.cwd,
            env={
                "HOME": str(spec.home),
                "CLAUDE_CONFIG_DIR": str(spec.claude_config_dir),
            },
        )
        if missing_ok and metadata.get("missing") is True:
            return None
        try:
            entry = ArtifactEntry(
                artifact_id=artifact_id,
                environment_path=source,
                sha256=metadata["digest"],
                byte_count=metadata["size"],
                media_type="application/json",
                schema_version=None,
                produced_by_session=spec.session_id,
                rollout_id=spec.rollout_id,
                attempt_id=spec.attempt_id,
                readable_by_roles=("edit",),
            )
        except (KeyError, ValueError, TypeError) as error:
            raise TransportError(
                "environment returned invalid output metadata"
            ) from error
        await self.download_file(entry, destination, user=spec.user)
        return entry

    def _probe_inputs(
        self,
        spec: SessionSpec,
        manifest: ArtifactManifest,
        *,
        artifact_ids: tuple[str, ...] | None = None,
        readonly_paths: tuple[str | PurePosixPath, ...] = (),
        writable_paths: tuple[str | PurePosixPath, ...] = (),
        stop_event: Event,
    ) -> _ProbeInputs:
        check_cancelled(stop_event)
        if manifest.rollout_id != spec.rollout_id:
            raise ValueError("session and artifact manifest have different rollouts")
        selected_ids = set(artifact_ids) if artifact_ids is not None else None
        if selected_ids is not None and len(selected_ids) != len(artifact_ids or ()):
            raise ValueError("artifact IDs must be unique")
        entries = (
            tuple(
                entry
                for entry in manifest.entries
                if (entry.artifact_id in selected_ids)
            )
            if selected_ids is not None
            else tuple(
                entry
                for entry in manifest.entries
                if spec.role in entry.readable_by_roles
            )
        )
        if (
            selected_ids is not None
            and {entry.artifact_id for entry in entries} != selected_ids
        ):
            raise ValueError("requested artifact is absent from manifest")
        access = spec.access_manifest

        def allowed(path: PurePosixPath, roots: tuple[PurePosixPath, ...]) -> bool:
            return any(path.is_relative_to(root) for root in roots) and not any(
                path.is_relative_to(root) for root in access.denied_paths
            )

        for entry in entries:
            check_cancelled(stop_event)
            self._path(entry.environment_path)
            if spec.role not in entry.readable_by_roles or not allowed(
                entry.environment_path, access.read_paths
            ):
                raise ValueError(
                    f"artifact is not allowed for session: {entry.artifact_id}"
                )
        for path in access.read_paths:
            check_cancelled(stop_event)
            if any(path.is_relative_to(root) for root in access.denied_paths):
                raise ValueError(f"read path conflicts with denied policy: {path}")
        readonly = tuple(self._path(path) for path in readonly_paths)
        writable = tuple(
            dict.fromkeys(
                str(environment_path(path))
                for path in (*writable_paths, *spec.expected_outputs)
            )
        )
        for path in readonly:
            check_cancelled(stop_event)
            if not allowed(PurePosixPath(path), access.read_paths):
                raise ValueError(f"readonly path is not permitted by session: {path}")
        for path in writable:
            check_cancelled(stop_event)
            if not allowed(PurePosixPath(path), access.write_paths):
                raise ValueError(f"write path is not permitted by session: {path}")
        artifact_records = []
        for entry in entries:
            check_cancelled(stop_event)
            artifact_records.append(
                {
                    "path": str(entry.environment_path),
                    "digest": entry.sha256,
                    "size": entry.byte_count,
                }
            )
        artifact_bytes = json.dumps(artifact_records).encode()
        check_cancelled(stop_event)
        list_entry = ArtifactEntry(
            artifact_id="access-probe-list",
            environment_path=self.paths.artifact_root
            / (".access-probe-" + uuid4().hex + ".json"),
            sha256=hashlib.sha256(artifact_bytes).hexdigest(),
            byte_count=len(artifact_bytes),
            media_type="application/json",
            schema_version=None,
            produced_by_session=None,
            rollout_id=spec.rollout_id,
            attempt_id=spec.attempt_id,
            readable_by_roles=(spec.role,),
        )
        check_cancelled(stop_event)
        return _ProbeInputs(entries, readonly, writable, artifact_bytes, list_entry)

    async def probe_session(
        self,
        spec: SessionSpec,
        manifest: ArtifactManifest,
        *,
        artifact_ids: tuple[str, ...] | None = None,
        readonly_paths: tuple[str | PurePosixPath, ...] = (),
        writable_paths: tuple[str | PurePosixPath, ...] = (),
    ) -> AccessProbeResult:
        inputs = await run_blocking(
            lambda stop: self._probe_inputs(
                spec,
                manifest,
                artifact_ids=artifact_ids,
                readonly_paths=readonly_paths,
                writable_paths=writable_paths,
                stop_event=stop,
            )
        )
        entries, readonly, writable = (
            inputs.entries,
            inputs.readonly_paths,
            inputs.writable_paths,
        )
        artifact_bytes, list_entry = inputs.artifact_bytes, inputs.list_entry
        access = spec.access_manifest
        try:
            with tempfile.TemporaryDirectory(prefix="evograph-access-probe-") as folder:
                local_list = Path(folder) / "artifacts.json"
                await run_blocking(
                    lambda stop: _write_bytes(local_list, artifact_bytes, stop)
                )
                await self.upload_file(local_list, list_entry)
            result = await self._execute(
                _PROBE,
                {
                    "user": spec.user,
                    "role": spec.role,
                    "group": spec.group,
                    "read_paths": [str(path) for path in access.read_paths],
                    "artifact_list": str(list_entry.environment_path),
                    "artifact_list_digest": list_entry.sha256,
                    "artifact_list_size": list_entry.byte_count,
                    "readonly_paths": list(readonly),
                    "writable_paths": list(writable),
                },
                user=spec.user,
                cwd=spec.cwd,
                env={
                    "HOME": str(spec.home),
                    "CLAUDE_CONFIG_DIR": str(spec.claude_config_dir),
                },
            )
        finally:
            await self._cleanup(str(list_entry.environment_path))
        if not isinstance(result.get("uid"), int) or not isinstance(
            result.get("gid"), int
        ):
            raise TransportError("access probe did not return its actual user identity")
        return AccessProbeResult(
            session_id=spec.session_id,
            role=spec.role,
            effective_uid=result["uid"],
            effective_gid=result["gid"],
            checked_artifact_ids=tuple(entry.artifact_id for entry in entries),
            readonly_paths=readonly,
            writable_paths=writable,
        )
