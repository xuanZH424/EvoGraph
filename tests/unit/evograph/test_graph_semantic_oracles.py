import math
import random

import pytest

from evograph.domain.graph import EvolutionEdge, GraphNode, GraphSnapshot
from evograph.domain.skill import RoutingDescription, SkillVersion
from evograph.graph.consolidation import candidate_groups, local_families
from evograph.graph.traversal import expand, resolve
from evograph.graph.validation import validate_snapshot
from evograph.graph.view import induced
from evograph.reuse.retrieval import retrieve


def graph_fixture():
    ids = ("A@1", "A@2", "A@3", "B@1", "B@2", "C@1", "D@1")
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
                    origin="seed" if node_id == "A@1" else "maintenance",
                ),
                activity="inactive" if node_id in {"A@1", "A@2", "B@1"} else "active",
            )
        )
    links = (
        ("A@1", "A@2", "revision"),
        ("A@2", "A@3", "revision"),
        ("A@1", "B@1", "derivation"),
        ("B@1", "B@2", "revision"),
        ("A@1", "C@1", "derivation"),
        ("C@1", "D@1", "derivation"),
    )
    return GraphSnapshot(
        snapshot_id="graph",
        parent_snapshot_id=None,
        commit_id="latest",
        nodes=tuple(nodes),
        edges=tuple(
            EvolutionEdge(
                source_node_id=a,
                target_node_id=b,
                relation=relation,
                evolution_commit_id="commit-" + b,
            )
            for a, b, relation in links
        ),
    )


def test_scope_nominations_ignore_edges_history_and_other_repositories():
    graph = graph_fixture()
    data = graph.model_dump()
    data["edges"] = ()
    data["nodes"][-1]["version"]["scope"] = "owner/repo"
    graph = GraphSnapshot.model_validate(data)
    vectors = {
        "A@3": (1, 0),
        "B@2": (1, 1),
        "C@1": (0, 2),
        "D@1": (1, 0),
    }
    assert candidate_groups(graph, vectors) == ()
    (group,) = candidate_groups(graph, vectors, use_evolution=False)
    assert group.sources == ("A@3", "B@2", "C@1")
    assert {n.source: n.target for n in group.nominations} == {
        "A@3": "B@2",
        "B@2": "A@3",
        "C@1": "B@2",
    }


def cosine_oracle(left, right):
    return sum(
        (a / math.hypot(*left)) * (b / math.hypot(*right))
        for a, b in zip(left, right, strict=True)
    )


def test_replacement_and_one_hop_expansion_survive_json_roundtrip():
    graph = GraphSnapshot.model_validate_json(graph_fixture().model_dump_json())
    validate_snapshot(graph)
    view = induced(graph, (n.version.node_id for n in graph.nodes))
    assert resolve(view, ("A@1",)) == {"A@1", "A@2", "A@3"}
    assert set(expand(view, ("A@1",)).node_ids) == {
        "A@1",
        "A@2",
        "A@3",
        "B@1",
        "B@2",
        "C@1",
    }
    assert set(expand(view, ("B@1",)).node_ids) == {
        "A@1",
        "A@2",
        "A@3",
        "B@1",
        "B@2",
        "C@1",
    }
    assert local_families(graph) == (("A@3", "B@2", "C@1"), ("C@1", "D@1"))


