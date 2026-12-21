import asyncio
import json

import pytest

from evograph.application import learning
from evograph.reuse.embedding import OpenAIEmbeddingBackend
from evograph.runtime.streaming import StreamingJobRunner
from tests.unit.evograph.job_support import configuration

pytestmark = pytest.mark.unit


def change_method(config, **fields):
    for path in config.runs:
        raw = json.loads(path.read_bytes())
        raw["method_config"]["method"].update(fields)
        if fields.get("maintenance_enabled") is False:
            raw["extraction"] = raw["editing"] = None
        path.write_text(json.dumps(raw))


async def test_same_repository_runs_in_order_while_another_can_start(tmp_path):
    config = configuration(
        tmp_path, count=3, concurrency=2, repositories=("org/a", "org/a", "org/b")
    )
    change_method(config, maintenance_enabled=False)
    started = {}
    finished = set()
    both_running = asyncio.Event()

    async def solve(run, *, rollout_id, **kwargs):
        index = next(
            i
            for i, issue in enumerate(runner.state["issues"])
            if issue["rollout_id"] == rollout_id
        )
        started[index] = finished.copy()
        if 0 in started and 2 in started:
            both_running.set()
        await both_running.wait()
        finished.add(index)
        return {}

    runner = StreamingJobRunner(config, solver_callback=solve)
    result = await asyncio.wait_for(runner.run(), timeout=10)
    assert result["completed_issues"] == 3
    assert not started[0] and not started[2]
    assert 0 in started[1]


async def test_frozen_concurrent_inference_keeps_snapshot_and_never_enters_learning(
    tmp_path,
):
    config = configuration(
        tmp_path, count=3, concurrency=3, repositories=("org/a", "org/b", "org/c")
    )
    change_method(config, maintenance_enabled=False)
    views = []
    simultaneous = asyncio.Event()

    async def solve(run, *, bank_snapshot, maintenance_handler, **kwargs):
        assert maintenance_handler is None
        views.append(bank_snapshot.graph.snapshot_id)
        if len(views) == 3:
            simultaneous.set()
        await asyncio.wait_for(simultaneous.wait(), 5)
        return {}

    runner = StreamingJobRunner(config, solver_callback=solve)
    before = runner.store.head()
    result = await runner.run()
    assert before is not None
    assert views == [before.snapshot_id] * 3
    assert (
        result["completed_issues"] == 3 and result["completed_maintenance_rounds"] == 0
    )
    assert runner.store.head() == before


