import asyncio
import json
import subprocess
from pathlib import Path, PurePosixPath

import pytest

from evograph.integrations.harbor.compat import (
    HarborCompatibilityError,
    redirect_claude_stream,
    temporary_queue_hooks,
)
from evograph.integrations.harbor.trial import create_evograph_trial
from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.trial.config import (
    AgentConfig,
    EnvironmentConfig,
    TaskConfig,
    TrialConfig,
    VerifierConfig,
)
from harbor.models.trial.result import TrialResult
from harbor.models.verifier.result import VerifierResult
from harbor.trial.hooks import TrialEvent
from harbor.trial.queue import TrialQueue
from harbor.verifier.base import BaseVerifier

pytestmark = pytest.mark.unit


def test_learning_stream_redirect_preserves_output_and_handles_spaces(tmp_path):
    destination = tmp_path / "edit session" / "stream.jsonl"
    destination.parent.mkdir()
    command, running = redirect_claude_stream(
        "printf '%s' 'claude --verbose --output-format=stream-json event' "
        "| tee /logs/agent/claude-code.txt",
        PurePosixPath(destination),
    )
    assert running
    result = subprocess.run(["sh", "-c", command], check=True, capture_output=True)
    assert (
        result.stdout
        == destination.read_bytes()
        == b"claude --verbose --output-format=stream-json event"
    )
    assert redirect_claude_stream(
        "mkdir -p /tmp/setup", PurePosixPath("/logs/edit")
    ) == ("mkdir -p /tmp/setup", False)


@pytest.mark.parametrize(
    "suffix",
    ["| tee /changed/path", "", "| tee /logs/agent/claude-code.txt; echo done"],
)
def test_upstream_launcher_changes_fail_before_session_execution(suffix):
    with pytest.raises(HarborCompatibilityError):
        redirect_claude_stream(
            "claude --verbose --output-format=stream-json --print -- task " + suffix,
            PurePosixPath("/logs/edit"),
        )


def test_batch_hook_lifetime_preserves_permanent_observers_on_failure():
    hooks = {TrialEvent.END: []}
    queue = TrialQueue(n_concurrent=1, hooks=hooks)
    permanent, transient = object(), object()
    queue.add_hook(TrialEvent.END, permanent)
    with pytest.raises(RuntimeError):
        with temporary_queue_hooks(queue):
            queue.add_hook(TrialEvent.END, transient)
            assert hooks[TrialEvent.END] == [permanent, transient]
            raise RuntimeError("batch interrupted")
    assert hooks[TrialEvent.END] == [permanent]


class LifecycleEnvironment(BaseEnvironment):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.alive = False
        self.logs = []
        self.stop_count = 0

    @staticmethod
    def type():
        return "lifecycle-test"

    def _validate_definition(self):
        pass

    async def start(self, force_build):
        self.alive = True

    async def stop(self, delete):
        assert self.alive
        self.alive = False
        self.stop_count += 1

    async def upload_file(self, source_path, target_path):
        raise NotImplementedError

    async def upload_dir(self, source_dir, target_dir):
        assert self.alive

    async def download_file(self, source_path, target_path):
        raise NotImplementedError

    async def download_dir(self, source_dir, target_dir):
        assert self.alive
        Path(target_dir).mkdir(parents=True, exist_ok=True)
        (Path(target_dir) / "observed-logs.json").write_text(json.dumps(self.logs))

    async def is_dir(self, path, user=None):
        return False

    async def exec(self, command, **kwargs):
        raise AssertionError("This lifecycle fixture must not launch processes")


class LifecycleAgent(BaseAgent):
    @staticmethod
    def name():
        return "lifecycle-test"

    def version(self):
        return "1"

    async def setup(self, environment):
        assert environment.alive

    async def run(self, instruction, environment, context):
        assert environment.alive
        environment.logs.append("solver-output")


class LifecycleVerifier(BaseVerifier):
    async def verify(self):
        assert self.environment.alive
        return VerifierResult(rewards={"reward": 0.75})


