import asyncio
import copy

import pytest

from evograph.application import learning
from evograph.domain.operations import OperationIdentity
from evograph.knowledge.bank import bank_writer
from evograph.knowledge.errors import PublicationConflict
from evograph.knowledge.io import digest
from evograph.reuse.embedding import OpenAIEmbeddingBackend
from evograph.runtime import consolidation
from evograph.runtime.job_state import StreamingJobState, validate_execution_state
from tests.unit.evograph.knowledge_support import package
from tests.unit.evograph.streaming_support import (
    make_runner,
    publish,
    read_current_resource,
    reopen,
    save_native_result,
    workspace,
)

pytestmark = pytest.mark.unit


def journal(count=5):
    fingerprint = "a" * 64
    return dict(
        schema_version="3",
        completed_through=0,
        cycle_base_head=None,
        job_id="job",
        fingerprint=fingerprint,
        initial_head="initial",
        publication_cursor=None,
        head="initial",
        status="running",
        completed_receipts=[],
        maintenance_order=[],
        issues=[
            dict(
                status="pending",
                rollout_id="rollout-"
                + digest({"job": fingerprint, "index": index})[:32],
            )
            for index in range(count)
        ],
    )


def validate(state, interval=3):
    original = journal(len(state["issues"]))
    validate_execution_state(
        StreamingJobState.model_validate(state),
        job_id="job",
        fingerprint=original["fingerprint"],
        rollout_ids=tuple(item["rollout_id"] for item in original["issues"]),
        interval=interval,
    )


async def forbidden_solver(*args, **kwargs):
    pytest.fail("durable or terminal work must not reenter the solver")


def start_issues(runner, *indices):
    for index in indices:
        runner.state["issues"][index].update(status="running", attempt=1)
    runner.save()


def run_index(runner, run):
    return next(
        i for i, item in enumerate(runner.runs) if item.task_input == run.task_input
    )


def add_candidate_family(runner):
    operation = OperationIdentity(
        job_id="seed",
        rollout_id="seed",
        maintenance_round_id="seed",
        operation_id="derive",
    )
    work = workspace(runner, operation, content=None)
    package(work.root / "output/derived")
    return bank_writer(runner.store).maintenance(
        operation, work, invoked_node_ids=(runner.store.load().active_by_skill_id["A"],)
    )


def offline_embeddings(monkeypatch):
    async def embed(self, texts):
        return tuple((1.0, 0.0) for _ in texts)

    monkeypatch.setattr(OpenAIEmbeddingBackend, "embed", embed)


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.update(completed_through=6),
        lambda s: s.update(completed_through=1),
        lambda s: s.update(completed_through=3),
        lambda s: s["issues"][1].update(rollout_id=s["issues"][0]["rollout_id"]),
        lambda s: s["issues"][4].update(status="running"),
        lambda s: s.update(cycle_base_head="different"),
        lambda s: s.update(cycle_base_head=s["head"]),
        lambda s: s.update(job_id="different"),
        lambda s: s["issues"][0].update(rollout_id="different"),
    ],
)
def test_restart_rejects_incoherent_progress_or_identity(change):
    state = journal()
    change(state)
    with pytest.raises(ValueError):
        validate(state)


def test_aggregation_baseline_requires_finished_current_interval():
    state = journal()
    for issue in state["issues"][:3]:
        issue["status"] = "failed"
    state["cycle_base_head"] = state["head"]
    validate(state)
    with pytest.raises(ValueError):
        validate(state, interval=None)
    state.update(completed_through=3, cycle_base_head=None)
    validate(state)
    for issue in state["issues"][3:]:
        issue["status"] = "complete"
    state.update(completed_through=5, status="complete_with_failures")
    validate(state)


async def test_slots_span_cleanup_and_refill_without_waiting_for_slow_peer(tmp_path):
    admitted, finished = [], []
    third_started, cleanup_first = asyncio.Event(), asyncio.Event()
    live = peak = 0

    async def solve(run, **kwargs):
        nonlocal live, peak
        index = run_index(runner, run)
        live += 1
        peak = max(peak, live)
        admitted.append(index)
        try:
            if index == 0:
                await third_started.wait()
                assert 2 in admitted and 0 not in finished
                await cleanup_first.wait()
            elif index == 2:
                third_started.set()
                cleanup_first.set()
            return {"error_type": None}
        finally:
            finished.append(index)
            live -= 1

    runner = make_runner(
        tmp_path,
        count=5,
        repositories=tuple(f"owner/repo-{i}" for i in range(5)),
        enabled=False,
        maintenance=False,
        solver_callback=solve,
    )
    result = await asyncio.wait_for(runner.run(), 5)
    assert peak == 2 and live == 0
    assert admitted == list(range(5))
    assert set(finished) == set(admitted)
    assert result["completed_issues"] == 5
    assert runner.state["completed_through"] == 5
    restarted = reopen(runner, solver_callback=forbidden_solver)
    assert await restarted.run(resume=True) == result


