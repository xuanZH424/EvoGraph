from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.resources import files
import json
import shlex
from pathlib import Path
from typing import Any
from uuid import uuid4

from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.runtime.cleanup import complete_cleanup as _complete_cleanup
from harbor.environments.base import BaseEnvironment, ExecResult
from harbor.environments.docker.docker import DockerEnvironment
from harbor.environments.docker.docker import _sanitize_docker_compose_project_name


_CONTROL_TIMEOUT_SEC = 30
_OBSERVATION_INTERVAL_SEC = 1.0
_PROCESS_STOP_TIMEOUT_SEC = 90
_EXECUTION_CLEANUP_TIMEOUT_SEC = 120
_CONTAINER_STOP_TIMEOUT_SEC = 180


class VerifierQuiescenceError(RuntimeError):
    pass


def _failure_record(path: Path, record: dict[str, Any], primary: BaseException) -> None:
    try:
        atomic_write(path, canonical_bytes(record))
    except OSError as error:
        primary.add_note(
            f"Verifier diagnostic persistence failed: {type(error).__name__}"
        )


class VerifierExecution:
    def __init__(self, environment: BaseEnvironment, archive: Path):
        self.environment, self.archive = environment, archive
        self.scope_id = uuid4().hex
        self.root = f"/tmp/evograph-verifier-{self.scope_id}"
        self.script = (
            files("evograph.integrations.harbor")
            .joinpath("_verifier_process.py")
            .read_text()
        )
        self.launch: asyncio.Task[ExecResult] | None = None
        self.confirmed = False

    def command(self, action: str, **kwargs) -> str:
        return (
            'EVOGRAPH_VERIFIER_PATH="$PATH" '
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin "
            + shlex.join(
                [
                    "python3",
                    "-I",
                    "-S",
                    "-c",
                    self.script,
                    json.dumps(
                        {
                            "action": action,
                            "scope_id": self.scope_id,
                            "root": self.root,
                            **kwargs,
                        }
                    ),
                ]
            )
        )

    async def observe(self, *, stop: bool) -> dict[str, Any]:
        result = await self.environment.exec(
            self.command("observe", stop=stop),
            user="root",
            timeout_sec=_CONTROL_TIMEOUT_SEC,
        )
        if result.return_code:
            raise VerifierQuiescenceError(
                "verifier kernel-state observation failed "
                f"(exit {result.return_code}): {result.stdout or result.stderr or ''}"
            )
        try:
            record = json.loads(result.stdout or "")
        except ValueError as error:
            raise VerifierQuiescenceError("invalid verifier observation") from error
        if record.get("status") == "confirmed":
            if record.get("scope_id") != self.scope_id:
                raise VerifierQuiescenceError("verifier observation identity differs")
            self.confirmed = True
            atomic_write(
                self.archive / f"{self.scope_id}.json", canonical_bytes(record)
            )
        return record

    async def stop(self) -> None:
        if self.confirmed or self.launch is None:
            return
        try:
            async with asyncio.timeout(_PROCESS_STOP_TIMEOUT_SEC):
                while not self.confirmed:
                    record = await self.observe(stop=True)
                    if record.get("status") == "starting" and self.launch.done():
                        raise VerifierQuiescenceError(
                            "verifier never registered its process"
                        )
                    if not self.confirmed:
                        await asyncio.sleep(_OBSERVATION_INTERVAL_SEC)
        except TimeoutError as error:
            raise VerifierQuiescenceError(
                "verifier process cleanup timed out"
            ) from error

    async def execute(self, command: str, **kwargs) -> ExecResult:
        self.launch = asyncio.create_task(
            self.environment.exec(
                self.command("run", command=command),
                **kwargs,
            )
        )
        launch = self.launch
        failure = None
        try:
            while not self.confirmed:
                if self.launch.done():
                    self.launch.result()
                    raise VerifierQuiescenceError(
                        "verifier supervisor exited before confirmation"
                    )
                record = await self.observe(stop=False)
                if record.get("status") == "starting" and self.launch.done():
                    raise VerifierQuiescenceError(
                        "verifier process supervision did not start"
                    )
                if not self.confirmed:
                    await asyncio.wait({launch}, timeout=_OBSERVATION_INTERVAL_SEC)
            return await self.launch
        except BaseException as error:
            failure = error
            raise
        finally:

            async def finish():
                try:
                    await self.stop()
                finally:
                    if not launch.done():
                        launch.cancel()
                    await asyncio.gather(launch, return_exceptions=True)

            try:
                await _complete_cleanup(
                    finish(), timeout_sec=_EXECUTION_CLEANUP_TIMEOUT_SEC
                )
            except BaseException as error:
                primary = (
                    failure
                    if isinstance(failure, asyncio.CancelledError)
                    else error
                    if isinstance(error, asyncio.CancelledError)
                    else failure or error
                )
                _failure_record(
                    self.archive / f"{self.scope_id}-failure.json",
                    {
                        "scope_id": self.scope_id,
                        "confirmed": self.confirmed,
                        "error_type": type(error).__name__,
                        "primary_error_type": type(primary).__name__,
                        "primary_error": str(primary),
                        "cleanup_error": str(error),
                        "cleanup_error_type": type(error.__cause__).__name__
                        if error.__cause__
                        else type(error).__name__,
                    },
                    primary,
                )
                if primary is not error:
                    raise primary from error
                raise


