import json
import shutil

import pytest

from evograph.knowledge.bank import bank_writer
from evograph.knowledge.errors import KnowledgeIntegrityError
from evograph.knowledge.flat import FlatBankStore
from evograph.knowledge.import_bank import initialize_isolated
from evograph.knowledge.io import digest
from evograph.knowledge.snapshots import SnapshotStore
from tests.unit.evograph.knowledge_support import operation
from tests.unit.evograph.test_publication_contract import (
    editing,
    failing_writer,
    initialized,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "damage",
    [
        "catalog_missing",
        "wrong_view",
        "missing_link",
        "missing_package",
        "corrupt_package",
    ],
)
@pytest.mark.parametrize(
    "storage_type", [SnapshotStore, FlatBankStore], ids=["history", "current"]
)
def test_prepared_candidate_must_still_be_complete_before_atomic_commit(
    tmp_path, storage_type, damage
):
    store = initialized(tmp_path, storage_type)
    original = store.head()
    work = editing(store, tmp_path / "prepared")
    (work.root / "output/S0/new.txt").write_text("only in proposed package")
    with pytest.raises(OSError):
        failing_writer(store, "after_prepare").maintenance(
            operation(), work, invoked_node_ids=()
        )
    state = json.loads(
        (
            store.root
            / "transactions"
            / ("commit-" + digest(operation()))
            / "state.json"
        ).read_bytes()
    )
    catalog = store.root / "generations" / state["target_generation"] / "catalog"
    record = json.loads((catalog / "skills.json").read_bytes())
    current = next(entry for entry in record["active"] if entry["skill_id"] == "S0")
    link = catalog / current["path"]
    if damage == "catalog_missing":
        shutil.rmtree(catalog)
    elif damage == "wrong_view":
        record["snapshot_id"] = "unrelated-view"
        (catalog / "skills.json").write_text(json.dumps(record))
    elif damage == "missing_link":
        link.unlink()
    elif damage == "missing_package":
        content = link.resolve()
        content.chmod(0o755)
        (content / "SKILL.md").unlink()
    else:
        skill = link.resolve() / "SKILL.md"
        skill.chmod(0o644)
        skill.write_text("corrupted source package")
    writer = bank_writer(store)
    with pytest.raises(KnowledgeIntegrityError):
        writer.recover(operation())
    assert store.head() == original
    assert writer.receipt(operation()) is None
    assert store.audit().graph.snapshot_id == original.snapshot_id


def bank_contents(root):
    return {
        path.relative_to(root).as_posix(): (
            ("link", str(path.readlink()))
            if path.is_symlink()
            else ("directory", None)
            if path.is_dir()
            else ("file", path.read_bytes())
        )
        for path in root.rglob("*")
    }


@pytest.mark.parametrize("storage_type", [SnapshotStore, FlatBankStore])
@pytest.mark.parametrize("operations", [(), (False,), (True,), (True, False)])
@pytest.mark.parametrize("with_initialization_record", [True, False])
def test_missing_current_rejects_reset_and_preserves_all_existing_data(
    tmp_path, storage_type, operations, with_initialization_record
):
    store = initialized(tmp_path, storage_type)
    for index, changes in enumerate(operations):
        work = editing(store, tmp_path / f"work-{index}")
        if changes:
            (work.root / "output/S0/new.txt").write_text(str(index))
        bank_writer(store).maintenance(operation(str(index)), work, invoked_node_ids=())
    expected = store.audit().graph
    receipts = bank_writer(store).committed_publications().receipts
    pointer = store.root / ".current"
    target = pointer.readlink()
    pointer.unlink()
    if not with_initialization_record:
        (store.root / ".initialization.json").unlink(missing_ok=True)
    damaged = bank_contents(store.root)
    for action in (
        store.head,
        lambda: storage_type(store.root),
        lambda: initialize_isolated(store, []),
        lambda: bank_writer(store).recover(operation("0")),
    ):
        with pytest.raises(KnowledgeIntegrityError):
            action()
        assert bank_contents(store.root) == damaged
    pointer.symlink_to(target)
    reopened = storage_type(store.root)
    assert reopened.audit().graph == expected
    assert bank_writer(reopened).committed_publications().receipts == receipts


