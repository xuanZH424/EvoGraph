import json
from types import SimpleNamespace

import pytest

from evograph.configuration import EvoGraphConfig
from evograph.graph.consolidation import candidate_groups
from evograph.knowledge.commit import EvolutionWriter
from evograph.runtime import consolidation as service
from evograph.runtime.retries import RetryConfig
from tests.unit.evograph.knowledge_support import (
    change_resource,
    operation,
    package,
    setup,
)


def cycle_fixture(tmp_path, monkeypatch, decision="merge"):
    store, snapshot, _, work = setup(tmp_path, selected=("A@1", "B@1"))
    change_resource(work, "B")
    EvolutionWriter(store).maintenance(operation(), work, invoked_node_ids=("A@1",))
    snapshot = store.load()
    model = SimpleNamespace(model_dump=lambda **kwargs: {"model": "offline"})
    config = SimpleNamespace(
        bank=store.root, method_config=EvoGraphConfig(), model=model, installation=model
    )
    candidates = candidate_groups(
        snapshot.graph, {"A@1": (1.0, 0.0), "B@2": (1.0, 0.0)}
    )
    assert len(candidates) == 1
    calls = []

    async def build(*args):
        candidate = candidates[0]
        return [
            dict(
                candidate=candidate.model_dump(mode="json"),
                context={"sources": list(candidate.sources)},
                key="assessment",
            )
        ]

    async def propose(config, policy, *, archive, sources, **kwargs):
        calls.append(tuple(sources))
        if decision != "merge":
            return {"status": decision}
        output = package(archive / "output")
        manifest = store.packages.ingest(output)
        return dict(
            status="merge",
            merges=[
                dict(
                    sources=list(sources),
                    path=str(output),
                    package_digest=manifest.package_digest,
                )
            ],
        )

    async def cleanup(*args):
        pass

    monkeypatch.setattr(service, "build_candidates", build)
    monkeypatch.setattr(service, "propose_merge", propose)
    monkeypatch.setattr(service, "cleanup_abandoned", cleanup)
    kwargs = dict(
        cycle_id="cycle",
        job_id="job",
        rollout_id="rollout",
        maintenance_round_id="round",
        base_snapshot_id=snapshot.graph.snapshot_id,
    )
    return store, snapshot, config, calls, kwargs


async def test_frozen_candidate_cycle_commits_once_and_reuses_sealed_decision(
    tmp_path, monkeypatch
):
    store, original, config, calls, kwargs = cycle_fixture(tmp_path, monkeypatch)
    root = tmp_path / "cycle"
    result = await service.run_cycle(config, RetryConfig(delay_sec=0), root, **kwargs)
    assert result["status"] == "complete"
    assert result["consumed"] == ["A@1", "B@2"]
    assert len(store.load().active_by_skill_id) == 1
    first = store.load().graph
    resumed = await service.run_cycle(config, RetryConfig(delay_sec=0), root, **kwargs)
    assert resumed == result and calls == [("A@1", "B@2")]
    assert store.load().graph == first


async def test_cycle_recovers_receipt_after_commit_before_cycle_checkpoint(
    tmp_path, monkeypatch
):
    store, original, config, calls, kwargs = cycle_fixture(tmp_path, monkeypatch)
    root = tmp_path / "cycle"
    write = service.atomic_write
    interrupted = False

    def power_loss(path, data):
        nonlocal interrupted
        if (
            path.name == "cycle.json"
            and json.loads(data)["consumed"]
            and not interrupted
        ):
            interrupted = True
            raise RuntimeError("lost cycle checkpoint")
        return write(path, data)

    monkeypatch.setattr(service, "atomic_write", power_loss)
    with pytest.raises(RuntimeError, match="checkpoint"):
        await service.run_cycle(config, RetryConfig(delay_sec=0), root, **kwargs)
    published = store.load().graph
    assert published.snapshot_id != original.graph.snapshot_id
    recovered = await service.run_cycle(
        config, RetryConfig(delay_sec=0), root, **kwargs
    )
    assert (
        recovered["status"] == "complete" and recovered["head"] == published.snapshot_id
    )
    assert calls == [("A@1", "B@2")] and store.load().graph == published


@pytest.mark.parametrize("decision", ["skip", "error"])
async def test_nonmerge_decisions_preserve_bank_and_distinguish_future_retry(
    tmp_path, monkeypatch, decision
):
    store, original, config, calls, kwargs = cycle_fixture(
        tmp_path, monkeypatch, decision
    )
    result = await service.run_cycle(
        config, RetryConfig(delay_sec=0), tmp_path / "cycle", **kwargs
    )
    ledger = json.loads((tmp_path / "aggregation-queue.json").read_bytes())
    assert store.load().graph == original.graph
    assert result["status"] == "complete" and not result["consumed"]
    assert bool(ledger["pending"]) == (decision == "error")
    assert bool(ledger["checked"]) == (decision == "skip")


