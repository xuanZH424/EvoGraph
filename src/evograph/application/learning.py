from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from evograph.domain.operations import OperationIdentity
from evograph.domain.task import TaskInput
from evograph.knowledge.contracts import KnowledgeSnapshot
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.knowledge.bank import open_bank, bank_writer
from evograph.knowledge.capabilities import publication_receipt
from evograph.methods.binding import bind_bank
from evograph.runtime.conflicts import publish_proposal
from evograph.integrations.harbor.resources import (
    ResourceCleanupError,
    ResourceRegistry,
)
from evograph.runtime.consolidation import InterruptedLearningError, run_cycle
from evograph.runtime.editing import edit_skills
from evograph.runtime.job import (
    JobConfig,
    input_fingerprint,
)
from evograph.runtime.job_state import StreamingJobState, validate_execution_state
from evograph.runtime.paths import native_result_path
from evograph.runtime.progress import NativeProgress
from evograph.runtime.retries import learning_attempts
from evograph.runtime.solver import M4RunConfig, load_run_config, run_solver
from evograph.application.recovery import ResumeReconciler
from evograph.application.publication_journal import (
    publication_suffix,
    reconcile_cycle,
    reconcile_maintenance,
)
from evograph.knowledge.errors import KnowledgeIntegrityError, PublicationConflict


RESOURCE_RECOVERY_RETRY_BACKOFF_SEC = 2.0


class FrozenInputUnavailable(RuntimeError):
    pass


