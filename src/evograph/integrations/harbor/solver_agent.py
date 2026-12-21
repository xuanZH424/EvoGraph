import shlex
from pathlib import Path
from types import SimpleNamespace
from typing import override

from evograph.claude.npm import NpmClaudeCode
from evograph.claude.installation import python_command
from evograph.claude.projection import ProjectionManifest, _inspect_projection
from evograph.claude.session import SessionSpec
from evograph.claude.vanilla import IsolatedClaudeCode
from evograph.evidence.jsonl import JsonlEventReader
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.prompts.solver import compose_solver_prompt
from evograph.runtime.session_backend import session_backend, execute_session


class EvoGraphClaudeCode(IsolatedClaudeCode):
    supports_skills = True

    def __init__(
        self,
        logs_dir: Path,
        *,
        session=None,
        projection_manifest=None,
        projection_root=None,
        prompt_components=(),
        prompt_inputs=None,
        **kwargs,
    ):
        self.session = (
            SessionSpec.model_validate(session) if session is not None else None
        )
        self.projection = (
            ProjectionManifest.model_validate(projection_manifest)
            if projection_manifest is not None
            else None
        )
        self.prompt_components = tuple(prompt_components)
        self.prompt_inputs = dict(prompt_inputs or {})
        self.execution_receipt = None
        self.cli_execution_requested = False
        self.cli_return_code = None
        self._alternative_backend = None
        if self.projection is not None and self.projection.plugin_namespace is not None:
            raise ValueError("Harbor Skill injection does not use a project plugin")
        super().__init__(logs_dir, **kwargs)
        self._configured = False

    @staticmethod
    @override
    def name() -> str:
        return "evograph-claude"

    @override
    async def setup(self, environment):
        if session_backend() is None:
            with environment.with_default_user("root"):
                await NpmClaudeCode.setup(self, environment)

    async def configure(self, environment):
        if self.session is None or self.projection is None:
            raise RuntimeError("prepare method inputs before Solver configuration")
        if self.isolation is None:
            raise RuntimeError("method isolation must be prepared before configuration")
        self._extra_env["HOME"] = str(self.runtime.solver_home)
        if session_backend() is not None:
            self._configured = True
            return
        await self.exec_as_root(
            environment,
            command="mkdir -p "
            + shlex.quote(str(self.runtime.solver_home / ".local/bin"))
            + " && ln -sf -- "
            + shlex.quote(str(self.runtime.installation.executable_path))
            + " "
            + shlex.quote(str(self.runtime.solver_home / ".local/bin/claude")),
        )
        self._configured = True

    @override
    def build_cli_flags(self):
        if self.session is None:
            raise RuntimeError("prepare method session before execution")
        return (
            super().build_cli_flags()
            + " --session-id "
            + shlex.quote(self.session.session_id)
        )

    @override
    async def run(self, instruction, environment, context):
        if (
            not self._configured
            or self.session is None
            or self.projection is None
            or self.isolation is None
        ):
            raise RuntimeError("configure method inputs before native execution")
        prompt = compose_solver_prompt(
            instruction,
            self.prompt_components,
            {
                "repo_id": self.projection.repo_id,
                "repository": self.session.cwd,
                **self.prompt_inputs,
            },
        )
        atomic_write(self.logs_dir / "prompt.txt", prompt.encode())
        backend = session_backend()
        if backend is not None:
            self._alternative_backend = backend
            self.cli_execution_requested = True
            registered = await environment.exec(
                python_command(
                    "import pathlib,shutil,json,sys;p=json.loads(sys.argv[1]);d=pathlib.Path(p['target']);d.parent.mkdir(parents=True,exist_ok=True);shutil.copytree(p['source'],d) if p['source'] else d.mkdir()",
                    {
                        "source": self.skills_dir,
                        "target": str(self.session.claude_config_dir / "skills"),
                    },
                ),
                user="root",
                timeout_sec=60,
            )
            if registered.return_code:
                raise RuntimeError("selected Skill registration failed")
            receipt = await execute_session(
                backend,
                self.session,
                self.runtime.model,
                prompt,
                tuple(self.solver_tools()),
                environment,
                self.logs_dir,
                skills=tuple(p.invocation_name for p in self.projection.packages),
                quiesce=self.isolation.quiesce,
            )
            self.cli_return_code = receipt.return_code
            return
        await super().run(prompt, environment, context)

    @override
    def populate_context_post_run(self, context):
        if self._alternative_backend is None:
            super().populate_context_post_run(context)
        if self.session is None or self.projection is None:
            return
        raw = self.logs_dir / (
            "stream.jsonl"
            if self._alternative_backend is not None
            else "claude-code.txt"
        )
        if not raw.exists():
            return
        alias = self.logs_dir / "stream.jsonl"
        if not alias.exists():
            alias.symlink_to(raw.name)
        initializations = []
        events = JsonlEventReader(raw)
        for event in events:
            if event.get("type") == "system" and event.get("subtype") == "init":
                initializations.append(event)
        verified = False
        if len(initializations) == 1:
            event = initializations[0]
            verified = (
                event.get("session_id") == self.session.session_id
                and (
                    event.get("backend") == self._alternative_backend.name
                    and event.get("backend_version")
                    == self._alternative_backend.version
                    if self._alternative_backend is not None
                    else event.get("claude_code_version") == self.session.cli_version
                )
                and event.get("cwd") == self.session.cwd
                and sorted(event.get("skills", []))
                == sorted(p.invocation_name for p in self.projection.packages)
                and sorted(event.get("tools", [])) == sorted(self.solver_tools())
                and not event.get("mcp_servers")
                and not event.get("plugins")
            )
        try:
            for package in self.projection.packages:
                directory = self.logs_dir / "sessions/skills" / package.alias
                verified = (
                    verified and _inspect_projection(directory) == package.entries
                )
        except (OSError, ValueError):
            verified = False
        self.execution_receipt = SimpleNamespace(projection_verified=verified)
        atomic_write(
            self.logs_dir / "skill-exposure.json",
            canonical_bytes(
                {
                    "session_id": self.session.session_id,
                    "projection_verified": verified,
                    "native_log": raw.name,
                    "stream_integrity": events.integrity.model_dump(mode="json"),
                }
            ),
        )
