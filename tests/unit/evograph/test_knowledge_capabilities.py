from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from concurrent.futures import ThreadPoolExecutor

import pytest

from evograph.domain.skill import PackageFile, RoutingDescription, SkillPackage
from evograph.knowledge.bank import open_bank
from evograph.knowledge.capabilities import knowledge_capabilities
from evograph.knowledge.contracts import (
    CurrentKnowledge,
    FrozenHistory,
    FrozenKnowledge,
    HistoricalKnowledge,
    KnowledgePublisher,
    PublicationReceipt,
    SkillMetadata,
    SkillReference,
)
from evograph.knowledge.errors import OperationConflict, PublicationConflict
from evograph.knowledge.flat import FlatBankStore
from evograph.knowledge.import_bank import InitialSkill, initialize_isolated
from evograph.knowledge.io import digest
from evograph.knowledge.snapshots import SnapshotStore
from evograph.knowledge.workspace import prepare_workspace
from tests.unit.evograph.knowledge_support import experiences, operation, package

pytestmark = pytest.mark.unit


@pytest.fixture(params=[SnapshotStore, FlatBankStore], ids=["history", "current-only"])
def bank(tmp_path, request):
    store = request.param(tmp_path / "bank")
    source = package(tmp_path / "seed")
    (source / "empty").mkdir()
    (source / "resources/check.bin").chmod(0o755)
    (source / "resource-link").symlink_to("resources/check.bin")
    initialize_isolated(
        store,
        (
            InitialSkill(skill_id="A", objective="Inspect", source=source),
            InitialSkill(
                skill_id="B",
                objective="Private",
                source=package(tmp_path / "private", scope="other/repo"),
            ),
        ),
    )
    return store


def edit(store, root, *, selected=("A@1",)):
    return prepare_workspace(
        store.load(),
        repo_id="owner/repo",
        selected_node_ids=selected,
        destination=root,
        workspace_id=root.name,
        maintenance_round_id="round",
        experiences=experiences(),
        variant="full" if store.retains_history else "no_evolution_relation",
    )


def seal(adapter, work, name, *, invoked=()):
    return adapter.seal_maintenance(operation(name), work, invoked_node_ids=invoked)


def consume(reader: CurrentKnowledge, target: Path):
    view = reader.freeze("owner/repo")
    item = next(item for item in view.skills if item.skill_id == "A")
    manifest = view.package(item.reference)
    content = view.skill_text(item.reference)
    view.materialize(item.reference, target, readonly=True)
    return view, manifest, content


def test_read_metadata_freeze_and_complete_materialization(bank, tmp_path):
    adapter = knowledge_capabilities(bank)
    assert isinstance(adapter, CurrentKnowledge)
    assert isinstance(adapter, KnowledgePublisher)
    frozen, manifest, original = consume(adapter, tmp_path / "materialized")
    assert isinstance(frozen, FrozenKnowledge)
    assert [item.skill_id for item in frozen.skills] == ["A"]
    assert frozen.skills[0].objective == "Inspect"
    assert frozen.skills[0].routing.name == "inspect-overrides"
    assert manifest.package_digest == frozen.skills[0].reference.package_digest
    target = tmp_path / "materialized"
    assert (target / "SKILL.md").read_bytes() == original
    assert (target / "resources/check.bin").read_bytes() == b"original\x00resource"
    assert (target / "empty").is_dir()
    assert (target / "resource-link").is_symlink()
    assert (target / "resource-link").read_bytes() == b"original\x00resource"
    assert (target / "resources/check.bin").stat().st_mode & 0o111 == 0o111
    assert (target / "resources/check.bin").stat().st_mode & 0o222 == 0
    with pytest.raises(FileExistsError):
        frozen.materialize(frozen.skills[0].reference, target)

    work = edit(bank, tmp_path / "edit")
    (work.root / "output/A/SKILL.md").write_bytes(original + b"\nNew instruction.\n")
    (work.root / "output/A/resources/check.bin").write_bytes(b"replacement")
    request = seal(adapter, work, "replace")
    receipt = adapter.publish(request, expected_revision=frozen.revision)
    assert receipt.status == "published"
    current = knowledge_capabilities(open_bank(bank.root)).freeze("owner/repo")
    assert current.revision == receipt.after_revision != frozen.revision
    assert current.skill_text(current.skills[0].reference).endswith(
        b"New instruction.\n"
    )
    assert frozen.skill_text(frozen.skills[0].reference) == original
    frozen.materialize(frozen.skills[0].reference, tmp_path / "old-after-reopen")
    assert (
        tmp_path / "old-after-reopen/resources/check.bin"
    ).read_bytes() == b"original\x00resource"
    writable = frozen.materialize(frozen.skills[0].reference, tmp_path / "writable")
    (writable / "SKILL.md").write_text("local edit")
    assert frozen.skill_text(frozen.skills[0].reference) == original
    with pytest.raises(ValueError, match="authorized frozen view"):
        current.package(frozen.skills[0].reference)


