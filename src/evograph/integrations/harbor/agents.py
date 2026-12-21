import json
import shlex
from uuid import uuid4
from typing import override, cast
from harbor.environments.base import BaseEnvironment

from harbor.agents.installed.claude_code import ClaudeCode
from evograph.integrations.harbor.claude_launcher import (
    bound_claude_command,
    ObservedExecution,
)


class LearningClaudeCode(ClaudeCode):
    def __init__(self, logs_dir, *, session, model, parameters):
        self.session = session
        self.tools = tuple(parameters["tools"])
        self.cli_return_code = None
        self.executable_sha256 = parameters["sha256"]
        super().__init__(
            logs_dir=logs_dir,
            model_name=model.model,
            version=session.cli_version,
            reasoning_effort=model.reasoning_effort,
            permission_mode="dontAsk",
            extra_env={
                **model.process_environment(),
                "HOME": str(session.home),
                "CLAUDE_CONFIG_DIR": str(session.claude_config_dir),
                "CLAUDE_CODE_DISABLE_BUNDLED_SKILLS": "1",
                "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
                "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                "DISABLE_DOCTOR_COMMAND": "1",
                "CLAUDE_FORCE_OAUTH": "0",
                "CLAUDE_CODE_USE_BEDROCK": "0",
                "NO_PROXY": "*",
                "no_proxy": "*",
                "HTTP_PROXY": "",
                "HTTPS_PROXY": "",
                "ALL_PROXY": "",
                "http_proxy": "",
                "https_proxy": "",
                "all_proxy": "",
            },
        )
        self.settings = {
            "disableAllHooks": True,
            "autoMemoryEnabled": False,
            "enabledPlugins": {},
            "permissions": {
                "allow": parameters["allowed_tools"],
                "deny": parameters["denied_tools"],
            },
        }

    @override
    def build_cli_flags(self):
        return (
            super().build_cli_flags()
            + " "
            + shlex.join(
                [
                    "--session-id",
                    self.session.session_id,
                    "--tools",
                    ",".join(self.tools),
                    "--setting-sources",
                    "",
                    "--strict-mcp-config",
                    "--mcp-config",
                    '{"mcpServers":{}}',
                    "--settings",
                    json.dumps(self.settings),
                ]
            )
        )

    @override
    async def exec_as_agent(
        self, environment, command, env=None, cwd=None, timeout_sec=None
    ):
        observation_id = uuid4().hex
        command, running_cli = bound_claude_command(
            command,
            executable=self.session.executable_path,
            sha256=self.executable_sha256,
            stream=self.session.stream_path,
            observation_id=observation_id,
            prompt_path=self.session.user_prompt_path,
        )
        if running_cli:
            self.program_binding = {
                "observation_id": observation_id,
                "status": "requested",
                "executable": str(self.session.executable_path),
                "sha256": self.executable_sha256,
            }
        result = await self._exec(
            cast(BaseEnvironment, ObservedExecution(environment, self))
            if running_cli
            else environment,
            command,
            user=self.session.user,
            env=env,
            cwd=self.session.cwd,
            timeout_sec=timeout_sec,
        )
        if running_cli:
            self.cli_return_code = result.return_code
        return result
