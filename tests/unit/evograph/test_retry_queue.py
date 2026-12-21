import asyncio
from collections import defaultdict
from pathlib import Path
from typing import override

import pytest

from evograph.integrations.harbor.job import ExperimentJob, ExperimentJobConfig
from evograph.integrations.harbor.resources import ResourceRegistry
from evograph.integrations.harbor.retry_queue import PreservingTrialQueue
from harbor.agents.installed.base import NonZeroAgentExitCodeError
from harbor.metrics.mean import Mean
from harbor.models.job.config import RetryConfig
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
from harbor.verifier.base import BaseVerifier
from tests.unit.evograph.test_harbor_boundary import LifecycleAgent
from tests.unit.test_job_status import _trial_result

pytestmark = pytest.mark.unit


class AttemptAgent(LifecycleAgent):
    def __init__(self, *args, counter_root, failures=1, scored_failure=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.counter_root = Path(counter_root)
        self.failures = failures
        self.scored_failure = scored_failure

    @override
    async def run(self, instruction, environment, context):
        marker = self.counter_root / self.logs_dir.parent.name
        count = int(marker.read_text()) + 1 if marker.exists() else 1
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(str(count))
        (self.logs_dir / "native-attempt.txt").write_text(f"attempt {count}")
        await asyncio.sleep(0)
        await super().run(instruction, environment, context)
        if self.scored_failure:
            raise NonZeroAgentExitCodeError("controlled agent exit")
        if count <= self.failures:
            raise RuntimeError("controlled infrastructure failure")


class ZeroVerifier(BaseVerifier):
    @override
    async def verify(self):
        return VerifierResult(rewards={"reward": 0.0})


def trial_config(tmp_path, name="first", *, failures=1, scored_failure=False):
    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True, exist_ok=True)
    (task / "tests").mkdir(exist_ok=True)
    (task / "instruction.md").write_text("Produce controlled solver output.")
    (task / "task.toml").write_text("")
    (task / "tests/test.sh").write_text("# configured external verifier\n")
    return TrialConfig(
        task=TaskConfig(path=task),
        trial_name=name,
        trials_dir=tmp_path / "job",
        agent=AgentConfig(
            import_path=f"{__name__}:AttemptAgent",
            kwargs={
                "counter_root": str(tmp_path / "counts"),
                "failures": failures,
                "scored_failure": scored_failure,
            },
        ),
        environment=EnvironmentConfig(
            import_path="tests.unit.evograph.test_harbor_boundary:LifecycleEnvironment"
        ),
        verifier=VerifierConfig(
            disable=not scored_failure, import_path=f"{__name__}:ZeroVerifier"
        ),
    )


def queue(tmp_path, **retry):
    return PreservingTrialQueue(
        1,
        retry_config=RetryConfig(max_retries=2, min_wait_sec=0, **retry),
        hooks={event: [] for event in TrialEvent},
        registry=ResourceRegistry(tmp_path / "registry"),
        archive=tmp_path / "job/evograph/infrastructure-retries",
    )


async def test_retry_preserves_attempts_hooks_and_concurrency(tmp_path):
    configs = [trial_config(tmp_path, name) for name in ("first", "second")]
    scheduled = queue(tmp_path)
    active = peak = starts = ends = 0

    async def observe(event):
        nonlocal active, peak, starts, ends
        if event.event == TrialEvent.START:
            active += 1
            starts += 1
            peak = max(peak, active)
        else:
            active -= 1
            ends += 1

    scheduled.add_hook(TrialEvent.START, observe)
    scheduled.add_hook(TrialEvent.END, observe)
    results = await asyncio.gather(*scheduled.submit_batch(configs))
    assert all(result.exception_info is None for result in results)
    assert (peak, active, starts, ends) == (1, 0, 4, 4)
    for config in configs:
        archived = list((scheduled.archive / config.trial_name).iterdir())
        assert len(archived) == 1
        assert (archived[0] / "agent/native-attempt.txt").read_text() == "attempt 1"
        failed = TrialResult.model_validate_json(
            (archived[0] / "result.json").read_bytes()
        )
        assert failed.exception_info is not None
        assert failed.exception_info.exception_type == "RuntimeError"
        current = config.trials_dir / config.trial_name
        assert (current / "agent/native-attempt.txt").read_text() == "attempt 2"
        assert (tmp_path / "counts" / config.trial_name).read_text() == "2"


async def test_unconfirmed_cleanup_keeps_failed_trial_without_retry(tmp_path):
    scheduled = queue(tmp_path)
    record = scheduled.registry.intent("owned", tmp_path / "archive", tmp_path)
    record["status"] = "cleanup_failed"
    scheduled.registry.save(record)
    config = trial_config(tmp_path)
    result = await scheduled.submit(config)
    assert result.exception_info is not None
    assert result.exception_info.exception_type == "RuntimeError"
    assert (tmp_path / "counts/first").read_text() == "1"
    assert (
        config.trials_dir / "first/agent/native-attempt.txt"
    ).read_text() == "attempt 1"
    assert (config.trials_dir / "first/result.json").is_file()
    assert not scheduled.archive.exists()