@pytest.mark.parametrize("learning_error", [None, "failed", "cancelled"])
@pytest.mark.parametrize("diagnostic_fails", [False, True])
async def test_scoring_is_durable_before_learning_and_environment_lives_until_archive(
    tmp_path, monkeypatch, learning_error, diagnostic_fails
):
    from evograph.integrations.harbor import trial as trial_module
    from evograph.knowledge import io

    def write(path, data):
        if diagnostic_fails and path.name == "maintenance-result.json":
            raise OSError("method diagnostic storage unavailable")
        return io.atomic_write(path, data)

    monkeypatch.setattr(trial_module, "atomic_write", write)
    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "instruction.md").write_text("Produce the controlled solver output.")
    (task / "task.toml").write_text("")
    (task / "tests/test.sh").write_text(
        "# scoring is provided by verifier.import_path\n"
    )
    config = TrialConfig(
        task=TaskConfig(path=task),
        trials_dir=tmp_path / "runs",
        agent=AgentConfig(import_path=f"{__name__}:LifecycleAgent"),
        environment=EnvironmentConfig(import_path=f"{__name__}:LifecycleEnvironment"),
        verifier=VerifierConfig(import_path=f"{__name__}:LifecycleVerifier"),
    )
    events = []

    class LearningHooks:
        scored_bytes = None
        archived = False

        async def prepare(self, trial):
            assert trial.agent_environment.alive

        async def collect_verifier_outputs(self, trial, environment):
            assert environment.alive

        async def after_verification(self, trial, *, verification_error):
            assert verification_error is None
            assert trial.agent_environment.alive
            self.scored_bytes = trial.paths.result_path.read_bytes()
            recorded = TrialResult.model_validate_json(self.scored_bytes)
            assert recorded.finished_at is not None
            assert recorded.verifier_result.rewards == {"reward": 0.75}
            assert recorded.exception_info is None
            assert events.count(TrialEvent.END) == 0
            trial.agent_environment.logs.append("learning-output")
            if learning_error == "failed":
                raise RuntimeError("editor failed")
            if learning_error == "cancelled":
                raise asyncio.CancelledError

        async def archive(self, trial):
            assert trial.agent_environment.alive
            downloaded = json.loads(
                (trial.paths.agent_dir / "observed-logs.json").read_text()
            )
            assert downloaded == ["solver-output", "learning-output"]
            self.archived = True

    hooks = LearningHooks()
    trial = await create_evograph_trial(config, hooks=hooks, archive_timeout_sec=1)

    async def observe(event):
        if event.event == TrialEvent.END:
            assert hooks.archived
            assert not trial.agent_environment.alive
        events.append(event.event)

    for event in (TrialEvent.END, TrialEvent.CANCEL):
        trial.add_hook(event, observe)
    if learning_error == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await trial.run()
    else:
        await trial.run()

    assert hooks.scored_bytes is not None
    assert hooks.archived
    assert not trial.agent_environment.alive
    assert trial.agent_environment.stop_count == 1
    assert events == [TrialEvent.END]
    assert trial.paths.result_path.read_bytes() == hooks.scored_bytes
    assert trial.result.verifier_result.rewards == {"reward": 0.75}
    assert trial.result.exception_info is None
    from evograph.integrations.harbor.evaluation import materialize_evaluation
    from evograph.knowledge.io import digest

    fact_path = trial.paths.trial_dir / "evograph/evaluation.json"
    fact = json.loads(fact_path.read_bytes())
    assert digest(fact["result"]) == fact["sha256"]
    assert fact["result"]["verifier_result"]["rewards"] == {"reward": 0.75}
    trial.paths.result_path.unlink()
    materialize_evaluation(trial.paths.trial_dir, trial.config)
    assert trial.paths.result_path.read_bytes() == hooks.scored_bytes
    fact["result"]["verifier_result"]["rewards"]["reward"] = 1
    fact_path.write_text(json.dumps(fact))
    with pytest.raises(ValueError, match="digest"):
        materialize_evaluation(trial.paths.trial_dir, trial.config)
    if learning_error is None:
        assert trial.method_exception is None
    else:
        assert trial.method_exception.exception_type == (
            "CancelledError" if learning_error == "cancelled" else "RuntimeError"
        )


