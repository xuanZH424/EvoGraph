from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Protocol

from evograph.domain.base import ContractModel, Identifier
from evograph.domain.task import PublicProblem
from evograph.graph.view import GraphView
from evograph.methods.policy import MethodPolicy, MethodVariant
from evograph.reuse.embedding import (
    CachedEmbedder,
    ISSUE_TEXT_VERSION,
    ROUTING_TEXT_VERSION,
    routing_text,
)
from evograph.reuse.retrieval import rank_anchors, ranked_candidates, RoutingScore


class CandidateSet(ContractModel):
    snapshot_id: Identifier
    node_ids: tuple[str, ...]
    anchors: tuple[str, ...] = ()
    scores: tuple[RoutingScore, ...] = ()


class RetrievalStrategy(Protocol):
    name: str
    version: str

    def validate(self, parameters: Mapping[str, Any]) -> None: ...

    async def __call__(
        self,
        view: GraphView,
        problem: PublicProblem,
        embedder: CachedEmbedder,
        *,
        variant: MethodVariant,
        top_n: int,
        parameters: Mapping[str, Any],
    ) -> CandidateSet: ...


class GraphCosineStrategy:
    name = "graph-cosine"
    version = "1"

    def validate(self, parameters: Mapping[str, Any]) -> None:
        if parameters:
            raise ValueError("graph-cosine has no additional strategy parameters")

    async def __call__(self, view, problem, embedder, *, variant, top_n, parameters):
        self.validate(parameters)
        entries = view.nodes
        if not entries:
            return CandidateSet(snapshot_id=view.snapshot_id, node_ids=())
        query = (
            await embedder.embed(
                (problem.retrieval_text(),), text_format=ISSUE_TEXT_VERSION
            )
        )[0]
        vectors = await embedder.embed(
            tuple(routing_text(n.version.routing) for n in entries),
            text_format=ROUTING_TEXT_VERSION,
        )
        anchors, ranked = rank_anchors(
            view,
            query,
            {
                node.version.node_id: vector
                for node, vector in zip(entries, vectors, strict=True)
            },
            top_n,
        )
        candidates = MethodPolicy(variant).candidates(view, anchors)
        return CandidateSet(
            snapshot_id=view.snapshot_id,
            node_ids=ranked_candidates(candidates, ranked),
            anchors=anchors,
            scores=ranked,
        )


_strategy: ContextVar[RetrievalStrategy | None] = ContextVar(
    "evograph_retrieval_strategy", default=None
)


@contextmanager
def use_retrieval_strategy(strategy: RetrievalStrategy):
    token = _strategy.set(strategy)
    try:
        yield
    finally:
        _strategy.reset(token)


def resolve_strategy(
    name: str, version: str, parameters: Mapping[str, Any]
) -> RetrievalStrategy:
    strategy = _strategy.get() or GraphCosineStrategy()
    if (strategy.name, strategy.version) != (name, version):
        raise ValueError(
            "configured retrieval strategy is not supplied by the composition"
        )
    strategy.validate(parameters)
    return strategy