def test_reference_authorization_cannot_be_widened(bank, tmp_path):
    adapter = knowledge_capabilities(bank)
    allowed = adapter.freeze("owner/repo")
    other = adapter.freeze("other/repo")
    private = next(item.reference for item in other.skills if item.skill_id == "B")
    forged = replace(private, view_id=allowed.view_id)
    for reference in (
        private,
        forged,
        replace(allowed.skills[0].reference, package_digest="0" * 64),
    ):
        with pytest.raises(ValueError, match="authorized frozen view"):
            allowed.package(reference)
        with pytest.raises(ValueError, match="authorized frozen view"):
            allowed.skill_text(reference)
        with pytest.raises(ValueError, match="authorized frozen view"):
            allowed.materialize(reference, tmp_path / "forbidden")
    assert not (tmp_path / "forbidden").exists()


@pytest.mark.parametrize("changed", [False, True], ids=["noop", "published"])
def test_operation_replay_persistence_and_old_query(bank, tmp_path, changed):
    adapter = knowledge_capabilities(bank)
    view = adapter.freeze("owner/repo")
    work = edit(bank, tmp_path / "first")
    if changed:
        (work.root / "output/A/first.txt").write_text("first")
    first = seal(adapter, work, "A")
    receipt = adapter.publish(first, expected_revision=view.revision)
    assert isinstance(receipt, PublicationReceipt)
    assert receipt.operation == operation("A")
    assert receipt.request_digest == first.request_digest
    assert receipt.effect_digest
    assert receipt.status == ("published" if changed else "noop")
    assert receipt.before_revision == view.revision
    if not changed:
        assert receipt.after_revision == view.revision
    assert adapter.publish(first, expected_revision=view.revision) == receipt
    with pytest.raises(OperationConflict):
        adapter.query_operation(operation("A"), "f" * 64)
    with pytest.raises(OperationConflict):
        adapter.recover_operation(operation("A"), "f" * 64)

    latest = adapter.freeze("owner/repo")
    second_work = edit(
        bank, tmp_path / "second", selected=(latest.skills[0].reference.node_id,)
    )
    (second_work.root / "output/A/second.txt").write_text("second")
    second = seal(adapter, second_work, "B")
    later = adapter.publish(second, expected_revision=latest.revision)
    work.root.rename(tmp_path / "old-work-unavailable")
    reopened: KnowledgePublisher = knowledge_capabilities(open_bank(bank.root))
    assert reopened.query_operation(operation("A"), first.request_digest) == receipt
    assert reopened.recover_operation(operation("A"), first.request_digest) == receipt
    assert reopened.publish(first, expected_revision=view.revision) == receipt
    assert reopened.query_operation(operation("B")) == later
    assert reopened.query_operation(operation("missing")) is None
    assert reopened.recover_operation(operation("missing")) is None
    assert (
        knowledge_capabilities(open_bank(bank.root)).freeze("owner/repo").revision
        == later.after_revision
    )