async def test_changed_cycle_identity_is_rejected_before_any_further_publication(
    tmp_path, monkeypatch
):
    store, original, config, calls, kwargs = cycle_fixture(tmp_path, monkeypatch)
    root = tmp_path / "cycle"
    await service.run_cycle(config, RetryConfig(delay_sec=0), root, **kwargs)
    before = store.load().graph
    changed = dict(kwargs, base_snapshot_id="different")
    with pytest.raises(ValueError, match="identity"):
        await service.run_cycle(config, RetryConfig(delay_sec=0), root, **changed)
    assert store.load().graph == before and len(calls) == 1


@pytest.mark.parametrize("count", [0, -1, True, 1.5])
def test_resource_budget_rejects_invalid_admission_counts(count):
    with pytest.raises(ValueError):
        service.AggregationResources(concurrency=count)


@pytest.mark.parametrize("limit", [1, 2])
async def test_restart_consumes_interrupted_assessment_and_uses_only_remaining_budget(
    tmp_path, monkeypatch, limit
):
    import asyncio

    store, original, config, calls, kwargs = cycle_fixture(tmp_path, monkeypatch)
    root = tmp_path / "cycle"
    starts = []
    policy = RetryConfig(delay_sec=0, consolidation_attempts=limit)
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait_for_cancellation(*args, **kwargs):
        starts.append(kwargs["archive"])
        entered.set()
        await release.wait()
        return {"status": "skip"}

    monkeypatch.setattr(service, "propose_merge", wait_for_cancellation)
    task = asyncio.create_task(service.run_cycle(config, policy, root, **kwargs))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel("host interrupted")
    with pytest.raises(asyncio.CancelledError):
        await task
    budget_path = root / "candidate-000000/budget.json"
    before = json.loads(budget_path.read_bytes())
    assert len(before["attempts"]) == 1
    assert before["attempts"][0]["status"] == "cancelled"
    release.set()
    result = await service.run_cycle(config, policy, root, **kwargs)
    assert len(starts) == limit
    assert result["results"][0]["status"] == ("skip" if limit == 2 else "error")
    after = json.loads(budget_path.read_bytes())
    assert len(after["attempts"]) == limit
    assert len({a["invocation_id"] for a in after["attempts"]}) == limit
    assert store.load().graph == original.graph
    await service.run_cycle(config, policy, root, **kwargs)
    assert len(starts) == limit


@pytest.mark.parametrize("failure", ["storage", "cancel", "summary"])
@pytest.mark.parametrize("limit", [1, 2])
async def test_sealed_decision_prevents_reexecution_when_budget_completion_fails(
    tmp_path, monkeypatch, failure, limit
):
    import asyncio

    from evograph.runtime import budgets

    store, original, config, calls, kwargs = cycle_fixture(
        tmp_path, monkeypatch, "skip"
    )
    write = budgets.atomic_write
    injected = False
    cancellation = asyncio.CancelledError("completion interrupted")

    def fail_completion(path, data):
        nonlocal injected
        value = json.loads(data)
        if (
            value.get("stage") == "consolidation"
            and value["attempts"]
            and value["attempts"][-1]["status"] == "complete"
            and not injected
        ):
            injected = True
            assert (path.parent / "attempt-1/proposal.json").is_file()
            if failure == "cancel":
                raise cancellation
            raise OSError("budget completion unavailable")
        return write(path, data)

    def fail_summary(path, data):
        nonlocal injected
        if (
            path.name == "proposal.json"
            and path.parent.name.startswith("candidate-")
            and not injected
        ):
            injected = True
            assert (path.parent / "attempt-1/proposal.json").is_file()
            raise OSError("candidate summary unavailable")
        return write(path, data)

    if failure == "summary":
        monkeypatch.setattr(service, "atomic_write", fail_summary)
    else:
        monkeypatch.setattr(budgets, "atomic_write", fail_completion)
    root = tmp_path / "cycle"
    policy = RetryConfig(consolidation_attempts=limit, delay_sec=0)
    if failure == "cancel":
        task = asyncio.create_task(service.run_cycle(config, policy, root, **kwargs))
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        assert caught.value is cancellation
    else:
        with pytest.raises(ExceptionGroup) as caught:
            await service.run_cycle(config, policy, root, **kwargs)
        assert any(isinstance(e, OSError) for e in caught.value.exceptions)
    assert json.loads((root / "cycle.json").read_bytes())["status"] == "running"
    assert len(calls) == 1
    resumed = await service.run_cycle(config, policy, root, **kwargs)
    assert resumed["results"][0]["status"] == "skip"
    assert len(calls) == 1
    assert store.load().graph == original.graph


