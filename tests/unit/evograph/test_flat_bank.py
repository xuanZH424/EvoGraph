import pytest

from evograph.knowledge.flat import FlatWriter
from evograph.knowledge.flat_view import freeze_current
from tests.unit.evograph.flat_support import bank, workspace
from tests.unit.evograph.knowledge_support import operation

pytestmark = pytest.mark.unit


def assert_current_only(store):
    snapshot = store.audit()
    assert {p.name for p in store.packages.root.iterdir()} == {
        node.version.package_digest for node in snapshot.graph.nodes
    }
    assert snapshot.graph.edges == ()
    assert not store.retains_history
    for receipt in FlatWriter(store).committed_publications().receipts:
        assert "new_versions" not in receipt.commit.model_dump()
        assert "added_edges" not in receipt.commit.model_dump()


def test_replacements_collect_old_content_but_preserve_out_of_scope_skills(tmp_path):
    store = bank(tmp_path)
    initial = store.load()
    hidden = initial.package("B@1").package_digest
    for index in range(3):
        work = workspace(store, tmp_path / f"work-{index}")
        assert {item.skill_id for item in work.manifest.editable} == {"A", "C"}
        (work.root / "output/A/revision.txt").write_text(str(index))
        writer = FlatWriter(store)
        receipt = writer.maintenance(operation(str(index)), work, invoked_node_ids=())
        assert writer.recover(operation(str(index))) == receipt
        assert (
            writer.maintenance(operation(str(index)), work, invoked_node_ids=())
            == receipt
        )
        assert store.load().package("B@1").package_digest == hidden
        assert_current_only(store)
    with pytest.raises(ValueError, match="historical"):
        store.load(initial.graph.snapshot_id)


@pytest.mark.parametrize("stage", ["before_publish", "after_publish"])
def test_interrupted_current_swap_reconciles_receipt_and_reclaims_orphans(
    tmp_path, stage
):
    store = bank(tmp_path)
    original = store.head()
    work = workspace(store, tmp_path / "work")
    (work.root / "output/A/revision.txt").write_text("new")

    def crash(actual):
        if actual == stage:
            raise RuntimeError("power loss")

    with pytest.raises(RuntimeError):
        FlatWriter(store, fault=crash).maintenance(
            operation(), work, invoked_node_ids=()
        )
    receipt = FlatWriter(store).recover(operation())
    assert (receipt is not None) == (stage == "after_publish")
    assert (store.head() == original) == (stage == "before_publish")
    assert_current_only(store)
    if receipt is None:
        receipt = FlatWriter(store).maintenance(operation(), work, invoked_node_ids=())
    assert FlatWriter(store).recover(operation()) == receipt


def test_frozen_reader_keeps_old_package_after_live_bank_collects_it(tmp_path):
    store = bank(tmp_path)
    frozen = freeze_current(store, "owner/repo")
    old = frozen.package("A@1").package_digest
    old_text = frozen.skill_text("A@1")
    work = workspace(store, tmp_path / "work")
    path = work.root / "output/A/SKILL.md"
    path.write_text(path.read_text() + "\nNew guidance.\n")
    FlatWriter(store).maintenance(operation(), work, invoked_node_ids=())
    assert not (store.packages.root / old).exists()
    frozen.materialize("A@1", tmp_path / "frozen-copy")
    assert (tmp_path / "frozen-copy/SKILL.md").read_bytes() == old_text
    assert store.load().skill_text("A@1") != old_text
    assert_current_only(store)


def test_noop_is_durable_and_reused_identity_rejects_changed_content(tmp_path):
    store = bank(tmp_path)
    work = workspace(store, tmp_path / "work")
    head = store.head()
    writer = FlatWriter(store)
    receipt = writer.maintenance(operation(), work, invoked_node_ids=())
    assert receipt.commit.status == "noop"
    assert writer.recover(operation()) == receipt
    assert store.head().snapshot_id == head.snapshot_id
    (work.root / "output/A/new.txt").write_text("different request")
    with pytest.raises(ValueError, match="different request"):
        writer.maintenance(operation(), work, invoked_node_ids=())
    assert_current_only(store)
