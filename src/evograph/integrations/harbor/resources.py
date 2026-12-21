from __future__ import annotations

import asyncio
import json
import shlex
import tempfile
from pathlib import Path
from uuid import uuid4
from typing import Any, override
from harbor.environments.base import ExecResult, OutputCallback

from evograph.claude.session import SessionSpec
from evograph.integrations.harbor.network import BridgeDockerEnvironment
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.runtime.cleanup import complete_cleanup
from harbor.environments.docker.docker import (
    DockerEnvironment,
    _sanitize_docker_compose_project_name,
)
from evograph.integrations.harbor.resource_commands import (
    execute_creation,
    confirm_creation,
)
from harbor.models.trial.config import EnvironmentConfig
from harbor.utils.import_path import import_class


def normalize_release_policy(config: EnvironmentConfig) -> EnvironmentConfig:
    if config.delete or not config.import_path:
        return config
    environment_class = import_class(config.import_path, label="environment")
    if not issubclass(environment_class, ManagedDockerEnvironment):
        return config
    return config.model_copy(
        update={"kwargs": {**config.kwargs, "keep_containers": True}}
    )


class ResourceCleanupError(RuntimeError):
    pass


class ResourceCreationError(RuntimeError):
    def __init__(self, operation: str, result: ExecResult, logs: Path):
        self.operation = operation
        self.result = result
        self.logs = logs
        super().__init__(
            f"Owned Compose {operation} failed (exit {result.return_code}); "
            f"stdout/stderr preserved in {logs}"
        )


DOCKER_TIMEOUT_ATTEMPTS = 3
DOCKER_TIMEOUT_BACKOFF_SEC = (1.0, 2.0)


def _is_readonly_docker_command(args: tuple[str, ...]) -> bool:
    return (
        args[0] == "ps"
        or (len(args) > 1 and args[1] in {"ls", "inspect"})
        or args[0] == "cp"
    )


