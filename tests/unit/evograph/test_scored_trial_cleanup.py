import asyncio
import json
from typing import override

import pytest

from evograph.integrations.harbor.trial import create_evograph_trial
from harbor.models.job.result import JobStats
from harbor.models.trial.config import (
    AgentConfig,
    EnvironmentConfig,
    TaskConfig,
    TrialConfig,
    VerifierConfig,
)
from harbor.models.trial.result import TrialResult
from harbor.trial.hooks import TrialEvent
from tests.unit.evograph.test_harbor_boundary import LifecycleEnvironment

pytestmark = pytest.mark.unit


class FailedReleaseEnvironment(LifecycleEnvironment):
    @override
    async def stop(self, delete):
        self.stop_count += 1
        raise TimeoutError("owned environment release is unconfirmed")


@pytest.mark.parametrize("cancel_learning", [False, True])
async def test_scored_cleanup_failure_notifies_without_replacing_evaluation(
    tmp_path, cancel_learning
):
    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "instruction.md").write_text("Produce the controlled solver output.")
    (task / "task.toml").write_text("")
    (task / "tests/test.sh").write_text("# external controlled scorer\n")
    fixture = "tests.unit.evograph.test_harbor_boundary"
    config = TrialConfig(
        task=TaskConfig(path=task),
        trials_dir=tmp_path / "runs",
        agent=AgentConfig(import_path=f"{fixture}:LifecycleAgent"),
        environment=EnvironmentConfig(
            import_path=f"{__name__}:FailedReleaseEnvironment"
        ),
        verifier=VerifierConfig(import_path=f"{fixture}:LifecycleVerifier"),
    )
    cancelled = asyncio.CancelledError("learning was interrupted")

    class Hooks:
        scored_bytes = None
        archived = False

        async def prepare(self, trial):
            pass

        async def collect_verifier_outputs(self, trial, environment):
            pass

        async def after_verification(self, trial, *, verification_error):
            self.scored_bytes = trial.paths.result_path.read_bytes()
            if cancel_learning:
                raise cancelled

        async def archive(self, trial):
            self.archived = True

    hooks = Hooks()
    trial = await create_evograph_trial(config, hooks=hooks)
    environment = trial.agent_environment
    assert isinstance(environment, FailedReleaseEnvironment)
    stats = JobStats()
    events = []

    async def observe(event):
        events.append(event.event)
        if event.event == TrialEvent.END:
            assert hooks.archived
            assert environment.stop_count == 1
            stats.increment(event.result)

    trial.add_hook(TrialEvent.END, observe)
    trial.add_hook(TrialEvent.CANCEL, observe)
    with pytest.raises(
        asyncio.CancelledError if cancel_learning else TimeoutError
    ) as caught:
        await trial.run()

    if cancel_learning:
        assert caught.value is cancelled
    assert events == [TrialEvent.END]
    assert stats.n_completed_trials == 1
    assert stats.n_errored_trials == 0
    assert hooks.scored_bytes is not None
    assert trial.paths.result_path.read_bytes() == hooks.scored_bytes
    scored = TrialResult.model_validate_json(hooks.scored_bytes)
    assert scored.verifier_result is not None
    assert scored.verifier_result.rewards == {"reward": 0.75}
    assert scored.exception_info is None
    assert environment.alive
    lifecycle = json.loads(
        (trial.paths.trial_dir / "evograph/lifecycle.json").read_text()
    )
    assert lifecycle["status"] == "cleanup_unconfirmed"
    assert lifecycle["environment_stopped"] is False
    assert lifecycle["finished_at"] is None
    assert lifecycle["release_exception"]["exception_type"] == "TimeoutError"
    assert lifecycle["method_exception"]["exception_type"] == (
        "CancelledError" if cancel_learning else "TimeoutError"
    )