async def test_cancelled_assessment_interrupts_cycle_without_sealing_failure(
    tmp_path, monkeypatch
):
    import asyncio

    store, original, config, calls, kwargs = cycle_fixture(tmp_path, monkeypatch)
    cancellation = asyncio.CancelledError("role cancelled")

    async def cancel(*args, **kwargs):
        raise cancellation

    monkeypatch.setattr(service, "propose_merge", cancel)
    root = tmp_path / "cycle"
    task = asyncio.create_task(
        service.run_cycle(config, RetryConfig(delay_sec=0), root, **kwargs)
    )
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert caught.value is cancellation
    assert json.loads((root / "cycle.json").read_bytes())["status"] == "running"
    assert not (root / "candidate-000000/proposal.json").exists()
    assert store.load().graph == original.graph


async def test_no_evolution_relation_consolidates_without_exposing_history(
    tmp_path, monkeypatch
):
    from evograph.knowledge.bank import bank_writer, open_bank
    from evograph.knowledge.import_bank import import_bank
    from evograph.methods.policy import MethodPolicy
    from evograph.runtime import aggregation_planning
    from tests.unit.evograph.publication_support import proposal
    from tests.unit.evograph.test_reuse_pipeline import Embeddings

    variant = "no_evolution_relation"
    source, _, _, work = setup(tmp_path, selected=("A@1", "B@1"))
    change_resource(work, "B")
    EvolutionWriter(source).maintenance(operation(), work, invoked_node_ids=())
    bank = tmp_path / "ablation"
    initial = import_bank(bank, source.root, variant=variant)
    assert initial.graph.edges == source.load().graph.edges
    store = open_bank(bank)
    edit = proposal(initial, tmp_path / "edit", ("A@1", "B@2"), variant)
    assert not edit.manifest.history and not (edit.root / "graph.json").exists()
    change_resource(edit, "A")
    bank_writer(store).maintenance(operation("edit"), edit, invoked_node_ids=("B@2",))
    snapshot = store.load()
    view = MethodPolicy(variant).visible(snapshot.graph, "owner/repo")
    assert set(view.node_ids) == {"A@2", "B@2"} and not view.edges

    method = EvoGraphConfig.model_validate({"method": {"variant": variant}})
    model = SimpleNamespace(model_dump=lambda **kwargs: {"model": "offline"})
    config = SimpleNamespace(
        bank=bank,
        output_dir=tmp_path,
        method_config=method,
        model=model,
        installation=model,
        embedding=SimpleNamespace(batch_size=4),
        embedding_cache=tmp_path / "vectors",
    )
    monkeypatch.setattr(
        aggregation_planning, "make_embedding_backend", lambda *a, **kw: Embeddings()
    )

    unrelated = SimpleNamespace(graph=snapshot.graph.model_copy(update={"edges": ()}))
    (record,) = await aggregation_planning.build_candidates(
        config, unrelated, {"checked": {}}, tmp_path
    )
    assert record["candidate"]["sources"] == ["A@2", "B@2"]

    async def merge(config, policy, *, archive, sources, context, **kwargs):
        assert set(sources) == {"A@2", "B@2"}
        assert context == {
            "sources": ["A@2", "B@2"],
            "scope": "general",
            "package_nodes": ["A@2", "B@2"],
        }
        full_context = aggregation_planning.input_context(snapshot, sources)
        assert set(full_context["package_nodes"]) == {"A@1", "A@2", "B@1", "B@2"}
        assert full_context["edges"]
        output = package(archive / "output")
        return dict(
            status="merge",
            merges=[
                dict(
                    sources=list(sources),
                    path=str(output),
                    package_digest=store.packages.ingest(output).package_digest,
                )
            ],
        )

    monkeypatch.setattr(service, "propose_merge", merge)
    result = await service.run_cycle(
        config,
        RetryConfig(delay_sec=0),
        tmp_path / "cycle",
        cycle_id="cycle",
        job_id="job",
        rollout_id="rollout",
        maintenance_round_id="round",
        base_snapshot_id=snapshot.graph.snapshot_id,
    )
    assert result["status"] == "complete"
    assert set(result["consumed"]) == {"A@2", "B@2"}
    merged = store.audit()
    assert len(merged.active_by_skill_id) == 1
    late = proposal(merged, tmp_path / "late", ("A@2", "B@2"), variant)
    assert len(late.manifest.editable) == 1
    assert not late.manifest.history and not late.manifest.graph.edges
    assert not (late.root / "graph.json").exists()
