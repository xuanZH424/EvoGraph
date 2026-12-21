import asyncio
import json

import pytest
from evograph.knowledge.bank import bank_writer

from evograph.application.publication import PublicationCoordinator
from evograph.knowledge.commit import EvolutionWriter
from evograph.knowledge.import_bank import InitialSkill, initialize_isolated
from evograph.knowledge.io import atomic_write
from evograph.knowledge.snapshots import SnapshotStore
from evograph.knowledge.workspace import MaintenanceWorkspace, workspace_metadata
from tests.unit.evograph.knowledge_support import experiences, package
from tests.unit.evograph.publication_support import operation, proposal

pytestmark = pytest.mark.unit


def bank(tmp_path, variant):
    store = SnapshotStore(
        tmp_path / "bank", repository_scope=variant != "no_repository_scope"
    )
    seeds = []
    for name in ("A", "B", "C", "D"):
        source = package(tmp_path / name)
        if variant == "no_repository_scope":
            path = source / "SKILL.md"
            path.write_text(path.read_text().replace("scope: general\n", ""))
        seeds.append(InitialSkill(skill_id=name, objective=name, source=source))
    return store, initialize_isolated(store, seeds)


@pytest.mark.parametrize("variant", ["full", "no_repository_scope"])
@pytest.mark.parametrize("invoked", ["C@1", "C@2"])
async def test_rebased_mixed_proposal_uses_only_original_invocations(
    tmp_path, variant, invoked
):
    store, solve = bank(tmp_path, variant)
    writer = EvolutionWriter(store)
    advance = proposal(solve, tmp_path / "advance/workspace", ("C@1",), variant)
    (advance.root / "output/C/new.txt").write_text("published while reflecting")
    writer.maintenance(operation("advance"), advance, invoked_node_ids=())
    editing = store.load()
    late = proposal(editing, tmp_path / "late/workspace", ("A@1", "D@1"), variant)
    manifest = late.manifest.model_copy(
        update={
            "invocation_snapshot_id": solve.graph.snapshot_id,
            "invocation_selected_node_ids": ("A@1", "C@1"),
        }
    )
    late = MaintenanceWorkspace(late.root, manifest)
    for name, data in workspace_metadata(manifest).items():
        atomic_write(late.root / name, data)
    context = json.loads((late.root / "context.json").read_bytes())
    assert ("repo_id" in context) == (variant == "full")
    (late.root / "output/A/change.txt").write_text("late contribution")
    (late.root / "output/D/change.txt").write_text("independent contribution")
    new = package(late.root / "output/new")
    if variant == "no_repository_scope":
        path = new / "SKILL.md"
        path.write_text(path.read_text().replace("scope: general\n", ""))
    first = proposal(editing, tmp_path / "first/workspace", ("A@1", "B@1"), variant)
    (first.root / "output/A/change.txt").write_text("first contribution")
    first_receipt = writer.maintenance(
        operation("first"), first, invoked_node_ids=("B@1",)
    )
    before = store.head()
    old_digest = store.load().package("A@2").package_digest
    calls = []

    class Resolver:
        async def resolve(self, groups, archive):
            calls.append(groups)
            (group,) = groups
            assert group.skill_id == "A"
            assert [node for node, _ in group.history] == ["A@1", "A@2"]
            assert (group.current / "change.txt").read_text() == "first contribution"
            assert (group.proposed / "change.txt").read_text() == "late contribution"
            return {"A": group.proposed}

    publisher = PublicationCoordinator(store, Resolver(), asyncio.Lock())
    if invoked == "C@2":
        with pytest.raises(ValueError, match="selected exact versions"):
            await publisher.publish(
                operation("late"),
                late,
                experiences=experiences(),
                invoked_node_ids=(invoked,),
            )
        assert store.head() == before
        assert writer.recover(operation("late")) is None
    else:
        receipt = await publisher.publish(
            operation("late"),
            late,
            experiences=experiences(),
            invoked_node_ids=(invoked,),
        )
        created = next(
            v
            for v in bank_writer(store)
            .receipt(receipt.operation, receipt.request_digest)
            .commit.new_versions
            if v.skill_id not in {"A", "B", "C", "D"}
        )
        assert (
            len(
                bank_writer(store)
                .receipt(receipt.operation, receipt.request_digest)
                .commit.new_versions
            )
            == 3
        )
        edges = {
            (e.source_node_id, e.target_node_id)
            for e in bank_writer(store)
            .receipt(receipt.operation, receipt.request_digest)
            .commit.added_edges
            if e.relation == "derivation"
        }
        assert edges == {
            ("C@1", "A@3"),
            ("C@1", "D@2"),
            ("C@1", created.node_id),
        }
        assert {
            (e.source_node_id, e.target_node_id)
            for e in bank_writer(store)
            .receipt(receipt.operation, receipt.request_digest)
            .commit.added_edges
            if e.relation == "revision"
        } == {("A@2", "A@3"), ("D@1", "D@2")}
        assert store.audit().package("A@2").package_digest == old_digest
        graph = store.load().graph
        assert all(edge in graph.edges for edge in first_receipt.commit.added_edges)
        assert {
            (e.source_node_id, e.target_node_id)
            for e in graph.edges
            if e.relation == "derivation"
        } == edges | {("B@1", "A@2")}
        assert store.load().active_by_skill_id["C"] == "C@2"
        assert store.publisher().recover_operation(operation("late")) == receipt
    assert len(calls) == 1