@pytest.mark.parametrize("all_failed", [False, True])
async def test_instance_intervals_include_failure_and_tail_and_block_next_admission(
    tmp_path, monkeypatch, all_failed
):
    trace = []
    runner = make_runner(tmp_path, count=7, interval=3)
    add_candidate_family(runner)
    offline_embeddings(monkeypatch)

    async def solve(run, **kwargs):
        index = run_index(runner, run)
        trace.append(("admit", index))
        trace.append(("cleanup", index))
        return {
            "error_type": "AgentTimeoutError" if all_failed or index % 2 else None,
            "maintenance_skip_reason": "extraction_output_missing",
        }

    async def propose(*args, **kwargs):
        completed = len([item for kind, item in trace if kind == "cleanup"])
        assert completed in {3, 6}
        assert all(
            issue["status"] in {"complete", "failed"}
            for issue in runner.state["issues"][:completed]
        )
        assert not any(kind == "admit" and index >= completed for kind, index in trace)
        trace.append(("assessment", completed))
        return {"status": "error", "error_type": "ModelUnavailable"}

    runner.solver_callback = solve
    monkeypatch.setattr(consolidation, "propose_merge", propose)
    result = await runner.run()
    assert [index for kind, index in trace if kind == "assessment"] == [3, 6]
    assert [index for kind, index in trace if kind == "admit"] == list(range(7))
    assert result["completed_maintenance_rounds"] == 0
    assert result["status"] == "complete_with_failures"
    restarted = reopen(runner, solver_callback=forbidden_solver)
    assert await restarted.run(resume=True) == result
    assert [index for kind, index in trace if kind == "assessment"] == [3, 6]


async def test_interrupted_cycle_retains_baseline_and_reopens_no_task(
    tmp_path, monkeypatch
):
    runner = make_runner(tmp_path, count=3)
    add_candidate_family(runner)
    await runner.initialize()
    for issue in runner.state["issues"]:
        issue.update(status="complete", attempt=1)
    runner.save()
    baseline = runner.store.load().graph.snapshot_id

    async def unavailable(self, texts):
        raise RuntimeError("external embedding service unavailable")

    monkeypatch.setattr(OpenAIEmbeddingBackend, "embed", unavailable)
    with pytest.raises(RuntimeError):
        await runner.finish_interval(0, 3)
    assert runner.state["completed_through"] == 0
    assert runner.state["cycle_base_head"] == baseline
    offline_embeddings(monkeypatch)
    assessments = []

    async def propose(*args, **kwargs):
        assessments.append(kwargs["base_snapshot_id"])
        return {"status": "skip"}

    monkeypatch.setattr(consolidation, "propose_merge", propose)
    restarted = reopen(runner, solver_callback=forbidden_solver)
    from evograph.runtime.budgets import StageBudgetExhausted

    with pytest.raises(StageBudgetExhausted):
        await restarted.run(resume=True)
    assert assessments == []
    assert restarted.state["cycle_base_head"] == baseline
    assert restarted.state["head"] == baseline


@pytest.mark.parametrize(
    "count,expected",
    [
        (99, [(0, 99)]),
        (100, [(0, 100)]),
        (101, [(0, 100), (100, 101)]),
        (200, [(0, 100), (100, 200)]),
    ],
)
def test_hundred_instance_intervals_preserve_partial_tail(tmp_path, count, expected):
    runner = make_runner(tmp_path, count=count, interval=100)
    assert list(runner.intervals()) == expected


@pytest.mark.parametrize("count,completed", [(2, 0), (4, 3)])
async def test_finished_tail_recovers_without_creating_a_cycle(
    tmp_path, monkeypatch, count, completed
):
    runner = make_runner(tmp_path, count=count, interval=3)
    add_candidate_family(runner)
    await runner.initialize()
    for issue in runner.state["issues"]:
        issue.update(status="failed", attempt=1)
    runner.state.update(completed_through=completed, status="interrupted")
    runner.save()

    async def forbidden_assessment(*args, **kwargs):
        pytest.fail("a partial final interval must not start aggregation")

    monkeypatch.setattr(OpenAIEmbeddingBackend, "embed", forbidden_assessment)
    for _ in range(2):
        restarted = reopen(runner, solver_callback=forbidden_solver)
        await restarted.run(resume=True)
        assert restarted.state["completed_through"] == count
        assert restarted.state["status"] == "complete_with_failures"


