import json
from types import SimpleNamespace

import pytest

from evograph.application import learning
from evograph.application.learning import LearningCoordinator
from evograph.knowledge import catalog
from evograph.knowledge.commit import EvolutionWriter
from evograph.knowledge.flat import FlatBankStore, FlatWriter
from evograph.knowledge.flat_view import freeze_current
from evograph.knowledge.workspace import prepare_workspace
from evograph.runtime.consolidation import InterruptedLearningError
from tests.unit.evograph.flat_support import bank, workspace
from tests.unit.evograph.job_support import configuration
from tests.unit.evograph.knowledge_support import experiences, operation, package

pytestmark = pytest.mark.unit


async def test_first_receipt_checkpoint_write_failure_recovers_from_disk_without_republication(
    tmp_path, monkeypatch
):
    coordinator = LearningCoordinator(configuration(tmp_path, count=1))
    await coordinator.initialize()
    coordinator.state["issues"][0].update(status="running", attempt=1)
    coordinator.save()
    journal = coordinator.root / "stream-job.json"
    original_journal = journal.read_bytes()
    op = coordinator.operation(0)
    run = coordinator.run_config(0, 1)
    evidence = experiences().model_copy(update={"rollout_id": op.rollout_id})
    work = prepare_workspace(
        coordinator.store.load(),
        repo_id="owner/repo",
        selected_node_ids=(),
        destination=run.output_dir / "editing/workspace",
        workspace_id="workspace",
        maintenance_round_id=op.maintenance_round_id,
        experiences=evidence,
    )
    package(work.root / "output/new")
    hooks = SimpleNamespace(
        config=run,
        root=run.output_dir,
        experience_batch=evidence,
        session=SimpleNamespace(rollout_id=op.rollout_id),
        invocations=SimpleNamespace(invoked_node_ids=()),
        retry_policy=None,
        journal=SimpleNamespace(prefix=""),
    )
    writer_calls = []
    original_maintenance = EvolutionWriter.maintenance

    def counted_maintenance(self, *args, **kwargs):
        writer_calls.append(args[0])
        return original_maintenance(self, *args, **kwargs)

    async def editor(hooks, trial):
        return await hooks.publish_workspace(op, work)

    monkeypatch.setattr(EvolutionWriter, "maintenance", counted_maintenance)
    monkeypatch.setattr(learning, "edit_skills", editor)
    real_write = learning.atomic_write
    failed_writes = []

    def fail_receipt_checkpoint(path, data):
        if path == journal and json.loads(data)["completed_receipts"]:
            failed_writes.append(path)
            raise OSError("journal storage unavailable after Bank publication")
        return real_write(path, data)

    with monkeypatch.context() as failure:
        failure.setattr(learning, "atomic_write", fail_receipt_checkpoint)
        with pytest.raises(InterruptedLearningError, match="paused for recovery"):
            await coordinator.maintain(0, hooks, None)
    assert failed_writes
    assert coordinator.fatal_error
    assert journal.read_bytes() == original_journal
    persisted = json.loads(journal.read_bytes())
    assert persisted["completed_receipts"] == []
    assert persisted["maintenance_order"] == []
    assert persisted["issues"][0]["status"] == "running"
    receipt = EvolutionWriter(coordinator.store).recover(op)
    assert receipt is not None
    durable_head = coordinator.store.head()
    assert durable_head.snapshot_id != persisted["head"]
    work.root.rename(work.root.with_name("unavailable-workspace"))

    async def forbidden_editor(*args):
        raise AssertionError("durable receipt must not reopen the editor")

    monkeypatch.setattr(learning, "edit_skills", forbidden_editor)
    for _ in range(2):
        reopened = LearningCoordinator(coordinator.config)
        await reopened.initialize(resume=True)
        assert reopened.store.head() == durable_head
        assert reopened.state["issues"][0]["status"] == "complete"
        assert reopened.state["completed_receipts"] == [receipt.commit.commit_id]
        assert reopened.state["maintenance_order"] == [0]
        assert reopened.state["head"] == durable_head.snapshot_id
    assert writer_calls == [op]


def test_flat_catalog_failure_does_not_commit_and_later_committed_failure_recovers(
    tmp_path, monkeypatch
):
    store = bank(tmp_path)
    frozen = freeze_current(store, "owner/repo")
    old_digest = frozen.package("A@1").package_digest
    old_text = frozen.skill_text("A@1")
    work = workspace(store, tmp_path / "workspace")
    path = work.root / "output/A/SKILL.md"
    path.write_text(path.read_text() + "\nNew current guidance.\n")
    op = operation("flat-catalog-failure")

    original_head = store.head()

    def unavailable_catalog(*args, **kwargs):
        raise OSError("catalog storage unavailable")

    with monkeypatch.context() as failure:
        failure.setattr(catalog, "publish_catalog", unavailable_catalog)
        with pytest.raises(OSError, match="catalog storage unavailable"):
            FlatWriter(store).maintenance(op, work, invoked_node_ids=())
    assert store.head() == original_head
    assert FlatWriter(store).receipt(op) is None
    assert store.load().skill_text("A@1") == old_text

    def crash_after_commit(stage):
        if stage == "after_publish":
            raise OSError("committed before caller checkpoint")

    with pytest.raises(OSError, match="committed before caller checkpoint"):
        FlatWriter(store, fault=crash_after_commit).maintenance(
            op, work, invoked_node_ids=()
        )
    durable_head = store.head()
    published = FlatWriter(store).committed_publications()
    assert len(published.receipts) == 1
    assert store.load().skill_text("A@1") != old_text
    assert (store.packages.root / old_digest).exists()
    work.root.rename(work.root.with_name("unavailable-workspace"))

    def forbidden_maintenance(*args, **kwargs):
        raise AssertionError("projection recovery must not republish maintenance")

    monkeypatch.setattr(FlatWriter, "maintenance", forbidden_maintenance)
    reopened = FlatBankStore(store.root)
    receipt = FlatWriter(reopened).recover(op)
    assert receipt is not None and receipt.commit.status == "published"
    assert FlatWriter(reopened).recover(op) == receipt
    assert store.head() == durable_head
    assert FlatWriter(store).committed_publications() == published
    assert (
        json.loads((store.root / "publication.json").read_bytes())["snapshot_id"]
        == published.head
    )
    assert {path.name for path in store.packages.root.iterdir()} == {
        node.version.package_digest for node in store.audit().graph.nodes
    }
    assert not (store.packages.root / old_digest).exists()
    frozen.materialize("A@1", tmp_path / "frozen-after-recovery")
    assert (tmp_path / "frozen-after-recovery/SKILL.md").read_bytes() == old_text
    assert frozen.skill_text("A@1") == old_text
    assert not store.retains_history
    with pytest.raises(ValueError):
        store.load(original_head.snapshot_id)
