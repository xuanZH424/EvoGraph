import asyncio
import json
import os
import shlex

import pytest

from evograph.domain.execution import SolverOutcome
from evograph.integrations.harbor.trial import create_evograph_trial
from evograph.integrations.harbor.verifier_execution import VerifierExecution
from harbor.agents.base import BaseAgent
from harbor.agents.installed.base import NonZeroAgentExitCodeError
from harbor.models.trial.config import (
    AgentConfig,
    EnvironmentConfig,
    TaskConfig,
    TrialConfig,
    VerifierConfig,
)


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("EVOGRAPH_DOCKER_IMAGE"),
        reason="requires an explicitly selected local Docker image",
    ),
]


class LocalAgent(BaseAgent):
    @staticmethod
    def name():
        return "verifier-supervision-test"

    def version(self):
        return "1"

    async def setup(self, environment):
        pass

    async def run(self, instruction, environment, context):
        self.cli_started = True
        if instruction in {"timeout", "cancel"}:
            await asyncio.sleep(60)
        result = await environment.exec(
            "exit 7" if instruction == "nonzero" else "true"
        )
        self.cli_return_code = result.return_code
        if result.return_code:
            raise NonZeroAgentExitCodeError("controlled process exit")


class FailingSetupAgent(LocalAgent):
    async def setup(self, environment):
        raise RuntimeError("controlled external agent setup failure")


WRITER = r"""
import os,time
if os.fork():
    os._exit(0)
os.setsid()
if os.fork():
    os._exit(0)
for descriptor in (0,1,2):
    try: os.close(descriptor)
    except OSError: pass
while True:
    with open('/logs/verifier/writes','a') as stream:
        stream.write('write\n')
    time.sleep(.02)
"""


def task_config(
    tmp_path, script, *, mode="shared", instruction="complete", verifier_timeout=10
):
    image = os.environ["EVOGRAPH_DOCKER_IMAGE"]
    task = tmp_path / "task"
    (task / "tests").mkdir(parents=True)
    (task / "environment").mkdir()
    (task / "instruction.md").write_text(instruction)
    (task / "task.toml").write_text(
        "[environment]\ndocker_image="
        + json.dumps(image)
        + '\nnetwork_mode="no-network"\n[verifier]\nuser="root"\nenvironment_mode='
        + json.dumps(mode)
        + "\n"
        + (
            '[verifier.environment]\nnetwork_mode="no-network"\n'
            if mode == "separate"
            else ""
        )
    )
    (task / "tests/test.sh").write_text(
        "#!/bin/bash\nset -eu\nmkdir -p /logs/verifier\n" + script
    )
    if mode == "separate":
        (task / "tests/Dockerfile").write_text(
            f"FROM {image}\nENTRYPOINT []\nCOPY . /tests\n"
        )
    compose = task / "fixture-compose.json"
    compose.write_text(
        json.dumps({"services": {"main": {"entrypoint": [], "pull_policy": "never"}}})
    )
    return TrialConfig(
        task=TaskConfig(path=task),
        trials_dir=tmp_path / "trials",
        agent=AgentConfig(
            import_path=f"{__name__}:LocalAgent",
            override_timeout_sec=0.3 if instruction == "timeout" else 10,
        ),
        environment=EnvironmentConfig(
            type="docker", delete=True, extra_docker_compose=[compose]
        ),
        verifier=VerifierConfig(override_timeout_sec=verifier_timeout),
    )


class ObservedHandoff:
    def __init__(self):
        self.learned = False
        self.outcome = None

    async def prepare(self, trial):
        pass

    async def collect_verifier_outputs(self, trial, environment):
        pass

    async def after_verification(self, trial, **kwargs):
        self.learned = True
        self.outcome = trial.solver_outcome
        writes = trial.paths.verifier_dir / "writes"
        before = writes.read_bytes() if writes.exists() else None
        await asyncio.sleep(0.2)
        assert (writes.read_bytes() if writes.exists() else None) == before

    async def archive(self, trial):
        pass