class LearningCoordinator:
    def __init__(
        self,
        config: JobConfig,
        *,
        solver_callback: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        legacy_results: bool = True,
    ):
        self.solver_callback = solver_callback
        self.legacy_results = legacy_results
        self.config = config
        self.root = config.job_dir.resolve()
        self.runs = tuple(load_run_config(p) for p in config.runs)
        self.bank = self.runs[0].bank
        self.store = open_bank(self.bank)
        self.vanilla = self.runs[0].method_config.method.variant == "vanilla"
        self.inference_only = (
            self.vanilla or not self.runs[0].method_config.method.maintenance_enabled
        )
        self.maintenance_lock = asyncio.Lock()
        self.state: dict[str, Any] = {}
        self.fatal_error = False
        self._input_snapshots: dict[int, KnowledgeSnapshot] = {}
        self.progress: NativeProgress | None = None
        common = None
        for run in self.runs:
            if run.bank != self.bank:
                raise ValueError("job requires one independent bank")
            if self.inference_only:
                if run.extraction is not None or run.editing is not None:
                    raise ValueError("inference-only jobs cannot run learning stages")
            elif run.extraction is None or run.editing is None:
                raise ValueError("learning experiments require extraction and editing")
            signature = run.model_dump(
                mode="json", exclude={"task_input", "harbor_task", "output_dir"}
            )
            if common is not None and signature != common:
                raise ValueError(
                    "runtime and method settings must remain fixed across the job"
                )
            common = signature
        if len(set(config.runs)) != len(config.runs):
            raise ValueError("duplicate issue configuration")

    def save(self) -> None:
        StreamingJobState.model_validate(self.state)
        atomic_write(self.root / "stream-job.json", canonical_bytes(self.state))

    def operation(self, index: int) -> OperationIdentity:
        rollout = self.state["issues"][index]["rollout_id"]
        return OperationIdentity(
            job_id=self.config.job_id,
            rollout_id=rollout,
            maintenance_round_id="maintenance-" + rollout,
            operation_id="edit-bank",
        )

    def run_config(self, index: int, attempt: int) -> M4RunConfig:
        run = self.runs[index]
        values: dict[str, Any] = {
            "output_dir": self.root / "issues" / f"{index:06d}" / f"attempt-{attempt}",
            "resource_registry": self.root / "resources",
        }
        if run.editing:
            values["editing"] = run.editing.model_copy(
                update={"job_id": self.config.job_id}
            )
        return run.model_copy(update=values)

    def result_path(self, index: int, attempt: int) -> Path:
        return native_result_path(
            self.run_config(index, attempt).output_dir, self.runs[index].harbor_task
        )

    def _accept_publication_state(self, updated: dict[str, Any]) -> None:
        for current, replacement in zip(
            self.state["issues"], updated["issues"], strict=True
        ):
            current.clear()
            current.update(replacement)
        self.state.update(
            {key: value for key, value in updated.items() if key != "issues"}
        )

    def record(self, index: int, receipt) -> None:
        if receipt.operation != self.operation(index):
            raise ValueError("maintenance receipt belongs to a different trial")
        published = bank_writer(self.store).committed_publications()
        normalized = publication_receipt(receipt)
        committed = next(
            (r for r in published.receipts if publication_receipt(r) == normalized),
            None,
        )
        if committed is None:
            raise ValueError("maintenance receipt is not committed in this bank")
        updated = reconcile_maintenance(
            self.state,
            published,
            tuple(self.operation(i) for i in range(len(self.runs))),
        )
        if updated["issues"][index].get("commit_id") != committed.commit.commit_id:
            raise ValueError("receipt was assigned to another trial")
        self._accept_publication_state(updated)
        self.save()

    def assert_bank_current(self) -> None:
        try:
            if publication_suffix(
                self.state, bank_writer(self.store).committed_publications()
            ):
                raise PublicationConflict("bank changed outside the job checkpoint")
        except (KnowledgeIntegrityError, PublicationConflict):
            self.fatal_error = True
            raise

    async def finish_publication(self, index, run) -> None:
        self.assert_bank_current()
        self.state["issues"][index]["status"] = "complete"
        self.save()

    def intervals(self):
        consolidation = self.runs[0].method_config.method.consolidation
        size = consolidation.interval if consolidation.enabled else len(self.runs)
        for start in range(0, len(self.runs), size):
            yield start, min(start + size, len(self.runs))

    async def finish_interval(self, start: int, end: int) -> None:
        if (start, end) not in set(self.intervals()):
            raise ValueError("unknown execution interval")
        if end <= self.state.get("completed_through", 0):
            return
        if start != self.state.get("completed_through", 0):
            raise ValueError("interval completion is out of order")
        if self.fatal_error or any(
            i["status"] not in {"complete", "failed"}
            for i in self.state["issues"][start:end]
        ):
            raise InterruptedLearningError("interval still has unfinished publication")
        run = self.run_config(end - 1, self.state["issues"][end - 1].get("attempt", 1))
        consolidation = run.method_config.method.consolidation
        if consolidation.enabled and end - start == consolidation.interval:
            cycle_id = f"cycle-{end:06d}"
            base = self.state.get("cycle_base_head")
            if base is None:
                self.assert_bank_current()
                base = self.state["head"]
                self.state["cycle_base_head"] = base
                self.save()
            result = await run_cycle(
                run,
                self.config.retries,
                self.root / "cycles" / cycle_id,
                cycle_id=cycle_id,
                job_id=self.config.job_id,
                rollout_id=self.state["issues"][end - 1]["rollout_id"],
                maintenance_round_id=self.operation(end - 1).maintenance_round_id,
                base_snapshot_id=base,
            )
            self._accept_publication_state(
                reconcile_cycle(
                    self.state, bank_writer(self.store).committed_publications(), result
                )
            )
        self.state["completed_through"] = end
        self.state["cycle_base_head"] = None
        self.save()

    async def maintain(self, index, hooks, trial) -> None:
        if self.fatal_error:
            raise InterruptedLearningError("publication paused for recovery")

        async def publish(operation, workspace):
            async with self.maintenance_lock:
                if self.fatal_error:
                    raise InterruptedLearningError("publication paused for recovery")
                self.assert_bank_current()
                try:
                    receipt = await publish_proposal(
                        hooks,
                        trial,
                        operation,
                        workspace,
                        publication_lock=self.maintenance_lock,
                    )
                    self.record(index, receipt)
                    await self.finish_publication(index, hooks.config)
                    return receipt
                except BaseException as primary:
                    try:
                        receipt = bank_writer(self.store).recover(self.operation(index))
                        if receipt is not None:
                            self.fatal_error = True
                            self.record(index, receipt)
                        else:
                            self.assert_bank_current()
                    except BaseException as secondary:
                        self.fatal_error = True
                        raise primary from secondary
                    raise

        hooks.publish_workspace = publish
        await learning_attempts(hooks, "editing", lambda: edit_skills(hooks, trial))
        if self.fatal_error:
            raise InterruptedLearningError("publication paused for recovery")

    def input_snapshot(self, index: int) -> KnowledgeSnapshot:
        if self.inference_only:
            self.assert_bank_current()
        if index in self._input_snapshots:
            return self._input_snapshots[index]
        issue = self.state["issues"][index]
        initial = issue.get("retrieval_start_head")
        task = TaskInput.model_validate_json(self.runs[index].task_input.read_bytes())
        snapshot = self.store.task_view(
            task.repo_id, initial if self.store.retains_history else None
        )
        if (
            not self.store.retains_history
            and initial is not None
            and snapshot.graph.snapshot_id != initial
        ):
            raise FrozenInputUnavailable(
                "Original flat bank view is unavailable; refusing newer task knowledge"
            )
        issue["retrieval_start_head"] = snapshot.graph.snapshot_id
        self._input_snapshots[index] = snapshot
        return snapshot

    async def execute(self, index: int) -> None:
        try:
            await self._execute(index)
        finally:
            self._input_snapshots.pop(index, None)

    def _write_resource_failure(
        self, index: int, attempt: int, error: Exception
    ) -> None:
        from datetime import datetime, timezone

        run = self.run_config(index, attempt)
        failure_path = run.output_dir / "failure.json"
        target_path = (
            run.output_dir / "cleanup-failure.json"
            if failure_path.exists()
            else failure_path
        )
        payload = {
            "exception_type": "ResourceCleanupError",
            "exception_message": f"{type(error).__name__}: {error}",
            "exception_traceback": "",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            atomic_write(target_path, canonical_bytes(payload))
        except OSError:
            pass

    async def _admit_resources(self) -> Exception | None:
        registry = ResourceRegistry(self.root / "resources")
        try:
            registry.admit()
            return None
        except ResourceCleanupError:
            pass
        except Exception as error:  # noqa: BLE001
            return error
        try:
            await registry.recover_blocking()
            registry.admit()
            return None
        except Exception as error:  # noqa: BLE001
            return error

    async def _recover_scope_resources(self, scope: Path) -> Exception | None:
        registry = ResourceRegistry(self.root / "resources")
        for attempt in range(2):
            try:
                await registry.recover(scope)
                return None
            except Exception as error:  # noqa: BLE001
                if attempt == 0 and isinstance(
                    error, (TimeoutError, ResourceCleanupError)
                ):
                    if RESOURCE_RECOVERY_RETRY_BACKOFF_SEC > 0:
                        await asyncio.sleep(RESOURCE_RECOVERY_RETRY_BACKOFF_SEC)
                    continue
                return error
        return None

    async def _execute(self, index: int) -> None:
        issue = self.state["issues"][index]
        admit_error = await self._admit_resources()
        if admit_error is not None:
            self._write_resource_failure(
                index, issue.get("attempt", 0) or 1, admit_error
            )
            issue.update(status="failed", error_type="ResourceCleanupError")
            self.save()
            return
        policy = self.config.retries
        attempt_limit = issue.get("attempt_limit", policy.max_retries + 1)
        for attempt in range(issue.get("attempt", 0) + 1, attempt_limit + 1):
            run = self.run_config(index, attempt)
            issue.update(
                status="running",
                attempt=attempt,
            )
            self.save()

            async def maintain(hooks, trial):
                await self.maintain(index, hooks, trial)

            try:
                snapshot = None if self.vanilla else self.input_snapshot(index)
                self.save()
                result = await (self.solver_callback or run_solver)(
                    run,
                    rollout_id=issue["rollout_id"],
                    retry_policy=policy,
                    bank_snapshot=snapshot,
                    maintenance_handler=None if self.inference_only else maintain,
                    retry_verification=attempt < attempt_limit,
                    **(
                        {
                            "progress_hook": self.progress.callback(
                                f"{run.harbor_task.name}__{index:06d}"
                            )
                        }
                        if self.progress is not None
                        else {}
                    ),
                )
            except Exception as error:  # noqa: BLE001
                result = {
                    "error_type": type(error).__name__,
                    "learning_sessions_executed": (
                        run.output_dir / "extraction"
                    ).exists(),
                    "editing_session_executed": (run.output_dir / "editing").exists(),
                    "rewards": None,
                }
            cleanup_error = await self._recover_scope_resources(run.output_dir)
            if self.fatal_error:
                raise InterruptedLearningError(
                    "a committed maintenance cycle requires recovery; new publication stopped"
                )
            receipt = (
                None
                if self.inference_only
                else bank_writer(self.store).recover(self.operation(index))
            )
            if receipt is not None and issue["status"] != "complete":
                async with self.maintenance_lock:
                    self.record(index, receipt)
                    await self.finish_publication(index, run)
            if self.legacy_results:
                atomic_write(
                    self.root / "results" / f"{index:06d}.json", canonical_bytes(result)
                )
            if cleanup_error is not None:
                self._write_resource_failure(index, attempt, cleanup_error)
            if issue["status"] == "complete":
                return
            if cleanup_error is not None:
                raw_error = result.get("error_type")
                effective_error = (
                    str(raw_error)
                    if raw_error and str(raw_error) != "TimeoutError"
                    else "ResourceCleanupError"
                )
                issue.update(
                    status="failed",
                    error_type=effective_error,
                )
                self.save()
                return
            raw_error = result.get("error_type")
            error = str(raw_error) if raw_error else None
            if result.get("maintenance_skip_reason") == "extraction_output_missing":
                issue.update(
                    status="failed" if error else "complete",
                    error_type=error,
                    maintenance_skip_reason="extraction_output_missing",
                )
                self.save()
                return
            if not error and self.inference_only:
                issue["status"] = "complete"
                self.save()
                return
            if (
                result.get("learning_phase_entered")
                or result.get("editing_session_executed")
                or result.get("learning_sessions_executed")
            ):
                issue.update(status="failed", error_type=error or "LearningIncomplete")
                self.save()
                return
            if ResumeReconciler(self).evaluation_is_durable(index, attempt):
                issue.update(
                    status="failed", error_type=error or "InterruptedLearningError"
                )
                self.save()
                return
            if not error:
                error = "MissingMaintenanceReceipt"
            if (
                error == "FrozenInputUnavailable"
                or attempt >= attempt_limit
                or not policy.permits(error)
            ):
                issue.update(status="failed", error_type=error)
                self.save()
                return
            await asyncio.sleep(policy.backoff(attempt))
        issue.update(status="failed", error_type="TrialAttemptsExhausted")
        self.save()

    def retryable_infrastructure_failure(self, index: int) -> bool:
        return ResumeReconciler(self).retryable_infrastructure_failure(index)

    async def recover(self, *, retry_failed_infrastructure: bool = False) -> None:
        await ResumeReconciler(self).recover(
            retry_failed_infrastructure=retry_failed_infrastructure
        )

    def recover_result(self, index: int) -> None:
        ResumeReconciler(self).recover_result(index)

    async def initialize(
        self, *, resume: bool = False, retry_failed_infrastructure: bool = False
    ) -> None:
        bind_bank(self.store, self.runs[0].method_config.method.variant)
        fingerprint = digest(
            {
                "job": self.config.model_dump(mode="json"),
                "inputs": input_fingerprint(self.runs),
            }
        )
        state_path = self.root / "stream-job.json"
        if state_path.exists():
            if not resume:
                raise ValueError("job already exists; use --resume")
            self.state = json.loads(state_path.read_bytes())
            consolidation = self.runs[0].method_config.method.consolidation
            validate_execution_state(
                StreamingJobState.model_validate(self.state),
                job_id=self.config.job_id,
                fingerprint=fingerprint,
                rollout_ids=tuple(
                    "rollout-" + digest({"job": fingerprint, "index": i})[:32]
                    for i in range(len(self.runs))
                ),
                interval=consolidation.interval if consolidation.enabled else None,
            )
            await self.recover(retry_failed_infrastructure=retry_failed_infrastructure)
            if self.state.get("cycle_base_head") is None:
                self.assert_bank_current()
            self.fatal_error = False
        else:
            if resume:
                raise ValueError("cannot resume missing streaming job")
            published = bank_writer(self.store).committed_publications()
            self.state = {
                "schema_version": "3",
                "completed_through": 0,
                "cycle_base_head": None,
                "job_id": self.config.job_id,
                "fingerprint": fingerprint,
                "head": published.head,
                "initial_head": published.head,
                "publication_cursor": published.receipts[-1].publication_id
                if published.receipts
                else None,
                "status": "running",
                "completed_receipts": [],
                "maintenance_order": [],
                "issues": [
                    {
                        "status": "pending",
                        "rollout_id": "rollout-"
                        + digest({"job": fingerprint, "index": i})[:32],
                    }
                    for i in range(len(self.runs))
                ],
            }
            self.save()
