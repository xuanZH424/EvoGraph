import asyncio

import pytest

from evograph.application.publication import PublicationCoordinator
from evograph.knowledge.commit import EvolutionWriter, maintenance_request_digest
from evograph.knowledge.diff import diff_workspace
from evograph.knowledge.errors import OperationConflict
from evograph.knowledge.import_bank import InitialSkill, initialize_isolated
from evograph.knowledge.snapshots import SnapshotStore
from tests.unit.evograph.knowledge_support import experiences, package
from tests.unit.evograph.publication_support import operation, proposal

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("bank_name", ["skills", "skill_bank", "bank"])
async def test_rebased_request_replays_after_later_publication(tmp_path, bank_name):
    store = SnapshotStore(tmp_path / bank_name)
    initial = initialize_isolated(
        store,
        [
            InitialSkill(skill_id=name, objective=name, source=package(tmp_path / name))
            for name in ("A", "B")
        ],
    )
    first = proposal(initial, tmp_path / "first", ("A@1",))
    late = proposal(initial, tmp_path / "late", ("A@1",))
    (first.root / "output/A/change.txt").write_text("first")
    (late.root / "output/A/change.txt").write_text("late")
    EvolutionWriter(store).maintenance(operation("first"), first, invoked_node_ids=())
    calls = []

    class Resolver:
        async def resolve(self, conflicts, archive):
            calls.append(tuple(c.skill_id for c in conflicts))
            return {c.skill_id: c.proposed for c in conflicts}

    publisher = PublicationCoordinator(store, Resolver(), asyncio.Lock())
    receipt = await publisher.publish(
        operation("late"), late, experiences=experiences(), invoked_node_ids=()
    )
    assert receipt.request_digest == maintenance_request_digest(
        operation("late"), late.manifest, diff_workspace(store.packages, late), ()
    )
    assert receipt.request_digest != receipt.effect_digest
    latest = store.load()
    next_work = proposal(latest, tmp_path / "next", ("B@1",))
    (next_work.root / "output/B/later.txt").write_text("must remain current")
    newer = EvolutionWriter(store).maintenance(
        operation("next"), next_work, invoked_node_ids=()
    )
    reopened = SnapshotStore(store.root)
    publisher = PublicationCoordinator(reopened, Resolver(), asyncio.Lock())
    replay = await publisher.publish(
        operation("late"), late, experiences=experiences(), invoked_node_ids=()
    )
    assert replay == receipt
    assert calls == [("A",)]
    current = reopened.load()
    assert current.graph.snapshot_id == newer.commit.snapshot_id
    current.materialize(current.active_by_skill_id["B"], tmp_path / "read-B")
    assert (tmp_path / "read-B/later.txt").read_text() == "must remain current"
    (late.root / "output/A/change.txt").write_text("different original request")
    with pytest.raises(OperationConflict):
        await publisher.publish(
            operation("late"), late, experiences=experiences(), invoked_node_ids=()
        )
    assert reopened.load().graph.snapshot_id == newer.commit.snapshot_id
    assert calls == [("A",)]


async def test_old_noop_request_remains_queryable_after_a_real_change(tmp_path):
    store = SnapshotStore(tmp_path / "knowledge")
    initial = initialize_isolated(
        store,
        [InitialSkill(skill_id="A", objective="A", source=package(tmp_path / "seed"))],
    )
    work = proposal(initial, tmp_path / "unchanged", ("A@1",))

    class Resolver:
        async def resolve(self, conflicts, archive):
            pytest.fail("an already committed noop must not resolve conflicts")

    publisher = PublicationCoordinator(store, Resolver(), asyncio.Lock())
    receipt = await publisher.publish(
        operation("noop"), work, experiences=experiences(), invoked_node_ids=()
    )
    assert receipt.status == "noop"
    change = proposal(store.load(), tmp_path / "change", ("A@1",))
    (change.root / "output/A/new.txt").write_text("later")
    latest = EvolutionWriter(store).maintenance(
        operation("change"), change, invoked_node_ids=()
    )
    replay = await publisher.publish(
        operation("noop"), work, experiences=experiences(), invoked_node_ids=()
    )
    assert replay == receipt
    published = EvolutionWriter(store).committed_publications()
    assert published.head == latest.commit.snapshot_id
    assert [r.publication_id for r in published.receipts] == [
        receipt.publication_id,
        latest.publication_id,
    ]
