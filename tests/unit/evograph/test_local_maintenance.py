import asyncio

import pytest
from evograph.knowledge.bank import bank_writer

from evograph.application.publication import PublicationCoordinator
from evograph.domain.graph import EvolutionEdge, GraphNode, GraphSnapshot
from evograph.domain.skill import RoutingDescription, SkillVersion
from evograph.graph.validation import validate_snapshot
from evograph.knowledge.commit import EvolutionWriter
from evograph.knowledge.flat import FlatWriter
from evograph.knowledge.import_bank import InitialSkill, initialize_isolated
from evograph.knowledge.snapshots import SnapshotStore
from evograph.methods.policy import MethodPolicy
from evograph.runtime import editing
from tests.unit.evograph.editing_support import setup_case
from tests.unit.evograph.flat_support import bank as flat_bank
from tests.unit.evograph.knowledge_support import experiences, package
from tests.unit.evograph.publication_support import operation, proposal

pytestmark = pytest.mark.unit


def _graph(ids, links, *, inactive=(), consolidated=()):
    nodes = []
    for node_id in ids:
        skill, number = node_id.split("@")
        nodes.append(
            GraphNode(
                version=SkillVersion(
                    node_id=node_id,
                    skill_id=skill,
                    version_no=int(number),
                    scope="general",
                    package_digest="a" * 64,
                    routing=RoutingDescription(
                        name=skill, description=skill, when_to_use=skill
                    ),
                    created_commit_id="commit-" + node_id,
                    origin="consolidation"
                    if node_id in consolidated
                    else "maintenance",
                ),
                activity="inactive" if node_id in inactive else "active",
            )
        )
    graph = GraphSnapshot(
        snapshot_id="latest",
        parent_snapshot_id=None,
        commit_id="latest-commit",
        nodes=tuple(nodes),
        edges=tuple(
            EvolutionEdge(
                source_node_id=source,
                target_node_id=target,
                relation=relation,
                evolution_commit_id="commit-" + target,
            )
            for source, target, relation in links
        ),
    )
    validate_snapshot(graph)
    return graph


@pytest.mark.parametrize("variant", ["full", "no_repository_scope"])
def test_stale_seed_resolves_revisions_without_expanding_replacement_neighbors(variant):
    graph = _graph(
        ("A@1", "A@2", "A@3", "B@1", "B@2", "X@1", "Y@1"),
        (
            ("A@1", "A@2", "revision"),
            ("A@2", "A@3", "revision"),
            ("A@1", "B@1", "derivation"),
            ("B@1", "B@2", "revision"),
            ("A@2", "X@1", "derivation"),
            ("B@2", "Y@1", "derivation"),
        ),
        inactive=("A@1", "A@2", "B@1"),
    )
    view = MethodPolicy(variant).maintenance(graph, "owner/repo", ("A@1",))
    assert set(view.node_ids) == {"A@1", "A@2", "A@3", "B@1", "B@2"}
    assert set(view.active_node_ids) == {"A@3", "B@2"}


@pytest.mark.parametrize("variant", ["full", "no_repository_scope"])
def test_consolidation_adds_parent_history_without_expanding_parent_or_target(variant):
    graph = _graph(
        ("A@1", "B@1", "B@2", "M@1", "X@1", "Y@1"),
        (
            ("B@1", "B@2", "revision"),
            ("A@1", "M@1", "consolidation"),
            ("B@2", "M@1", "consolidation"),
            ("B@2", "X@1", "derivation"),
            ("M@1", "Y@1", "derivation"),
        ),
        inactive=("A@1", "B@1", "B@2"),
        consolidated=("M@1",),
    )
    view = MethodPolicy(variant).maintenance(graph, "owner/repo", ("A@1",))
    assert set(view.node_ids) == {"A@1", "B@1", "B@2", "M@1"}
    assert view.active_node_ids == ("M@1",)
    assert len(view.edges) == 3


@pytest.mark.parametrize(
    "variant", ["full", "no_repository_scope", "no_evolution_relation"]
)
def test_empty_selection_never_exposes_existing_bank(variant):
    graph = _graph(("A@1", "B@1"), (("A@1", "B@1", "derivation"),))
    view = MethodPolicy(variant).maintenance(graph, "owner/repo", ())
    assert view.nodes == view.edges == ()