def test_conditions_and_sealed_request_are_enforced(bank, tmp_path):
    adapter = knowledge_capabilities(bank)
    original = adapter.freeze("owner/repo")
    work = edit(bank, tmp_path / "work")
    (work.root / "output/A/new.txt").write_text("sealed")
    request = seal(adapter, work, "A")
    with pytest.raises(PublicationConflict):
        adapter.publish(request, expected_revision="unrelated-view")
    assert adapter.query_operation(operation("A")) is None
    assert adapter.freeze("owner/repo").revision == original.revision
    (work.root / "output/A/new.txt").write_text("changed after seal")
    with pytest.raises(OperationConflict, match="changed after"):
        adapter.publish(request, expected_revision=original.revision)
    assert adapter.freeze("owner/repo").revision == original.revision
    (work.root / "output/A/new.txt").write_text("sealed")
    stale = seal(adapter, edit(bank, tmp_path / "stale"), "stale")
    receipt = adapter.publish(request, expected_revision=original.revision)
    with pytest.raises(PublicationConflict):
        adapter.publish(stale, expected_revision=original.revision)
    assert adapter.freeze("owner/repo").revision == receipt.after_revision
    (work.root / "output/A/new.txt").write_text("different request")
    different = seal(adapter, work, "A")
    with pytest.raises(OperationConflict):
        adapter.publish(different, expected_revision=original.revision)


@pytest.mark.parametrize("violation", ["invocation", "scope", "input", "delete"])
def test_rejected_authorization_changes_no_visible_knowledge(bank, tmp_path, violation):
    adapter = knowledge_capabilities(bank)
    before = adapter.freeze("owner/repo")
    work = edit(bank, tmp_path / "work")
    if violation == "scope":
        path = work.root / "output/A/SKILL.md"
        path.write_text(path.read_text().replace("scope: general", "scope: other/repo"))
    elif violation == "input":
        path = work.root / "input/A/SKILL.md"
        path.chmod(0o644)
        path.write_text("tampered immutable input")
    elif violation == "delete":
        (work.root / "output/A").rename(tmp_path / "removed")
    with pytest.raises(ValueError):
        request = seal(
            adapter, work, "bad", invoked=("B@1",) if violation == "invocation" else ()
        )
        adapter.publish(request, expected_revision=before.revision)
    after = adapter.freeze("owner/repo")
    assert after.revision == before.revision
    assert after.skills == before.skills
    assert after.skill_text(after.skills[0].reference) == before.skill_text(
        before.skills[0].reference
    )
    assert adapter.query_operation(operation("bad")) is None


