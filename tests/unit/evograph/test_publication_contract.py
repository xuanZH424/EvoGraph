import shutil
from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml

from evograph.knowledge.bank import bank_writer, open_bank
from evograph.knowledge.commit import EvolutionWriter, maintenance_request_digest
from evograph.knowledge.capabilities import knowledge_capabilities
from evograph.knowledge.diff import diff_workspace
from evograph.knowledge.errors import OperationConflict, PublicationConflict
from evograph.knowledge.flat import FlatBankStore, FlatWriter
from evograph.knowledge.import_bank import InitialSkill, initialize_isolated
from evograph.knowledge.snapshots import SnapshotStore
from evograph.knowledge.workspace import prepare_workspace
from tests.unit.evograph.knowledge_support import experiences, operation, package

pytestmark = pytest.mark.unit


@pytest.fixture(params=[SnapshotStore, FlatBankStore], ids=["history", "current"])
def storage_type(request):
    return request.param


def initialized(tmp_path, storage_type, names=("ordinary-name",)):
    store = storage_type(tmp_path / "independent-bank")
    seeds = []
    for index, name in enumerate(names):
        skill_id = f"S{index}"
        source = package(tmp_path / skill_id)
        header = yaml.safe_dump(
            {
                "name": name,
                "description": "Check behavior",
                "when_to_use": "When changing code",
                "scope": "general",
            },
            allow_unicode=True,
        )
        (source / "SKILL.md").write_text(f"---\n{header}---\nProcedure {index}.\n")
        seeds.append(InitialSkill(skill_id=skill_id, objective="Check", source=source))
    initialize_isolated(store, seeds)
    return store


def editing(store, destination):
    snapshot = store.load()
    return prepare_workspace(
        snapshot,
        repo_id="owner/repo",
        selected_node_ids=tuple(snapshot.active_by_skill_id.values()),
        destination=destination,
        workspace_id=destination.name,
        maintenance_round_id="round",
        experiences=experiences(),
        variant="full" if store.retains_history else "no_evolution_relation",
    )


def failing_writer(store, stage):
    def fault(actual):
        if actual == stage:
            raise OSError("publication interrupted")

    return (
        EvolutionWriter(store, fault_injector=fault)
        if store.retains_history
        else FlatWriter(store, fault=fault)
    )


def test_legal_names_never_hide_or_alias_other_skill_contents(tmp_path, storage_type):
    names = (
        "x",
        "x",
        "x--S0",
        ".",
        "..",
        "中文技能" * 80,
        "a" * 240 + "x",
        "a" * 240 + "y",
        "name/with%bytes",
    )
    store = initialized(tmp_path, storage_type, names)
    work = editing(store, tmp_path / "edit")
    (work.root / "output/S0/new.txt").write_text("distinct new content")
    receipt = bank_writer(store).maintenance(operation(), work, invoked_node_ids=())
    reopened = open_bank(store.root)
    assert reopened.audit().graph.snapshot_id == receipt.commit.snapshot_id
    view = knowledge_capabilities(reopened).freeze("owner/repo")
    assert len(view.skills) == len(names)
    assert len({item.skill_id for item in view.skills}) == len(names)
    for item in view.skills:
        index = int(item.skill_id[1:])
        assert item.routing.name == names[index]
        target = tmp_path / f"export-{index}"
        view.materialize(item.reference, target)
        content = (target / "SKILL.md").read_bytes()
        assert content == view.skill_text(item.reference)
        assert f"Procedure {index}.".encode() in content


@pytest.mark.parametrize(
    "first_changes,second_changes",
    [(True, True), (False, True), (True, False), (False, False)],
)
def test_committed_result_survives_later_operations_without_old_workspace_or_receipt_files(
    tmp_path, storage_type, first_changes, second_changes
):
    store = initialized(tmp_path, storage_type)
    first = editing(store, tmp_path / "first")
    if first_changes:
        (first.root / "output/S0/first.txt").write_text("first")
    stage = "after_head" if store.retains_history else "after_publish"
    with pytest.raises(OSError):
        failing_writer(store, stage).maintenance(
            operation("A"), first, invoked_node_ids=()
        )
    first_receipt = bank_writer(store).committed_publications().receipts[0]
    second = editing(store, tmp_path / "second")
    if second_changes:
        (second.root / "output/S0/second.txt").write_text("second")
    second_receipt = bank_writer(store).maintenance(
        operation("B"), second, invoked_node_ids=()
    )
    expected = store.audit().graph
    first.root.rename(tmp_path / "unavailable-first")
    shutil.rmtree(store.root / "transactions")
    reopened = open_bank(store.root)
    writer = bank_writer(reopened)
    assert writer.recover(operation("A")) == first_receipt
    assert writer.recover(operation("A")) == first_receipt
    assert writer.committed_publications().receipts == (first_receipt, second_receipt)
    assert reopened.audit().graph == expected
    assert first_receipt.publication_id != second_receipt.publication_id


def test_noop_invalidates_prepared_write_condition_without_losing_either_operation(
    tmp_path, storage_type
):
    store = initialized(tmp_path, storage_type)
    first = editing(store, tmp_path / "prepared")
    (first.root / "output/S0/new.txt").write_text("candidate")
    request = maintenance_request_digest(
        operation("A"), first.manifest, diff_workspace(store.packages, first), ()
    )
    original = store.head().snapshot_id
    with pytest.raises(OSError):
        failing_writer(store, "after_prepare").maintenance(
            operation("A"), first, invoked_node_ids=()
        )
    writer = bank_writer(store)
    with pytest.raises(OperationConflict):
        writer.receipt(operation("A"), "f" * 64)
    with pytest.raises(OperationConflict):
        writer.recover(operation("A"), "f" * 64)
    second = editing(store, tmp_path / "noop")
    noop = writer.maintenance(operation("B"), second, invoked_node_ids=())
    assert noop.commit.status == "noop"
    assert store.head().snapshot_id == original
    with pytest.raises(PublicationConflict):
        writer.recover(operation("A"), request)
    assert writer.receipt(operation("A"), request) is None
    committed = writer.maintenance(
        operation("A"), first, invoked_node_ids=(), request_digest=request
    )
    assert writer.committed_publications().receipts == (noop, committed)
    assert committed.request_digest == request


def test_concurrent_noops_preserve_every_receipt_and_one_knowledge_revision(
    tmp_path, storage_type
):
    store = initialized(tmp_path, storage_type)
    original = store.head().snapshot_id
    works = [editing(store, tmp_path / f"attempt-{index}") for index in range(4)]

    def publish(index):
        return bank_writer(store).maintenance(
            operation(str(index)), works[index], invoked_node_ids=()
        )

    with ThreadPoolExecutor(max_workers=4) as executor:
        receipts = list(executor.map(publish, range(4)))
    writer = bank_writer(open_bank(store.root))
    published = writer.committed_publications()
    assert published.head == original
    assert len(published.receipts) == 4
    assert {receipt.publication_id for receipt in published.receipts} == {
        receipt.publication_id for receipt in receipts
    }
    for receipt in receipts:
        assert receipt.commit.status == "noop"
        assert writer.recover(receipt.operation) == receipt
