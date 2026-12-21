from __future__ import annotations

import json
import shlex
from pathlib import Path, PurePosixPath
from uuid import uuid4
from typing import Any, override, cast

from pydantic import Field

from evograph.benchmarks import get_profile
from evograph.claude.execution import (
    SESSION_TOOLS,
    SOLVER_TOOLS,
    ClaudeModelSpec,
)
from evograph.claude.installation import (
    ClaudeInstallationError,
    ClaudeInstallationSpec,
    install_claude,
)
from evograph.claude.npm import NpmClaudeCode
from evograph.integrations.harbor.claude_launcher import (
    bound_claude_command,
    ObservedExecution,
)
from evograph.domain.base import ContractModel, EnvironmentPath
from evograph.domain.task import BenchmarkProfileId
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.runtime.isolation import (
    GuardedDockerEnvironment,
    LeakagePolicy,
    PhaseIsolation,
)
from evograph.runtime.network import BridgeNetworkConfig
from evograph.runtime.cleanup import preserve_primary_cleanup
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext


class VanillaRuntime(ContractModel):
    model: ClaudeModelSpec
    installation: ClaudeInstallationSpec
    network: BridgeNetworkConfig = Field(default_factory=BridgeNetworkConfig)
    isolation: LeakagePolicy = Field(default_factory=LeakagePolicy)
    solver_home: EnvironmentPath = PurePosixPath("/home/evograph")
    solver_timeout_sec: float = Field(default=3600, gt=0)
    extra_docker_compose: tuple[Path, ...] = ()
    cpus: int = Field(default=20, strict=True, gt=0)
    memory_mb: int = Field(default=8192, strict=True, gt=0)


class IsolatedClaudeCode(NpmClaudeCode):
    supports_skills = False

    def solver_tools(self) -> tuple[str, ...]:
        return SOLVER_TOOLS if self.supports_skills else SESSION_TOOLS

    @override
    async def exec_as_agent(
        self, environment, command, env=None, cwd=None, timeout_sec=None
    ):
        receipt = getattr(self, "installation_receipt", None)
        observation_id = uuid4().hex
        command, running_cli = bound_claude_command(
            command,
            executable=self.runtime.installation.executable_path,
            sha256=receipt.sha256
            if receipt is not None
            else self.runtime.installation.sha256,
            stream=PurePosixPath("/logs/agent/claude-code.txt"),
            observation_id=observation_id,
        )
        if running_cli:
            self.program_binding = {
                "observation_id": observation_id,
                "status": "requested",
                "executable": str(self.runtime.installation.executable_path),
                "sha256": receipt.sha256
                if receipt is not None
                else self.runtime.installation.sha256,
            }
            environment = ObservedExecution(environment, self)
        return await super().exec_as_agent(
            cast(BaseEnvironment, environment),
            command,
            env=env,
            cwd=cwd,
            timeout_sec=timeout_sec,
        )

    def __init__(
        self,
        logs_dir: Path,
        *,
        benchmark: BenchmarkProfileId,
        runtime: dict[str, Any],
        **kwargs: Any,
    ):
        self.runtime = VanillaRuntime.model_validate(runtime)
        self.benchmark = benchmark
        for name in (
            "skills_dir",
            "mcp_servers",
            "memory_dir",
            "prompt_template_path",
            "append_system_prompt",
        ):
            if name == "skills_dir" and self.supports_skills:
                continue
            if kwargs.get(name):
                raise ValueError(f"Vanilla cannot add {name}")
        kwargs.update(
            version=self.runtime.installation.version,
            model_name=self.runtime.model.model,
            permission_mode="dontAsk",
            reasoning_effort=self.runtime.model.reasoning_effort,
            allowed_tools=",".join(self.solver_tools()),
            disable_autoupdater="1",
        )
        super().__init__(logs_dir=logs_dir, **kwargs)
        self.isolation: PhaseIsolation | None = None

    @override
    async def install(self, environment: BaseEnvironment) -> None:
        try:
            receipt = await install_claude(environment, self.runtime.installation)
            self.installation_receipt = receipt
        except ClaudeInstallationError as error:
            atomic_write(
                self.logs_dir / "installation-error.json",
                canonical_bytes(error.diagnostic),
            )
            raise
        atomic_write(self.logs_dir / "installation.json", canonical_bytes(receipt))
        await self.exec_as_agent(
            environment,
            command='mkdir -p "$HOME/.local/bin" && ln -sf -- '
            + shlex.quote(str(self.runtime.installation.executable_path))
            + ' "$HOME/.local/bin/claude"',
        )

    @override
    def build_cli_flags(self) -> str:
        tools = self.solver_tools()
        settings = {
            "disableAllHooks": True,
            "autoMemoryEnabled": False,
            "enabledPlugins": {},
        }
        return (
            super().build_cli_flags()
            + " "
            + shlex.join(
                [
                    "--tools",
                    ",".join(tools),
                    "--setting-sources",
                    "user" if self.supports_skills else "",
                    "--strict-mcp-config",
                    "--mcp-config",
                    '{"mcpServers":{}}',
                    "--settings",
                    json.dumps(settings),
                ]
            )
        )

    @override
    async def setup(self, environment: BaseEnvironment) -> None:
        from evograph.experiments.prepare import normalized_task

        if not isinstance(environment, GuardedDockerEnvironment):
            raise ValueError("Vanilla restrictions require GuardedDockerEnvironment")
        task = normalized_task(
            environment.environment_dir.parent,
            self.benchmark,
            self.runtime.isolation.agent_user,
        )
        self.isolation = PhaseIsolation(
            environment,
            policy=self.runtime.isolation,
            repository=get_profile(self.benchmark).repository_root,
            repo_id=task.repo_id,
            home=self.runtime.solver_home,
            model_urls=(self.runtime.model.base_url,),
            archive_root=self.logs_dir.parent / "evograph/isolation-private",
        )
        await self.isolation.prepare()
        self._extra_env.update(HOME=str(self.runtime.solver_home))
        with environment.with_default_user(self.runtime.isolation.agent_user):
            await super().setup(environment)

    @override
    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        if self.isolation is None:
            raise RuntimeError("Complete isolation setup before running Vanilla")
        self._extra_env.update(self.runtime.model.process_environment())
        self._extra_env.update(
            CLAUDE_CODE_DISABLE_BUNDLED_SKILLS="1",
            CLAUDE_CODE_DISABLE_CLAUDE_MDS="1",
            CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
            DISABLE_DOCTOR_COMMAND="1",
            CLAUDE_FORCE_OAUTH="0",
            CLAUDE_CODE_USE_BEDROCK="0",
            NO_PROXY="*",
            no_proxy="*",
            HTTP_PROXY="",
            HTTPS_PROXY="",
            ALL_PROXY="",
            http_proxy="",
            https_proxy="",
            all_proxy="",
        )
        await self.isolation.restrict()
        try:
            with environment.with_default_user(self.runtime.isolation.agent_user):
                await super().run(instruction, environment, context)
        finally:
            await preserve_primary_cleanup(self.isolation.trusted_verifier_start())