async def test_harbor_slot_is_held_until_whole_callback_finishes():
    queue = TrialQueue(n_concurrent=1)
    maintenance_started, release = asyncio.Event(), asyncio.Event()
    events = []

    async def execute(item):
        events.append((item, "score"))
        if item == "first":
            maintenance_started.set()
            await release.wait()
        events.append((item, "cleanup"))
        return item

    queue._execute_trial_with_retries = execute
    first = asyncio.create_task(queue.submit("first"))
    await maintenance_started.wait()
    second = asyncio.create_task(queue.submit("second"))
    await asyncio.sleep(0)
    assert events == [("first", "score")]
    release.set()
    assert await asyncio.gather(first, second) == ["first", "second"]
    assert events == [
        ("first", "score"),
        ("first", "cleanup"),
        ("second", "score"),
        ("second", "cleanup"),
    ]


@pytest.mark.parametrize("fault", ["view_unwritable", "digest", "identity"])
async def test_coordinator_checks_scoring_fact_before_retry_when_view_is_missing(
    tmp_path, monkeypatch, fault
):
    from evograph.application.recovery import ResumeReconciler
    from evograph.integrations.harbor import evaluation
    from evograph.knowledge.io import digest
    from evograph.runtime.paths import native_trial_paths
    from tests.unit.evograph.streaming_support import make_runner

    calls = {"solver": 0, "verifier": 0}
    agent_run, verify = LifecycleAgent.run, LifecycleVerifier.verify

    async def counted_run(self, *args, **kwargs):
        calls["solver"] += 1
        return await agent_run(self, *args, **kwargs)

    async def counted_verify(self):
        calls["verifier"] += 1
        return await verify(self)

    monkeypatch.setattr(LifecycleAgent, "run", counted_run)
    monkeypatch.setattr(LifecycleVerifier, "verify", counted_verify)
    write = evaluation.atomic_write

    def fail_view(path, data):
        if path.name == "result.json":
            raise OSError("native view storage unavailable")
        return write(path, data)

    monkeypatch.setattr(evaluation, "atomic_write", fail_view)

    class Hooks:
        async def prepare(self, trial):
            pass

        async def collect_verifier_outputs(self, trial, environment):
            pass

        async def after_verification(self, trial, **kwargs):
            raise AssertionError("unmaterialized score must not enter learning")

        async def archive(self, trial):
            pass

    async def execute_native_trial(run, **kwargs):
        paths = native_trial_paths(run.output_dir, run.harbor_task)
        config = TrialConfig(
            task=TaskConfig(path=run.harbor_task),
            trials_dir=paths.trial_dir.parent,
            trial_name=paths.trial_dir.name,
            agent=AgentConfig(import_path=f"{__name__}:LifecycleAgent"),
            environment=EnvironmentConfig(
                import_path=f"{__name__}:LifecycleEnvironment"
            ),
            verifier=VerifierConfig(import_path=f"{__name__}:LifecycleVerifier"),
        )
        trial = await create_evograph_trial(config, hooks=Hooks())
        try:
            await trial.run()
        finally:
            assert not trial.agent_environment.alive
            if fault != "view_unwritable":
                fact_path = paths.trial_dir / "evograph/evaluation.json"
                value = json.loads(fact_path.read_bytes())
                if fault == "digest":
                    value["sha256"] = "invalid"
                else:
                    value["result"]["trial_name"] = "other-trial"
                    value["sha256"] = digest(value["result"])
                fact_path.write_text(json.dumps(value))
        raise AssertionError("expected native view failure")

    coordinator = make_runner(
        tmp_path / "inputs",
        count=1,
        enabled=False,
        maintenance=False,
        solver_callback=execute_native_trial,
    )
    await coordinator.initialize()
    if fault == "view_unwritable":
        await coordinator.execute(0)
        assert ResumeReconciler(coordinator).evaluation_is_durable(0, 1)
        path = coordinator.result_path(0, 1)
        assert not path.exists()
        monkeypatch.setattr(evaluation, "atomic_write", write)
        config = TrialConfig.model_validate_json(
            (path.parent / "config.json").read_bytes()
        )
        restored = evaluation.materialize_evaluation(path.parent, config)
        assert restored.verifier_result.rewards == {"reward": 0.75}
    else:
        with pytest.raises(ValueError):
            await coordinator.execute(0)
    assert calls == {"solver": 1, "verifier": 1}
    assert coordinator.state["issues"][0]["attempt"] == 1
