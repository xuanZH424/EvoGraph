import asyncio
from uuid import uuid4

import pytest

from evograph.claude.session import SessionSpec
from evograph.integrations.harbor.solver_agent import EvoGraphClaudeCode
from evograph.integrations.harbor import trial as trial_module
from evograph.integrations.harbor.verifier_execution import (
    _complete_cleanup,
    _failure_record,
)
from harbor.agents.installed.base import NonZeroAgentExitCodeError
from harbor.agents.installed.claude_code import ClaudeCode
from harbor.environments.base import ExecResult
from harbor.models.agent.context import AgentContext
from harbor.agents.base import BaseAgent
from harbor.models.trial.config import (
    AgentConfig,
    EnvironmentConfig,
    TaskConfig,
    TrialConfig,
    VerifierConfig,
)
from tests.unit.evograph.test_harbor_boundary import LifecycleEnvironment

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_cancellation_during_cleanup_remains_cancellation(cleanup_fails):
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def cleanup():
        entered.set()
        await release.wait()
        finished.set()
        if cleanup_fails:
            raise OSError("controlled external cleanup failure")

    task = asyncio.create_task(_complete_cleanup(cleanup()))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel("original cancellation")
    release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(task, 1)
    assert finished.is_set()
    assert caught.value.args == ("original cancellation",)
    assert isinstance(caught.value.__cause__, OSError) is cleanup_fails


def test_diagnostic_persistence_cannot_replace_primary_cancellation(tmp_path):
    occupied = tmp_path / "occupied"
    occupied.write_bytes(b"not a directory")
    cancelled = asyncio.CancelledError()
    _failure_record(
        occupied / "diagnostic.json", {"learning_allowed": False}, cancelled
    )
    assert cancelled.__notes__


def solver_configuration(tmp_path):
    spec = SessionSpec(
        role="solve",
        session_id=str(uuid4()),
        rollout_id="rollout",
        attempt_id="solve-1",
        executable_path="/tools/claude",
        cli_version="2.1.229",
        model_config_ref="model",
        cwd="/testbed",
        user="author",
        group="author",
        home="/home/author",
        claude_config_dir="/home/author/config",
        tool_profile="solve",
        access_manifest={"read_paths": ["/testbed"], "write_paths": ["/testbed"]},
        user_prompt_path="/input/prompt.txt",
        stdout_path="/logs/stdout",
        stderr_path="/logs/stderr",
        stream_path="/logs/events",
        timeout_sec=10.0,
        expected_outputs=(),
    )
    return dict(
        benchmark="swebench",
        session=spec.model_dump(mode="json"),
        runtime={
            "model": {"model": "offline", "base_url": "http://example.invalid"},
            "installation": {
                "sha256": "a" * 64,
                "source_path": str(tmp_path / "unused"),
            },
        },
    )


def solver(tmp_path):
    return EvoGraphClaudeCode(logs_dir=tmp_path, **solver_configuration(tmp_path))


@pytest.mark.parametrize("return_code", [0, 7])
async def test_native_claude_launch_reports_actual_exit_code(tmp_path, return_code):
    class Transport:
        async def exec(self, command, **kwargs):
            return ExecResult(
                return_code=return_code
                if "--output-format=stream-json" in command
                else 0
            )

    agent = solver(tmp_path)
    if return_code:
        with pytest.raises(NonZeroAgentExitCodeError):
            await ClaudeCode.run(agent, "solve this task", Transport(), AgentContext())
    else:
        await ClaudeCode.run(agent, "solve this task", Transport(), AgentContext())
    assert agent.cli_execution_requested
    assert agent.cli_return_code == return_code


async def test_transport_request_is_not_claimed_as_successful_cli_start(tmp_path):
    class Transport:
        async def exec(self, command, **kwargs):
            if "--output-format=stream-json" in command:
                raise ConnectionError("controlled external transport failure")
            return ExecResult(return_code=0)

    agent = solver(tmp_path)
    with pytest.raises(ConnectionError):
        await ClaudeCode.run(agent, "solve this task", Transport(), AgentContext())
    assert agent.cli_execution_requested
    assert agent.cli_return_code is None


async def test_native_prelaunch_command_failure_is_not_a_cli_exit(tmp_path):
    class Transport:
        async def exec(self, command, **kwargs):
            return ExecResult(return_code=7)

    agent = solver(tmp_path)
    with pytest.raises(NonZeroAgentExitCodeError):
        await ClaudeCode.run(agent, "solve this task", Transport(), AgentContext())
    assert not agent.cli_execution_requested
    assert agent.cli_return_code is None


