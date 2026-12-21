from __future__ import annotations

import asyncio
import json
from typing import Any

from evograph.application.learning import (
    FrozenInputUnavailable as FrozenInputUnavailable,
)
from evograph.application.learning import LearningCoordinator
from evograph.integrations.harbor.queue import CoordinatorQueue
from evograph.runtime.consolidation import InterruptedLearningError
from evograph.runtime.job import job_lock
from evograph.runtime.paths import native_result_path
from evograph.runtime.usage import usage_scope
from evograph.runtime.progress import NativeProgress, trial_progress
from harbor.models.trial.result import TrialResult


class StreamingJobRunner(LearningCoordinator):
    async def run(
        self,
        *,
        resume: bool = False,
        display: bool = False,
        retry_failed_infrastructure: bool = False,
    ) -> dict[str, Any]:
        if not display:
            return await self._run(
                resume=resume,
                retry_failed_infrastructure=retry_failed_infrastructure,
            )
        completed = 0
        old = self.root / "stream-job.json"
        state = json.loads(old.read_bytes()) if resume and old.exists() else {}
        completed = sum(
            i["status"] == "complete"
            or (i["status"] == "failed" and not retry_failed_infrastructure)
            for i in state.get("issues", [])
        )
        with trial_progress(len(self.runs), completed=completed) as (
            loading,
            task,
            running,
        ):
            self.progress = NativeProgress(loading, task, running)
            for index, issue in enumerate(state.get("issues", [])):
                attempt = issue.get("attempt", 0)
                path = native_result_path(
                    self.run_config(index, attempt).output_dir,
                    self.runs[index].harbor_task,
                )
                if (
                    issue["status"] == "complete"
                    or (issue["status"] == "failed" and not retry_failed_infrastructure)
                ) and path.exists():
                    result = TrialResult.model_validate_json(path.read_bytes())
                    self.progress.record(
                        result.model_copy(
                            update={
                                "trial_name": f"{self.runs[index].harbor_task.name}__{index:06d}"
                            }
                        )
                    )
            result = await self._run(
                resume=resume,
                retry_failed_infrastructure=retry_failed_infrastructure,
            )
        self.progress.finish(
            self.root,
            len(self.runs),
            sum(max(0, i.get("attempt", 0) - 1) for i in self.state["issues"]),
        )
        return result

    async def _run(
        self, *, resume: bool = False, retry_failed_infrastructure: bool = False
    ) -> dict[str, Any]:
        with (
            job_lock(self.root / ".job.lock"),
            job_lock(self.bank / ".job.lock"),
            usage_scope(self.root / "invocations"),
        ):
            await self.initialize(
                resume=resume, retry_failed_infrastructure=retry_failed_infrastructure
            )
            queue = CoordinatorQueue(self)

            try:
                for start, end in self.intervals():
                    async with asyncio.TaskGroup() as group:
                        for index in range(start, end):
                            if self.state["issues"][index]["status"] == "pending":
                                group.create_task(queue.submit_index(index))
                    await self.finish_interval(start, end)
                if self.store.load().graph.snapshot_id != self.state["head"]:
                    raise InterruptedLearningError(
                        "final bank HEAD differs from job journal"
                    )
                self.state["status"] = (
                    "complete_with_failures"
                    if any(i["status"] == "failed" for i in self.state["issues"])
                    else "complete"
                )
                self.save()
            except BaseException:
                self.state["status"] = "interrupted"
                self.save()
                raise
            return {
                "job_id": self.config.job_id,
                "status": self.state["status"],
                "completed_maintenance_rounds": len(self.state["completed_receipts"]),
                "completed_issues": sum(
                    i["status"] == "complete" for i in self.state["issues"]
                ),
                "failed_issues": sum(
                    i["status"] == "failed" for i in self.state["issues"]
                ),
                "head": self.state["head"],
            }