@pytest.mark.parametrize("mode", ["shared", "separate"])
@pytest.mark.parametrize("termination", ["completed", "timeout", "cancelled"])
async def test_verifier_daemon_writers_stop_before_learning(
    tmp_path, mode, termination
):
    script = "python3 - <<'PY'\n" + WRITER + "\nPY\n"
    script += "while [ ! -s /logs/verifier/writes ]; do sleep .02; done\n"
    script += "printf '1' > /logs/verifier/reward.txt\n"
    if termination != "completed":
        script += "sleep 60\n"
    hooks = ObservedHandoff()
    trial = await create_evograph_trial(
        task_config(
            tmp_path,
            script,
            mode=mode,
            verifier_timeout=2 if termination == "timeout" else 30,
        ),
        hooks=hooks,
    )
    running = asyncio.create_task(trial.run())
    if termination == "cancelled":
        async with asyncio.timeout(45):
            while not (trial.paths.verifier_dir / "writes").exists():
                await asyncio.sleep(0.05)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert not hooks.learned
    else:
        await running
        assert hooks.learned
    assert trial.verifier_quiescent
    writes = trial.paths.verifier_dir / "writes"
    before = writes.read_bytes()
    await asyncio.sleep(0.2)
    assert writes.read_bytes() == before
    confirmations = list(
        (trial.paths.trial_dir / "evograph/verifier-processes").glob("*.json")
    )
    assert confirmations
    assert all(
        json.loads(p.read_bytes()).get("status") == "confirmed" for p in confirmations
    )
    if termination == "completed":
        assert trial.result.verifier_result.rewards == {"reward": 1}


async def test_dead_supervisor_closes_container_and_blocks_learning(tmp_path):
    killer = r"""
import json,os,pathlib,signal
pid=os.getppid()
while pid>1:
    argv=pathlib.Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
    try: request=json.loads(argv[-2])
    except (ValueError,IndexError): request={}
    if request.get('action')=='run' and request.get('scope_id'):
        os.kill(pid,signal.SIGKILL)
        break
    pid=int(pathlib.Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[1])
else: raise RuntimeError('supervisor not found')
"""
    script = "python3 - <<'PY'\n" + WRITER + "\nPY\n"
    script += "while [ ! -s /logs/verifier/writes ]; do sleep .02; done\n"
    script += "python3 - <<'PY'\n" + killer + "\nPY\nsleep 60\n"
    hooks = ObservedHandoff()
    trial = await create_evograph_trial(task_config(tmp_path, script), hooks=hooks)
    await trial.run()
    assert not hooks.learned
    assert not trial.verifier_quiescent
    assert trial.method_exception is not None
    writes = trial.paths.verifier_dir / "writes"
    before = writes.read_bytes()
    await asyncio.sleep(0.2)
    assert writes.read_bytes() == before


@pytest.mark.parametrize(
    "instruction,termination,exit_code",
    [
        ("complete", "completed", 0),
        ("nonzero", "nonzero_exit", 7),
        ("timeout", "timeout", None),
    ],
)
async def test_solver_outcome_is_captured_before_same_reward_learning(
    tmp_path, instruction, termination, exit_code
):
    hooks = ObservedHandoff()
    trial = await create_evograph_trial(
        task_config(
            tmp_path,
            "printf '0' > /logs/verifier/reward.txt\n",
            instruction=instruction,
        ),
        hooks=hooks,
    )
    await trial.run()
    assert hooks.learned
    assert trial.result.verifier_result.rewards == {"reward": 0}
    assert hooks.outcome.termination == termination
    assert hooks.outcome.exit_code == exit_code
    assert hooks.outcome.elapsed_sec >= 0
    assert hooks.outcome.budget_sec == trial.config.agent.override_timeout_sec
    recorded = SolverOutcome.model_validate_json(
        (trial.paths.trial_dir / "evograph/solver-outcome.json").read_bytes()
    )
    assert recorded == hooks.outcome


@pytest.mark.parametrize("failure", ["setup", "cancel"])
async def test_solver_preparation_and_cancellation_do_not_start_learning(
    tmp_path, failure
):
    config = task_config(
        tmp_path, "printf 1 > /logs/verifier/reward.txt\n", instruction="cancel"
    )
    if failure == "setup":
        config = config.model_copy(
            update={
                "agent": config.agent.model_copy(
                    update={
                        "import_path": f"{__name__}:FailingSetupAgent",
                    }
                )
            }
        )
    hooks = ObservedHandoff()
    trial = await create_evograph_trial(config, hooks=hooks)
    running = asyncio.create_task(trial.run())
    if failure == "cancel":
        async with asyncio.timeout(30):
            while not getattr(trial.agent, "cli_started", False):
                await asyncio.sleep(0.02)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    else:
        await running
    assert not hooks.learned
    assert trial.solver_outcome.termination == (
        "cancelled" if failure == "cancel" else "failed_to_start"
    )
    assert trial.result.verifier_result is None
    assert (
        SolverOutcome.model_validate_json(
            (trial.paths.trial_dir / "evograph/solver-outcome.json").read_bytes()
        )
        == trial.solver_outcome
    )