async def test_scored_failure_is_not_replayed_or_archived(tmp_path):
    scheduled = queue(tmp_path)
    config = trial_config(tmp_path, scored_failure=True)
    result = await scheduled.submit(config)
    assert result.exception_info is not None
    assert result.exception_info.exception_type == "NonZeroAgentExitCodeError"
    assert result.verifier_result is not None
    assert result.verifier_result.rewards == {"reward": 0.0}
    assert (tmp_path / "counts/first").read_text() == "1"
    assert (config.trials_dir / "first/result.json").is_file()
    assert not scheduled.archive.exists()


@pytest.mark.parametrize(
    "policy,expected_attempts",
    [
        ({"exclude_exceptions": {"RuntimeError"}}, 1),
        ({"include_exceptions": {"TimeoutError"}}, 1),
        ({}, 3),
    ],
)
async def test_native_retry_limits_and_exception_policy(
    tmp_path, policy, expected_attempts
):
    scheduled = queue(tmp_path, **policy)
    config = trial_config(tmp_path, failures=5)
    result = await scheduled.submit(config)
    assert result.exception_info is not None
    assert (tmp_path / "counts/first").read_text() == str(expected_attempts)
    assert len(list(scheduled.archive.glob("first/*"))) == expected_attempts - 1


async def test_completed_job_exposes_preserved_attempts(tmp_path):
    config = ExperimentJobConfig(
        jobs_dir=tmp_path,
        job_name="job",
        tasks=[],
        environment=EnvironmentConfig(
            import_path="evograph.runtime.isolation:GuardedDockerEnvironment",
            kwargs={"resource_registry": str(tmp_path / "registry")},
        ),
        evograph={"variant": "vanilla"},
    )
    job = ExperimentJob(
        config, _task_configs=config.tasks, _metrics=defaultdict(lambda: [Mean()])
    )
    try:
        (job.job_dir / "evograph/infrastructure-retries").mkdir(parents=True)
        await job.run()
        assert job.metadata["artifacts"]["infrastructure_retries"] == (
            "evograph/infrastructure-retries"
        )
    finally:
        job._close_logger_handlers()


@pytest.mark.parametrize(
    "error,scored,excluded,requeued",
    [
        ("CancelledError", False, False, True),
        ("ResourceCleanupError", False, False, True),
        ("CancelledError", True, False, False),
        ("ResourceCleanupError", True, False, False),
        ("CancelledError", False, True, False),
        ("RuntimeError", False, False, False),
    ],
)
async def test_explicit_resume_requeues_only_unscored_infrastructure(
    tmp_path, error, scored, excluded, requeued
):
    config = ExperimentJobConfig(
        jobs_dir=tmp_path,
        job_name="resume",
        quiet=True,
        tasks=[TaskConfig(path=tmp_path / "task")],
        retry=RetryConfig(exclude_exceptions={error} if excluded else set()),
        evograph={"variant": "vanilla"},
    )
    job = ExperimentJob(
        config, _task_configs=config.tasks, _metrics=defaultdict(lambda: [Mean()])
    )
    try:
        trial = job._trial_configs[0]
        result = _trial_result(trial, exception_type=error)
        result.verifier_result = (
            VerifierResult(rewards={"reward": 0}) if scored else None
        )
        directory = job.job_dir / trial.trial_name
        directory.mkdir()
        (directory / "config.json").write_text(trial.model_dump_json())
        original = result.model_dump_json().encode()
        (directory / "result.json").write_bytes(original)
        (directory / "trace.txt").write_text("original attempt")
        (job.job_dir / "config.json").write_text(job.config.model_dump_json())
        job._maybe_init_existing_job()
        job._init_remaining_trial_configs()
        job.requeue_vanilla_infrastructure_failures()
        archived = list((job.job_dir / "evograph/infrastructure-retries").glob("*/*"))
        assert len(archived) == int(requeued)
        preserved = archived[0] if requeued else directory
        assert (preserved / "result.json").read_bytes() == original
        assert (preserved / "trace.txt").read_text() == "original attempt"
        job.requeue_vanilla_infrastructure_failures()
        attempts = []

        async def evaluate(pending):
            attempts.append(pending.trial_name)
            return _trial_result(pending)

        job._trial_queue._execute_trial_with_retries = evaluate
        await job.run()
        assert attempts == ([trial.trial_name] if requeued else [])
    finally:
        job._close_logger_handlers()