def test_concurrent_noops_preserve_durable_operations(bank, tmp_path):
    adapter = knowledge_capabilities(bank)
    view = adapter.freeze("owner/repo")
    proposals = [
        seal(adapter, edit(bank, tmp_path / f"work-{i}"), str(i)) for i in range(4)
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        receipts = list(
            pool.map(
                lambda proposal: adapter.publish(
                    proposal, expected_revision=view.revision
                ),
                proposals,
            )
        )
    reopened = knowledge_capabilities(open_bank(bank.root))
    assert reopened.freeze("owner/repo").revision == view.revision
    for proposal, receipt in zip(proposals, receipts, strict=True):
        assert receipt.status == "noop"
        assert reopened.query_operation(proposal.operation) == receipt
        assert reopened.recover_operation(proposal.operation) == receipt


def test_history_capability_is_real_and_separate(bank, tmp_path):
    adapter = knowledge_capabilities(bank)
    initial = adapter.freeze("owner/repo")
    work = edit(bank, tmp_path / "edit")
    (work.root / "output/A/new.txt").write_text("new")
    adapter.publish(seal(adapter, work, "A"), expected_revision=initial.revision)
    if not bank.retains_history:
        assert not isinstance(adapter, HistoricalKnowledge)
        assert not isinstance(adapter.freeze("owner/repo"), FrozenHistory)
        return
    assert isinstance(adapter, HistoricalKnowledge)
    history = adapter.freeze_history("owner/repo")
    assert isinstance(history, FrozenHistory)
    assert {item.reference.node_id for item in history.skills} == {"A@1", "A@2"}
    assert history.graph.inactive_node_ids == ("A@1",)
    assert {
        (e.source_node_id, e.target_node_id, e.relation) for e in history.graph.edges
    } == {("A@1", "A@2", "revision")}
    old = next(
        item.reference for item in history.skills if item.reference.node_id == "A@1"
    )
    history.materialize(old, tmp_path / "historical")
    assert not (tmp_path / "historical/new.txt").exists()
    earlier = adapter.freeze_history("owner/repo", revision=initial.revision)
    assert earlier.revision == initial.revision
    assert earlier.skill_text(earlier.skills[0].reference) == initial.skill_text(
        initial.skills[0].reference
    )
    assert {item.skill_id for item in earlier.skills} == {"A"}
    with pytest.raises(ValueError, match="never published"):
        adapter.freeze_history("owner/repo", revision="unknown")


@dataclass(frozen=True)
class MemoryView:
    view_id: str = "memory-view"
    revision: str = "memory-revision"

    @property
    def skills(self):
        return (
            SkillMetadata(
                SkillReference(self.view_id, "opaque-A", self.package_digest),
                "A",
                "Inspect",
                "general",
                RoutingDescription(
                    name="memory", description="memory", when_to_use="test"
                ),
            ),
        )

    @property
    def package_digest(self):
        return digest(b"memory package")

    def _check(self, reference):
        if reference != self.skills[0].reference:
            raise ValueError("unauthorized reference")

    def package(self, reference):
        self._check(reference)
        return SkillPackage(
            package_digest=self.package_digest,
            entries=(
                PackageFile(
                    relative_path=PurePosixPath("SKILL.md"),
                    content_digest=digest(b"in memory"),
                    byte_count=9,
                    mode=0o644,
                ),
            ),
        )

    def skill_text(self, reference):
        self._check(reference)
        return b"in memory"

    def materialize(self, reference, destination, *, readonly=False):
        self._check(reference)
        destination.mkdir()
        path = destination / "SKILL.md"
        path.write_bytes(self.skill_text(reference))
        path.chmod(0o444 if readonly else 0o644)
        return destination


class MemoryKnowledge:
    def freeze(self, repo_id):
        assert repo_id == "owner/repo"
        return MemoryView()


def test_same_consumer_accepts_a_non_directory_implementation(tmp_path):
    reader: CurrentKnowledge = MemoryKnowledge()
    view, manifest, data = consume(reader, tmp_path / "materialized")
    assert view.revision == "memory-revision"
    assert data == b"in memory"
    assert manifest.package_digest == view.skills[0].reference.package_digest
    assert (tmp_path / "materialized/SKILL.md").read_bytes() == data


@pytest.mark.parametrize("window", ["prepared", "committed"])
@pytest.mark.parametrize("changed", [False, True], ids=["noop", "published"])
def test_real_backend_failure_reconciles_through_public_capability(
    bank, tmp_path, window, changed
):
    from evograph.knowledge.commit import EvolutionWriter
    from evograph.knowledge.flat import FlatWriter

    adapter = knowledge_capabilities(bank)
    before = adapter.freeze("owner/repo")
    work = edit(bank, tmp_path / "failure")
    if changed:
        (work.root / "output/A/new.txt").write_text("complete package")
    request = seal(adapter, work, "interrupted")
    stage = (
        "after_prepare"
        if window == "prepared"
        else ("after_head" if bank.retains_history else "after_publish")
    )

    def fault(actual):
        if actual == stage:
            raise OSError("injected interruption")

    adapter._writer = (
        EvolutionWriter(bank, fault_injector=fault)
        if bank.retains_history
        else FlatWriter(bank, fault=fault)
    )
    with pytest.raises(OSError, match="injected interruption"):
        adapter.publish(request, expected_revision=before.revision)
    reopened = knowledge_capabilities(open_bank(bank.root))
    if window == "prepared":
        assert (
            reopened.query_operation(request.operation, request.request_digest) is None
        )
        assert reopened.freeze("owner/repo").revision == before.revision
    else:
        assert (
            reopened.query_operation(request.operation, request.request_digest)
            is not None
        )
    work.root.rename(tmp_path / "unavailable-request")
    recovered = reopened.recover_operation(request.operation, request.request_digest)
    assert recovered is not None
    assert recovered.status == ("published" if changed else "noop")
    assert (
        reopened.recover_operation(request.operation, request.request_digest)
        == recovered
    )
    after = reopened.freeze("owner/repo")
    assert after.revision == recovered.after_revision
    after.materialize(after.skills[0].reference, tmp_path / "recovered")
    assert (tmp_path / "recovered/new.txt").exists() is changed
    assert before.skill_text(before.skills[0].reference) == after.skill_text(
        after.skills[0].reference
    )
    later_work = edit(
        open_bank(bank.root),
        tmp_path / "later",
        selected=(after.skills[0].reference.node_id,),
    )
    (later_work.root / "output/A/later.txt").write_text("later")
    later = reopened.publish(
        seal(reopened, later_work, "later"), expected_revision=after.revision
    )
    again = knowledge_capabilities(open_bank(bank.root))
    assert (
        again.recover_operation(request.operation, request.request_digest) == recovered
    )
    assert again.freeze("owner/repo").revision == later.after_revision


def test_real_publication_exposes_all_packages_together(bank, tmp_path):
    from evograph.knowledge.commit import EvolutionWriter
    from evograph.knowledge.flat import FlatWriter

    adapter = knowledge_capabilities(bank)
    before = adapter.freeze("owner/repo")
    work = edit(bank, tmp_path / "work")
    (work.root / "output/A/changed.txt").write_text("updated A")
    package(work.root / "output/new")
    observed = []
    after_stage = "after_head" if bank.retains_history else "after_publish"

    def observe(stage):
        if stage in {"after_prepare", after_stage}:
            view = adapter.freeze("owner/repo")
            original = next(item for item in view.skills if item.skill_id == "A")
            paths = {
                str(entry.relative_path)
                for entry in view.package(original.reference).entries
            }
            observed.append((stage, len(view.skills), "changed.txt" in paths))

    adapter._writer = (
        EvolutionWriter(bank, fault_injector=observe)
        if bank.retains_history
        else FlatWriter(bank, fault=observe)
    )
    adapter.publish(seal(adapter, work, "atomic"), expected_revision=before.revision)
    assert observed == [("after_prepare", 1, False), (after_stage, 2, True)]


@pytest.mark.parametrize("storage_type", [SnapshotStore, FlatBankStore])
def test_local_catalog_projection_preserves_name_collision_regression(
    tmp_path, storage_type
):
    import json
    from evograph.knowledge.bank import bank_writer
    from tests.unit.evograph.test_publication_contract import initialized, editing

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
    catalog = json.loads((store.root / "skills.json").read_bytes())
    active = catalog["active"]
    assert len(active) == len(names)
    assert len({entry["path"] for entry in active}) == len(names)
    for entry in active:
        index = int(entry["skill_id"][1:])
        assert entry["name"] == names[index]
        content = (store.root / ".catalog" / entry["path"] / "SKILL.md").read_bytes()
        node = reopened.load().active_by_skill_id[entry["skill_id"]]
        assert content == reopened.load().skill_text(node)
