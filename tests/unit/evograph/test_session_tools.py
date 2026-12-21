import json
import shlex
from pathlib import PurePosixPath

import pytest

from evograph.claude.editing import EditingRunner
from evograph.claude.execution import ClaudeModelSpec
from evograph.claude.extraction import ExtractionRunner
from evograph.claude.installation import ClaudeInstallationSpec
from evograph.claude.session import AccessManifest
from evograph.integrations.harbor.agents import LearningClaudeCode
from evograph.integrations.harbor.solver_agent import EvoGraphClaudeCode
from evograph.integrations.harbor.vanilla_agent import IsolatedClaudeCode
from evograph.runtime.aggregation_environment import ConsolidationRunner
from evograph.runtime.conflict_session import ConflictRunner
from evograph.runtime.routing import ROUTING_OUTPUT, RouterRunner
from tests.unit.evograph.test_evidence_streams import session
from tests.unit.evograph.test_execution_supervision import solver_configuration

pytestmark = pytest.mark.unit

COMMON_TOOLS = {"Bash", "Edit", "Glob", "Grep", "Read", "Write"}


def flag(arguments, name):
    for argument in arguments:
        if argument.startswith(name + "="):
            return argument.split("=", 1)[1]
    return arguments[arguments.index(name) + 1]


@pytest.mark.parametrize(
    "role,runner_type",
    [
        ("extract", ExtractionRunner),
        ("edit", EditingRunner),
        ("router", RouterRunner),
        ("consolidate", ConsolidationRunner),
        ("consolidate", ConflictRunner),
    ],
)
def test_role_launcher_exposes_common_tools_with_scoped_file_permissions(
    tmp_path, role, runner_type
):
    output = (
        ROUTING_OUTPUT
        if role == "router"
        else PurePosixPath("/work/output/result.json")
    )
    access = AccessManifest(
        read_paths=(PurePosixPath("/work/evidence"),),
        write_paths=(output.parent,),
        denied_paths=(PurePosixPath("/private"),),
    )
    spec = session().model_copy(
        update={
            "role": role,
            "cwd": "/work/evidence",
            "access_manifest": access,
            "expected_outputs": (output,) if role in {"extract", "router"} else (),
        }
    )
    model = ClaudeModelSpec(model="offline", base_url="http://example.invalid")
    runner = runner_type(
        ClaudeInstallationSpec(
            executable_path=spec.executable_path,
            source_path=tmp_path / "unused-program",
            sha256="a" * 64,
        ),
        model,
        tmp_path / "runner",
    )
    agent = LearningClaudeCode(
        logs_dir=tmp_path / "agent",
        session=spec,
        model=model,
        parameters=runner.parameters(spec),
    )
    argv = shlex.split(agent.build_cli_flags())
    assert set(flag(argv, "--tools").split(",")) == COMMON_TOOLS
    assert flag(argv, "--permission-mode") == "dontAsk"
    permissions = json.loads(flag(argv, "--settings"))["permissions"]
    assert "Bash" in permissions["allow"]
    assert "Skill" not in permissions["allow"]
    writable = str(output) if role == "extract" else str(output.parent) + "/**"
    assert f"Edit(/{writable})" in permissions["allow"]
    assert "Edit" not in permissions["allow"]
    assert "Read(//work/evidence/**)" in permissions["allow"]
    assert "Read(//private/**)" in permissions["deny"]
    assert "Edit(//private/**)" in permissions["deny"]
    assert json.loads(flag(argv, "--mcp-config")) == {"mcpServers": {}}


@pytest.mark.parametrize("skill_enabled", [False, True])
def test_solver_launcher_adds_skill_only_for_evograph(tmp_path, skill_enabled):
    config = solver_configuration(tmp_path)
    if skill_enabled:
        agent = EvoGraphClaudeCode(logs_dir=tmp_path / "agent", **config)
    else:
        config.pop("session")
        agent = IsolatedClaudeCode(logs_dir=tmp_path / "agent", **config)
    argv = shlex.split(agent.build_cli_flags())
    expected = COMMON_TOOLS | ({"Skill"} if skill_enabled else set())
    assert set(flag(argv, "--tools").split(",")) == expected
    assert set(flag(argv, "--allowedTools").split(",")) == expected
