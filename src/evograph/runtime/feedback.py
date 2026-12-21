from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, Protocol, Self

from pydantic import model_validator

from evograph.domain.base import ContractModel, Identifier, Sha256
from evograph.domain.evidence import (
    NonNegativeInt,
    ReportAvailability,
    TestCounts,
    TestExecution,
    TestFinding,
    TestOutcome,
    TestReport,
)
from evograph.domain.task import NativeFeedbackArtifact, TaskContract
from evograph.knowledge.io import atomic_write, canonical_bytes, sync_directory


class OutputDownloadEnvironment(Protocol):
    async def download_file(
        self, source_path: str, target_path: Path | str
    ) -> None: ...


class CapturedNativeOutput(ContractModel):
    """Host-private metadata; it must never be used as an agent artifact manifest."""

    artifact: NativeFeedbackArtifact
    available: bool
    host_path: Path | None = None
    sha256: Sha256 | None = None
    byte_count: NonNegativeInt | None = None
    error_type: str | None = None
    error_message: str | None = None

    @model_validator(mode="after")
    def validate_availability(self) -> Self:
        observed = (self.host_path, self.sha256, self.byte_count)
        if self.available:
            if any(value is None for value in observed):
                raise ValueError(
                    "available native output requires path, digest and size"
                )
            if self.error_type is not None or self.error_message is not None:
                raise ValueError(
                    "available native output cannot include download error"
                )
        elif any(value is not None for value in observed):
            raise ValueError("unavailable native output cannot claim observed bytes")
        return self


class NativeOutputCapture(ContractModel):
    """Availability of each profile-declared file, including missing optional logs."""

    entries: tuple[CapturedNativeOutput, ...]
    visibility: Literal["host_private"] = "host_private"

    @model_validator(mode="after")
    def unique_entries(self) -> Self:
        identifiers = [entry.artifact.artifact_id for entry in self.entries]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("native output capture contains duplicate artifact IDs")
        return self


async def collect_native_outputs(
    environment: OutputDownloadEnvironment,
    contract: TaskContract,
    destination: Path,
) -> NativeOutputCapture:

    if destination.is_symlink():
        raise ValueError("native output destination cannot be a symlink")
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination.chmod(0o700)
    captured = []
    for artifact in contract.native_verifier.artifacts:
        host_path = destination / artifact.artifact_id
        if host_path.is_symlink():
            raise ValueError("native output target cannot be a symlink")
        with tempfile.TemporaryDirectory(prefix=".capture-", dir=destination) as temp:
            staged = Path(temp) / "download"
            try:
                await environment.download_file(str(artifact.environment_path), staged)
                if staged.is_symlink() or not staged.is_file():
                    raise ValueError("native output download did not produce a file")
                staged.chmod(0o600)
                with staged.open("rb") as stream:
                    sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
                    os.fsync(stream.fileno())
                byte_count = staged.stat().st_size
                os.replace(staged, host_path)
                sync_directory(destination)
            except Exception as error:  # noqa: BLE001
                captured.append(
                    CapturedNativeOutput(
                        artifact=artifact,
                        available=False,
                        error_type=type(error).__name__,
                        error_message=str(error),
                    )
                )
            else:
                captured.append(
                    CapturedNativeOutput(
                        artifact=artifact,
                        available=True,
                        host_path=host_path.absolute(),
                        sha256=sha256,
                        byte_count=byte_count,
                    )
                )
    result = NativeOutputCapture(entries=tuple(captured))
    atomic_write(destination / "capture.json", canonical_bytes(result))
    return result


def build_minimal_test_report(
    capture: NativeOutputCapture,
    *,
    report_id: Identifier,
    rewards: Mapping[str, object] | None,
    verification_error: Exception | None,
    command_started: bool | None = None,
) -> TestReport:

    reward = rewards.get("reward") if rewards is not None else None
    recognized = type(reward) in (int, float) and reward in (0, 1)
    overall: Literal["passed", "failed", "unknown"] = "unknown"
    if recognized:
        overall = "passed" if reward == 1 else "failed"
    available = any(entry.available for entry in capture.entries)
    required_missing = any(
        entry.artifact.required_for_complete_run and not entry.available
        for entry in capture.entries
    )
    verification_state: Literal["complete", "partial", "unavailable"]
    if verification_error is None and recognized and available and not required_missing:
        verification_state = "complete"
    elif available or recognized:
        verification_state = "partial"
    else:
        verification_state = "unavailable"

    termination: Literal["completed", "timeout", "unknown"] = "completed"
    if isinstance(verification_error, TimeoutError):
        termination = "timeout"
    elif verification_error is not None:
        termination = "unknown"

    observation = (
        "Native grading wrapper reported a passing outcome."
        if overall == "passed"
        else "Native grading wrapper reported a failing outcome."
        if overall == "failed"
        else "Native grading wrapper outcome is unavailable or not a standard binary reward."
    )
    if verification_error is not None:
        observation += " Verification did not finish normally; repository test details are unknown."
    else:
        observation += " Repository test details have not been parsed."

    return TestReport(
        report_id=report_id,
        verification_state=verification_state,
        execution=TestExecution(
            command_started=command_started,
            exit_code=None,
            termination=termination,
            phases_observed=("unknown",),
        ),
        outcome=TestOutcome(
            overall=overall,
            counts=TestCounts(
                level="grading_wrapper" if recognized else "unknown",
                passed=None,
                failed=None,
                skipped=None,
                errors=None,
            ),
        ),
        findings=(
            TestFinding(
                finding_id="native-verifier-summary",
                stage="unknown",
                category="grading_wrapper_outcome",
                observation=observation,
                allowed_source_locations=(),
                evidence_refs=(),
                certainty="observed" if recognized else "unknown",
            ),
        ),
        availability=ReportAvailability(
            raw_logs_available=any(
                entry.available and entry.artifact.format == "text"
                for entry in capture.entries
            ),
            structured_report_available=any(
                entry.available
                and entry.artifact.format
                in {
                    "ctrf_grading_wrapper",
                    "swebench_report",
                    "swebenchpro_test_results",
                }
                for entry in capture.entries
            ),
            parser_status="partial" if available or recognized else "unavailable",
            truncation=False,
            omitted_private_detail_categories=(
                "private_test_identity",
                "hidden_assertion_expectation",
                "reference_patch",
            ),
        ),
    )