async def docker(*args: str) -> str:
    operation = shlex.join(["docker", *args])
    if args[0] == "rm":
        timeout_sec = 120
    elif args[0] == "stop" or (len(args) > 1 and args[1] == "rm"):
        timeout_sec = 45
    else:
        timeout_sec = 30
    attempts = (
        max(1, DOCKER_TIMEOUT_ATTEMPTS) if _is_readonly_docker_command(args) else 1
    )
    for attempt in range(1, attempts + 1):
        process = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout_sec)
        except BaseException as error:
            if process.returncode is None:
                process.kill()
                await process.wait()
            if isinstance(error, TimeoutError):
                if attempt < attempts:
                    delay = (
                        DOCKER_TIMEOUT_BACKOFF_SEC[attempt - 1]
                        if attempt - 1 < len(DOCKER_TIMEOUT_BACKOFF_SEC)
                        else DOCKER_TIMEOUT_BACKOFF_SEC[-1]
                        if DOCKER_TIMEOUT_BACKOFF_SEC
                        else 0.0
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue
                suffix = f" ({attempts} attempts)" if attempts > 1 else ""
                raise TimeoutError(
                    f"{operation} timed out after {timeout_sec} seconds{suffix}"
                ) from error
            raise
        if process.returncode:
            raise ResourceCleanupError(
                f"{operation} failed (exit {process.returncode}): "
                + stderr.decode(errors="replace").strip()
            )
        return stdout.decode()
    raise AssertionError("unreachable")


def _resource_missing(error: ResourceCleanupError, kind: str, handle: str) -> bool:
    message = str(error).lower()
    return "no such " in message or f"{kind} {handle.lower()} not found" in message


async def _inspect(kind: str, handle: str) -> dict[str, Any] | None:
    try:
        return json.loads(await docker(kind, "inspect", handle))[0]
    except ResourceCleanupError as error:
        if not _resource_missing(error, kind, handle):
            raise
        return None


class ResourceRegistry:
    _blocked: dict[Path, set[str]] = {}
    _inflight: dict[tuple[Path, str], asyncio.Event] = {}
    _blocking_recovery: dict[Path, asyncio.Task[None]] = {}
    _blocking_waiters: dict[Path, int] = {}

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.owner = digest(str(self.root).encode())

    def records(self):
        if not self.root.exists():
            return []
        return [self._read_record(path) for path in sorted(self.root.glob("*.json"))]

    def _read_record(self, path: Path):
        record = json.loads(path.read_bytes())
        if (
            record.get("owner") != self.owner
            or record.get("resource_id") != path.stem
            or record.get("project") != "evograph-" + path.stem
        ):
            raise ResourceCleanupError("resource registry identity mismatch")
        return record

    def save(self, record):
        atomic_write(
            self.root / f"{record['resource_id']}.json", canonical_bytes(record)
        )

    def is_blocking_record(self, record: dict[str, Any]) -> bool:
        return record["status"] in {"unknown", "cleanup_failed"} or (
            record["status"] == "cleanup_pending"
            and (self.root, record["resource_id"]) not in self._inflight
        )

    def admit(self):
        if self._blocked.get(self.root) or any(
            self.is_blocking_record(r) for r in self.records()
        ):
            raise ResourceCleanupError("unresolved resources block new admission")

    def intent(self, role: str, archive: Path, scope: Path, *, retain: bool = False):
        self.admit()
        identity = uuid4().hex
        record = {
            "resource_id": identity,
            "owner": self.owner,
            "project": "evograph-" + identity,
            "role": role,
            "archive": str(archive.resolve()),
            "scope": str(scope.resolve()),
            "status": "intent",
            "release_policy": "retain" if retain else "delete",
            "handles": {},
        }
        self.save(record)
        return record

    def labels(self, record):
        return {
            "com.docker.compose.project": record["project"],
            "evograph.owner": self.owner,
            "evograph.resource": record["resource_id"],
        }

    async def observe(self, record):
        selector = "label=com.docker.compose.project=" + record["project"]
        found = {}
        for kind, listing in (
            ("container", ("ps", "-aq")),
            ("network", ("network", "ls", "-q")),
            ("volume", ("volume", "ls", "-q")),
            ("image", ("image", "ls", "-q")),
        ):
            identities = (await docker(*listing, "--filter", selector)).split()
            for known in record.get("handles", {}).get(kind, []):
                if kind == "image":
                    available = (
                        await docker("image", "ls", "--no-trunc", "-q")
                    ).split()
                    if known in available:
                        identities.append(known)
                else:
                    key = "name" if kind == "volume" else "id"
                    matches = (
                        await docker(*listing, "--filter", f"{key}={known}")
                    ).split()
                    identities.extend(
                        m for m in matches if kind != "volume" or m == known
                    )
            items = []
            seen = set()
            for identity in set(identities):
                info = await _inspect(kind, identity)
                if info is None:
                    continue
                labels = (
                    info.get("Config", {}) if kind in {"container", "image"} else info
                ).get("Labels") or {}
                if any(labels.get(k) != v for k, v in self.labels(record).items()):
                    raise ResourceCleanupError("resource ownership mismatch")
                handle = info.get("Id", info.get("Name"))
                if handle not in seen:
                    items.append(info)
                    seen.add(handle)
            found[kind] = items
        return found

    async def _release(self, record, kind, handle, *, delete):
        if kind == "container":
            arguments = ("rm", "-f", handle) if delete else ("stop", handle)
        else:
            arguments = (kind, "rm", handle)
        max_attempts = 1 if (kind == "container" and delete) else 2
        for release_attempt in range(max_attempts):
            try:
                await docker(*arguments)
                return
            except ResourceCleanupError as error:
                removing = "already in progress" in str(error).lower()
                if not delete or (
                    not removing and not _resource_missing(error, kind, handle)
                ):
                    raise
                attempts = 20 if removing else 1
                for attempt in range(attempts):
                    observed = await self.observe(record)
                    remaining = next(
                        (
                            item
                            for item in observed[kind]
                            if item.get("Id", item.get("Name")) == handle
                        ),
                        None,
                    )
                    if remaining is None:
                        return
                    if attempt + 1 < attempts:
                        await asyncio.sleep(0.25)
                raise
            except TimeoutError as error:
                observed = await self.observe(record)
                remaining = next(
                    (
                        item
                        for item in observed[kind]
                        if item.get("Id", item.get("Name")) == handle
                    ),
                    None,
                )
                if remaining is None or (
                    not delete and not remaining["State"]["Running"]
                ):
                    return
                if release_attempt + 1 < max_attempts:
                    continue
                raise ResourceCleanupError(
                    f"{shlex.join(['docker', *arguments])} timed out; "
                    "resource release remains unconfirmed"
                ) from error

    async def reconcile(
        self, record, *, delete: bool | None = True, before_delete=None
    ):
        key = (self.root, record["resource_id"])
        refresh = delete is None or key in self._inflight
        while (previous := self._inflight.get(key)) is not None:
            await previous.wait()
        if refresh:
            current = self._read_record(self.root / f"{record['resource_id']}.json")
            record.clear()
            record.update(current)
        if delete is None:
            delete = record["release_policy"] == "delete"
        record["release_policy"] = "delete" if delete else "retain"
        finished = self._inflight[key] = asyncio.Event()
        try:
            self.save(record)
            await confirm_creation(self, record)
            found = await self.observe(record)
            record["handles"] = {
                kind: [i.get("Id", i.get("Name")) for i in items]
                for kind, items in found.items()
            }
            record["status"] = "cleanup_pending"
            self.save(record)
            if before_delete is not None and found["container"]:
                await before_delete()
            for item in found["container"]:
                if (
                    item.get("Config", {})
                    .get("Labels", {})
                    .get("com.docker.compose.service")
                    == "main"
                ):
                    await self.archive_logs(record, item["Id"])
                await self._release(record, "container", item["Id"], delete=delete)
            if delete:
                for item in found["network"]:
                    info = await _inspect("network", item["Id"])
                    if info is None:
                        continue
                    if info.get("Containers"):
                        raise ResourceCleanupError(
                            "owned network has remaining attachments"
                        )
                    await self._release(record, "network", item["Id"], delete=True)
                for item in found["volume"]:
                    await self._release(record, "volume", item["Name"], delete=True)
                for item in found["image"]:
                    await self._release(record, "image", item["Id"], delete=True)
            remaining = await self.observe(record)
            if delete and any(remaining.values()):
                raise ResourceCleanupError("resources remain after release")
            if not delete and any(
                i.get("State", {}).get("Running") for i in remaining["container"]
            ):
                raise ResourceCleanupError("retained containers are still running")
            record["status"] = "released" if delete else "retained"
            record.pop("error_type", None)
            self.save(record)
            self._blocked.setdefault(self.root, set()).discard(record["resource_id"])
        except BaseException as error:
            self._blocked.setdefault(self.root, set()).add(record["resource_id"])
            record["status"] = (
                "unknown"
                if isinstance(error, asyncio.CancelledError)
                else "cleanup_failed"
            )
            record["error_type"] = type(error).__name__
            try:
                self.save(record)
            except Exception as secondary:
                error.add_note(
                    f"Resource state persistence failed: {type(secondary).__name__}"
                )
            raise
        finally:
            del self._inflight[key]
            finished.set()

    async def archive_logs(self, record, container):
        archive = Path(record["archive"])
        missing = []
        for path in archive.rglob("session.json"):
            try:
                spec = SessionSpec.model_validate_json(path.read_bytes())
                for name, remote in (
                    ("stream.jsonl", spec.stream_path),
                    ("stdout.txt", spec.stdout_path),
                    ("stderr.txt", spec.stderr_path),
                ):
                    target = (
                        archive
                        / "recovery-logs"
                        / record["resource_id"]
                        / spec.session_id
                        / name
                    )
                    target.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        await docker("cp", f"{container}:{remote}", str(target))
                    except ResourceCleanupError:
                        missing.append(f"{spec.session_id}/{name}")
            except (OSError, ValueError) as error:
                missing.append(type(error).__name__)
        record["missing_logs"] = missing

    async def recover_blocking(self) -> None:
        task = self._blocking_recovery.get(self.root)
        if task is None or task.done():

            async def _run() -> None:
                blocked_ids = set(self._blocked.get(self.root, set()))
                targets = [
                    record
                    for record in self.records()
                    if record["resource_id"] in blocked_ids
                    or self.is_blocking_record(record)
                ]
                if not targets:
                    self._blocked.pop(self.root, None)
                    return
                limit = asyncio.Semaphore(10)

                async def _recover_one(record: dict[str, Any]) -> None:
                    async with limit:
                        await self.reconcile(record, delete=None)

                outcomes = await asyncio.gather(
                    *(_recover_one(record) for record in targets),
                    return_exceptions=True,
                )
                for outcome in outcomes:
                    if isinstance(outcome, BaseException):
                        raise outcome

            task = asyncio.create_task(_run())
            self._blocking_recovery[self.root] = task

        self._blocking_waiters[self.root] = self._blocking_waiters.get(self.root, 0) + 1
        try:
            await asyncio.shield(task)
        finally:
            remaining = self._blocking_waiters.get(self.root, 1) - 1
            if remaining <= 0:
                self._blocking_waiters.pop(self.root, None)
                if self._blocking_recovery.get(self.root) is task:
                    self._blocking_recovery.pop(self.root, None)
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            else:
                self._blocking_waiters[self.root] = remaining
                if self._blocking_recovery.get(self.root) is task and task.done():
                    self._blocking_recovery.pop(self.root, None)

    async def recover(self, scope: Path | None = None, *, recursive: bool = False):
        pending = []
        limit = asyncio.Semaphore(10)

        async def recover_record(record):
            async with limit:
                await self.reconcile(record, delete=None)

        for record in self.records():
            if scope is not None:
                recorded_scope = Path(record["scope"])
                if recorded_scope != scope.resolve() and not (
                    recursive and recorded_scope.is_relative_to(scope.resolve())
                ):
                    continue
            pending.append(recover_record(record))
        outcomes = await asyncio.gather(*pending, return_exceptions=True)
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome


class _CreationDockerEnvironment(DockerEnvironment):
    registry: ResourceRegistry
    resource: dict[str, Any]

    @override
    async def _run_docker_compose_command(
        self, command, check=True, timeout_sec=None, on_output=None
    ):
        if not command or command[0] not in {"build", "up"}:
            return await super()._run_docker_compose_command(
                command, check=check, timeout_sec=timeout_sec, on_output=on_output
            )
        arguments = [
            "docker",
            "compose",
            "--project-name",
            _sanitize_docker_compose_project_name(self.session_id),
            "--project-directory",
            str(self.environment_dir.resolve().absolute()),
        ]
        for path in self._docker_compose_paths:
            arguments.extend(["-f", str(path.resolve().absolute())])
        arguments.extend(command)
        environment = self._compose_env_vars(include_os_env=True)
        if not environment.get("BUILDX_CONFIG"):
            buildx = self.registry.root / "buildx" / self.resource["resource_id"]
            buildx.mkdir(parents=True, exist_ok=True)
            environment["BUILDX_CONFIG"] = str(buildx)
        result = await execute_creation(
            self.registry,
            self.resource,
            arguments,
            env=environment,
            timeout_sec=timeout_sec,
            on_output=on_output,
        )
        if check and result.return_code:
            token = self.resource["creation_commands"][-1]["token"]
            raise ResourceCreationError(
                command[0],
                result,
                self.registry.root / "commands" / self.resource["resource_id"] / token,
            )
        return result


class ManagedDockerEnvironment(BridgeDockerEnvironment, _CreationDockerEnvironment):
    def __init__(
        self,
        *,
        session_id: str,
        resource_registry: str | None = None,
        resource_scope: str | None = None,
        resource_archive: str | None = None,
        **kwargs,
    ):
        paths = kwargs["trial_paths"]
        self.registry = ResourceRegistry(
            Path(resource_registry)
            if resource_registry
            else paths.trial_dir / "evograph/resources"
        )
        self.resource = self.registry.intent(
            session_id,
            Path(resource_archive) if resource_archive else paths.trial_dir,
            Path(resource_scope) if resource_scope else paths.trial_dir,
            retain=kwargs.get("keep_containers", False),
        )
        self._resource_directory = tempfile.TemporaryDirectory(
            prefix="evograph-resource-"
        )
        self._resource_path = Path(self._resource_directory.name) / "ownership.json"
        self._resource_path.write_text("{}")
        super().__init__(session_id=self.resource["project"], **kwargs)

    @override
    async def _subnet_command(self, *args):
        if args[:3] == ("docker", "network", "create"):
            result = await execute_creation(
                self.registry, self.resource, args, timeout_sec=60
            )
            return result.return_code, result.stdout or "", result.stderr or ""
        return await super()._subnet_command(*args)

    @property
    @override
    def managed_resource_labels(self):
        return {
            k: v
            for k, v in self.registry.labels(self.resource).items()
            if not k.startswith("com.docker.compose.")
        }

    @property
    @override
    def _docker_compose_paths(self):
        return [*super()._docker_compose_paths, self._resource_path]

    @override
    async def _run_docker_compose_command(
        self,
        command: list[str],
        check: bool = True,
        timeout_sec: int | None = None,
        on_output: OutputCallback | None = None,
    ) -> ExecResult:
        if command and command[0] in {"build", "up"}:
            self.registry.admit()
            effective = await DockerEnvironment._run_docker_compose_command(
                self, ["config", "--format", "json"], timeout_sec=30
            )
            document = json.loads(effective.stdout or "{}")
            labels = self.managed_resource_labels
            override = {
                "services": {
                    name: {"labels": labels} for name in document.get("services", {})
                }
            }
            for name, service in document.get("services", {}).items():
                if service.get("build"):
                    override["services"][name]["build"] = {
                        "labels": self.registry.labels(self.resource)
                    }
            for kind in ("networks", "volumes"):
                override[kind] = {
                    name: {"labels": labels}
                    for name, value in document.get(kind, {}).items()
                    if not value.get("external")
                    and not (
                        kind == "networks"
                        and name == "default"
                        and self.bridge.subnet_pool is not None
                    )
                }
            self._resource_path.write_bytes(canonical_bytes(override))
        result = await super()._run_docker_compose_command(
            command, check=check, timeout_sec=timeout_sec, on_output=on_output
        )
        if command and command[0] == "up":
            found = await self.registry.observe(self.resource)
            self.resource["handles"] = {
                kind: [i.get("Id", i.get("Name")) for i in items]
                for kind, items in found.items()
            }
            self.resource["status"] = "active"
            self.registry.save(self.resource)
        return result

    @override
    async def stop(self, delete: bool):
        async def finish():
            await self.registry.reconcile(
                self.resource,
                delete=delete and not self._keep_containers,
                before_delete=self.prepare_logs_for_host,
            )

        try:
            await complete_cleanup(finish(), timeout_sec=240)
        finally:
            self._cleanup_mounts_compose_file()
            self._cleanup_resources_compose_file()
            self._bridge_directory.cleanup()
            self._resource_directory.cleanup()
