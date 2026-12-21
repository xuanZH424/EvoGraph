import shutil

import pytest

from evograph.knowledge.commit import EvolutionWriter
from evograph.knowledge.snapshots import SnapshotStore
from tests.unit.evograph.knowledge_support import (
    setup,
    operation,
    package,
    change_resource,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("invoked", [(), ("A@1",), ("B@1",), ("A@1", "B@1")])
def test_batch_edit_preserves_identities_and_records_actual_sources(tmp_path, invoked):
    store, initial, _, work = setup(tmp_path, selected=("A@1", "B@1"), count=3)
    change_resource(work, "A")
    package(work.root / "output/new")
    receipt = EvolutionWriter(store).maintenance(
        operation(), work, invoked_node_ids=invoked
    )
    assert len(receipt.commit.new_versions) == 2
    created = next(v for v in receipt.commit.new_versions if v.skill_id != "A")
    current = store.audit()
    assert current.identity("A") == initial.identity("A")
    assert (
        current.package("A@1").package_digest == initial.package("A@1").package_digest
    )
    assert current.active_by_skill_id["A"] == "A@2"
    edges = {
        (e.source_node_id, e.target_node_id, e.relation) for e in current.graph.edges
    }
    assert ("A@1", "A@2", "revision") in edges
    assert {
        source
        for source, target, relation in edges
        if target == created.node_id and relation == "derivation"
    } == set(invoked)
    assert {
        source
        for source, target, relation in edges
        if target == "A@2" and relation == "derivation"
    } == set(invoked) - {"A@1"}
    output = tmp_path / "materialized"
    current.materialize("A@2", output)
    assert (output / "resources/check.bin").read_bytes() == b"new\x00resource"
    assert (
        EvolutionWriter(store).maintenance(operation(), work, invoked_node_ids=invoked)
        == receipt
    )


@pytest.mark.parametrize(
    "damage",
    [
        "delete",
        "readonly",
        "metadata",
        "scope",
        "foreign_create",
        "foreign_invocation",
        "wrong_round",
        "symlink",
    ],
)
def test_invalid_authoring_cannot_advance_bank(tmp_path, damage):
    store, initial, _, work = setup(tmp_path)
    invocation, op = (), operation()
    if damage == "delete":
        shutil.rmtree(work.root / "output/A")
    elif damage == "readonly":
        path = work.root / "input/A/SKILL.md"
        path.chmod(0o644)
        path.write_text("changed")
    elif damage == "metadata":
        path = work.root / "context.json"
        path.chmod(0o644)
        path.write_text("{}")
    elif damage == "scope":
        path = work.root / "output/A/SKILL.md"
        path.write_text(path.read_text().replace("scope: general", "scope: owner/repo"))
    elif damage == "foreign_create":
        package(work.root / "output/new", scope="other/repo")
    elif damage == "foreign_invocation":
        invocation = ("B@1",)
    elif damage == "wrong_round":
        op = op.model_copy(update={"maintenance_round_id": "other"})
    else:
        (work.root / "output/A/escape").symlink_to(tmp_path / "bank")
    with pytest.raises(ValueError):
        EvolutionWriter(store).maintenance(op, work, invoked_node_ids=invocation)
    assert store.audit().graph == initial.graph
    assert EvolutionWriter(store).recover(op) is None


@pytest.mark.parametrize("stage", ["after_prepare", "after_head", "after_commit_mark"])
def test_recovery_finishes_recorded_transaction_without_workspace(tmp_path, stage):
    store, initial, _, work = setup(tmp_path)
    change_resource(work)

    def crash(actual):
        if actual == stage:
            raise RuntimeError("power loss")

    with pytest.raises(RuntimeError):
        EvolutionWriter(store, fault_injector=crash).maintenance(
            operation(), work, invoked_node_ids=()
        )
    work.root.rename(work.root.with_name("unavailable-workspace"))
    reopened = SnapshotStore(store.root)
    receipt = EvolutionWriter(reopened).recover(operation())
    assert receipt is not None
    assert EvolutionWriter(reopened).recover(operation()) == receipt
    assert reopened.audit().active_by_skill_id == {"A": "A@2", "B": "B@1"}
    assert len(reopened.load().graph.nodes) == len(initial.graph.nodes) + 1


def test_unchanged_authoring_is_durable_noop_and_operation_cannot_be_repurposed(
    tmp_path,
):
    store, initial, _, work = setup(tmp_path)
    writer = EvolutionWriter(store)
    receipt = writer.maintenance(operation(), work, invoked_node_ids=())
    assert receipt.commit.status == "noop"
    assert store.load().graph == initial.graph
    assert writer.recover(operation()) == receipt
    change_resource(work)
    with pytest.raises(ValueError, match="different inputs"):
        writer.maintenance(operation(), work, invoked_node_ids=())
    assert store.load().graph == initial.graph


def test_consolidation_creates_new_identity_without_rewriting_sources(tmp_path):
    store, initial, _, work = setup(tmp_path, selected=("A@1", "B@1"))
    receipt = EvolutionWriter(store).consolidate(
        operation("merge"),
        base_snapshot_id=initial.graph.snapshot_id,
        source_node_ids=("B@1", "A@1"),
        merged_package=package(tmp_path / "merged"),
        objective="Combined guidance",
        consolidation_cycle_id="cycle",
    )
    (created,) = receipt.commit.new_versions
    assert created.skill_id not in {"A", "B"}
    assert created.version_no == 1
    current = store.audit()
    assert current.active_by_skill_id == {created.skill_id: created.node_id}
    assert (
        current.package("A@1").package_digest == initial.package("A@1").package_digest
    )
    assert {
        (e.source_node_id, e.target_node_id, e.relation)
        for e in receipt.commit.added_edges
    } == {
        ("A@1", created.node_id, "consolidation"),
        ("B@1", created.node_id, "consolidation"),
    }
    from evograph.application.publication import revision_history

    assert [v.node_id for v in revision_history(current, created.skill_id)] == [
        created.node_id
    ]


@pytest.mark.parametrize("metadata", ["graph.json", "manifest.json"])
def test_corrupt_snapshot_metadata_is_detected_on_read(tmp_path, metadata):
    store, snapshot, _, _ = setup(tmp_path)
    path = store.root / "snapshots" / snapshot.graph.snapshot_id / metadata
    path.chmod(0o644)
    path.write_text("{}")
    with pytest.raises(ValueError):
        store.load()


def test_catalog_construction_failure_cannot_publish_knowledge(tmp_path, monkeypatch):
    from evograph.knowledge import catalog

    store, original, _, work = setup(tmp_path)
    change_resource(work)
    real_publish = catalog.publish_catalog

    def unavailable(*args, **kwargs):
        raise OSError("projection unavailable")

    monkeypatch.setattr(catalog, "publish_catalog", unavailable)
    with pytest.raises(OSError):
        EvolutionWriter(store).maintenance(operation(), work, invoked_node_ids=())
    assert store.load().graph == original.graph
    assert EvolutionWriter(store).receipt(operation()) is None
    assert EvolutionWriter(store).recover(operation()) is None
    monkeypatch.setattr(catalog, "publish_catalog", real_publish)
    receipt = EvolutionWriter(store).maintenance(operation(), work, invoked_node_ids=())
    assert receipt.commit.status == "published"
    assert EvolutionWriter(store).recover(operation()) == receipt
    assert store.audit().active_by_skill_id["A"] == "A@2"
