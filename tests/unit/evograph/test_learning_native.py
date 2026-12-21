import asyncio
import json
from datetime import datetime, UTC
from types import SimpleNamespace
from typing import cast

import pytest
import yaml

from evograph.domain.operations import OperationIdentity
from evograph.knowledge.io import atomic_write
from evograph.knowledge.bank import open_bank
from evograph.knowledge.workspace import prepare_workspace
from evograph.experiments.prepare import prepare_experiment
from evograph.integrations.harbor import learning_job
from evograph.application import learning as streaming
from evograph.reuse.embedding import OpenAIEmbeddingBackend
from evograph.runtime.harbor_job import ExperimentJobConfig
from evograph.runtime.learning_job import LearningJob
from harbor.trial.hooks import TrialEvent
from tests.unit.evograph.test_experiment_presets import task
from tests.unit.evograph.knowledge_support import experiences, package
from tests.unit.test_job_status import _hook_event, _trial_result

pytestmark = pytest.mark.unit


def config(
    tmp_path,
    *,
    count=2,
    variant="evograph",
    consolidation_enabled=False,
    repositories=None,
    concurrency=20,
):
    dataset = tmp_path / "tasks"
    for index in range(count):
        path = task(dataset, f"issue-{index}", "swebench")
        if repositories:
            metadata = path / "tests/config.json"
            raw = json.loads(metadata.read_text())
            raw["repo"] = repositories[index]
            metadata.write_text(json.dumps(raw))
        (path / "instruction.md").write_text("Original benchmark task")
        (path / "tests/test.sh").write_text("exit 0\n")
        (path / "environment").mkdir()
        (path / "environment/Dockerfile").write_text("FROM ubuntu:22.04\n")
    output = tmp_path / "experiment"
    runtime = tmp_path / "runtime.yaml"
    runtime.write_text(
        yaml.safe_dump(
            {
                "embedding": {
                    "endpoint": "http://example.invalid/embeddings",
                    "model": "offline-embedding",
                },
                "router": {"timeout_sec": 600},
                "model": {"base_url": "http://example.invalid", "model": "offline"},
                "installation": {"source": "npm", "timeout_sec": 600},
                "solver_timeout_sec": 3600,
                "extraction": {"timeout_sec": 2400},
                "editing": {},
            }
        )
    )
    preset = tmp_path / "preset.yaml"
    preset.write_text(
        yaml.safe_dump(
            {
                "benchmark": "swebench",
                "runtime": runtime.name,
                "bank_initialization": "empty",
                "concurrency": concurrency,
                "method_config": {
                    "method": {
                        "variant": {
                            "evograph": "full",
                            "no-repository-scope": "no_repository_scope",
                            "no-evolution-relation": "no_evolution_relation",
                        }[variant],
                        "consolidation": {
                            "enabled": consolidation_enabled,
                            "interval": 2,
                        },
                    }
                },
            }
        )
    )
    order = tmp_path / "order.txt"
    order.write_text("\n".join(f"issue-{i}" for i in range(count)))
    prepare_experiment(preset, dataset, output, task_list=order)
    return ExperimentJobConfig.model_validate_json(
        (output / "config.json").read_bytes()
    )