@pytest.mark.parametrize("count,completed", [(99, 0), (101, 100)])
def test_resume_rejects_consolidation_baseline_for_partial_interval(count, completed):
    state = journal(count)
    for issue in state["issues"]:
        issue["status"] = "failed"
    state.update(completed_through=completed, cycle_base_head=state["head"])
    with pytest.raises(ValueError):
        validate(state, interval=100)


async def test_interval_cannot_skip_predecessor_or_finish_running_work(tmp_path):
    runner = make_runner(tmp_path, count=5)
    await runner.initialize()
    with pytest.raises(ValueError):
        await runner.finish_interval(3, 5)
    with pytest.raises(ValueError):
        await runner.finish_interval(0, 2)
    with pytest.raises(learning.InterruptedLearningError):
        await runner.finish_interval(0, 3)


async def test_scored_interruption_does_not_reenter_solver(tmp_path):
    runner = make_runner(tmp_path, count=1, enabled=False)
    await runner.initialize()
    start_issues(runner, 0)
    path = save_native_result(runner)
    saved = path.read_bytes()
    restarted = reopen(runner, solver_callback=forbidden_solver)
    await restarted.run(resume=True)
    issue = restarted.state["issues"][0]
    assert issue["status"] == "failed"
    assert issue["error_type"] == "InterruptedLearningError"
    assert issue["attempt"] == 1 and path.read_bytes() == saved


@pytest.mark.parametrize("variant", ["full", "vanilla"])
@pytest.mark.parametrize("reward", [0, 0.75])
async def test_inference_only_recovers_scoring_without_inventing_learning_failure(
    tmp_path, variant, reward
):
    runner = make_runner(
        tmp_path, count=1, enabled=False, maintenance=False, variant=variant
    )
    await runner.initialize()
    calls = []
    scored = []

    async def interrupted_after_score(run, **kwargs):
        calls.append(run)
        assert kwargs["maintenance_handler"] is None
        scored.append(save_native_result(runner, reward=reward))
        raise asyncio.CancelledError("after durable score")

    runner.solver_callback = interrupted_after_score
    with pytest.raises(asyncio.CancelledError):
        await runner.execute(0)
    original = scored[0].read_bytes()
    for _ in range(2):
        runner = reopen(runner, solver_callback=forbidden_solver)
        await runner.run(resume=True)
        assert runner.state["issues"][0]["status"] == "complete"
        assert runner.state["issues"][0].get("error_type") is None
        assert scored[0].read_bytes() == original
    assert len(calls) == 1


async def test_repeated_resume_cannot_add_attempts_after_unknown_execution(tmp_path):
    calls = []

    async def interrupted(run, **kwargs):
        calls.append(run)
        raise asyncio.CancelledError("execution outcome unknown")

    runner = make_runner(
        tmp_path, count=1, enabled=False, maintenance=False, solver_callback=interrupted
    )
    await runner.initialize()
    limit = runner.config.retries.max_retries + 1
    for _ in range(limit):
        with pytest.raises(asyncio.CancelledError):
            await runner.execute(0)
        runner = reopen(runner, solver_callback=interrupted)
        await runner.initialize(resume=True)
    for _ in range(2):
        runner = reopen(runner, solver_callback=forbidden_solver)
        await runner.run(resume=True)
        assert runner.state["issues"][0]["status"] == "failed"
        assert runner.state["issues"][0]["error_type"] == "TrialAttemptsExhausted"
        assert runner.state["issues"][0].get("attempt_limit", limit) == limit
    assert len(calls) == limit


