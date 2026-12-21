from __future__ import annotations

import asyncio
import traceback
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Annotated, cast

from pydantic import Field, model_serializer, model_validator

from evograph.runtime.budgets import StageBudget
from evograph.claude.installation import python_command
from evograph.claude.learning import LearningSessionTimeoutError
from evograph.domain.base import ContractModel
from evograph.domain.operations import OperationIdentity
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.knowledge.bank import open_bank

if TYPE_CHECKING:
    from evograph.runtime.solver import SolverHooks

Count = Annotated[int, Field(strict=True, ge=1, le=20)]


class RetryConfig(ContractModel):
    max_retries: int = Field(default=2, strict=True, ge=0, le=19)
    exclude_exceptions: tuple[str, ...] = (
        "AgentTimeoutError",
        "VerifierTimeoutError",
        "RewardFileNotFoundError",
        "RewardFileEmptyError",
        "VerifierOutputParseError",
    )
    wait_multiplier: float = Field(default=2.0, gt=0, allow_inf_nan=False)
    min_wait_sec: float = Field(default=1.0, ge=0, allow_inf_nan=False)
    max_wait_sec: float = Field(default=60.0, ge=0, allow_inf_nan=False)
    retrieval_attempts: Count = 3
    extraction_attempts: Count = 3
    editing_attempts: Count = 3
    consolidation_attempts: Count = 3
    conflict_attempts: Count | None = None
    delay_sec: Annotated[float, Field(ge=0, le=60, allow_inf_nan=False)] = 1
    consolidation_timeout_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 1800

    @model_serializer(mode="wrap")
    def serialize_compatible(self, handler):
        data = handler(self)
        if self.conflict_attempts is None:
            data.pop("conflict_attempts", None)
        return data

    @property
    def effective_conflict_attempts(self) -> int:
        return (
            self.conflict_attempts
            if self.conflict_attempts is not None
            else self.consolidation_attempts
        )

    @model_validator(mode="before")
    @classmethod
    def inherit_attempt_limit(cls, value):
        if isinstance(value, dict) and type(value.get("max_retries")) is int:
            value = dict(value)
            for role in ("retrieval", "extraction", "editing", "consolidation"):
                value.setdefault(role + "_attempts", value["max_retries"] + 1)
        return value

    def permits(self, error: str) -> bool:
        return error not in self.exclude_exceptions

    def backoff(self, attempt: int) -> float:
        if self.delay_sec == 0:
            return 0
        return float(
            min(
                self.max_wait_sec,
                self.min_wait_sec * self.wait_multiplier ** (attempt - 1),
            )
        )


def maintenance_operation(hooks: SolverHooks) -> OperationIdentity:
    if hooks.config.editing is None:
        raise ValueError("editing is disabled")
    return OperationIdentity(
        job_id=hooks.config.editing.job_id,
        rollout_id=hooks.session.rollout_id,
        maintenance_round_id="maintenance-" + hooks.session.rollout_id,
        operation_id="edit-bank",
    )


async def learning_attempts[T](
    hooks: SolverHooks, role: str, action: Callable[[], Awaitable[T]]
) -> T:
    policy = hooks.retry_policy
    count = getattr(policy, f"{role}_attempts") if policy else 1
    archive_name = "extraction" if role == "extraction" else "editing"
    budget = StageBudget(
        hooks.root / "budgets" / f"{role}.json", stage=role, limit=count
    )
    for attempt in budget.remaining():
        hooks.learning_attempt = attempt
        hooks.journal.prefix = "" if attempt == 1 else f"{role}-{attempt}-"
        try:
            with budget.invocation(attempt):
                return await action()
        except Exception as error:
            atomic_write(
                hooks.root / "retries" / f"{role}-{attempt}.json",
                canonical_bytes(
                    {
                        "role": role,
                        "attempt": attempt,
                        "error_type": type(error).__name__,
                        "message": str(error),
                        "traceback": traceback.format_exc(),
                    }
                ),
            )
            if role == "editing":
                receipt = (
                    open_bank(hooks.config.bank)
                    .publisher()
                    .recover_operation(maintenance_operation(hooks))
                )
                if receipt is not None:
                    hooks.maintenance_receipt = receipt
                    atomic_write(
                        hooks.root / "editing/commit-receipt.json",
                        canonical_bytes(receipt),
                    )
                    return cast(T, receipt)
            if isinstance(error, LearningSessionTimeoutError) or (
                role == "extraction" and getattr(hooks, "extraction_timed_out", False)
            ):
                raise
            if type(error).__name__ == "ConflictResolutionError":
                raise
            if attempt == count or (
                policy and not policy.permits(type(error).__name__)
            ):
                raise
            if hooks.isolation is None or hooks.transport is None:
                raise RuntimeError(
                    "same environment is unavailable for retry"
                ) from error
            await hooks.isolation.quiesce()
            old = hooks.root / archive_name
            if old.exists():
                old.rename(hooks.root / f"{archive_name}-attempt-{attempt}")
            if role == "editing":
                root = str(hooks.contract.paths.bank_input.parent)
                result = await hooks.transport.environment.exec(
                    python_command(
                        "import json,pathlib,sys; p=json.loads(sys.argv[1]); r=pathlib.Path(p['root']); "
                        "r.rename(r.with_name('bank-failed-'+p['attempt'])) if r.exists() else None",
                        {"root": root, "attempt": str(attempt)},
                    ),
                    user="root",
                    timeout_sec=30,
                )
                if result.return_code:
                    raise RuntimeError(
                        "could not preserve failed editor scratch bank"
                    ) from error
            await asyncio.sleep(policy.backoff(attempt) if policy else 0)
        finally:
            hooks.journal.prefix = ""
    raise RuntimeError("unreachable attempt state")
