from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import PurePosixPath
from typing import Protocol

from evograph.domain.base import (
    ContractModel,
    Identifier,
    NonEmptyStr,
    RepositoryId,
    Sha256,
)
from evograph.domain.skill import VersionNodeId, scope_fields
from evograph.domain.task import PublicProblem
from evograph.graph import induced, validate_selection
from evograph.knowledge.io import canonical_bytes, digest
from evograph.knowledge.contracts import KnowledgeSnapshot
from evograph.methods.policy import MethodPolicy
from evograph.prompts.roles import router_prompt
from evograph.reuse.retrieval import RetrievalResult

ROUTER_PROMPT_VERSION = "evograph-router-v2"
ROUTER_OUTPUT_PATH = "/evograph/routing/output/selection.json"


class RouterBackend(Protocol):
    async def prepare(
        self, snapshot: KnowledgeSnapshot, retrieval: RetrievalResult
    ) -> Mapping[str, str]: ...

    async def complete(self, system: str, user: str) -> str: ...


class RouterSelection(ContractModel):
    node_id: VersionNodeId
    reason: NonEmptyStr = "Selected by the routing agent"
    preconditions: tuple[NonEmptyStr, ...] = ()


class RouterDecision(ContractModel):
    snapshot_id: Identifier
    selections: tuple[RouterSelection, ...]
    reject_reason_if_empty: NonEmptyStr | None = None


class RouterIssue(ContractModel):
    index: int | None = None
    reason: str


class RouterAudit(ContractModel):
    snapshot_id: Identifier
    anchors: tuple[VersionNodeId, ...]
    prompt_digest: Sha256
    raw_response: str
    issues: tuple[RouterIssue, ...]
    selected_node_ids: tuple[VersionNodeId, ...]
    fallback_used: bool = False
    retry_required: bool = False


class RouterResult(ContractModel):
    snapshot_id: Identifier
    repo_id: RepositoryId | None
    prompt_version: str = ROUTER_PROMPT_VERSION
    prompt_digest: Sha256
    response_digest: Sha256
    decision: RouterDecision
    audit: RouterAudit | None = None

    @property
    def selected_node_ids(self) -> tuple[str, ...]:
        return tuple(item.node_id for item in self.decision.selections)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("router JSON contains duplicate keys")
        result[key] = value
    return result


async def route(
    snapshot: KnowledgeSnapshot,
    retrieval: RetrievalResult,
    problem: PublicProblem,
    backend: RouterBackend,
    *,
    max_selected: int = 5,
    router_prompt_template: str | None = None,
    record_audit: Callable[[RouterAudit], None] | None = None,
) -> RouterResult:
    if type(max_selected) is not int or max_selected < 0:
        raise ValueError("router max_selected must be a nonnegative integer")
    if retrieval.snapshot_id != snapshot.graph.snapshot_id:
        raise ValueError("router retrieval belongs to a different snapshot")
    candidate = retrieval.candidate_graph
    policy = MethodPolicy(retrieval.variant)
    visible = policy.visible(snapshot.graph, retrieval.repo_id)
    if candidate != induced(visible, candidate.node_ids):
        raise ValueError(
            "router candidate graph differs from the frozen scoped snapshot"
        )

    can_select = bool(candidate.active_node_ids) and max_selected > 0
    directories = dict(await backend.prepare(snapshot, retrieval)) if can_select else {}
    if can_select:
        if set(directories) != set(candidate.node_ids):
            raise ValueError(
                "router directories must cover exactly the candidate graph"
            )
        for directory in directories.values():
            if (
                not isinstance(directory, str)
                or not PurePosixPath(directory).is_absolute()
                or ".." in PurePosixPath(directory).parts
            ):
                raise ValueError(
                    "router candidate directories must be absolute container paths"
                )
        if len(set(directories.values())) != len(directories):
            raise ValueError("router candidate versions require distinct directories")

    system = (
        router_prompt_template.replace("{max_selected}", str(max_selected))
        if router_prompt_template is not None
        else router_prompt(retrieval.variant, max_selected)
    )
    payload_input: dict[str, object] = {
        "snapshot_id": snapshot.graph.snapshot_id,
        "public_problem": problem.model_dump(mode="json"),
        "candidate_directories": directories,
        "candidate_order": retrieval.ranked_node_ids or candidate.node_ids,
        "output_path": ROUTER_OUTPUT_PATH,
    }
    if policy.repository_scope:
        payload_input["repo_id"] = retrieval.repo_id
    if policy.evolution:
        version_bookkeeping = {"origin", "package_digest", "created_commit_id"}
        payload_input["candidate_graph"] = candidate.model_dump(
            mode="json",
            exclude={
                "nodes": {
                    "__all__": {
                        "version": version_bookkeeping
                        if policy.repository_scope
                        else version_bookkeeping | {"scope"}
                    }
                },
                "edges": {"__all__": {"evolution_commit_id"}},
            },
        )
    else:
        payload_input["candidates"] = [
            {
                "node_id": node.version.node_id,
                **scope_fields(node.version),
                "routing": node.version.routing.model_dump(mode="json"),
            }
            for node in candidate.nodes
        ]
    user = canonical_bytes(payload_input).decode("utf-8")
    response = (
        await backend.complete(system, user)
        if can_select
        else '{"selected_node_ids":[]}'
    )
    selected: tuple[str, ...] = ()
    issues: list[RouterIssue] = []
    try:
        payload = json.loads(response, object_pairs_hook=_unique_keys)
        if (
            not isinstance(payload, dict)
            or set(payload) != {"selected_node_ids"}
            or not isinstance(payload["selected_node_ids"], list)
            or any(
                not isinstance(node_id, str) for node_id in payload["selected_node_ids"]
            )
        ):
            raise ValueError("router output violates the JSON skill list contract")
        proposed = tuple(payload["selected_node_ids"])
        validate_selection(candidate, proposed, max_selected=max_selected)
        selected = proposed
    except (ValueError, TypeError) as error:
        issues.append(RouterIssue(reason=str(error)))
    audit = RouterAudit(
        snapshot_id=snapshot.graph.snapshot_id,
        anchors=retrieval.anchors,
        prompt_digest=digest({"system": system, "user": user}),
        raw_response=response,
        issues=tuple(issues),
        selected_node_ids=selected,
        retry_required=bool(issues),
    )
    if record_audit is not None:
        record_audit(audit)
    if issues:
        raise ValueError("; ".join(issue.reason for issue in issues))
    return RouterResult(
        snapshot_id=snapshot.graph.snapshot_id,
        repo_id=retrieval.repo_id,
        prompt_digest=audit.prompt_digest,
        response_digest=digest(response.encode("utf-8")),
        decision=RouterDecision(
            snapshot_id=snapshot.graph.snapshot_id,
            selections=tuple(RouterSelection(node_id=node_id) for node_id in selected),
            reject_reason_if_empty="No skills selected" if not selected else None,
        ),
        audit=audit,
    )
