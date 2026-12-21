from __future__ import annotations

import asyncio
from pathlib import Path
from typing import cast

from evograph.claude.execution import (
    SESSION_TOOLS,
    ClaudeModelSpec,
    ExecutionReceipt,
)
from evograph.claude.learning_agent import LearningClaudeCode
from evograph.claude.installation import ClaudeInstallationSpec, python_command
from evograph.claude.session import SessionSpec
from evograph.claude.records import archive_native_session
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.evidence.jsonl import JsonlEventReader
from evograph.runtime.transport import TransferEnvironment
from evograph.runtime.cleanup import complete_cleanup
from harbor.models.agent.context import AgentContext
from evograph.runtime.session_backend import (
    session_backend,
    execute_session,
    validate_backend,
)

_PREPARE = r"""
import hashlib,json,pathlib,pwd,grp,os,sys
p=json.loads(sys.argv[1]);s=p['session'];config=pathlib.Path(s['claude_config_dir'])
for value in [s['claude_config_dir'],*s['expected_outputs']]:
    path=pathlib.Path(value)
    if any(x.is_symlink() for x in (path,*path.parents)):raise ValueError('symlink in session output')
    if path.exists():raise ValueError('fresh output already exists')
h=hashlib.sha256()
with open(s['executable_path'],'rb') as f:
    for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
if h.hexdigest()!=p['sha256']:raise ValueError('Claude binary changed')
uid=pwd.getpwnam(s['user']).pw_uid;gid=grp.getgrnam(s['group']).gr_gid
if uid==0:raise ValueError('learning agent must not run as root')
config.mkdir(parents=True,mode=0o700)
settings={'disableAllHooks':True,'autoMemoryEnabled':False,'enabledPlugins':{},'permissions':{'allow':p['allowed_tools'],'deny':p['denied_tools']}}
(config/'settings.json').write_text(json.dumps(settings))
for path in [config,config/'settings.json',config.parent]:os.chown(path,uid,gid)
for value in s['expected_outputs']:
    path=pathlib.Path(value);path.parent.mkdir(parents=True,exist_ok=True);os.chown(path.parent,uid,gid)
print(json.dumps({'prepared':True}))
"""

_PREPARE_BACKEND = r"""
import json,pathlib,pwd,grp,os,sys
s=json.loads(sys.argv[1]);uid=pwd.getpwnam(s['user']).pw_uid;gid=grp.getgrnam(s['group']).gr_gid
if uid==0:raise ValueError('session user must not be root')
for name in s['expected_outputs']:
    if pathlib.Path(name).exists():raise ValueError('fresh output already exists')
for name in s['access_manifest']['write_paths']:
    p=pathlib.Path(name)
    if any(x.is_symlink() for x in (p,*p.parents)):raise ValueError('symlink in session output')
    p.mkdir(parents=True,exist_ok=True);os.chown(p,uid,gid)
"""


class LearningSessionTimeoutError(TimeoutError):
    pass