def install_model_double(monkeypatch, *, scored_failure=False, interrupt=False):
    executions, original_results = [], {}

    async def execute(
        run, *, harbor_trial, rollout_id, maintenance_handler, progress_hook, **kwargs
    ):
        executions.append(harbor_trial.trial_name)
        run.output_dir.mkdir(parents=True, exist_ok=True)
        await progress_hook(_hook_event(TrialEvent.START, harbor_trial))
        result = _trial_result(harbor_trial)
        result.finished_at = datetime.now(UTC)
        root = harbor_trial.trials_dir / harbor_trial.trial_name
        content = result.model_dump_json().encode()
        atomic_write(root / "result.json", content)
        original_results[root / "result.json"] = content
        await progress_hook(_hook_event(TrialEvent.END, harbor_trial, result=result))
        if interrupt:
            raise asyncio.CancelledError()
        if scored_failure:
            return {"error_type": "EditingFailure", "learning_phase_entered": True}
        hooks = SimpleNamespace(
            config=run,
            root=run.output_dir,
            session=SimpleNamespace(rollout_id=rollout_id),
            experience_batch=experiences().model_copy(
                update={"rollout_id": rollout_id}
            ),
            invocations=SimpleNamespace(invoked_node_ids=()),
            retry_policy=None,
            learning_attempt=1,
            journal=SimpleNamespace(prefix=""),
            publish_workspace=None,
        )
        await maintenance_handler(hooks, None)
        return {"error_type": None, "learning_phase_entered": True}

    async def edit(hooks, trial):
        operation = OperationIdentity(
            job_id=hooks.config.editing.job_id,
            rollout_id=hooks.session.rollout_id,
            maintenance_round_id="maintenance-" + hooks.session.rollout_id,
            operation_id="edit-bank",
        )
        workspace = prepare_workspace(
            open_bank(hooks.config.bank).load(),
            repo_id="owner/repo",
            selected_node_ids=(),
            destination=hooks.root / "proposal",
            workspace_id="proposal",
            maintenance_round_id=operation.maintenance_round_id,
            experiences=hooks.experience_batch,
            variant=hooks.config.method_config.method.variant,
        )
        created = package(workspace.root / "output/new")
        if hooks.config.method_config.method.variant == "no_repository_scope":
            skill = created / "SKILL.md"
            skill.write_text(skill.read_text().replace("scope: general\n", ""))
        return await hooks.publish_workspace(operation, workspace)

    monkeypatch.setattr(learning_job, "run_solver", execute)
    monkeypatch.setattr(streaming, "edit_skills", edit)
    return executions, original_results


@pytest.mark.parametrize(
    "variant", ["evograph", "no-repository-scope", "no-evolution-relation"]
)
async def test_prepared_inputs_reach_native_results_and_durable_bank_once(
    tmp_path, monkeypatch, variant
):
    settings = config(tmp_path, variant=variant)
    executions, recorded = install_model_double(monkeypatch)
    first = cast(LearningJob, await LearningJob.create(settings))
    end_events = []

    async def observer(event):
        end_events.append(event.trial_id)

    first.add_hook(TrialEvent.END, observer)
    result = await first.run()
    assert len(executions) == len(set(executions)) == 2
    assert sorted(end_events) == sorted(executions)
    assert result.stats.n_completed_trials == 2
    assert result.stats.n_errored_trials == 0
    assert len(first.maintenance.state["completed_receipts"]) == 2
    assert (
        first.maintenance.store.load().graph.snapshot_id
        == first.maintenance.state["head"]
    )
    identity = (first.job_dir / "lock.json").read_bytes()
    second = cast(LearningJob, await LearningJob.create(settings))
    resumed = await second.run()
    assert len(executions) == 2
    assert (resumed.id, resumed.started_at) == (result.id, result.started_at)
    assert (second.job_dir / "lock.json").read_bytes() == identity
    assert all(path.read_bytes() == data for path, data in recorded.items())


@pytest.mark.parametrize("interrupted", [False, True])
async def test_learning_loss_after_scoring_never_replays_or_changes_evaluation(
    tmp_path, monkeypatch, interrupted
):
    settings = config(tmp_path, count=1)
    calls, recorded = install_model_double(
        monkeypatch, scored_failure=True, interrupt=interrupted
    )
    first = cast(LearningJob, await LearningJob.create(settings))
    if interrupted:
        with pytest.raises(asyncio.CancelledError):
            await first.run()
    else:
        await first.run()
    resumed = cast(LearningJob, await LearningJob.create(settings))
    result = await resumed.run()
    assert len(calls) == 1
    assert result.stats.n_completed_trials == 1
    assert result.stats.n_errored_trials == 0
    assert result.trial_results[0].verifier_result is not None
    assert result.trial_results[0].verifier_result.rewards == {"reward": 1}
    assert all(path.read_bytes() == data for path, data in recorded.items())
    assert resumed.maintenance.state["issues"][0]["status"] == "failed"


