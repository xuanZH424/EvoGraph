import pytest

from evograph.domain.task import PublicProblem
from evograph.reuse.embedding import CachedEmbedder
from evograph.reuse.pipeline import retrieve_and_route
from evograph.reuse.strategy import CandidateSet, use_retrieval_strategy
from tests.unit.evograph.test_reuse_pipeline import Embeddings
from tests.unit.evograph.test_router import Reply, bank, decision


class Select:
    name = "selected"
    version = "1"

    def __init__(self, selection, snapshot_id=None):
        self.selection, self.snapshot_id = selection, snapshot_id

    def validate(self, parameters):
        if parameters:
            raise ValueError("unexpected strategy parameter")

    async def __call__(self, view, problem, embedder, **kwargs):
        assert "F@1" not in view.node_ids
        return CandidateSet(
            snapshot_id=self.snapshot_id or view.snapshot_id, node_ids=self.selection
        )


@pytest.mark.parametrize("selection", [("A@1",), ("B@1", "A@1")])
async def test_different_legal_candidates_are_consumed_with_order(tmp_path, selection):
    snapshot = bank(tmp_path)
    router = Reply(decision(snapshot, (selection[0],)))
    with use_retrieval_strategy(Select(selection)):
        result = await retrieve_and_route(
            snapshot,
            "owner/repo",
            PublicProblem(issue="Fix API"),
            CachedEmbedder(tmp_path / "cache", Embeddings()),
            router,
            strategy_name="selected",
        )
    assert result.selected_node_ids == (selection[0],)
    assert router.prepared[0][1].ranked_node_ids == selection
    assert set(router.prepared[0][1].candidate_graph.node_ids) == set(selection)


@pytest.mark.parametrize(
    "selection,snapshot_id,limit",
    [
        (("F@1",), None, 3),
        (("A@1",), "other", 3),
        (("A@1", "A@1"), None, 3),
        (("A@1", "B@1"), None, 1),
    ],
)
async def test_invalid_strategy_cannot_reach_router(
    tmp_path, selection, snapshot_id, limit
):
    snapshot = bank(tmp_path)
    router = Reply(decision(snapshot, ("A@1",)))
    with (
        use_retrieval_strategy(Select(selection, snapshot_id)),
        pytest.raises(ValueError, match="authorized view"),
    ):
        await retrieve_and_route(
            snapshot,
            "owner/repo",
            PublicProblem(issue="Fix API"),
            CachedEmbedder(tmp_path / "cache", Embeddings()),
            router,
            strategy_name="selected",
            max_candidates=limit,
        )
    assert not router.calls and not router.prepared


async def test_current_only_strategy_sees_no_history_and_bad_config_fails_early(
    tmp_path,
):
    snapshot = bank(tmp_path)
    router = Reply(decision(snapshot, ("A@1",)))

    class Current(Select):
        async def __call__(self, view, problem, embedder, **kwargs):
            assert not view.edges
            assert all(n.activity == "active" for n in view.nodes)
            return await super().__call__(view, problem, embedder, **kwargs)

    backend = Embeddings()
    with use_retrieval_strategy(Current(("A@1",))):
        await retrieve_and_route(
            snapshot,
            "owner/repo",
            PublicProblem(issue="Fix"),
            CachedEmbedder(tmp_path / "cache", backend),
            router,
            strategy_name="selected",
            variant="no_evolution_relation",
        )
        with pytest.raises(ValueError, match="parameter"):
            await retrieve_and_route(
                snapshot,
                "owner/repo",
                PublicProblem(issue="Fix"),
                CachedEmbedder(tmp_path / "cache", backend),
                router,
                strategy_name="selected",
                strategy_parameters={"unknown": True},
            )
    assert not backend.inputs


async def test_empty_authorized_view_needs_no_vector_service(tmp_path):
    from evograph.knowledge.import_bank import initialize_isolated
    from evograph.knowledge.snapshots import SnapshotStore
    from evograph.methods.policy import MethodPolicy
    from evograph.reuse.strategy import GraphCosineStrategy

    snapshot = initialize_isolated(SnapshotStore(tmp_path / "empty"), ())

    class Unused:
        async def embed(self, *args, **kwargs):
            raise AssertionError("no candidate exists to compare")

    view = MethodPolicy("full").visible(snapshot.graph, "owner/repo")
    result = await GraphCosineStrategy()(
        view, None, Unused(), variant="full", top_n=3, parameters={}
    )
    assert result.snapshot_id == view.snapshot_id
    assert result.node_ids == result.anchors == result.scores == ()
