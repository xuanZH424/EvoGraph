import asyncio
import json

import pytest
from evograph.knowledge.bank import bank_writer

from evograph.application.publication import PublicationCoordinator, PublicationPlan
from evograph.knowledge.commit import EvolutionWriter
from evograph.knowledge.diff import diff_workspace
from evograph.knowledge.import_bank import InitialSkill, initialize_isolated
from evograph.knowledge.snapshots import SnapshotStore
from tests.unit.evograph.publication_support import operation, proposal
from tests.unit.evograph.knowledge_support import experiences, package

pytestmark = pytest.mark.unit


def setup_bank(tmp_path):
    store = SnapshotStore(tmp_path / "bank")
    snapshot = initialize_isolated(
        store,
        [
            InitialSkill(skill_id=name, objective=name, source=package(tmp_path / name))
            for name in ("A", "B", "C", "D")
        ],
    )
    return store, snapshot


def edit(work, skill, text):
    (work.root / "output" / skill / "change.txt").write_text(text)


def test_plan_distinguishes_conflict_identical_disjoint_and_creation(tmp_path):
    store, snapshot = setup_bank(tmp_path)
    late = proposal(snapshot, tmp_path / "late/workspace", ("A@1", "B@1", "C@1", "D@1"))
    first = proposal(
        snapshot, tmp_path / "first/workspace", ("A@1", "B@1", "C@1", "D@1")
    )
    edit(first, "A", "other")
    edit(first, "B", "same")
    EvolutionWriter(store).maintenance(operation("first"), first, invoked_node_ids=())
    edit(late, "A", "mine")
    edit(late, "B", "same")
    edit(late, "C", "mine")
    package(late.root / "output/new")
    delta = diff_workspace(store.packages, late)
    latest = store.load()
    before = latest.graph.model_dump_json()
    plan = PublicationPlan.build(late.manifest, delta, latest)
    assert {item.package_key: item.action for item in plan.changes} == {
        "A": "conflict",
        "B": "identical",
        "C": "update",
        "D": "unchanged",
        "new": "create",
    }
    assert dict(plan.successors) == {
        "A@1": "A@2",
        "B@1": "B@2",
        "C@1": "C@1",
        "D@1": "D@1",
    }
    assert latest.graph.model_dump_json() == before
    assert plan == PublicationPlan.build(late.manifest, delta, latest)


@pytest.mark.parametrize(
    "result", ["complete", "missing", "extra", "invalid_scope", "failure"]
)
async def test_whole_proposal_requires_all_conflict_outputs(tmp_path, result):
    store, snapshot = setup_bank(tmp_path)
    first = proposal(
        snapshot, tmp_path / "first/workspace", ("A@1", "B@1", "C@1", "D@1")
    )
    late = proposal(snapshot, tmp_path / "late/workspace", ("A@1", "B@1", "C@1", "D@1"))
    for skill in ("A", "B"):
        edit(first, skill, "published")
        edit(late, skill, "proposed")
    edit(late, "C", "disjoint")
    package(late.root / "output/new")
    EvolutionWriter(store).maintenance(operation("first"), first, invoked_node_ids=())
    head = store.head()
    batches = []

    class Resolver:
        async def resolve(self, conflicts, archive):
            batches.append(conflicts)
            assert {item.skill_id for item in conflicts} == {"A", "B"}
            assert store.head() == head
            if result == "failure":
                raise RuntimeError("model unavailable")
            outputs = {item.skill_id: item.proposed for item in conflicts}
            if result == "missing":
                outputs.pop("B")
            if result == "extra":
                outputs["unknown"] = outputs["A"]
            if result == "invalid_scope":
                outputs["B"] = package(tmp_path / "wrong", scope="another/repo")
            return outputs

    coordinator = PublicationCoordinator(store, Resolver(), asyncio.Lock())
    if result == "complete":
        receipt = await coordinator.publish(
            operation("late"), late, experiences=experiences(), invoked_node_ids=()
        )
        assert (
            len(
                bank_writer(store)
                .receipt(receipt.operation, receipt.request_digest)
                .commit.new_versions
            )
            == 4
        )
        assert {"A@3", "B@3", "C@2", "D@1"} <= set(
            store.load().active_by_skill_id.values()
        )
    else:
        with pytest.raises((RuntimeError, ValueError)):
            await coordinator.publish(
                operation("late"), late, experiences=experiences(), invoked_node_ids=()
            )
        assert store.head() == head
        assert EvolutionWriter(store).recover(operation("late")) is None
    assert len(batches) == 1
    assert (late.root / "output/A/change.txt").read_text() == "proposed"