@pytest.mark.parametrize(
    "concurrency,interval,count", [(2, 3, 7), (10, 3, 7), (1, 2, 5)]
)
async def test_native_slots_and_instance_barriers_preserve_order_after_real_journal_reload(
    tmp_path, monkeypatch, concurrency, interval, count
):
    config = configuration(
        tmp_path,
        count=count,
        concurrency=concurrency,
        repositories=[f"org/repo{i}" for i in range(count)],
    )
    change_method(config, consolidation={"enabled": True, "interval": interval})
    completed, active, trace = set(), set(), []
    peak = 0
    wave_gates = {}
    running_cycle = False
    cycle_overlaps = []

    def index_for(rollout_id):
        return next(
            i
            for i, issue in enumerate(runner.state["issues"])
            if issue["rollout_id"] == rollout_id
        )

    async def solve(run, *, rollout_id, **kwargs):
        nonlocal peak
        index = index_for(rollout_id)
        if running_cycle:
            cycle_overlaps.append(index)
        active.add(index)
        peak = max(peak, len(active))
        trace.append(("solve", index))
        start = index // interval * interval
        wave_start = start + (index - start) // concurrency * concurrency
        wave_end = min(wave_start + concurrency, start + interval, count)
        gate = wave_gates.setdefault(wave_start, asyncio.Event())
        if set(range(wave_start, wave_end)) <= active:
            gate.set()
        try:
            await asyncio.wait_for(gate.wait(), 5)
        finally:
            active.remove(index)
        completed.add(index)
        return {"error_type": "AgentTimeoutError"}

    run_cycle = learning.run_cycle

    async def cycle(run, policy, root, **kwargs):
        nonlocal running_cycle
        end = len(completed)
        assert not active
        assert completed == set(range(end))
        trace.append(("barrier", end))
        running_cycle = True
        try:
            return await run_cycle(run, policy, root, **kwargs)
        finally:
            running_cycle = False

    async def embed(self, texts):
        return tuple((1.0, 0.0) for _ in texts)

    monkeypatch.setattr(learning, "run_cycle", cycle)
    monkeypatch.setattr(OpenAIEmbeddingBackend, "embed", embed)
    runner = StreamingJobRunner(config, solver_callback=solve)
    await runner.run()
    identities = [issue["rollout_id"] for issue in runner.state["issues"]]
    fingerprint = runner.state["fingerprint"]
    original_trace = list(trace)
    restarted = StreamingJobRunner(config, solver_callback=solve)
    await restarted.run(resume=True)
    assert trace == original_trace
    assert not cycle_overlaps
    assert peak == min(interval, concurrency)
    assert [i for event, i in trace if event == "solve"] == list(range(count))
    assert [i for event, i in trace if event == "barrier"] == list(
        range(interval, count + 1, interval)
    )
    assert restarted.state["fingerprint"] == fingerprint
    assert [issue["rollout_id"] for issue in restarted.state["issues"]] == identities


async def test_exhausted_cycle_restart_preserves_baseline_and_blocks_next_instance(
    tmp_path, monkeypatch
):
    config = configuration(tmp_path, count=3, concurrency=2)
    change_method(config, consolidation={"enabled": True, "interval": 2})
    admitted, bases = [], []
    available = False

    async def solve(run, *, rollout_id, **kwargs):
        admitted.append(
            next(
                i
                for i, issue in enumerate(runner.state["issues"])
                if issue["rollout_id"] == rollout_id
            )
        )
        return {"error_type": "AgentTimeoutError"}

    run_cycle = learning.run_cycle

    async def cycle(run, policy, root, **kwargs):
        bases.append(kwargs["base_snapshot_id"])
        if len(bases) == 2:
            assert admitted == [0, 1]
        return await run_cycle(run, policy, root, **kwargs)

    async def embed(self, texts):
        if not available:
            raise RuntimeError("external embedding service unavailable")
        return tuple((1.0, 0.0) for _ in texts)

    monkeypatch.setattr(learning, "run_cycle", cycle)
    monkeypatch.setattr(OpenAIEmbeddingBackend, "embed", embed)
    runner = StreamingJobRunner(config, solver_callback=solve)
    with pytest.raises(RuntimeError):
        await runner.run()
    saved = json.loads((config.job_dir / "stream-job.json").read_bytes())
    assert saved["cycle_base_head"] == bases[0] and saved["completed_through"] == 0
    available = True
    restarted = StreamingJobRunner(config, solver_callback=solve)
    from evograph.runtime.budgets import StageBudgetExhausted

    with pytest.raises(StageBudgetExhausted):
        await restarted.run(resume=True)
    assert admitted == [0, 1]
    assert bases[0] == bases[1]
    assert len(bases) == 2
    assert restarted.state["cycle_base_head"] == bases[0]


async def test_relocated_or_changed_input_cannot_silently_reassign_rollout_identity(
    tmp_path,
):
    config = configuration(tmp_path, count=1, vanilla=True)
    first = StreamingJobRunner(config)
    await first.initialize()
    saved = (config.job_dir / "stream-job.json").read_bytes()
    raw = json.loads(config.runs[0].read_bytes())
    raw["solver_timeout_sec"] += 1
    config.runs[0].write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="inputs changed"):
        await StreamingJobRunner(config).initialize(resume=True)
    assert (config.job_dir / "stream-job.json").read_bytes() == saved
