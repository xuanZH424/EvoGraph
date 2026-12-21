from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from evograph.claude.execution import ClaudeModelSpec, ExecutionReceipt
from evograph.claude.session import AccessManifest, SessionSpec
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.runtime.cleanup import complete_cleanup
from evograph.runtime.transport import TransferEnvironment
from evograph.runtime.usage import Invocation


@dataclass(frozen=True)
class SessionRequest:
    role: str
    session_id: str
    prompt: str
    cwd: str
    user: str
    access: AccessManifest
    tools: tuple[str, ...]
    outputs: tuple[str, ...]
    timeout_sec: float
    model: str
    endpoint: str
    credential_env: str
    skills: tuple[str, ...] = ()
    conversation_mode: str = "fresh"


@dataclass(frozen=True)
class SessionObservation:
    session_id: str
    return_code: int
    tools: tuple[str, ...]
    skills: tuple[str, ...] = ()
    events: tuple[dict[str, Any], ...] = ()
    usage: dict[str, Any] | None = None
    cost_usd: float | None = None


class SessionBackend(Protocol):
    name: str
    version: str
    roles: frozenset[str]
    tools: frozenset[str]
    fresh_sessions: bool
    file_permissions: bool

    async def execute(
        self, request: SessionRequest, environment: TransferEnvironment
    ) -> SessionObservation: ...


_backend: ContextVar[SessionBackend | None] = ContextVar(
    "evograph_session_backend", default=None
)


@contextmanager
def use_session_backend(backend: SessionBackend):
    token = _backend.set(backend)
    try:
        yield
    finally:
        _backend.reset(token)


def session_backend() -> SessionBackend | None:
    return _backend.get()


def validate_backend(name: str, version: str, roles: set[str], tools: set[str]) -> None:
    backend = session_backend()
    if backend is None:
        if (name, version) != ("claude-code", "1"):
            raise ValueError("configured session backend has not been supplied")
        return
    if (backend.name, backend.version) != (name, version):
        raise ValueError("session backend differs from frozen configuration")
    if (
        not backend.fresh_sessions
        or not backend.file_permissions
        or not roles <= backend.roles
        or not tools <= backend.tools
    ):
        raise ValueError(
            "session backend lacks required role, tools, fresh session or permissions"
        )


async def execute_session(
    backend: SessionBackend,
    spec: SessionSpec,
    model: ClaudeModelSpec,
    prompt: str,
    tools: tuple[str, ...],
    environment: TransferEnvironment,
    archive: Path,
    *,
    skills: tuple[str, ...] = (),
    quiesce: Callable[[], Awaitable[None]] | None = None,
) -> ExecutionReceipt:
    validate_backend(backend.name, backend.version, {spec.role}, set(tools))
    request = SessionRequest(
        role=spec.role,
        session_id=spec.session_id,
        prompt=prompt,
        cwd=spec.cwd,
        user=spec.user,
        access=spec.access_manifest,
        tools=tools,
        outputs=tuple(map(str, spec.expected_outputs)),
        timeout_sec=spec.timeout_sec,
        model=model.model,
        endpoint=model.base_url,
        credential_env=model.api_key_env,
        skills=skills,
    )
    invocation = Invocation(
        role=spec.role,
        model=model.model,
        archive=archive,
        session_id=spec.session_id,
        level="session",
        directory=archive / "invocations",
    )
    failure = None
    observation = None
    deadline = asyncio.timeout(spec.timeout_sec)
    cleanup_errors = []
    try:
        async with deadline:
            observation = await backend.execute(request, environment)
        if (
            observation.session_id != spec.session_id
            or set(observation.tools) != set(tools)
            or set(observation.skills) != set(skills)
        ):
            raise ValueError(
                "backend observation differs from requested session capabilities"
            )
        events = [
            {
                "type": "system",
                "subtype": "init",
                "session_id": spec.session_id,
                "cwd": spec.cwd,
                "backend": backend.name,
                "backend_version": backend.version,
                "tools": observation.tools,
                "skills": observation.skills,
                "plugins": [],
                "mcp_servers": [],
            },
            *observation.events,
        ]
        atomic_write(
            archive / "stream.jsonl",
            b"".join(canonical_bytes(e) + b"\n" for e in events),
        )
        if observation.return_code:
            raise RuntimeError("session backend returned nonzero exit")
    except BaseException as error:
        failure = error
    finally:
        if quiesce is not None:
            try:
                await complete_cleanup(quiesce(), timeout_sec=60)
            except BaseException as secondary:
                cleanup_errors.append(type(secondary).__name__)
                if (
                    failure is None
                    or isinstance(secondary, asyncio.CancelledError)
                    and not isinstance(failure, asyncio.CancelledError)
                ):
                    failure = secondary
                else:
                    failure.add_note(
                        f"Session cleanup failed: {type(secondary).__name__}"
                    )
        receipt = ExecutionReceipt(
            session_id=spec.session_id,
            return_code=observation.return_code if observation else None,
            timed_out=deadline.expired(),
            cleanup_errors=tuple(cleanup_errors),
            cancelled=isinstance(failure, asyncio.CancelledError),
            init_verified=observation is not None and failure is None,
            error=type(failure).__name__ if failure else None,
            actual_tools=observation.tools if observation else (),
            actual_skills=observation.skills if observation else (),
        )
        try:
            atomic_write(archive / "execution.json", canonical_bytes(receipt))
            invocation.finish(
                "cancelled"
                if receipt.cancelled
                else "failed"
                if failure
                else "received",
                usage=observation.usage if observation else None,
                cost_usd=observation.cost_usd if observation else None,
                primary=failure,
            )
        except Exception as secondary:
            if failure is None:
                raise
            failure.add_note(
                f"Session receipt persistence failed: {type(secondary).__name__}"
            )
    if failure is not None:
        raise failure
    return receipt
