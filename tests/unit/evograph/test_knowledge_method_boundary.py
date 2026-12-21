import asyncio

import pytest

from evograph.application.publication import PublicationCoordinator
from evograph.knowledge.flat import FlatBankStore
from evograph.knowledge.snapshots import SnapshotStore
from evograph.knowledge.workspace import prepare_workspace
from tests.unit.evograph.test_publication_contract import initialized
from tests.unit.evograph.knowledge_support import experiences, operation


class BankCapabilities:
    def __init__(self, store):
        self._store = store

    @property
    def retains_history(self):
        return self._store.retains_history

    @property
    def repository_scope(self):
        return self._store.repository_scope

    def load(self):
        return self._store.load()

    def task_view(self, repo_id, snapshot_id=None):
        return self._store.task_view(repo_id, snapshot_id)

    def inspect_proposal(self, workspace):
        return self._store.inspect_proposal(workspace)

    def publisher(self):
        return self._store.publisher()


class NoConflict:
    async def resolve(self, conflicts, destination):
        raise AssertionError("independent edits must not invoke conflict model")


@pytest.mark.parametrize("storage_type", [SnapshotStore, FlatBankStore])
async def test_publication_and_frozen_reads_through_layout_free_capabilities(
    tmp_path, storage_type
):
    store = initialized(tmp_path, storage_type)
    api = BankCapabilities(store)
    old = api.task_view("owner/repo")
    node = old.active_by_skill_id["S0"]
    content = old.skill_text(node)
    view_id = old.graph.snapshot_id
    destination = tmp_path / "arbitrary-projection"
    old.materialize(node, destination, readonly=True)
    assert (destination / "SKILL.md").read_bytes() == content
    workspace = prepare_workspace(
        old,
        repo_id="owner/repo",
        selected_node_ids=(node,),
        destination=tmp_path / "workspace",
        workspace_id="workspace",
        maintenance_round_id="round",
        experiences=experiences(),
        variant="full" if api.retains_history else "no_evolution_relation",
    )
    (workspace.root / "output/S0/SKILL.md").write_bytes(
        content + b"\nNew supported guidance.\n"
    )
    publisher = PublicationCoordinator(api, NoConflict(), asyncio.Lock())
    receipt = await publisher.publish(
        operation("A"), workspace, experiences=experiences(), invoked_node_ids=()
    )
    assert receipt.status == "published"
    current = api.task_view("owner/repo")
    assert b"New supported guidance." in current.skill_text(
        current.active_by_skill_id["S0"]
    )
    assert old.skill_text(node) == content
    assert old.graph.snapshot_id == view_id
    assert store.publisher().recover_operation(operation("A")) == receipt
    reopened = storage_type(store.root)
    assert reopened.publisher().recover_operation(operation("A")) == receipt
    if api.retains_history:
        assert api.task_view("owner/repo", view_id).skill_text(node) == content
    else:
        assert not current.graph.edges
        with pytest.raises(ValueError, match="older task view"):
            api.task_view("owner/repo", view_id)
    second = prepare_workspace(
        current,
        repo_id="owner/repo",
        selected_node_ids=tuple(current.active_by_skill_id.values()),
        destination=tmp_path / "noop",
        workspace_id="noop",
        maintenance_round_id="round",
        experiences=experiences(),
        variant="full" if api.retains_history else "no_evolution_relation",
    )
    noop = await publisher.publish(
        operation("B"), second, experiences=experiences(), invoked_node_ids=()
    )
    assert noop.status == "noop"
    assert (
        await publisher.publish(
            operation("A"), workspace, experiences=experiences(), invoked_node_ids=()
        )
        == receipt
    )
    assert api.task_view("owner/repo").graph.snapshot_id == current.graph.snapshot_id