@pytest.mark.parametrize("seed", range(12))
def test_retrieval_and_merge_scores_match_independent_oracle(seed):
    graph = graph_fixture()
    rng = random.Random(seed)
    vectors = {
        n.version.node_id: tuple(rng.uniform(-2, 2) for _ in range(7))
        for n in graph.nodes
    }
    query = tuple(rng.uniform(-2, 2) for _ in range(7))
    expected = sorted(vectors, key=lambda n: (-cosine_oracle(query, vectors[n]), n))
    expected_anchors = []
    seen_skills = set()
    for node_id in expected:
        skill = node_id.split("@")[0]
        if skill not in seen_skills:
            seen_skills.add(skill)
            expected_anchors.append(node_id)
    result = retrieve(graph, None, query, vectors, anchor_top_n=3)
    assert result.anchors == tuple(expected_anchors[:3])
    assert tuple(s.node_id for s in result.scores) == tuple(expected)
    assert tuple(s.cosine_similarity for s in result.scores) == pytest.approx(
        tuple(cosine_oracle(query, vectors[n]) for n in expected), abs=1e-14
    )

    neighbors = {
        "A@3": {"B@2", "C@1"},
        "B@2": {"A@3", "C@1"},
        "C@1": {"A@3", "B@2", "D@1"},
        "D@1": {"C@1"},
    }
    choices = {
        n: min(peers, key=lambda p: (-cosine_oracle(vectors[n], vectors[p]), p))
        for n, peers in neighbors.items()
    }
    components = [{n} for n in neighbors]
    for source, target in choices.items():
        touched = [group for group in components if source in group or target in group]
        components = [group for group in components if group not in touched]
        components.append(set().union(*touched))
    candidates = candidate_groups(graph, vectors)
    assert {c.sources for c in candidates} == {tuple(sorted(c)) for c in components}
    for candidate in candidates:
        assert {n.source: n.target for n in candidate.nominations} == {
            n: choices[n] for n in candidate.sources
        }
        expected_scores = [
            cosine_oracle(vectors[n], vectors[choices[n]]) for n in candidate.sources
        ]
        assert candidate.score == pytest.approx(
            sum(expected_scores) / len(expected_scores)
        )


@pytest.mark.parametrize("scale", [1.0, 1e300, 1e-300])
def test_ties_negative_scores_and_scale_do_not_change_selection(scale):
    graph = graph_fixture()
    vectors = {n.version.node_id: (-scale, 0.0) for n in graph.nodes}
    result = retrieve(graph, None, (scale, 0.0), vectors, anchor_top_n=99)
    assert result.anchors == ("A@1", "B@1", "C@1", "D@1")
    assert tuple(score.node_id for score in result.scores) == (
        "A@1",
        "A@2",
        "A@3",
        "B@1",
        "B@2",
        "C@1",
        "D@1",
    )
    assert all(score.cosine_similarity == -1 for score in result.scores)
    (candidate,) = candidate_groups(graph, vectors)
    assert candidate.sources == ("A@3", "B@2", "C@1", "D@1")
    assert {n.source: n.target for n in candidate.nominations} == {
        "A@3": "B@2",
        "B@2": "A@3",
        "C@1": "A@3",
        "D@1": "C@1",
    }


def test_anchor_deduplication_keeps_historical_expansion_and_defaults_to_top_three():
    graph = graph_fixture()
    vectors = {
        "A@1": (1.0, 0.0),
        "A@2": (0.95, 0.2),
        "A@3": (0.99, 0.1),
        "B@1": (0.8, 0.6),
        "B@2": (0.7, 0.7),
        "C@1": (0.6, 0.8),
        "D@1": (0.0, 1.0),
    }
    top_two = retrieve(graph, None, (1.0, 0.0), vectors, anchor_top_n=2)
    assert top_two.anchors == ("A@1", "B@1")
    assert {"A@3", "B@2", "C@1"} <= set(top_two.candidate_graph.node_ids)
    default_result = retrieve(graph, None, (1.0, 0.0), vectors)
    assert default_result.anchors == ("A@1", "B@1", "C@1")
    top_five = retrieve(graph, None, (1.0, 0.0), vectors, anchor_top_n=5)
    assert top_five.anchors == ("A@1", "B@1", "C@1", "D@1")


def test_revision_only_history_can_win_the_skill_anchor():
    graph = graph_fixture()
    vectors = {n.version.node_id: (0.0, 1.0) for n in graph.nodes}
    vectors["A@2"] = (1.0, 0.0)
    result = retrieve(graph, None, (1.0, 0.0), vectors)
    assert result.anchors == ("A@2", "B@1", "C@1")
    assert "A@3" in result.candidate_graph.active_node_ids


def test_empty_graph_has_no_retrieval_or_merge_candidates():
    graph = GraphSnapshot(
        snapshot_id="empty",
        parent_snapshot_id=None,
        commit_id="seed",
        nodes=(),
        edges=(),
    )
    result = retrieve(graph, None, (1.0, 0.0), {})
    assert result.anchors == result.scores == result.candidate_graph.nodes == ()
    assert candidate_groups(graph, {}) == ()