@pytest.mark.parametrize("variant", ["full", "no_repository_scope"])
@pytest.mark.parametrize("concurrent", [False, True])
async def test_invoking_same_identity_preserves_only_its_revision_chain(
    tmp_path, variant, concurrent
):
    store, initial = bank(tmp_path, variant)
    writer = EvolutionWriter(store)
    first = proposal(initial, tmp_path / "first/workspace", ("A@1",), variant)
    (first.root / "output/A/change.txt").write_text("first revision")
    writer.maintenance(operation("first"), first, invoked_node_ids=("A@1",))
    current = store.load()
    baseline = initial if concurrent else current
    invoked = "A@1" if concurrent else "A@2"
    late = proposal(baseline, tmp_path / "late/workspace", (invoked,), variant)
    (late.root / "output/A/change.txt").write_text("second revision")
    calls = []

    class Resolver:
        async def resolve(self, groups, archive):
            calls.append(groups)
            (group,) = groups
            assert [node for node, _ in group.history] == ["A@1", "A@2"]
            return {"A": group.proposed}

    receipt = await PublicationCoordinator(store, Resolver(), asyncio.Lock()).publish(
        operation("late"), late, experiences=experiences(), invoked_node_ids=(invoked,)
    )
    assert len(calls) == int(concurrent)
    assert [
        version.node_id
        for version in bank_writer(store)
        .receipt(receipt.operation, receipt.request_digest)
        .commit.new_versions
    ] == ["A@3"]
    graph = store.audit().graph
    assert {
        (edge.source_node_id, edge.target_node_id, edge.relation)
        for edge in graph.edges
    } == {("A@1", "A@2", "revision"), ("A@2", "A@3", "revision")}
    assert {
        node.version.node_id: node.activity
        for node in graph.nodes
        if node.version.skill_id == "A"
    } == {
        "A@1": "inactive",
        "A@2": "inactive",
        "A@3": "active",
    }


async def test_conflict_payload_for_consolidated_identity_excludes_source_ancestors(
    tmp_path,
):
    store, initial = bank(tmp_path, "full")
    writer = EvolutionWriter(store)
    merged = writer.consolidate(
        operation("consolidate"),
        base_snapshot_id=initial.graph.snapshot_id,
        source_node_ids=("A@1", "B@1"),
        merged_package=package(tmp_path / "merged"),
        objective="Combined procedure",
        consolidation_cycle_id="cycle",
    )
    identity = merged.commit.new_versions[0].skill_id
    baseline = store.load()
    first = proposal(baseline, tmp_path / "first/workspace", (f"{identity}@1",))
    late = proposal(baseline, tmp_path / "late/workspace", (f"{identity}@1",))
    (first.root / "output" / identity / "change.txt").write_text("first")
    (late.root / "output" / identity / "change.txt").write_text("late")
    writer.maintenance(operation("first"), first, invoked_node_ids=())
    payloads = []

    class Resolver:
        async def resolve(self, groups, archive):
            payloads.append(groups)
            (group,) = groups
            assert group.skill_id == identity
            assert group.base_node_id == f"{identity}@1"
            assert group.current_node_id == f"{identity}@2"
            assert [node for node, _ in group.history] == [
                f"{identity}@1",
                f"{identity}@2",
            ]
            assert all(path.is_dir() for _, path in group.history)
            return {identity: group.proposed}

    receipt = await PublicationCoordinator(store, Resolver(), asyncio.Lock()).publish(
        operation("late"), late, experiences=experiences(), invoked_node_ids=()
    )
    assert len(payloads) == 1
    assert [
        v.node_id
        for v in bank_writer(store)
        .receipt(receipt.operation, receipt.request_digest)
        .commit.new_versions
    ] == [f"{identity}@3"]
    assert (
        store.audit().package("A@1").package_digest
        == initial.package("A@1").package_digest
    )
    assert store.load().active_by_skill_id[identity] == f"{identity}@3"