class LearningRunner:
    def __init__(
        self,
        installation: ClaudeInstallationSpec,
        model: ClaudeModelSpec,
        archive: Path,
    ):
        self.installation, self.model, self.archive = installation, model, archive
        self.receipt: ExecutionReceipt | None = None
        self.started = False
        self.quiesce = None

    def parameters(self, spec: SessionSpec) -> dict[str, object]:
        raise NotImplementedError

    def session_parameters(
        self,
        spec: SessionSpec,
        allowed: list[str],
        denied: list[str],
    ) -> dict[str, object]:
        if (
            spec.executable_path != self.installation.executable_path
            or spec.cli_version != self.installation.version
        ):
            raise ValueError("learning executable differs from pinned installation")
        return {
            "session": spec.model_dump(mode="json"),
            "tools": list(SESSION_TOOLS),
            "allowed_tools": ["Bash", *allowed],
            "denied_tools": denied,
            "sha256": self.installation.sha256,
            "model": self.model.model,
            "reasoning_effort": self.model.reasoning_effort,
        }

    async def prepare(
        self, environment: TransferEnvironment, spec: SessionSpec
    ) -> None:
        backend = session_backend()
        if backend is not None:
            tools = tuple(cast(list[str], self.parameters(spec)["tools"]))
            validate_backend(backend.name, backend.version, {spec.role}, set(tools))
            result = await environment.exec(
                python_command(_PREPARE_BACKEND, spec.model_dump(mode="json")),
                user="root",
                timeout_sec=60,
            )
            if result.return_code:
                raise RuntimeError("fresh backend session preparation failed")
            atomic_write(self.archive / "session.json", canonical_bytes(spec))
            return
        result = await environment.exec(
            python_command(_PREPARE, self.parameters(spec)), user="root", timeout_sec=60
        )
        if result.return_code:
            raise RuntimeError("fresh learning session preparation failed")
        atomic_write(self.archive / "session.json", canonical_bytes(spec))

    async def run(self, environment: TransferEnvironment, spec: SessionSpec) -> None:
        if self.started:
            raise RuntimeError("learning session cannot resume or retry implicitly")
        self.started = True
        self.archive.mkdir(parents=True, exist_ok=True)
        params = self.parameters(spec)
        backend = session_backend()
        if backend is not None:
            await environment.download_file(
                str(spec.user_prompt_path), self.archive / "prompt.txt"
            )
            self.receipt = await execute_session(
                backend,
                spec,
                self.model,
                (self.archive / "prompt.txt").read_text(),
                tuple(cast(list[str], params["tools"])),
                environment,
                self.archive,
                quiesce=self.quiesce,
            )
            return
        agent = LearningClaudeCode(
            self.archive, session=spec, model=self.model, parameters=params
        )
        context = AgentContext()
        failure = None
        cleanup_errors: list[BaseException] = []
        archive_errors: tuple[str, ...] = ()
        timed_out = cancelled = False
        try:
            await environment.download_file(
                str(spec.user_prompt_path), self.archive / "prompt.txt"
            )
            prompt = (self.archive / "prompt.txt").read_bytes().decode("utf-8")
            async with asyncio.timeout(spec.timeout_sec):
                await agent.run(prompt, environment, context)
        except TimeoutError as error:
            failure, timed_out = error, True
        except BaseException as error:
            failure, cancelled = error, isinstance(error, asyncio.CancelledError)

        async def finish():
            nonlocal archive_errors
            if self.quiesce is not None:
                try:
                    await self.quiesce()
                except Exception as error:
                    cleanup_errors.append(error)
            try:
                await asyncio.wait_for(
                    environment.download_file(
                        str(spec.stream_path), self.archive / "stream.jsonl"
                    ),
                    30,
                )
            except Exception:
                try:
                    atomic_write(
                        self.archive / "missing-logs.json",
                        canonical_bytes({"missing": ["stream.jsonl"]}),
                    )
                except Exception as error:
                    cleanup_errors.append(error)
            try:
                archive_errors = await archive_native_session(
                    environment, spec, self.archive
                )
            except Exception as error:
                cleanup_errors.append(error)
            try:
                agent.populate_context_post_run(context)
                atomic_write(
                    self.archive / "agent-context.json", canonical_bytes(context)
                )
            except Exception as error:
                cleanup_errors.append(error)

        try:
            await complete_cleanup(finish(), timeout_sec=60)
        except BaseException as error:
            cleanup_errors.append(error)
        for error in cleanup_errors:
            if failure is None or (
                isinstance(error, asyncio.CancelledError)
                and not isinstance(failure, asyncio.CancelledError)
            ):
                failure = error
            else:
                failure.add_note(f"Session cleanup failed: {type(error).__name__}")
        cancelled = isinstance(failure, asyncio.CancelledError)
        verified = False
        protocol_error = None
        try:
            stream = self.archive / "stream.jsonl"
            reader = JsonlEventReader(stream) if stream.exists() else None
            events = list(reader) if reader is not None else []
            inits = [
                e
                for e in events
                if e.get("type") == "system" and e.get("subtype") == "init"
            ]
            init = inits[0] if len(inits) == 1 else {}
            verified = (
                init.get("session_id") == spec.session_id
                and init.get("cwd") == spec.cwd
                and init.get("claude_code_version") == spec.cli_version
                and sorted(init.get("tools", [])) == sorted(agent.tools)
                and not init.get("skills")
                and not init.get("plugins")
                and not init.get("mcp_servers")
            )
            results = [e for e in events if e.get("type") == "result"]
            protocol_error = None
            if not verified:
                protocol_error = (
                    "native learning initialization did not match the role contract"
                )
            elif (
                not timed_out
                and not cancelled
                and (not results or results[-1].get("is_error"))
            ):
                protocol_error = (
                    "native learning session has no successful terminal result"
                )
            self.receipt = ExecutionReceipt(
                session_id=spec.session_id,
                return_code=agent.cli_return_code,
                timed_out=timed_out,
                cancelled=cancelled,
                init_verified=verified,
                stream_integrity=reader.integrity if reader is not None else None,
                error=protocol_error
                or (
                    str(failure)
                    if failure and not timed_out and not cancelled
                    else None
                ),
                actual_tools=tuple(init.get("tools", [])),
                actual_skills=tuple(init.get("skills", [])),
                observed_cli_version=init.get("claude_code_version"),
                cleanup_errors=tuple(type(error).__name__ for error in cleanup_errors)
                + archive_errors,
            )
        except Exception as secondary:
            cleanup_errors.append(secondary)
            if failure is None:
                failure = secondary
            else:
                failure.add_note(
                    f"Session observation failed: {type(secondary).__name__}"
                )
            self.receipt = ExecutionReceipt(
                session_id=spec.session_id,
                return_code=agent.cli_return_code,
                timed_out=timed_out,
                cancelled=cancelled,
                init_verified=False,
                error=f"Session observation failed: {type(secondary).__name__}",
                cleanup_errors=tuple(type(error).__name__ for error in cleanup_errors)
                + archive_errors,
            )
        try:
            atomic_write(self.archive / "execution.json", canonical_bytes(self.receipt))
        except Exception as secondary:
            if failure is None:
                raise
            failure.add_note(
                f"Execution receipt persistence failed: {type(secondary).__name__}"
            )
        if cancelled and failure is not None:
            raise failure
        if timed_out and verified:
            raise LearningSessionTimeoutError(
                "learning session reached its time limit"
            ) from failure
        if failure is not None:
            raise failure
        if protocol_error:
            raise RuntimeError(protocol_error)