@pytest.mark.parametrize("selected", [(), ("A@1",)])
async def test_editor_handoff_uses_router_selection_and_can_create_from_empty(
    tmp_path, monkeypatch, selected
):
    hooks, trial, state, initial = setup_case(
        tmp_path,
        monkeypatch,
        selected=selected,
        mode="noop" if selected else "create-only",
    )
    hooks.reuse = hooks.reuse.model_copy(
        update={
            "retrieval": hooks.reuse.retrieval.model_copy(update={"anchors": selected})
        }
    )
    receipt = await editing.edit_skills(hooks, trial)
    workspace = state.workspace
    assert workspace.manifest.selected_node_ids == selected
    assert {p.node_id for p in workspace.manifest.editable} == set(selected)
    assert {p.name for p in (workspace.root / "input").iterdir()} == (
        {"A"} if selected else set()
    )
    assert workspace.manifest.history == ()
    store = SnapshotStore(hooks.config.bank)
    current = store.audit()
    assert current.active_by_skill_id["B"] == "B@1"
    assert (
        current.package("B@1").package_digest == initial.package("B@1").package_digest
    )
    assert len(
        bank_writer(store)
        .receipt(receipt.operation, receipt.request_digest)
        .commit.new_versions
    ) == (0 if selected else 1)
    assert state.started == 1


@pytest.mark.parametrize("selected", [("A@1",), ()])
@pytest.mark.parametrize(
    "variant", ["full", "no_repository_scope", "no_evolution_relation"]
)
async def test_editor_seeds_only_from_router_selection_across_variants(
    tmp_path, monkeypatch, selected, variant
):
    hooks, trial, state, _ = setup_case(
        tmp_path, monkeypatch, selected=selected, mode="noop"
    )
    method = hooks.config.method_config.method.model_copy(update={"variant": variant})
    hooks.config = hooks.config.model_copy(
        update={
            "method_config": hooks.config.method_config.model_copy(
                update={"method": method}
            )
        }
    )
    if variant == "no_repository_scope":
        unscoped = SnapshotStore(tmp_path / "unscoped-bank", repository_scope=False)
        skills = []
        for name in ("A", "B"):
            source = package(tmp_path / "unscoped-source" / name)
            skill = source / "SKILL.md"
            skill.write_text(skill.read_text().replace("scope: general\n", ""))
            skills.append(InitialSkill(skill_id=name, objective=name, source=source))
        snapshot = initialize_isolated(unscoped, skills)
        hooks.config = hooks.config.model_copy(update={"bank": unscoped.root})
        identity = snapshot.graph.snapshot_id
        hooks.reuse = hooks.reuse.model_copy(
            update={
                "retrieval": hooks.reuse.retrieval.model_copy(
                    update={
                        "variant": variant,
                        "snapshot_id": identity,
                        "candidate_graph": MethodPolicy(variant).visible(
                            snapshot.graph, "owner/repo"
                        ),
                    }
                ),
                "routing": hooks.reuse.routing.model_copy(
                    update={
                        "snapshot_id": identity,
                        "decision": hooks.reuse.routing.decision.model_copy(
                            update={"snapshot_id": identity}
                        ),
                    }
                ),
            }
        )
    hooks.reuse = hooks.reuse.model_copy(
        update={
            "retrieval": hooks.reuse.retrieval.model_copy(update={"anchors": ("B@1",)})
        }
    )
    await editing.edit_skills(hooks, trial)
    assert state.workspace.manifest.selected_node_ids == selected
    assert {p.node_id for p in state.workspace.manifest.editable} == set(selected)
    assert state.workspace.manifest.invocation_provenance.selected_node_ids == selected
    if variant == "no_evolution_relation":
        assert state.workspace.manifest.history == ()
        assert not (state.workspace.root / "graph.json").exists()


