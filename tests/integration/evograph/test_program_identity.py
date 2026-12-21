import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from evograph.claude.execution import ClaudeModelSpec
from evograph.claude.session import SessionSpec
from evograph.integrations.harbor.agents import LearningClaudeCode
from harbor.environments.base import ExecResult
from harbor.models.agent.context import AgentContext
from tests.unit.evograph.test_execution_supervision import solver_configuration

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.name != "posix", reason="POSIX native execution contract"),
]


@pytest.mark.parametrize("damage", [None, "digest", "writable_program"])
async def test_native_learning_launch_ignores_home_alias_and_rejects_identity_drift(
    tmp_path, damage
):
    executable = Path(shutil.which("true")).resolve()
    expected = hashlib.sha256(executable.read_bytes()).hexdigest()
    if damage == "digest":
        expected = "0" * 64
    elif damage == "writable_program":
        replacement = tmp_path / "user-owned-program"
        shutil.copyfile(executable, replacement)
        replacement.chmod(0o755)
        executable = replacement
    home = tmp_path / "home"
    alias = home / ".local/bin/claude"
    alias.parent.mkdir(parents=True)
    alias.write_text("#!/bin/sh\nexit 74\n")
    alias.chmod(0o755)
    data = solver_configuration(tmp_path)["session"]
    data.update(
        home=str(home),
        executable_path=str(executable),
        claude_config_dir=str(tmp_path / "config"),
        stream_path=str(tmp_path / "stream.jsonl"),
    )
    spec = SessionSpec.model_validate(data)
    agent = LearningClaudeCode(
        tmp_path / "logs",
        session=spec,
        model=ClaudeModelSpec(
            model="offline",
            base_url="http://example.invalid",
            api_key_env="EVOGRAPH_TEST_UNUSED_KEY",
        ),
        parameters={
            "tools": ["Read"],
            "allowed_tools": ["Read"],
            "denied_tools": [],
            "sha256": expected,
        },
    )

    class LocalTransport:
        async def exec(self, command, **kwargs):
            result = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c", command],
                cwd=tmp_path,
                env={
                    "PATH": f"{alias.parent}:/usr/bin:/bin",
                    "HOME": str(home),
                    **kwargs.get("env", {}),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            return ExecResult(
                return_code=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
            )

    if damage:
        with pytest.raises(Exception):
            await agent.run(
                "A prompt with shell text $(exit 75); `false`",
                LocalTransport(),
                AgentContext(),
            )
        assert agent.cli_return_code not in {None, 0, 74}
    else:
        await agent.run(
            "A prompt with shell text $(exit 75); `false`",
            LocalTransport(),
            AgentContext(),
        )
        assert agent.cli_return_code == 0