@pytest.mark.parametrize("variant", ["full", "no_evolution_relation"])
async def test_recovery_accounts_for_a_then_b_without_rewinding_current_bank(
    tmp_path, monkeypatch, variant
):
    runner = make_runner(tmp_path, count=2, enabled=False, variant=variant)
    await runner.initialize()
    start_issues(runner, 0, 1)
    scored = [save_native_result(runner, index) for index in range(2)]
    original_results = [path.read_bytes() for path in scored]
    first, _ = publish(runner, 0, content=b"publication A")
    checkpoint = runner.root / "stream-job.json"
    prior_checkpoint = checkpoint.read_bytes()
    write = learning.atomic_write

    def unavailable_checkpoint(path, data):
        if path == checkpoint:
            raise OSError("controlled checkpoint storage failure")
        return write(path, data)

    with monkeypatch.context() as failure:
        failure.setattr(learning, "atomic_write", unavailable_checkpoint)
        with pytest.raises(OSError):
            runner.record(0, first)
    assert checkpoint.read_bytes() == prior_checkpoint
    assert bank_writer(runner.store).committed_publications().receipts == (first,)
    second, _ = publish(runner, 1, content=b"publication B")
    assert first.commit.snapshot_id != second.commit.snapshot_id
    before = bank_writer(runner.store).committed_publications()
    for attempt in range(2):
        restarted = reopen(runner, solver_callback=forbidden_solver)
        result = await restarted.run(resume=True)
        assert result["head"] == second.commit.snapshot_id
        assert result["completed_issues"] == 2
        assert result["completed_maintenance_rounds"] == 2
        assert restarted.state["completed_receipts"] == [
            first.commit.commit_id,
            second.commit.commit_id,
        ]
        assert restarted.state["maintenance_order"] == [0, 1]
        assert bank_writer(restarted.store).committed_publications() == before
        assert (
            read_current_resource(restarted, tmp_path / f"current-{attempt}")
            == b"publication B"
        )
    assert [path.read_bytes() for path in scored] == original_results


@pytest.mark.parametrize("variant", ["full", "no_evolution_relation"])
async def test_noops_and_duplicate_delivery_are_accounted_once_in_publication_order(
    tmp_path, variant
):
    runner = make_runner(tmp_path, count=3, enabled=False, variant=variant)
    await runner.initialize()
    start_issues(runner, 0, 1, 2)
    first, work = publish(runner, 2, content=None)
    duplicate = bank_writer(runner.store).maintenance(
        runner.operation(2), work, invoked_node_ids=()
    )
    middle, _ = publish(runner, 0, content=b"changed")
    last, _ = publish(runner, 1, content=None)
    assert first == duplicate
    assert first.commit.status == last.commit.status == "noop"
    assert last.commit.snapshot_id == middle.commit.snapshot_id
    expected = [first.commit.commit_id, middle.commit.commit_id, last.commit.commit_id]
    for _ in range(2):
        restarted = reopen(runner, solver_callback=forbidden_solver)
        await restarted.run(resume=True)
        assert restarted.state["completed_receipts"] == expected
        assert restarted.state["maintenance_order"] == [2, 0, 1]
        assert restarted.state["publication_cursor"] == last.publication_id
        assert len(bank_writer(restarted.store).committed_publications().receipts) == 3


@pytest.mark.parametrize("variant", ["full", "no_evolution_relation"])
async def test_initialization_pins_preexisting_noop_without_counting_it_as_job_work(
    tmp_path, variant
):
    runner = make_runner(tmp_path, count=1, enabled=False, variant=variant)
    earlier = OperationIdentity(
        job_id="earlier-job",
        rollout_id="earlier-rollout",
        maintenance_round_id="earlier-round",
        operation_id="edit-bank",
    )
    baseline, _ = publish(runner, 0, content=None, operation=earlier)
    await runner.initialize()
    assert runner.state["initial_head"] == baseline.commit.snapshot_id
    assert runner.state["publication_cursor"] == baseline.publication_id
    assert runner.state["completed_receipts"] == []
    start_issues(runner, 0)
    current, _ = publish(runner, 0, content=b"this job's publication")
    restarted = reopen(runner, solver_callback=forbidden_solver)
    await restarted.run(resume=True)
    assert restarted.state["completed_receipts"] == [current.commit.commit_id]
    assert restarted.state["publication_cursor"] == current.publication_id


