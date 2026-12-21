from typing import Literal, Self

from pydantic import Field, model_validator

from evograph.domain.base import ContractModel, Identifier, Sha256


class BudgetAuthorization(ContractModel):
    authorization_id: Identifier
    reason: Literal["explicit_retry_failed_infrastructure"]
    authorized_at: str
    after_attempt: int = Field(strict=True, ge=0)
    previous_limit: int = Field(strict=True, ge=1)
    new_limit: int = Field(strict=True, ge=1)

    @model_validator(mode="after")
    def valid_allocation(self) -> Self:
        if self.new_limit < self.previous_limit or self.new_limit <= self.after_attempt:
            raise ValueError("invalid explicit budget allocation")
        return self


class StreamingIssueState(ContractModel):
    maintenance_skip_reason: Literal["extraction_output_missing"] | None = None
    status: Literal["pending", "running", "maintenance", "complete", "failed"]
    rollout_id: Identifier
    attempt: int | None = Field(default=None, strict=True, ge=1)
    attempt_limit: int | None = Field(default=None, strict=True, ge=1)
    budget_authorizations: tuple[BudgetAuthorization, ...] = ()
    retrieval_start_head: Identifier | None = None
    commit_id: Identifier | None = None
    count: int | None = Field(default=None, strict=True, ge=1)
    head: Identifier | None = None
    error_type: str | None = None

    @model_validator(mode="after")
    def consistent_attempt(self) -> Self:
        grants = self.budget_authorizations
        if grants:
            if self.attempt_limit != grants[-1].new_limit or len(
                {g.authorization_id for g in grants}
            ) != len(grants):
                raise ValueError(
                    "attempt allocation disagrees with authorization ledger"
                )
            if any(a.new_limit != b.previous_limit for a, b in zip(grants, grants[1:])):
                raise ValueError("budget authorization chain is discontinuous")
        if self.status in {"running", "maintenance"} and self.attempt is None:
            raise ValueError("active issue requires a recorded attempt")
        if (
            self.attempt_limit is not None
            and self.attempt is not None
            and self.attempt > self.attempt_limit
        ):
            raise ValueError("issue attempt exceeds its recorded retry allowance")
        if (self.commit_id is None) != (self.count is None) or (
            self.commit_id is None
        ) != (self.head is None):
            raise ValueError(
                "publication identity, order and head must be recorded together"
            )
        return self


class StreamingJobState(ContractModel):
    schema_version: Literal["3"] = "3"
    completed_through: int = Field(default=0, strict=True, ge=0)
    cycle_base_head: Identifier | None = None
    job_id: Identifier
    fingerprint: Sha256
    initial_head: Identifier
    publication_cursor: Identifier | None
    head: Identifier
    status: Literal["running", "complete", "complete_with_failures", "interrupted"]
    completed_receipts: tuple[Identifier, ...]
    maintenance_order: tuple[int, ...]
    issues: tuple[StreamingIssueState, ...]

    @model_validator(mode="after")
    def consistent_publications(self) -> Self:
        if self.completed_through > len(self.issues):
            raise ValueError("completed boundary exceeds the planned issues")
        if len({issue.rollout_id for issue in self.issues}) != len(self.issues):
            raise ValueError("each issue requires a distinct rollout identity")
        if any(
            issue.status not in {"complete", "failed"}
            for issue in self.issues[: self.completed_through]
        ):
            raise ValueError("completed interval contains unfinished issues")
        if self.cycle_base_head is not None and (
            self.completed_through == len(self.issues)
            or self.cycle_base_head != self.head
            or self.status in {"complete", "complete_with_failures"}
        ):
            raise ValueError(
                "active consolidation baseline disagrees with job progress"
            )
        if (
            len(self.completed_receipts) != len(self.maintenance_order)
            or len(set(self.completed_receipts)) != len(self.completed_receipts)
            or len(set(self.maintenance_order)) != len(self.maintenance_order)
        ):
            raise ValueError(
                "streaming publications must have unique receipts and issues"
            )
        for issue in self.issues:
            if issue.maintenance_skip_reason is not None and (
                issue.status not in {"complete", "failed"}
                or issue.commit_id is not None
                or issue.count is not None
            ):
                raise ValueError("skipped maintenance cannot have a publication")
        for position, (index, receipt) in enumerate(
            zip(self.maintenance_order, self.completed_receipts, strict=True), 1
        ):
            if index < 0 or index >= len(self.issues):
                raise ValueError("maintenance order references an unknown issue")
            issue = self.issues[index]
            if (
                issue.commit_id != receipt
                or issue.count != position
                or issue.head is None
                or issue.status not in {"maintenance", "complete"}
            ):
                raise ValueError("issue publication disagrees with ordered receipts")
        if {
            i for i, issue in enumerate(self.issues) if issue.commit_id is not None
        } != set(self.maintenance_order):
            raise ValueError("streaming issue has an uncounted receipt")
        if self.status in {"complete", "complete_with_failures"}:
            if any(i.status not in {"complete", "failed"} for i in self.issues):
                raise ValueError("completed streaming job has unfinished issues")
            if (self.status == "complete_with_failures") != any(
                i.status == "failed" for i in self.issues
            ):
                raise ValueError("streaming terminal status disagrees with failures")
        return self


def validate_execution_state(
    state: StreamingJobState,
    *,
    job_id: str,
    fingerprint: str,
    rollout_ids: tuple[str, ...],
    interval: int | None,
) -> None:
    if state.job_id != job_id or state.fingerprint != fingerprint:
        raise ValueError("job identity or inputs changed; cannot resume")
    if tuple(issue.rollout_id for issue in state.issues) != rollout_ids:
        raise ValueError("persisted rollout identities differ from the ordered plan")
    total = len(rollout_ids)
    size = interval or total
    boundaries = {0, total, *range(size, total, size)}
    if state.completed_through not in boundaries:
        raise ValueError("completed boundary splits a consolidation interval")
    if (
        state.status in {"complete", "complete_with_failures"}
        and state.completed_through != total
    ):
        raise ValueError("terminal job has an unfinished interval barrier")
    if state.cycle_base_head is not None:
        if interval is None:
            raise ValueError("disabled consolidation cannot have an active baseline")
        if state.completed_through + size > total:
            raise ValueError(
                "partial interval cannot have an active consolidation baseline"
            )
        end = min(state.completed_through + size, total)
        if any(
            issue.status not in {"complete", "failed"}
            for issue in state.issues[state.completed_through : end]
        ):
            raise ValueError("consolidation began before its interval finished")
    if interval is not None:
        end = min(state.completed_through + size, total)
        if any(issue.status != "pending" for issue in state.issues[end:]):
            raise ValueError("later issues started before the consolidation barrier")