@pytest.mark.parametrize("kill_fails", [False, True])
async def test_cancel_survives_observation_and_cleanup_failures(
    tmp_path, monkeypatch, kill_fails
):
    script = "python3 - <<'PY'\n" + WRITER + "\nPY\nsleep 60\n"
    hooks = ObservedHandoff()
    trial = await create_evograph_trial(
        task_config(tmp_path, script, verifier_timeout=30), hooks=hooks
    )
    running = asyncio.create_task(trial.run())
    async with asyncio.timeout(30):
        while not (trial.paths.verifier_dir / "writes").exists():
            await asyncio.sleep(0.02)
    environment = trial.agent_environment
    native_exec = environment.exec
    native_compose = environment._run_docker_compose_command

    async def failed_control(command, *args, **kwargs):
        if kwargs.get("user") == "root":
            raise RuntimeError("controlled Docker exec transport failure")
        return await native_exec(command, *args, **kwargs)

    async def failed_kill(command, *args, **kwargs):
        if command == ["kill", "main"]:
            raise RuntimeError("controlled Docker kill transport failure")
        return await native_compose(command, *args, **kwargs)

    monkeypatch.setattr(environment, "exec", failed_control)
    if kill_fails:
        monkeypatch.setattr(environment, "_run_docker_compose_command", failed_kill)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert not hooks.learned
    assert not trial.verifier_quiescent
    diagnostic = json.loads(
        (
            trial.paths.trial_dir / "evograph/verifier-processes/unsafe-handoff.json"
        ).read_bytes()
    )
    assert diagnostic["primary_error_type"] == "CancelledError"
    assert diagnostic["container_stopped"] is not kill_fails
    assert (diagnostic["container_stop_error_type"] is not None) is kill_fails
    writes = trial.paths.verifier_dir / "writes"
    before = writes.read_bytes()
    await asyncio.sleep(0.2)
    assert writes.read_bytes() == before


async def test_exec_timeout_stops_scope_without_an_outer_trial_timeout(tmp_path):
    class ExecDeadlineHandoff(ObservedHandoff):
        async def after_verification(self, trial, **kwargs):
            scope = VerifierExecution(
                trial.agent_environment, tmp_path / "deadline-proof"
            )
            async with asyncio.timeout(8):
                with pytest.raises(RuntimeError):
                    await scope.execute("sleep 60", timeout_sec=1)
            assert scope.confirmed
            assert (await trial.agent_environment.exec("true")).return_code == 0
            await super().after_verification(trial, **kwargs)

    hooks = ExecDeadlineHandoff()
    trial = await create_evograph_trial(
        task_config(
            tmp_path,
            "printf 1 > /logs/verifier/reward.txt\n",
        ),
        hooks=hooks,
    )
    await trial.run()
    assert hooks.learned
    assert trial.method_exception is None
    assert trial.result.verifier_result.rewards == {"reward": 1}


async def test_slow_control_transport_does_not_shorten_verifier_budget(
    tmp_path, monkeypatch
):
    class DelayedObservationHandoff(ObservedHandoff):
        delayed = False

        async def prepare(self, trial):
            environment = trial.agent_environment
            native_exec = environment.exec

            async def delayed_control(command, *args, **kwargs):
                try:
                    parameters = json.loads(shlex.split(command)[-1])
                except (ValueError, IndexError):
                    parameters = {}
                if (
                    not self.delayed
                    and isinstance(parameters, dict)
                    and parameters.get("action") == "observe"
                ):
                    self.delayed = True
                    command = "sleep 6; " + command
                return await native_exec(command, *args, **kwargs)

            monkeypatch.setattr(environment, "exec", delayed_control)

    hooks = DelayedObservationHandoff()
    trial = await create_evograph_trial(
        task_config(
            tmp_path,
            "printf 1 > /logs/verifier/reward.txt\n",
            verifier_timeout=20,
        ),
        hooks=hooks,
    )
    await trial.run()
    assert hooks.delayed
    assert hooks.learned
    assert trial.verifier_quiescent
    assert trial.method_exception is None
    assert trial.result.verifier_result.rewards == {"reward": 1}
