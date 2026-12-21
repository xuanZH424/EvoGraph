import pytest

from evograph.claude.installation import (
    ClaudeInstallationError,
    ClaudeInstallationSpec,
    install_claude,
)
from harbor.environments.base import ExecResult


async def test_installer_reports_online_shell_failure_without_host_upload():
    class Environment:
        async def exec(self, command, **kwargs):
            if "CLAUDE_CODE_VERSION" in (kwargs.get("env") or {}):
                return ExecResult(return_code=1, stderr="transport failure")
            return ExecResult(return_code=0, stdout="{}")

        async def upload_file(self, source_path, target_path):
            pytest.fail("online installation must not upload a host binary")

    with pytest.raises(ClaudeInstallationError) as caught:
        await install_claude(Environment(), ClaudeInstallationSpec(source="npm"))
    assert caught.value.diagnostic["stage"] == "npm"
    assert caught.value.diagnostic["stderr"] == "transport failure"
