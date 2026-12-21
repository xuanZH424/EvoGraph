from typing import Annotated, Literal

from pydantic import Field

from evograph.domain.base import ContractModel, NonEmptyStr


class SolverOutcome(ContractModel):
    schema_version: Literal[1] = 1
    trial_id: NonEmptyStr
    session_id: NonEmptyStr | None = None
    termination: Literal[
        "not_started",
        "completed",
        "timeout",
        "nonzero_exit",
        "failed_to_start",
        "cancelled",
        "failed",
        "unknown",
    ]
    budget_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None
    elapsed_sec: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None
    exit_code: int | None = None
    error_type: NonEmptyStr | None = None