@pytest.mark.parametrize("storage_type", [SnapshotStore, FlatBankStore])
@pytest.mark.parametrize("window", ["catalog", "before_pointer", "after_pointer"])
def test_interrupted_first_initialization_never_accepts_replacement_seed(
    tmp_path, monkeypatch, storage_type, window
):
    from evograph.knowledge import catalog, generation

    real_replace = generation.os.replace
    real_catalog = catalog.publish_catalog
    root = tmp_path / "independent-bank"

    def replace(source, destination):
        if destination == root / ".current":
            if window == "before_pointer":
                raise OSError("initial pointer not switched")
            result = real_replace(source, destination)
            if window == "after_pointer":
                raise OSError("initial pointer switched but response lost")
            return result
        return real_replace(source, destination)

    def build_catalog(*args, **kwargs):
        if window == "catalog":
            raise OSError("initial catalog interrupted")
        return real_catalog(*args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(generation.os, "replace", replace)
        fault.setattr(catalog, "publish_catalog", build_catalog)
        with pytest.raises(OSError):
            initialized(tmp_path, storage_type)
    before = bank_contents(root)
    if window == "after_pointer":
        store = storage_type(root)
        assert len(store.audit().graph.nodes) == 1
        with pytest.raises(ValueError, match="cannot reset"):
            initialize_isolated(store, [])
    else:
        with pytest.raises(KnowledgeIntegrityError):
            storage_type(root)
    assert bank_contents(root) == before


@pytest.mark.parametrize("storage_type", [SnapshotStore, FlatBankStore])
def test_genuinely_fresh_storage_accepts_empty_seed(tmp_path, storage_type):
    store = storage_type(tmp_path / "fresh")
    assert store.head() is None
    assert initialize_isolated(store, []).graph.nodes == ()
    reopened = storage_type(store.root)
    assert reopened.head() is not None
    assert reopened.audit().graph.nodes == ()


@pytest.mark.parametrize("storage_type", [SnapshotStore, FlatBankStore])
@pytest.mark.parametrize(
    "window", ["before_journal", "after_ingest", "before_snapshot"]
)
def test_initialization_owns_seed_writes_before_publication_preparation(
    tmp_path, monkeypatch, storage_type, window
):
    from evograph.knowledge import generation
    from evograph.knowledge.packages import PackageStore

    real_write = generation.atomic_write
    real_ingest = PackageStore.ingest
    real_snapshot = SnapshotStore.write_snapshot

    def write(path, data):
        if window == "before_journal" and path.name == ".initialization.json":
            raise OSError("first journal write unavailable")
        return real_write(path, data)

    def ingest(self, *args, **kwargs):
        result = real_ingest(self, *args, **kwargs)
        if window == "after_ingest" or (
            window == "before_snapshot" and not storage_type.retains_history
        ):
            raise OSError("seed is durable but initialization is incomplete")
        return result

    def snapshot(self, *args, **kwargs):
        if window == "before_snapshot":
            raise OSError("seed snapshot interrupted")
        return real_snapshot(self, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(generation, "atomic_write", write)
        fault.setattr(PackageStore, "ingest", ingest)
        fault.setattr(SnapshotStore, "write_snapshot", snapshot)
        with pytest.raises(OSError):
            initialized(tmp_path, storage_type)
    root = tmp_path / "independent-bank"
    before = bank_contents(root)
    if window == "before_journal":
        assert not any((root / "packages").iterdir())
        store = storage_type(root)
        assert store.head() is None
        initialize_isolated(store, [])
    else:
        with pytest.raises(KnowledgeIntegrityError):
            storage_type(root)
        assert bank_contents(root) == before
        (root / ".initialization.json").unlink()
        before = bank_contents(root)
        with pytest.raises(KnowledgeIntegrityError):
            storage_type(root)
        assert bank_contents(root) == before
