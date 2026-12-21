import asyncio

import pytest

from evograph.application.publication import PublicationCoordinator
from evograph.knowledge.flat import FlatWriter
from evograph.knowledge.flat_view import freeze_current
from evograph.knowledge.workspace import prepare_workspace
from tests.unit.evograph.flat_support import bank, workspace
from tests.unit.evograph.knowledge_support import experiences, operation, package

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "mode",
    [
        "conflict",
        "identical",
        "disjoint",
        "unchanged",
        "missing",
        "invalid_scope",
        "failure",
    ],
)
async def test_current_only_rebase_is_atomic_and_uses_retained_trial_evidence(
    tmp_path, mode
):
    store = bank(tmp_path)
    frozen = freeze_current(store, "owner/repo")
    first = workspace(store, tmp_path / "first")
    (first.root / "output/A/change.txt").write_text("published")
    FlatWriter(store).maintenance(operation("first"), first, invoked_node_ids=())
    head = store.head()
    objects = {p.name for p in store.packages.root.iterdir()}
    late = prepare_workspace(
        frozen,
        repo_id="owner/repo",
        selected_node_ids=("A@1", "C@1"),
        destination=tmp_path / "late/workspace",
        workspace_id="late",
        maintenance_round_id="round",
        experiences=experiences(),
        variant="no_evolution_relation",
    )
    if mode != "unchanged":
        skill = "C" if mode == "disjoint" else "A"
        (late.root / "output" / skill / "change.txt").write_text(
            "published" if mode == "identical" else "proposed"
        )
    calls = []

    class Resolver:
        async def resolve(self, groups, archive):
            calls.append(groups)
            (group,) = groups
            assert group.skill_id == "A"
            assert [name for name, _ in group.history] == ["base", "current"]
            assert (group.current / "change.txt").read_text() == "published"
            assert (group.proposed / "change.txt").read_text() == "proposed"
            assert not (group.history[0][1] / "change.txt").exists()
            if mode == "failure":
                raise RuntimeError("merge failed")
            if mode == "missing":
                return {}
            if mode == "invalid_scope":
                return {"A": package(tmp_path / "invalid", scope="another/repo")}
            result = package(tmp_path / "merged", scope="owner/repo")
            (result / "change.txt").write_text("published + proposed")
            return {"A": result}

    coordinator = PublicationCoordinator(store, Resolver(), asyncio.Lock())
    if mode in {"missing", "invalid_scope", "failure"}:
        with pytest.raises((RuntimeError, ValueError)):
            await coordinator.publish(
                operation("late"), late, experiences=experiences(), invoked_node_ids=()
            )
        assert store.head() == head
        assert {p.name for p in store.packages.root.iterdir()} == objects
        assert FlatWriter(store).recover(operation("late")) is None
    else:
        receipt = await coordinator.publish(
            operation("late"), late, experiences=experiences(), invoked_node_ids=()
        )
        assert receipt.status == (
            "noop" if mode in {"identical", "unchanged"} else "published"
        )
        assert store.publisher().recover_operation(operation("late")) == receipt
        current = store.load()
        current.materialize("A@1", tmp_path / "current")
        assert (tmp_path / "current/change.txt").read_text() == (
            "published + proposed" if mode == "conflict" else "published"
        )
    assert len(calls) == int(
        mode in {"conflict", "missing", "invalid_scope", "failure"}
    )
    assert not store.retains_history
    assert store.audit().graph.edges == ()
    assert not (store.root / "snapshots").exists()
