from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import uuid4
from typing import TYPE_CHECKING

from evograph.knowledge.bank import bank_writer
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.integrations.harbor.resources import ResourceRegistry
from harbor.models.trial.result import TrialResult
from harbor.models.trial.config import TrialConfig
from evograph.runtime.paths import native_trial_paths
from evograph.integrations.harbor.evaluation import (
    materialize_evaluation,
    read_evaluation,
)

if TYPE_CHECKING:
    from evograph.application.learning import LearningCoordinator


class ResumeReconciler:
    def __init__(self, coordinator: LearningCoordinator):
        self.coordinator = coordinator

    def evaluation_is_durable(self, index: int, attempt: int) -> bool:
        path = self.coordinator.result_path(index, attempt)
        if (path.parent / "evograph/evaluation.json").is_file():
            config = TrialConfig.model_validate_json(
                (path.parent / "config.json").read_bytes()
            )
            run = self.coordinator.run_config(index, attempt)
            if config.task.get_local_path().resolve() != run.harbor_task.resolve():
                raise ValueError("evaluation task differs from frozen run")
            fact = read_evaluation(path.parent, config)
            return fact is not None and fact.verifier_result is not None
        if not path.is_file():
            return False
        native = json.loads(path.read_bytes())
        return (
            native.get("finished_at") is not None
            and native.get("verifier_result") is not None
        )

    def retryable_infrastructure_failure(self, index: int) -> bool:
        issue = self.coordinator.state["issues"][index]
        attempt = issue.get("attempt", 0)
        if attempt:
            if self.evaluation_is_durable(index, attempt):
                return False
            root = self.coordinator.run_config(index, attempt).output_dir
            if any((root / name).exists() for name in ("extraction", "editing")):
                return False
            native_path = self.coordinator.result_path(index, attempt)
            if native_path.exists():
                native = json.loads(native_path.read_bytes())
                if native.get("verifier_result") is not None:
                    return False
        if issue.get("error_type") in {
            "ClaudeInstallationError",
            "GitIsolationError",
            "IsolationError",
            "NetworkContractError",
            "ResourceCleanupError",
            "SubnetAllocationError",
            "TransportError",
        }:
            return True
        attempt = issue.get("attempt", 0)
        if not attempt or issue.get("error_type") not in {
            "RuntimeError",
            "TrialAttemptsExhausted",
            "ValueError",
        }:
            return False
        root = self.coordinator.run_config(index, attempt).output_dir.parent
        details = "\n".join(
            path.read_text(errors="replace") for path in root.rglob("exception.txt")
        ).lower()
        return any(
            marker in details
            for marker in (
                "all predefined address pools have been fully subnetted",
                "environment access/transfer failed",
                "native installation prerequisites failed",
            )
        )

    async def recover(self, *, retry_failed_infrastructure: bool = False) -> None:
        await ResourceRegistry(self.coordinator.root / "resources").recover()
        for index, issue in enumerate(self.coordinator.state["issues"]):
            attempt = issue.get("attempt", 0)
            if attempt:
                run = self.coordinator.run_config(index, attempt)
                paths = native_trial_paths(run.output_dir, run.harbor_task)
                if (paths.trial_dir / "evograph/evaluation.json").exists():
                    config = TrialConfig.model_validate_json(
                        paths.config_path.read_bytes()
                    )
                    if (
                        config.task.path is None
                        or config.task.path.resolve() != run.harbor_task.resolve()
                    ):
                        raise ValueError("evaluation task differs from frozen run")
                    materialize_evaluation(paths.trial_dir, config)
            if issue["status"] == "complete":
                self.recover_result(index)
                continue
            if issue["status"] == "failed" and retry_failed_infrastructure:
                if (
                    index >= self.coordinator.state.get("completed_through", 0)
                    or not self.coordinator.runs[
                        0
                    ].method_config.method.consolidation.enabled
                ) and self.retryable_infrastructure_failure(index):
                    self.coordinator.state["status"] = "running"
                    previous_limit = issue.get(
                        "attempt_limit", self.coordinator.config.retries.max_retries + 1
                    )
                    new_limit = max(
                        previous_limit,
                        issue.get("attempt", 0)
                        + self.coordinator.config.retries.max_retries
                        + 1,
                    )
                    issue.setdefault("budget_authorizations", []).append(
                        {
                            "authorization_id": str(uuid4()),
                            "reason": "explicit_retry_failed_infrastructure",
                            "authorized_at": datetime.now(timezone.utc).isoformat(),
                            "after_attempt": issue.get("attempt", 0),
                            "previous_limit": previous_limit,
                            "new_limit": new_limit,
                        }
                    )
                    issue["attempt_limit"] = new_limit
                    issue["status"] = "pending"
                    if not self.coordinator.runs[
                        0
                    ].method_config.method.consolidation.enabled:
                        self.coordinator.state["completed_through"] = 0
                    issue.pop("error_type", None)
                    self.coordinator.save()
                continue
            if issue["status"] in {"failed", "pending"}:
                continue
            receipt = (
                None
                if self.coordinator.inference_only
                else bank_writer(self.coordinator.store).recover(
                    self.coordinator.operation(index)
                )
            )
            if receipt is not None:
                self.coordinator.record(index, receipt)
                await self.coordinator.finish_publication(
                    index, self.coordinator.run_config(index, attempt)
                )
                self.recover_result(index)
            else:
                root = self.coordinator.run_config(index, attempt).output_dir
                summary = root / "summary.json"
                if (
                    summary.is_file()
                    and json.loads(summary.read_bytes()).get("maintenance_skip_reason")
                    == "extraction_output_missing"
                ):
                    native = TrialResult.model_validate_json(
                        self.coordinator.result_path(index, attempt).read_bytes()
                    )
                    if native.finished_at is None:
                        raise ValueError(
                            "skipped maintenance lacks a finished native trial"
                        )
                    issue.update(
                        status="failed" if native.exception_info else "complete",
                        error_type=native.exception_info.exception_type
                        if native.exception_info
                        else None,
                        maintenance_skip_reason="extraction_output_missing",
                    )
                elif self.coordinator.inference_only and self.evaluation_is_durable(
                    index, attempt
                ):
                    native = TrialResult.model_validate_json(
                        self.coordinator.result_path(index, attempt).read_bytes()
                    )
                    issue.update(
                        status="failed" if native.exception_info else "complete",
                        error_type=native.exception_info.exception_type
                        if native.exception_info
                        else None,
                    )
                    self.recover_result(index)
                elif (root / "extraction").exists() or (root / "editing").exists():
                    issue.update(status="failed", error_type="InterruptedLearningError")
                elif (
                    (
                        native_path := self.coordinator.result_path(index, attempt)
                    ).is_file()
                    and (
                        native := TrialResult.model_validate_json(
                            native_path.read_bytes()
                        )
                    ).finished_at
                    is not None
                    and native.verifier_result is not None
                ):
                    issue.update(status="failed", error_type="InterruptedLearningError")
                else:
                    if attempt >= issue.get(
                        "attempt_limit", self.coordinator.config.retries.max_retries + 1
                    ):
                        issue.update(
                            status="failed", error_type="TrialAttemptsExhausted"
                        )
                    else:
                        issue["status"] = "pending"
                self.coordinator.save()

    def recover_result(self, index: int) -> None:
        if not self.coordinator.legacy_results:
            return
        target = self.coordinator.root / "results" / f"{index:06d}.json"
        if target.exists():
            return
        issue = self.coordinator.state["issues"][index]
        root = self.coordinator.run_config(index, issue["attempt"]).output_dir
        if (root / "summary.json").exists():
            result = json.loads((root / "summary.json").read_bytes())
        else:
            path = self.coordinator.result_path(index, issue["attempt"])
            native = json.loads(path.read_bytes()) if path.exists() else {}
            result = {
                "rewards": (native.get("verifier_result") or {}).get("rewards"),
                "recovered_from_receipt": True,
                "score_status": "inspect_preserved_native_artifacts",
            }
        atomic_write(target, canonical_bytes(result))
