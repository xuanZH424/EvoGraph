import math
from collections.abc import Mapping, Sequence
from typing import Annotated

from pydantic import Field

from evograph.domain.base import ContractModel, Identifier, RepositoryId
from evograph.domain.graph import GraphSnapshot
from evograph.domain.skill import VersionNodeId
from evograph.graph import GraphView
from evograph.graph.vectors import unit_vector as _unit_vector
from evograph.methods.policy import MethodPolicy, MethodVariant


class RoutingScore(ContractModel):
    node_id: VersionNodeId
    cosine_similarity: Annotated[float, Field(ge=-1, le=1, allow_inf_nan=False)]


class RetrievalResult(ContractModel):
    variant: MethodVariant = "full"
    snapshot_id: Identifier
    repo_id: RepositoryId | None
    anchors: tuple[VersionNodeId, ...]
    scores: tuple[RoutingScore, ...]
    candidate_graph: GraphView
    ranked_node_ids: tuple[VersionNodeId, ...] = ()


def ranked_candidates(
    candidates: GraphView, ranked: tuple[RoutingScore, ...]
) -> tuple[str, ...]:
    included = set(candidates.node_ids)
    return tuple(score.node_id for score in ranked if score.node_id in included)


def retrieve(
    graph: GraphSnapshot,
    repo_id: str | None,
    query_vector: Sequence[float],
    routing_vectors: Mapping[str, Sequence[float]],
    anchor_top_n: int = 3,
    *,
    variant: MethodVariant = "full",
) -> RetrievalResult:
    policy = MethodPolicy(variant)
    view = policy.visible(graph, repo_id)
    anchors, ranked = rank_anchors(view, query_vector, routing_vectors, anchor_top_n)
    candidates = policy.candidates(view, anchors)
    return RetrievalResult(
        variant=variant,
        snapshot_id=graph.snapshot_id,
        repo_id=repo_id,
        anchors=anchors,
        scores=ranked,
        candidate_graph=candidates,
        ranked_node_ids=ranked_candidates(candidates, ranked),
    )


def rank_anchors(
    view: GraphView,
    query_vector: Sequence[float],
    routing_vectors: Mapping[str, Sequence[float]],
    anchor_top_n: int,
) -> tuple[tuple[str, ...], tuple[RoutingScore, ...]]:
    if (
        isinstance(anchor_top_n, bool)
        or not isinstance(anchor_top_n, int)
        or anchor_top_n < 1
    ):
        raise ValueError("anchor_top_n must be a positive integer")
    query = _unit_vector(query_vector, "query_vector")
    skill_by_node = {node.version.node_id: node.version.skill_id for node in view.nodes}
    scores: list[RoutingScore] = []
    for node in view.nodes:
        node_id = node.version.node_id
        if node_id not in routing_vectors:
            raise ValueError(f"missing routing vector for scoped node: {node_id}")
        vector = _unit_vector(routing_vectors[node_id], f"routing vector {node_id}")
        if len(vector) != len(query):
            raise ValueError(f"routing vector dimension differs from query: {node_id}")
        similarity = math.fsum(
            left * right for left, right in zip(query, vector, strict=True)
        )
        scores.append(
            RoutingScore(
                node_id=node_id, cosine_similarity=max(-1.0, min(1.0, similarity))
            )
        )
    ranked = tuple(
        sorted(scores, key=lambda score: (-score.cosine_similarity, score.node_id))
    )
    selected: list[str] = []
    seen_skills: set[str] = set()
    for score in ranked:
        skill_id = skill_by_node[score.node_id]
        if skill_id in seen_skills:
            continue
        seen_skills.add(skill_id)
        selected.append(score.node_id)
        if len(selected) == anchor_top_n:
            break
    return tuple(selected), ranked