class WaitingAgent(BaseAgent):
    def __init__(self, *args, wait_in_setup=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.entered = asyncio.Event()
        self.wait_in_setup = wait_in_setup

    @staticmethod
    def name():
        return "outcome-persistence-test"

    def version(self):
        return "1"

    async def setup(self, environment):
        if self.wait_in_setup:
            self.entered.set()
            await asyncio.Event().wait()

    async def run(self, instruction, environment, context):
        self.entered.set()
        await asyncio.Event().wait()


class NativeLaunchAgent(EvoGraphClaudeCode):
    async def setup(self, environment):
        pass

    async def run(self, instruction, environment, context):
        await ClaudeCode.run(self, instruction, environment, context)


class UnknownExitAgent(BaseAgent):
    @staticmethod
    def name():
        return "unknown-exit-test"

    def version(self):
        return "1"

    async def setup(self, environment):
        pass

    async def run(self, instruction, environment, context):
        raise NonZeroAgentExitCodeError("external agent reported a failed process")


class NativeLaunchEnvironment(LifecycleEnvironment):
    def __init__(self, *args, failure_phase, **kwargs):
        super().__init__(*args, **kwargs)
        self.failure_phase = failure_phase

    async def exec(self, command, **kwargs):
        running_cli = "--output-format=stream-json" in command
        failed = self.failure_phase == "prelaunch" or (
            self.failure_phase == "cli" and running_cli
        )
        return ExecResult(return_code=7 if failed else 0)


@pytest.mark.parametrize(
    "phase,termination,exit_code",
    [
        ("prelaunch", "failed_to_start", None),
        ("cli", "nonzero_exit", 7),
        ("success", "completed", 0),
        ("unknown", "nonzero_exit", None),
    ],
)
async def test_trial_classifies_native_launch_and_unknown_agent_failures(
    tmp_path,
    phase,
    termination,
    exit_code,
):
    import json

    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "task.toml").write_text("")
    (task / "instruction.md").write_text("Invoke the selected external command")
    (task / "tests/test.sh").write_text("")

    class Hooks:
        outcome = None

        async def prepare(self, trial):
            pass

        async def collect_verifier_outputs(self, trial, environment):
            pass

        async def after_verification(self, trial, **kwargs):
            self.outcome = trial.solver_outcome

        async def archive(self, trial):
            pass

    hooks = Hooks()
    trial = await trial_module.create_evograph_trial(
        TrialConfig(
            task=TaskConfig(path=task),
            trials_dir=tmp_path / "runs",
            agent=AgentConfig(
                import_path=f"{__name__}:"
                + ("UnknownExitAgent" if phase == "unknown" else "NativeLaunchAgent"),
                kwargs={} if phase == "unknown" else solver_configuration(tmp_path),
                override_timeout_sec=5,
            ),
            environment=EnvironmentConfig(
                import_path=f"{__name__}:NativeLaunchEnvironment",
                kwargs={"failure_phase": phase},
            ),
            verifier=VerifierConfig(
                import_path="tests.unit.evograph.test_harbor_boundary:LifecycleVerifier"
            ),
        ),
        hooks=hooks,
    )
    result = await trial.run()
    assert hooks.outcome.termination == termination
    assert hooks.outcome.exit_code == exit_code
    assert hooks.outcome.budget_sec == 5
    assert hooks.outcome.elapsed_sec >= 0
    assert json.loads(
        (trial.paths.trial_dir / "evograph/solver-outcome.json").read_bytes()
    ) == hooks.outcome.model_dump(mode="json")
    assert result.verifier_result.rewards == {"reward": 0.75}


@pytest.mark.parametrize("phase", ["prepare", "run"])
async def test_outcome_write_failure_does_not_replace_trial_cancellation(
    tmp_path, monkeypatch, phase
):
    from evograph.knowledge import io

    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "task.toml").write_text("")
    (task / "instruction.md").write_text("Wait for cancellation")
    (task / "tests/test.sh").write_text("")

    class Hooks:
        learned = False

        async def prepare(self, trial):
            pass

        async def collect_verifier_outputs(self, trial, environment):
            pass

        async def after_verification(self, trial, **kwargs):
            self.learned = True

        async def archive(self, trial):
            pass

    hooks = Hooks()
    trial = await trial_module.create_evograph_trial(
        TrialConfig(
            task=TaskConfig(path=task),
            trials_dir=tmp_path / "runs",
            agent=AgentConfig(
                import_path=f"{__name__}:WaitingAgent",
                kwargs={"wait_in_setup": phase == "prepare"},
            ),
            environment=EnvironmentConfig(
                import_path="tests.unit.evograph.test_harbor_boundary:LifecycleEnvironment"
            ),
            verifier=VerifierConfig(
                import_path="tests.unit.evograph.test_harbor_boundary:LifecycleVerifier"
            ),
        ),
        hooks=hooks,
    )
    running = asyncio.create_task(trial.run())
    await asyncio.wait_for(trial.agent.entered.wait(), 1)

    def disk_failure(path, data):
        if path.name == "solver-outcome.json":
            raise OSError("controlled external storage failure")
        return io.atomic_write(path, data)

    monkeypatch.setattr(trial_module, "atomic_write", disk_failure)
    running.cancel()
    with pytest.raises(asyncio.CancelledError) as caught:
        await running
    assert caught.value.__notes__
    assert trial.solver_outcome.termination == "cancelled"
    assert not hooks.learned
    assert not trial.agent_environment.alive