class _VerifierEnvironment:
    def __init__(self, environment: BaseEnvironment, archive: Path):
        self.environment, self.archive = environment, archive
        self.executions: list[VerifierExecution] = []

    def __getattr__(self, name):
        return getattr(self.environment, name)

    @property
    def verifier_quiescent(self) -> bool:
        return all(execution.confirmed for execution in self.executions)

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
        execution = VerifierExecution(self.environment, self.archive)
        self.executions.append(execution)
        return await execution.execute(
            command,
            cwd=cwd,
            env=env,
            timeout_sec=timeout_sec,
            user=user,
        )


async def _inspect_container(identity: str) -> dict[str, Any]:
    process = await asyncio.create_subprocess_exec(
        "docker",
        "inspect",
        identity,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(), _CONTROL_TIMEOUT_SEC)
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode:
        raise VerifierQuiescenceError("cannot inspect verifier container state")
    return json.loads(out)[0]


async def stop_verifier_container(environment: BaseEnvironment) -> None:
    if not isinstance(environment, DockerEnvironment):
        raise VerifierQuiescenceError(
            "unconfirmed verifier requires a Docker environment"
        )
    ids = await environment._run_docker_compose_command(
        ["ps", "-aq", "main"], timeout_sec=_CONTROL_TIMEOUT_SEC
    )
    identities = (ids.stdout or "").split()
    if not identities:
        raise VerifierQuiescenceError("verifier container identity is unavailable")
    for identity in identities:
        before = await _inspect_container(identity)
        labels = before.get("Config", {}).get("Labels", {})
        if labels.get("com.docker.compose.service") != "main" or labels.get(
            "com.docker.compose.project"
        ) != _sanitize_docker_compose_project_name(environment.session_id):
            raise VerifierQuiescenceError("verifier container ownership differs")
    await environment._run_docker_compose_command(
        ["kill", "main"], timeout_sec=_CONTROL_TIMEOUT_SEC
    )
    for identity in identities:
        state = (await _inspect_container(identity))["State"]
        if state.get("Running") or state.get("Restarting"):
            raise VerifierQuiescenceError("verifier container remains running")


@asynccontextmanager
async def supervised_verification(
    environment: BaseEnvironment,
    archive: Path,
) -> AsyncIterator[_VerifierEnvironment]:
    if environment.os != "linux":
        raise VerifierQuiescenceError("verifier supervision currently requires Linux")
    proxy = _VerifierEnvironment(environment, archive)
    failure = None
    try:
        yield proxy
    except BaseException as error:
        failure = error
        raise
    finally:
        unconfirmed = [e for e in proxy.executions if not e.confirmed]
        if unconfirmed:
            stop_error = None
            try:
                await _complete_cleanup(
                    stop_verifier_container(environment),
                    timeout_sec=_CONTAINER_STOP_TIMEOUT_SEC,
                )
            except BaseException as error:
                stop_error = error
            finally:
                blocked = VerifierQuiescenceError(
                    "verifier stop was not proven; learning is blocked"
                )
                primary = (
                    failure
                    if isinstance(failure, asyncio.CancelledError)
                    else stop_error
                    if isinstance(stop_error, asyncio.CancelledError)
                    else failure or blocked
                )
                _failure_record(
                    archive / "unsafe-handoff.json",
                    {
                        "learning_allowed": False,
                        "primary_error_type": type(primary).__name__,
                        "container_stop_error_type": type(stop_error).__name__
                        if stop_error
                        else None,
                        "cleanup_error_type": type(stop_error.__cause__).__name__
                        if stop_error and stop_error.__cause__
                        else None,
                        "container_stopped": stop_error is None,
                    },
                    primary,
                )
                if stop_error is not None and primary is not stop_error:
                    raise primary from stop_error
                raise primary