async def test_empty_router_creates_root_without_exposing_retrieved_history(
    tmp_path, monkeypatch
):
    hooks, trial, state, solve = setup_case(
        tmp_path, monkeypatch, selected=(), mode="create-only"
    )
    store = SnapshotStore(hooks.config.bank)
    _update(store, tmp_path, "revise-a", ("A@1",), "A")
    original_reuse = hooks.reuse

    receipt = await editing.edit_skills(hooks, trial)

    manifest = state.workspace.manifest
    assert original_reuse.retrieval.anchors == ("A@1", "B@1")
    assert manifest.selected_node_ids == ()
    assert manifest.editable == manifest.history == ()
    assert not any((state.workspace.root / "input").iterdir())
    assert not any((state.workspace.root / "history").iterdir())
    assert manifest.invocation_provenance.snapshot_id == solve.graph.snapshot_id
    assert manifest.invocation_provenance.selected_node_ids == ()
    assert hooks.reuse == original_reuse
    current = store.audit()
    assert current.active_by_skill_id["A"] == "A@2"
    assert current.active_by_skill_id["B"] == "B@1"
    durable = EvolutionWriter(store).receipt(receipt.operation, receipt.request_digest)
    assert durable is not None
    commit = durable.commit
    assert not commit.added_edges
    assert len(commit.new_versions) == 1


def _bank(tmp_path):
    store = SnapshotStore(tmp_path / "bank")
    initialize_isolated(
        store,
        [
            InitialSkill(skill_id=name, objective=name, source=package(tmp_path / name))
            for name in ("A", "B", "C")
        ],
    )
    return store


def _update(store, tmp_path, name, selected, changed, invoked=()):
    work = proposal(store.load(), tmp_path / name, selected)
    (work.root / "output" / changed / "change.txt").write_text(name)
    return EvolutionWriter(store).maintenance(
        operation(name), work, invoked_node_ids=invoked
    )


def test_historical_seed_cannot_fabricate_invocation_without_solve_snapshot(tmp_path):
    store = _bank(tmp_path)
    _update(store, tmp_path, "advance-a", ("A@1",), "A")
    work = proposal(store.load(), tmp_path / "invalid", ("A@1",))
    (work.root / "output/A/change.txt").write_text("another change")
    before = store.head()
    with pytest.raises(ValueError, match="inactive"):
        EvolutionWriter(store).maintenance(
            operation("fabricated"), work, invoked_node_ids=("A@1",)
        )
    assert store.head() == before


class _NoConflict:
    async def resolve(self, conflicts, archive):
        raise AssertionError("disjoint edits must not require a conflict resolver")


async def test_editor_uses_latest_content_without_expanding_latest_replacement(
    tmp_path, monkeypatch
):
    hooks, trial, state, solve = setup_case(
        tmp_path, monkeypatch, selected=("A@1",), mode="noop"
    )
    hooks.reuse = hooks.reuse.model_copy(
        update={
            "retrieval": hooks.reuse.retrieval.model_copy(update={"anchors": ("A@1",)})
        }
    )
    store = SnapshotStore(hooks.config.bank)
    _update(store, tmp_path, "revise-a", ("A@1",), "A")
    branch = proposal(store.load(), tmp_path / "derive-from-a2", ("A@2",))
    package(branch.root / "output/new")
    EvolutionWriter(store).maintenance(
        operation("derive-from-a2"), branch, invoked_node_ids=("A@2",)
    )
    latest = store.load()
    receipt = await editing.edit_skills(hooks, trial)
    manifest = state.workspace.manifest
    assert manifest.base_snapshot_id == latest.graph.snapshot_id
    assert manifest.invocation_provenance.snapshot_id == solve.graph.snapshot_id
    assert manifest.invocation_provenance.selected_node_ids == ("A@1",)
    assert manifest.selected_node_ids == ("A@1",)
    assert tuple(p.node_id for p in manifest.editable) == ("A@2",)
    assert tuple(p.node_id for p in manifest.history) == ("A@1",)
    assert (state.workspace.root / "input/A/change.txt").read_text() == "revise-a"
    assert receipt.status == "noop"


