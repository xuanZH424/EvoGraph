from collections.abc import Callable
from typing import Any

from evograph.domain.base import ContractModel
from evograph.domain.task import PublicProblem
from evograph.knowledge.contracts import KnowledgeSnapshot
from evograph.methods.policy import MethodPolicy, MethodVariant
from evograph.reuse.embedding import CachedEmbedder
from evograph.reuse.retrieval import RetrievalResult
from evograph.reuse.strategy import resolve_strategy
from evograph.graph.view import induced
from evograph.reuse.router import RouterAudit, RouterBackend, RouterResult, route


class ReuseResult(ContractModel):
    retrieval: RetrievalResult
    routing: RouterResult

    @property
    def selected_node_ids(self) -> tuple[str, ...]:
        return self.routing.selected_node_ids


async def retrieve_and_route(
    snapshot: KnowledgeSnapshot,
    repo_id: str | None,
    problem: PublicProblem,
    embedder: CachedEmbedder,
    router: RouterBackend,
    *,
    anchor_top_n: int = 3,
    max_selected: int = 5,
    variant: MethodVariant = "full",
    active_top_k: int = 3,
    router_prompt_template: str | None = None,
    record_audit: Callable[[RouterAudit], None] | None = None,
    strategy_name: str = "graph-cosine",
    strategy_version: str = "1",
    strategy_parameters: dict[str, Any] | None = None,
    max_candidates: int = 10000,
) -> ReuseResult:
    if type(anchor_top_n) is not int or anchor_top_n < 1:
        raise ValueError("anchor_top_n must be a positive integer")
    if type(max_selected) is not int or max_selected < 0:
        raise ValueError("max_selected must be a nonnegative integer")
    policy = MethodPolicy(variant)
    view = policy.visible(snapshot.graph, repo_id)
    parameters = strategy_parameters or {}
    strategy = resolve_strategy(strategy_name, strategy_version, parameters)
    candidates = await strategy(
        view,
        problem,
        embedder,
        variant=variant,
        top_n=anchor_top_n if policy.evolution else active_top_k,
        parameters=parameters,
    )
    if (
        candidates.snapshot_id != view.snapshot_id
        or len(candidates.node_ids) != len(set(candidates.node_ids))
        or len(candidates.node_ids) > max_candidates
        or not set(candidates.node_ids) <= set(view.node_ids)
        or not set(candidates.anchors) <= set(view.node_ids)
        or not {s.node_id for s in candidates.scores} <= set(view.node_ids)
    ):
        raise ValueError("retrieval candidates violate the authorized view or limits")
    retrieval = RetrievalResult(
        variant=variant,
        snapshot_id=view.snapshot_id,
        repo_id=repo_id,
        anchors=candidates.anchors,
        scores=candidates.scores,
        candidate_graph=induced(view, candidates.node_ids),
        ranked_node_ids=candidates.node_ids,
    )
    routing = await route(
        snapshot,
        retrieval,
        problem,
        router,
        max_selected=max_selected,
        router_prompt_template=router_prompt_template,
        record_audit=record_audit,
    )
    return ReuseResult(retrieval=retrieval, routing=routing)


def empty_reuse(snapshot: KnowledgeSnapshot, repo_id: str) -> ReuseResult:
    from evograph.graph.view import induced
    from evograph.knowledge.io import digest
    from evograph.reuse.retrieval import RetrievalResult
    from evograph.reuse.router import RouterDecision, RouterResult

    identity = snapshot.graph.snapshot_id
    return ReuseResult(
        retrieval=RetrievalResult(
            variant="vanilla",
            snapshot_id=identity,
            repo_id=repo_id,
            anchors=(),
            scores=(),
            candidate_graph=induced(snapshot.graph, ()),
        ),
        routing=RouterResult(
            snapshot_id=identity,
            repo_id=repo_id,
            prompt_digest=digest(b"vanilla:no-router"),
            response_digest=digest(b"vanilla:no-router"),
            decision=RouterDecision(snapshot_id=identity, selections=()),
        ),
    )
