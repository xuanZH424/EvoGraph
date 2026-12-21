import asyncio
import json
from collections import defaultdict
from pathlib import Path

import pytest

from evograph.runtime.harbor_job import ExperimentJob, ExperimentJobConfig
from harbor.metrics.mean import Mean
from harbor.models.agent.context import AgentContext
from harbor.models.job.result import JobResult
from harbor.models.trial.config import TaskConfig
from harbor.models.trial.result import TrialResult
from harbor.utils.logger import logger
from tests.unit.test_job_status import _trial_result

pytestmark = pytest.mark.unit


def make_job(tmp_path, *, quiet=True, seed=42, concurrency=10):
    config = ExperimentJobConfig(
        jobs_dir=tmp_path,
        job_name="experiment",
        quiet=quiet,
        n_concurrent_trials=concurrency,
        tasks=[TaskConfig(path=Path("/tmp/task"))],
        evograph={"variant": "full", "benchmark": "fixture", "seed": seed},
    )
    return ExperimentJob(
        config, _task_configs=config.tasks, _metrics=defaultdict(lambda: [Mean()])
    )


@pytest.mark.parametrize("cancelled", [False, True])
async def test_job_status_is_durable_and_logger_released_on_abort(
    tmp_path, monkeypatch, cancelled
):
    handlers = tuple(logger.handlers)
    job = make_job(tmp_path)

    async def abort(*args):
        raise (
            asyncio.CancelledError() if cancelled else RuntimeError("queue unavailable")
        )

    monkeypatch.setattr(job, "_run_trials_with_queue", abort)
    with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
        await job.run()
    saved = json.loads((job.job_dir / "result.json").read_bytes())
    assert saved["evograph"]["status"] == ("interrupted" if cancelled else "failed")
    assert saved["stats"]["n_running_trials"] == 0
    assert saved["finished_at"]
    assert tuple(logger.handlers) == handlers


@pytest.mark.parametrize("quiet", [False, True])
async def test_native_result_metrics_metadata_and_resume_have_separate_authority(
    tmp_path, quiet
):
    job = make_job(tmp_path, quiet=quiet, concurrency=3)
    calls = []

    async def evaluate(config):
        calls.append(config.trial_name)
        value = _trial_result(config)
        value.agent_result = AgentContext(
            n_input_tokens=40, n_output_tokens=8, cost_usd=0.125
        )
        directory = job.job_dir / config.trial_name
        directory.mkdir()
        (directory / "config.json").write_text(config.model_dump_json())
        (directory / "result.json").write_text(value.model_dump_json())
        return value

    job._trial_queue._execute_trial_with_retries = evaluate
    first = await job.run()
    persisted = JobResult.model_validate_json(
        (job.job_dir / "result.json").read_bytes()
    )
    assert persisted.stats.n_completed_trials == 1
    assert (
        persisted.stats.n_input_tokens,
        persisted.stats.n_output_tokens,
        persisted.stats.cost_usd,
    ) == (40, 8, 0.125)
    assert persisted.id == first.id
    bank = job.job_dir / "evograph/bank/keep"
    bank.parent.mkdir(parents=True)
    bank.write_bytes(b"knowledge")
    incomplete = job.job_dir / "unfinished/trace"
    incomplete.parent.mkdir()
    incomplete.write_bytes(b"evidence")
    lock = (job.job_dir / "lock.json").read_bytes()
    resumed = make_job(tmp_path, quiet=quiet, concurrency=3)
    again = await resumed.run()
    assert (again.id, again.started_at) == (first.id, first.started_at)
    assert len(calls) == 1
    assert bank.read_bytes() == b"knowledge"
    assert incomplete.read_bytes() == b"evidence"
    assert (job.job_dir / "lock.json").read_bytes() == lock
    assert again.stats.n_input_tokens == 40
    with pytest.raises(FileExistsError):
        make_job(tmp_path, quiet=quiet, seed=99, concurrency=3)


async def test_saved_trial_cannot_be_imported_from_another_job(tmp_path):
    job = make_job(tmp_path)
    config = job._trial_configs[0]
    result = _trial_result(config)
    from uuid import uuid4

    result.config = result.config.model_copy(update={"job_id": uuid4()})
    directory = job.job_dir / config.trial_name
    directory.mkdir()
    (directory / "config.json").write_text(config.model_dump_json())
    (directory / "result.json").write_text(result.model_dump_json())
    (job.job_dir / "config.json").write_text(job.config.model_dump_json())
    try:
        with pytest.raises(ValueError, match="another job"):
            job._maybe_init_existing_job()
    finally:
        job._close_logger_handlers()


@pytest.mark.parametrize("fault", [None, "digest", "identity"])
async def test_native_job_recovers_scoring_fact_before_considering_reexecution(
    tmp_path, fault
):
    from datetime import datetime

    from evograph.integrations.harbor.evaluation import commit_evaluation
    from evograph.knowledge.io import digest

    job = make_job(tmp_path)
    config = job._trial_configs[0]
    result = _trial_result(config)
    result.finished_at = datetime.now()
    directory = job.job_dir / config.trial_name
    directory.mkdir()
    (directory / "config.json").write_text(config.model_dump_json())
    (job.job_dir / "config.json").write_text(job.config.model_dump_json())
    commit_evaluation(directory, result)
    fact_path = directory / "evograph/evaluation.json"
    if fault:
        fact = json.loads(fact_path.read_bytes())
        if fault == "digest":
            fact["sha256"] = "0" * 64
        else:
            fact["result"]["trial_name"] = "another-trial"
            fact["sha256"] = digest(fact["result"])
        fact_path.write_text(json.dumps(fact))
    try:
        if fault:
            with pytest.raises(ValueError, match="digest|identity"):
                job._maybe_init_existing_job()
            assert not (directory / "result.json").exists()
        else:
            job._maybe_init_existing_job()
            assert (
                TrialResult.model_validate_json(
                    (directory / "result.json").read_bytes()
                )
                == result
            )
            fact = fact_path.read_bytes()
            saved = (directory / "result.json").read_bytes()
            job._maybe_init_existing_job()
            assert fact_path.read_bytes() == fact
            assert (directory / "result.json").read_bytes() == saved
    finally:
        job._close_logger_handlers()


@pytest.mark.parametrize(
    "delete,keep,retained",
    [(False, False, True), (True, True, True), (True, False, False)],
)
async def test_trial_honors_release_policy_without_mutating_input(
    tmp_path, delete, keep, retained
):
    from harbor.models.trial.config import EnvironmentConfig

    config = ExperimentJobConfig(
        jobs_dir=tmp_path,
        job_name="policy",
        quiet=True,
        tasks=[TaskConfig(path=tmp_path / "task")],
        environment=EnvironmentConfig(
            import_path="evograph.runtime.isolation:GuardedDockerEnvironment",
            delete=delete,
            kwargs={"keep_containers": keep},
        ),
        evograph={"variant": "vanilla"},
    )
    job = ExperimentJob(
        config, _task_configs=config.tasks, _metrics=defaultdict(lambda: [Mean()])
    )
    observed = []

    async def evaluate(trial):
        observed.append(trial.environment.kwargs["keep_containers"])
        return _trial_result(trial)

    job._trial_queue._execute_trial_with_retries = evaluate
    await job.run()
    assert observed == [retained]
    assert config.environment.kwargs["keep_containers"] is keep