async def test_real_merge_advances_job_cursor_and_is_not_replayed_on_resume(
    tmp_path, monkeypatch
):
    runner = make_runner(tmp_path, count=3, interval=3)
    baseline = add_candidate_family(runner)
    offline_embeddings(monkeypatch)
    assessments = []

    async def solve(run, **kwargs):
        return {
            "error_type": None,
            "maintenance_skip_reason": "extraction_output_missing",
        }

    async def propose(*args, **kwargs):
        assessments.append(kwargs["sources"])
        output = package(kwargs["archive"] / "merged-output")
        captured = runner.store.packages.ingest(output)
        return {
            "status": "merge",
            "merges": [
                {
                    "sources": list(kwargs["sources"]),
                    "path": str(output),
                    "package_digest": captured.package_digest,
                }
            ],
        }

    runner.solver_callback = solve
    monkeypatch.setattr(consolidation, "propose_merge", propose)
    result = await runner.run()
    publications = bank_writer(runner.store).committed_publications()
    assert len(assessments) == 1
    assert publications.receipts[-1].commit.kind == "consolidation"
    assert publications.head != baseline.commit.snapshot_id
    assert (
        runner.state["publication_cursor"] == publications.receipts[-1].publication_id
    )
    assert result["completed_maintenance_rounds"] == 0
    assert len(runner.store.load().active_by_skill_id) == 1
    restarted = reopen(runner, solver_callback=forbidden_solver)
    assert await restarted.run(resume=True) == result
    assert len(assessments) == 1
    assert bank_writer(restarted.store).committed_publications() == publications


@pytest.mark.parametrize("unexpected", ["external", "unstarted"])
@pytest.mark.parametrize("content", [b"unknown B", None], ids=["changed", "noop"])
@pytest.mark.parametrize("variant", ["full", "no_evolution_relation"])
async def test_unknown_publication_is_rejected_without_rewriting_bank_or_job(
    tmp_path, unexpected, content, variant
):
    runner = make_runner(tmp_path, count=2, enabled=False, variant=variant)
    await runner.initialize()
    start_issues(runner, 0)
    publish(runner, 0, content=b"known A")
    operation = runner.operation(1)
    if unexpected == "external":
        operation = operation.model_copy(update={"job_id": "another-job"})
    publish(runner, 1, content=content, operation=operation)
    before_bank = bank_writer(runner.store).committed_publications()
    before_job = copy.deepcopy(runner.state)
    restarted = reopen(runner, solver_callback=forbidden_solver)
    with pytest.raises(PublicationConflict):
        await restarted.initialize(resume=True)
    assert restarted.state == before_job
    assert bank_writer(restarted.store).committed_publications() == before_bank
    assert read_current_resource(restarted, tmp_path / "current") == (
        content if content is not None else b"known A"
    )


@pytest.mark.parametrize("artifact", ["extraction", "editing", "scored"])
@pytest.mark.parametrize("error_type", ["TransportError", "ResourceCleanupError"])
async def test_explicit_infrastructure_retry_never_reopens_learning_or_scored_trial(
    tmp_path, artifact, error_type
):
    runner = make_runner(tmp_path, count=1, enabled=False)
    await runner.initialize()
    runner.state["issues"][0].update(status="failed", attempt=1, error_type=error_type)
    root = runner.run_config(0, 1).output_dir
    if artifact == "scored":
        save_native_result(runner)
    else:
        (root / artifact).mkdir(parents=True)
    runner.save()
    restarted = reopen(runner, solver_callback=forbidden_solver)
    await restarted.run(resume=True, retry_failed_infrastructure=True)
    assert restarted.state["issues"][0]["status"] == "failed"
    assert restarted.state["issues"][0]["attempt"] == 1


@pytest.mark.parametrize(
    "error_type,attempt", [("TransportError", 1), ("ResourceCleanupError", 3)]
)
async def test_explicit_retry_reopens_only_unscored_infrastructure_and_resets_unbarriered_progress(
    tmp_path, error_type, attempt
):
    runner = make_runner(tmp_path, count=1, enabled=False)
    await runner.initialize()
    runner.state["issues"][0].update(
        status="failed", attempt=attempt, error_type=error_type
    )
    runner.state.update(completed_through=1, status="complete_with_failures")
    runner.save()
    restarted = reopen(runner)
    await restarted.initialize(resume=True, retry_failed_infrastructure=True)
    assert restarted.state["issues"][0]["status"] == "pending"
    assert (
        restarted.state["issues"][0]["attempt_limit"]
        == attempt + runner.config.retries.max_retries + 1
    )
    assert restarted.state["completed_through"] == 0
    grants = restarted.state["issues"][0]["budget_authorizations"]
    assert len(grants) == 1
    assert grants[0]["reason"] == "explicit_retry_failed_infrastructure"
    assert grants[0]["after_attempt"] == attempt
    assert grants[0]["new_limit"] == restarted.state["issues"][0]["attempt_limit"]
    again = reopen(restarted)
    await again.initialize(resume=True, retry_failed_infrastructure=True)
    assert again.state["issues"][0]["budget_authorizations"] == grants


