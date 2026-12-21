from __future__ import annotations

from copy import deepcopy
from collections.abc import Mapping
from typing import Any

from evograph.domain.operations import OperationIdentity
from evograph.knowledge.commit import PublishedState
from evograph.knowledge.errors import KnowledgeIntegrityError, PublicationConflict


def publication_suffix(state: dict[str, Any], published: PublishedState):
    receipts = published.receipts
    cursor = state["publication_cursor"]
    if cursor is None:
        start = 0
        if state["head"] != state["initial_head"]:
            raise KnowledgeIntegrityError("job revision changed without a publication")
    else:
        positions = [
            i for i, receipt in enumerate(receipts) if receipt.publication_id == cursor
        ]
        if len(positions) != 1:
            raise KnowledgeIntegrityError("job publication cursor is unavailable")
        start = positions[0] + 1
        if receipts[start - 1].commit.snapshot_id != state["head"]:
            raise KnowledgeIntegrityError("job revision disagrees with its publication")
    head = state["head"]
    suffix = receipts[start:]
    for receipt in suffix:
        if receipt.commit.base_snapshot_id != head:
            raise KnowledgeIntegrityError(
                "publication facts do not form a serial chain"
            )
        head = receipt.commit.snapshot_id
    if head != published.head:
        raise KnowledgeIntegrityError("knowledge revision lacks a publication fact")
    return suffix


def reconcile_maintenance(
    state: dict[str, Any],
    published: PublishedState,
    operations: tuple[OperationIdentity, ...],
) -> dict[str, Any]:
    suffix = publication_suffix(state, published)
    updated = deepcopy(state)
    for receipt in suffix:
        try:
            index = operations.index(receipt.operation)
        except ValueError as error:
            raise PublicationConflict(
                "bank changed outside the planned job operations"
            ) from error
        issue = updated["issues"][index]
        if receipt.commit.kind != "maintenance" or issue.get("attempt") is None:
            raise PublicationConflict("publication does not belong to a started task")
        identity = receipt.commit.commit_id
        if (
            issue.get("commit_id") is not None
            or identity in updated["completed_receipts"]
        ):
            raise KnowledgeIntegrityError("task has more than one publication identity")
        updated["completed_receipts"].append(identity)
        updated["maintenance_order"].append(index)
        issue.update(
            status="maintenance",
            commit_id=identity,
            count=len(updated["completed_receipts"]),
            head=receipt.commit.snapshot_id,
        )
        updated["publication_cursor"] = receipt.publication_id
    updated["head"] = published.head
    return updated


def reconcile_cycle(
    state: dict[str, Any], published: PublishedState, result: Mapping[str, Any]
) -> dict[str, Any]:
    expected = []
    for index, group in enumerate(result["results"]):
        for merge_index, merge in enumerate(group["merges"]):
            expected.append(
                (
                    OperationIdentity(
                        job_id=result["job_id"],
                        rollout_id=result["rollout_id"],
                        maintenance_round_id=result["maintenance_round_id"],
                        operation_id=f"{result['cycle_id']}-candidate-{index}-merge-{merge_index}",
                    ),
                    merge["commit_id"],
                )
            )
    suffix = publication_suffix(state, published)
    if (
        result["status"] != "complete"
        or result["head"] != published.head
        or [(r.operation, r.commit.commit_id) for r in suffix] != expected
        or any(r.commit.kind != "consolidation" for r in suffix)
    ):
        raise PublicationConflict("bank publications differ from the completed cycle")
    updated = deepcopy(state)
    updated["head"] = published.head
    if suffix:
        updated["publication_cursor"] = suffix[-1].publication_id
    return updated