@pytest.mark.parametrize("enabled", [False, True])
async def test_aggregation_admission_boundary_and_tail_follow_completed_lifecycles(
    tmp_path, monkeypatch, enabled
):
    from harbor.job import Job

    native_progress_runs = []
    native_run = Job._run_trials_with_queue

    async def register_progress_once(self, *args, **kwargs):
        native_progress_runs.append(self)
        return await native_run(self, *args, **kwargs)

    monkeypatch.setattr(Job, "_run_trials_with_queue", register_progress_once)
    settings = config(tmp_path, count=5, consolidation_enabled=enabled)
    calls, _ = install_model_double(monkeypatch)
    job = cast(LearningJob, await LearningJob.create(settings))
    boundaries = []
    run_cycle = streaming.run_cycle

    async def embed(self, texts):
        return tuple((1.0, 0.0) for _ in texts)

    monkeypatch.setattr(OpenAIEmbeddingBackend, "embed", embed)

    async def aggregate(run, policy, root, **kwargs):
        admitted = len(calls)
        assert all(
            issue["status"] == "complete"
            for issue in job.maintenance.state["issues"][:admitted]
        )
        assert all(
            issue["status"] == "pending"
            for issue in job.maintenance.state["issues"][admitted:]
        )
        boundaries.append(admitted)
        return await run_cycle(run, policy, root, **kwargs)

    monkeypatch.setattr(streaming, "run_cycle", aggregate)
    await job.run()
    assert boundaries == ([2, 4] if enabled else [])
    assert len(calls) == 5
    assert job.maintenance.state["completed_through"] == 5
    assert native_progress_runs == [job]


async def test_preflight_exhaustion_preserves_native_error_and_explicit_retry_identity(
    tmp_path, monkeypatch
):
    from evograph.runtime.transport import TransportError
    from evograph.integrations.harbor.evaluation import (
        commit_evaluation,
        materialize_evaluation,
    )

    settings = config(tmp_path, count=1)
    attempts = []
    facts = []

    async def unavailable(run, **kwargs):
        attempts.append(run.output_dir)
        native = _trial_result(kwargs["harbor_trial"], exception_type="TransportError")
        native.verifier_result = None
        native.finished_at = datetime.now(UTC)
        root = native.config.trials_dir / native.trial_name
        commit_evaluation(root, native)
        materialize_evaluation(root, native.config)
        facts.append((root / "evograph/evaluation.json").read_bytes())
        raise TransportError("offline transport unavailable")

    monkeypatch.setattr(learning_job, "run_solver", unavailable)
    first = cast(LearningJob, await LearningJob.create(settings))
    result = await first.run()
    assert len(attempts) == first.maintenance.config.retries.max_retries + 1
    failed = result.trial_results[0]
    assert failed.verifier_result is None
    assert failed.exception_info is not None
    assert failed.exception_info.exception_type == "TransportError"
    preserved = (first.job_dir / failed.trial_name / "result.json").read_bytes()
    calls, _ = install_model_double(monkeypatch)
    resumed = cast(LearningJob, await LearningJob.create(settings))
    resumed.retry_failed_infrastructure = True
    recovered = await resumed.run()
    assert calls == [failed.trial_name]
    assert recovered.id == result.id
    assert recovered.stats.n_errored_trials == 0
    archived = (
        first.job_dir
        / failed.trial_name
        / "evograph"
        / f"attempt-{len(attempts)}"
        / "native/result.json"
    )
    assert archived.read_bytes() == preserved
    for attempt, content in enumerate(facts, 1):
        archived_fact = (
            first.job_dir
            / failed.trial_name
            / "evograph"
            / f"attempt-{attempt}"
            / "native/evograph/evaluation.json"
        )
        assert archived_fact.read_bytes() == content
    assert not (first.job_dir / failed.trial_name / "evograph/evaluation.json").exists()


async def test_same_repo_reads_previous_publication_while_other_repo_runs(
    tmp_path, monkeypatch
):
    settings = config(
        tmp_path,
        count=3,
        concurrency=2,
        repositories=("Owner/Repo.git", "owner/repo", "owner/other"),
    )
    install_model_double(monkeypatch)
    execute = learning_job.run_solver
    peer = asyncio.Event()
    published = []
    starts = []

    async def observe(run, **kwargs):
        name = run.harbor_task.name
        starts.append(name)
        if name == "issue-0":
            await peer.wait()
            assert starts == ["issue-0", "issue-2"]
        elif name == "issue-1":
            assert published
            assert kwargs["bank_snapshot"].graph.snapshot_id == published[0]
        result = await execute(run, **kwargs)
        if name == "issue-2":
            peer.set()
        if name == "issue-0":
            published.append(job.maintenance.state["head"])
        return result

    monkeypatch.setattr(learning_job, "run_solver", observe)
    job = cast(LearningJob, await LearningJob.create(settings))
    await asyncio.wait_for(job.run(), 15)
    assert starts == ["issue-0", "issue-2", "issue-1"]
    assert len(job.maintenance.state["completed_receipts"]) == 3
