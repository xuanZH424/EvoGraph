import asyncio
import json

import pytest

from evograph.domain.task import PublicProblem
from evograph.reuse.embedding import CachedEmbedder
from evograph.reuse.pipeline import empty_reuse, retrieve_and_route
from evograph.reuse.retrieval import retrieve
from tests.unit.evograph.test_graph_semantic_oracles import graph_fixture
from tests.unit.evograph.test_router import Reply, bank, decision


class Embeddings:
    def __init__(self):
        self.inputs = []

    def cache_identity(self):
        return {"provider": "test", "model": "two-dimensional"}

    async def embed(self, texts):
        self.inputs.extend(texts)
        return tuple((1.0, 0.0) for _ in texts)


@pytest.mark.parametrize(
    "variant", ["full", "no_repository_scope", "no_evolution_relation"]
)
async def test_router_receives_similarity_order_not_graph_order(tmp_path, variant):
    snapshot = bank(tmp_path)

    class RankedEmbeddings(Embeddings):
        async def embed(self, texts):
            vectors = {"A": (0, 1), "B": (1, 0), "F": (-1, 0)}
            return tuple(
                (1, 0) if text == "Fix B" else vectors[json.loads(text)["name"].upper()]
                for text in texts
            )

    class CheckOrder(Reply):
        async def complete(self, system, user):
            assert json.loads(user)["candidate_order"] == ["B@1", "A@1"]
            return await super().complete(system, user)

    await retrieve_and_route(
        snapshot,
        "owner/repo",
        PublicProblem(issue="Fix B"),
        CachedEmbedder(tmp_path / "vectors", RankedEmbeddings()),
        CheckOrder(decision(snapshot, ("B@1",))),
        anchor_top_n=2,
        variant=variant,
    )


def test_direct_retrieval_ranks_expanded_neighbors_and_excludes_unrelated_nodes():
    graph = graph_fixture()
    vectors = {n.version.node_id: (0, 1) for n in graph.nodes}
    vectors.update({"B@1": (1, 0), "D@1": (0.9, 0.1), "C@1": (0.8, 0.2)})
    result = retrieve(graph, None, (1, 0), vectors, anchor_top_n=1)
    assert result.anchors == ("B@1",)
    assert result.ranked_node_ids == ("B@1", "C@1", "A@1", "A@2", "A@3", "B@2")


def test_repeated_retrieval_reuses_embeddings_and_respects_scope(tmp_path):
    snapshot = bank(tmp_path)
    embedding = Embeddings()
    embedder = CachedEmbedder(tmp_path / "vectors", embedding)
    router = Reply(decision(snapshot, ("A@1",)))
    problem = PublicProblem(
        issue="Fix API",
        requirements=("Preserve behavior",),
        allowed_actions=("HOST_ONLY",),
    )

    async def run():
        first = await retrieve_and_route(
            snapshot,
            "owner/repo",
            problem,
            embedder,
            router,
        )
        inputs = tuple(embedding.inputs)
        second = await retrieve_and_route(
            snapshot,
            "owner/repo",
            problem,
            embedder,
            router,
        )
        assert tuple(embedding.inputs) == inputs
        assert first == second
        return first

    result = asyncio.run(run())
    assert result.selected_node_ids == ("A@1",)
    assert "Preserve behavior" in embedding.inputs[0]
    assert all(
        "HOST_ONLY" not in text and "Guidance F" not in text
        for text in embedding.inputs
    )
    assert set(router.prepared[0][1].candidate_graph.node_ids) == {"A@1", "B@1"}
    assert len(router.prepared) == 2


def test_model_transport_failure_propagates_after_retrieval(tmp_path):
    with pytest.raises(ConnectionError):
        asyncio.run(
            retrieve_and_route(
                bank(tmp_path),
                "owner/repo",
                PublicProblem(issue="fix"),
                CachedEmbedder(tmp_path / "cache", Embeddings()),
                Reply(ConnectionError("offline")),
            )
        )


def test_vanilla_projection_has_no_candidates_or_selection(tmp_path):
    result = empty_reuse(bank(tmp_path), "owner/repo")
    assert not result.selected_node_ids and not result.retrieval.candidate_graph.nodes
    assert result.retrieval.variant == "vanilla"
