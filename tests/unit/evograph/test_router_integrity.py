import asyncio

import pytest

from evograph.domain.task import PublicProblem
from evograph.knowledge.commit import EvolutionWriter
from evograph.knowledge.import_bank import initialize_isolated
from evograph.knowledge.snapshots import SnapshotStore
from evograph.reuse.retrieval import retrieve
from evograph.reuse.router import route
from tests.unit.evograph.knowledge_support import operation, package, setup
from tests.unit.evograph.test_router import Reply, bank, decision


def revised(tmp_path, variant="full"):
    store, _, _, workspace = setup(tmp_path)
    path = workspace.root / "output/A/SKILL.md"
    path.write_text(path.read_text() + "\nAdditional applicability requirement.\n")
    EvolutionWriter(store).maintenance(operation(), workspace, invoked_node_ids=())
    snapshot = store.load()
    retrieved = retrieve(
        snapshot.graph,
        "owner/repo",
        (1, 0),
        {"A@1": (1, 0), "A@2": (1, 0), "B@1": (0, 1)},
        anchor_top_n=1,
        variant=variant,
    )
    return snapshot, retrieved


@pytest.mark.parametrize("variant", ["full", "no_repository_scope"])
def test_active_and_historical_versions_have_distinct_execution_rights(
    tmp_path, variant
):
    snapshot, retrieved = revised(tmp_path, variant)
    backend = Reply(decision(snapshot, ("A@2",)))
    result = asyncio.run(
        route(snapshot, retrieved, PublicProblem(issue="issue"), backend)
    )
    candidates = backend.prepared[0][1].candidate_graph
    assert set(candidates.node_ids) == {"A@1", "A@2"}
    assert set(candidates.active_node_ids) == {"A@2"}
    assert any(edge.relation == "revision" for edge in candidates.edges)
    assert result.selected_node_ids == ("A@2",)


def test_historical_choice_is_rejected_even_beside_valid_choice(tmp_path):
    snapshot, retrieved = revised(tmp_path)
    with pytest.raises(ValueError, match="inactive"):
        asyncio.run(
            route(
                snapshot,
                retrieved,
                PublicProblem(issue="issue"),
                Reply(decision(snapshot, ("A@2", "A@1"))),
            )
        )


def test_modified_candidate_metadata_fails_before_materialization(tmp_path):
    snapshot = bank(tmp_path)
    retrieved = retrieve(
        snapshot.graph,
        "owner/repo",
        (1, 0),
        {"A@1": (1, 0), "B@1": (0, 1)},
        anchor_top_n=1,
    )
    candidate = retrieved.candidate_graph
    changed = candidate.nodes[0].model_copy(update={"activity": "inactive"})
    retrieved = retrieved.model_copy(
        update={"candidate_graph": candidate.model_copy(update={"nodes": (changed,)})}
    )
    backend = Reply(decision(snapshot, ("A@1",)))
    with pytest.raises(ValueError, match="candidate graph differs"):
        asyncio.run(route(snapshot, retrieved, PublicProblem(issue="issue"), backend))
    assert backend.prepared == [] and backend.calls == 0


def test_consolidated_parents_are_available_but_not_substituted_for_model(tmp_path):
    store, snapshot, _, _ = setup(tmp_path)
    receipt = EvolutionWriter(store).consolidate(
        operation("merge"),
        base_snapshot_id=snapshot.graph.snapshot_id,
        source_node_ids=("A@1", "B@1"),
        merged_package=package(tmp_path / "merged"),
        objective="Combined guidance",
        consolidation_cycle_id="cycle-1",
    )
    snapshot = store.load()
    successor = receipt.commit.new_versions[0].node_id
    retrieved = retrieve(
        snapshot.graph,
        "owner/repo",
        (1, 0),
        {"A@1": (1, 0), "B@1": (1, 0), successor: (0, 1)},
        anchor_top_n=2,
    )
    backend = Reply(decision(snapshot, (successor,)))
    result = asyncio.run(
        route(snapshot, retrieved, PublicProblem(issue="issue"), backend)
    )
    assert set(backend.prepared[0][1].candidate_graph.node_ids) == {
        "A@1",
        "B@1",
        successor,
    }
    assert result.selected_node_ids == (successor,)
    with pytest.raises(ValueError, match="inactive"):
        asyncio.run(
            route(
                snapshot,
                retrieved,
                PublicProblem(issue="issue"),
                Reply(decision(snapshot, ("A@1", "B@1"))),
            )
        )


def test_empty_bank_does_not_require_a_model(tmp_path):
    snapshot = initialize_isolated(SnapshotStore(tmp_path / "bank"), ())
    retrieved = retrieve(snapshot.graph, "owner/repo", (1, 0), {})
    backend = Reply(RuntimeError("must not run"))
    result = asyncio.run(
        route(snapshot, retrieved, PublicProblem(issue="issue"), backend)
    )
    assert result.selected_node_ids == ()
    assert not backend.prepared and not backend.calls
    assert not result.audit.retry_required


def test_flat_variant_exposes_current_packages_without_graph_relations(tmp_path):
    snapshot = bank(tmp_path)
    retrieved = retrieve(
        snapshot.graph,
        "owner/repo",
        (1, 0),
        {"A@1": (1, 0), "B@1": (0, 1)},
        anchor_top_n=1,
        variant="no_evolution_relation",
    )
    backend = Reply(decision(snapshot, ("A@1",)))
    result = asyncio.run(
        route(snapshot, retrieved, PublicProblem(issue="issue"), backend)
    )
    candidates = backend.prepared[0][1].candidate_graph
    assert candidates.node_ids == ("A@1",)
    assert not candidates.edges
    assert result.selected_node_ids == ("A@1",)