async def test_merge_holds_publication_lock_but_does_not_block_editing(tmp_path):
    store, snapshot = setup_bank(tmp_path)
    first = proposal(
        snapshot, tmp_path / "first/workspace", ("A@1", "B@1", "C@1", "D@1")
    )
    late = proposal(snapshot, tmp_path / "late/workspace", ("A@1", "B@1", "C@1", "D@1"))
    third = proposal(
        snapshot, tmp_path / "third/workspace", ("A@1", "B@1", "C@1", "D@1")
    )
    edit(first, "A", "first")
    edit(late, "A", "late")
    EvolutionWriter(store).maintenance(operation("first"), first, invoked_node_ids=())
    entered, release = asyncio.Event(), asyncio.Event()
    lock = asyncio.Lock()

    class Resolver:
        async def resolve(self, conflicts, archive):
            assert lock.locked()
            entered.set()
            await release.wait()
            return {item.skill_id: item.proposed for item in conflicts}

    coordinator = PublicationCoordinator(store, Resolver(), lock)
    task = asyncio.create_task(
        coordinator.publish(
            operation("late"), late, experiences=experiences(), invoked_node_ids=()
        )
    )
    await asyncio.wait_for(entered.wait(), 5)
    edit(third, "D", "third")
    waiting = asyncio.create_task(
        coordinator.publish(
            operation("third"), third, experiences=experiences(), invoked_node_ids=()
        )
    )
    await asyncio.sleep(0)
    assert not waiting.done()
    assert store.load().active_by_skill_id["D"] == "D@1"
    release.set()
    await asyncio.wait_for(asyncio.gather(task, waiting), 5)
    assert store.load().active_by_skill_id["A"] == "A@3"
    assert store.load().active_by_skill_id["D"] == "D@2"
    assert not lock.locked()


async def test_cancellation_during_merge_leaves_no_commit_and_releases_lock(tmp_path):
    store, snapshot = setup_bank(tmp_path)
    first = proposal(
        snapshot, tmp_path / "first/workspace", ("A@1", "B@1", "C@1", "D@1")
    )
    late = proposal(snapshot, tmp_path / "late/workspace", ("A@1", "B@1", "C@1", "D@1"))
    edit(first, "A", "first")
    edit(late, "A", "late")
    EvolutionWriter(store).maintenance(operation("first"), first, invoked_node_ids=())
    head = store.head()
    entered = asyncio.Event()
    lock = asyncio.Lock()

    class Resolver:
        async def resolve(self, conflicts, archive):
            entered.set()
            await asyncio.Event().wait()

    coordinator = PublicationCoordinator(store, Resolver(), lock)
    task = asyncio.create_task(
        coordinator.publish(
            operation("late"), late, experiences=experiences(), invoked_node_ids=()
        )
    )
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.head() == head
    assert not lock.locked()
    assert EvolutionWriter(store).recover(operation("late")) is None


def test_conflict_retry_policy_preserves_legacy_serialization():
    from evograph.runtime.retries import RetryConfig

    legacy = RetryConfig(consolidation_attempts=7)
    assert legacy.effective_conflict_attempts == 7
    assert "conflict_attempts" not in legacy.model_dump(mode="json")
    independent = RetryConfig(consolidation_attempts=7, conflict_attempts=2)
    assert independent.effective_conflict_attempts == 2
    assert independent.consolidation_attempts == 7
    assert RetryConfig.model_validate_json(independent.model_dump_json()) == independent


@pytest.mark.parametrize("variant", ["full", "no_evolution_relation"])
async def test_conflict_workspace_limits_revision_access_by_variant(tmp_path, variant):
    from evograph.knowledge.packages import PackageStore
    from evograph.runtime.conflicts import _write_conflict_inputs

    store, snapshot = setup_bank(tmp_path)
    late = proposal(snapshot, tmp_path / "late/workspace", ("A@1",), variant)
    edit(late, "A", "proposed")
    for number, text in enumerate(("intermediate", "current"), start=1):
        work = proposal(store.load(), tmp_path / text, (f"A@{number}",), variant)
        edit(work, "A", text)
        EvolutionWriter(store).maintenance(operation(text), work, invoked_node_ids=())

    class Resolver:
        async def resolve(self, conflicts, archive):
            tree = archive / "workspace"
            inputs = tree / "input"
            inputs.mkdir(parents=True)
            _write_conflict_inputs(
                tree,
                PackageStore(archive / "packages"),
                conflicts,
                include_history=variant == "full",
            )
            (entry,) = json.loads((inputs / "conflicts.json").read_text())["conflicts"]
            paths = {p.name for p in (inputs / "A").iterdir()}
            if variant == "full":
                assert entry["history"] == ["A@1", "A@2", "A@3"]
                assert paths == {"A@1", "A@2", "A@3", "proposal"}
            else:
                assert entry == {
                    "skill_id": "A",
                    "base_version": "base",
                    "current_version": "current",
                    "proposal": "proposal",
                }
                assert paths == {"base", "current", "proposal"}
                assert not (inputs / "A/base/change.txt").exists()
                assert (inputs / "A/current/change.txt").read_text() == "current"
                assert (inputs / "A/proposal/change.txt").read_text() == "proposed"
            return {"A": conflicts[0].proposed}

    coordinator = PublicationCoordinator(store, Resolver(), asyncio.Lock())
    await coordinator.publish(
        operation("late"), late, experiences=experiences(), invoked_node_ids=()
    )
    assert store.load().active_by_skill_id["A"] == "A@4"