async def test_cancellation_finishes_cleanup_before_slot_can_reopen(tmp_path):
    from evograph.integrations.harbor.queue import CoordinatorQueue

    cleanup, started, cleaning, second_started = (asyncio.Event() for _ in range(4))
    admitted = []
    runner = make_runner(
        tmp_path, count=2, enabled=False, maintenance=False, concurrency=1
    )
    await runner.initialize()

    async def solve(run, **kwargs):
        index = run_index(runner, run)
        admitted.append(index)
        if index == 0:
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await cleanup.wait()
        else:
            second_started.set()
        return {"error_type": None}

    runner.solver_callback = solve
    queue = CoordinatorQueue(runner)
    first = asyncio.create_task(queue.submit_index(0))
    await asyncio.wait_for(started.wait(), 2)
    second = asyncio.create_task(queue.submit_index(1))
    first.cancel()
    await asyncio.wait_for(cleaning.wait(), 2)
    assert not second_started.is_set()
    assert admitted == [0]
    cleanup.set()
    results = await asyncio.wait_for(
        asyncio.gather(first, second, return_exceptions=True), 3
    )
    assert isinstance(results[0], asyncio.CancelledError)
    assert admitted == [0, 1]


async def test_exception_after_durable_evaluation_does_not_retry_before_learning_archive(
    tmp_path,
):
    runner = make_runner(tmp_path, count=1, enabled=False, maintenance=False)
    calls = []

    async def solve(run, **kwargs):
        calls.append(run)
        save_native_result(runner, reward=0.5)
        raise RuntimeError("post-evaluation artifact export failed")

    runner.solver_callback = solve
    await runner.run()
    assert len(calls) == 1
    assert runner.state["issues"][0]["status"] == "failed"
    assert runner.state["issues"][0]["attempt"] == 1


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s["issues"][0].update(status="running"),
        lambda s: s["issues"][0].update(attempt=3, attempt_limit=2),
        lambda s: s["issues"][0].update(count=1),
        lambda s: s["issues"][0].update(head="unaccounted"),
    ],
)
def test_issue_progress_cannot_invent_attempts_or_partial_receipts(change):
    state = journal()
    change(state)
    with pytest.raises(ValueError):
        StreamingJobState.model_validate(state)


async def test_single_trial_cleanup_timeout_does_not_abort_job(tmp_path, monkeypatch):
    import json
    from evograph.application import learning
    from evograph.integrations.harbor import resources

    monkeypatch.setattr(learning, "RESOURCE_RECOVERY_RETRY_BACKOFF_SEC", 0.0)
    runner = make_runner(tmp_path, count=2, enabled=False, maintenance=False)
    calls = []

    async def solve(run, **kwargs):
        calls.append(run.output_dir)
        return {"rewards": {"reward": 1.0}}

    runner.solver_callback = solve
    original_recover = resources.ResourceRegistry.recover
    fail_scope = runner.run_config(0, 1).output_dir.resolve()
    recover_attempts = 0

    async def flaky_recover(self, scope=None, *, recursive=False):
        nonlocal recover_attempts
        if scope is not None and scope.resolve() == fail_scope:
            recover_attempts += 1
            raise TimeoutError("docker network ls timed out")
        return await original_recover(self, scope, recursive=recursive)

    monkeypatch.setattr(resources.ResourceRegistry, "recover", flaky_recover)
    await runner.run()
    assert recover_attempts == 2
    assert runner.state["issues"][0]["status"] == "failed"
    assert runner.state["issues"][0]["error_type"] == "ResourceCleanupError"
    failure_json = json.loads(
        (runner.run_config(0, 1).output_dir / "failure.json").read_text()
    )
    assert "TimeoutError" in failure_json["exception_message"]
    assert runner.state["issues"][1]["status"] == "complete"
    assert runner.state["status"] == "complete_with_failures"
    assert runner.retryable_infrastructure_failure(0) is True


async def test_repository_waiters_do_not_occupy_worker_slots(tmp_path):
    started = []
    peer = asyncio.Event()

    async def solve(run, **kwargs):
        index = run_index(runner, run)
        started.append(index)
        if index == 0:
            await peer.wait()
            assert started == [0, 2]
        elif index == 2:
            peer.set()
        return {"error_type": None}

    runner = make_runner(
        tmp_path,
        count=3,
        concurrency=2,
        enabled=False,
        maintenance=False,
        repositories=("Owner/Repo.git", "owner/repo", "owner/other"),
        solver_callback=solve,
    )
    await asyncio.wait_for(runner.run(), 5)
    assert started == [0, 2, 1]