def observe_publication_workspaces(monkeypatch, store):
    manifests = []
    native_factory = store.publisher

    class ObservedWriter:
        def __init__(self, writer):
            self.writer = writer

        def __getattr__(self, name):
            return getattr(self.writer, name)

        def seal_maintenance(self, operation, workspace, **kwargs):
            manifests.append(workspace.manifest)
            return self.writer.seal_maintenance(operation, workspace, **kwargs)

    monkeypatch.setattr(store, "publisher", lambda: ObservedWriter(native_factory()))
    return manifests


async def test_publication_rebase_does_not_promote_editable_neighbors_to_seeds(
    tmp_path, monkeypatch
):
    store = _bank(tmp_path)
    _update(store, tmp_path, "make-b", ("A@1", "B@1"), "B", ("A@1",))
    _update(store, tmp_path, "make-c", ("B@2", "C@1"), "C", ("B@2",))
    late = proposal(store.load(), tmp_path / "late/workspace", ("A@1",))
    assert {p.skill_id for p in late.manifest.editable} == {"A", "B"}
    (late.root / "output/A/proposed.txt").write_text("local edit")
    _update(store, tmp_path, "concurrent", ("B@2",), "B")
    manifests = observe_publication_workspaces(monkeypatch, store)
    coordinator = PublicationCoordinator(store, _NoConflict(), asyncio.Lock())
    receipt = await coordinator.publish(
        operation("late"), late, experiences=experiences(), invoked_node_ids=()
    )
    assert len(manifests) == 1
    assert {p.skill_id for p in manifests[0].editable} == {"A", "B"}
    assert manifests[0].selected_node_ids == ("A@1",)
    assert manifests[0].invocation_provenance == late.manifest.invocation_provenance
    assert {
        v.node_id
        for v in bank_writer(store)
        .receipt(receipt.operation, receipt.request_digest)
        .commit.new_versions
    } == {"A@2"}
    assert store.audit().active_by_skill_id == {"A": "A@2", "B": "B@3", "C": "C@2"}


async def test_empty_creation_survives_rebase_without_importing_concurrent_bank(
    tmp_path, monkeypatch
):
    store = _bank(tmp_path)
    late = proposal(store.load(), tmp_path / "late/workspace", ())
    package(late.root / "output/new")
    _update(store, tmp_path, "concurrent", ("A@1",), "A")
    manifests = observe_publication_workspaces(monkeypatch, store)
    coordinator = PublicationCoordinator(store, _NoConflict(), asyncio.Lock())
    receipt = await coordinator.publish(
        operation("late"), late, experiences=experiences(), invoked_node_ids=()
    )
    assert len(manifests) == 1
    assert manifests[0].editable == ()
    assert manifests[0].history == ()
    assert manifests[0].selected_node_ids == ()
    assert (
        len(
            bank_writer(store)
            .receipt(receipt.operation, receipt.request_digest)
            .commit.new_versions
        )
        == 1
    )
    assert (
        bank_writer(store)
        .receipt(receipt.operation, receipt.request_digest)
        .commit.added_edges
        == ()
    )
    current = store.audit()
    assert current.active_by_skill_id["A"] == "A@2"
    assert len(current.active_by_skill_id) == 4


def test_flat_selection_remains_local_across_current_content_replacements(tmp_path):
    store = flat_bank(tmp_path)
    initial = store.load()
    original_text = initial.skill_text("A@1")
    previous_digest = initial.package("A@1").package_digest
    untouched = {node: initial.package(node).package_digest for node in ("B@1", "C@1")}
    for index in range(2):
        work = proposal(
            store.load(), tmp_path / f"flat-{index}", ("A@1",), "no_evolution_relation"
        )
        assert tuple(p.node_id for p in work.manifest.editable) == ("A@1",)
        assert work.manifest.history == ()
        assert work.manifest.graph.edges == ()
        assert {p.name for p in (work.root / "output").iterdir()} == {"A"}
        (work.root / "output/A/revision.txt").write_text(str(index))
        FlatWriter(store).maintenance(
            operation(f"flat-{index}"), work, invoked_node_ids=()
        )
        current = store.audit()
        assert current.skill_text("A@1") == original_text
        assert current.package("A@1").package_digest != previous_digest
        previous_digest = current.package("A@1").package_digest
        assert {
            node: current.package(node).package_digest for node in untouched
        } == untouched
        assert current.active_by_skill_id["A"] == "A@1"