@pytest.mark.parametrize("top_n", [0, -1, True, 1.5])
def test_invalid_anchor_limits_are_rejected(top_n):
    with pytest.raises(ValueError, match="positive integer"):
        retrieve(graph_fixture(), None, (1.0, 0.0), {}, anchor_top_n=top_n)


@pytest.mark.parametrize("algorithm", ["retrieve", "merge"])
def test_vector_dimension_mismatch_is_rejected(algorithm):
    graph = graph_fixture()
    vectors = {n.version.node_id: (1.0, 0.0) for n in graph.nodes}
    vectors["D@1"] = (1.0, 0.0, 0.0)
    with pytest.raises(ValueError, match="dimension"):
        if algorithm == "retrieve":
            retrieve(graph, None, (1.0, 0.0), vectors)
        else:
            candidate_groups(graph, vectors)


@pytest.mark.parametrize("defect", ["cycle", "missing_revision", "duplicate_edge"])
def test_invalid_evolution_histories_are_rejected(defect):
    data = graph_fixture().model_dump()
    if defect == "cycle":
        data["edges"] += (
            {
                "source_node_id": "D@1",
                "target_node_id": "A@1",
                "relation": "derivation",
                "evolution_commit_id": "commit-A@1",
            },
        )
    elif defect == "missing_revision":
        data["edges"] = tuple(e for e in data["edges"] if e["target_node_id"] != "A@2")
    else:
        data["edges"] += (data["edges"][0],)
    with pytest.raises(ValueError):
        validate_snapshot(GraphSnapshot.model_validate(data))


def test_durable_revision_chain_then_merge_retains_all_snapshots(tmp_path):
    from evograph.knowledge.commit import EvolutionWriter
    from evograph.knowledge.snapshots import SnapshotStore
    from evograph.knowledge.workspace import prepare_workspace
    from tests.unit.evograph.knowledge_support import setup, operation, package

    store, initial, batch, _ = setup(tmp_path)
    histories = [initial.graph]
    immutable_files = {}
    for number in range(2, 7):
        current = SnapshotStore(store.root).audit()
        work = prepare_workspace(
            current,
            repo_id="owner/repo",
            selected_node_ids=(f"A@{number - 1}",),
            destination=tmp_path / f"work-{number}",
            workspace_id=f"work-{number}",
            maintenance_round_id="round",
            experiences=batch,
        )
        (work.root / "output/A/resources/check.bin").write_bytes(
            f"version-{number}".encode()
        )
        EvolutionWriter(store).maintenance(
            operation(f"edit-{number}"), work, invoked_node_ids=()
        )
        reopened = SnapshotStore(store.root).audit()
        assert reopened.active_by_skill_id == {"A": f"A@{number}", "B": "B@1"}
        histories.append(reopened.graph)
        for graph in histories:
            assert SnapshotStore(store.root).load(graph.snapshot_id).graph == graph
            graph_path = store.root / "snapshots" / graph.snapshot_id / "graph.json"
            assert graph_path.read_bytes() == immutable_files.setdefault(
                graph.snapshot_id, graph_path.read_bytes()
            )

    receipt = EvolutionWriter(store).consolidate(
        operation("merge-final"),
        base_snapshot_id=histories[-1].snapshot_id,
        source_node_ids=("A@6", "B@1"),
        merged_package=package(tmp_path / "merged"),
        objective="Combined guidance",
        consolidation_cycle_id="cycle",
    )
    (merged,) = receipt.commit.new_versions
    final = SnapshotStore(store.root).audit()
    assert final.active_by_skill_id == {merged.skill_id: merged.node_id}
    assert len(final.graph.nodes) == 8
    assert {
        (e.source_node_id, e.target_node_id, e.relation) for e in final.graph.edges
    } == {
        *((f"A@{i}", f"A@{i + 1}", "revision") for i in range(1, 6)),
        ("A@6", merged.node_id, "consolidation"),
        ("B@1", merged.node_id, "consolidation"),
    }
    view = induced(final.graph, (n.version.node_id for n in final.graph.nodes))
    assert resolve(view, ("A@1",)) == {*(f"A@{i}" for i in range(1, 7)), merged.node_id}
    for graph in histories:
        assert SnapshotStore(store.root).audit(graph.snapshot_id).graph == graph
        assert store.is_published(graph.snapshot_id)
