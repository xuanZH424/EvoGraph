from __future__ import annotations

import shutil
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, override

from evograph.integrations.harbor.compat import (
    temporary_queue_hooks,
    collect_queue_batch,
    validate_native_result_identity,
)
from evograph.integrations.harbor.evaluation import (
    materialize_evaluation,
    read_evaluation,
)
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.runtime.harbor_job import ExperimentJob, ExperimentJobConfig
from evograph.runtime.job import JobConfig, job_lock
from evograph.runtime.retries import RetryConfig
from evograph.integrations.harbor.queue import RepositoryQueue
from evograph.runtime.solver import M4RunConfig, run_solver
from evograph.application.learning import LearningCoordinator
from evograph.runtime.trial import PreparationFailureTrial
from evograph.domain.task import TaskInput
from harbor.models.job.result import JobStats
from harbor.models.task.task import Task
from harbor.models.trial.config import TrialConfig
from harbor.models.trial.result import AgentInfo, ExceptionInfo, TrialResult
from harbor.trial.hooks import TrialEvent, TrialHookEvent


class NativeMaintenance(LearningCoordinator):
    def __init__(self, config: JobConfig, trials: list[TrialConfig]):
        super().__init__(config, solver_callback=self.solve, legacy_results=False)
        self.trials = trials
        self.queue: LearningQueue | None = None
        if len(trials) != len(self.runs) or any(
            trial.task.get_local_path().resolve() != run.harbor_task.resolve()
            for trial, run in zip(trials, self.runs, strict=True)
        ):
            raise ValueError("Native tasks and ordered method runs must agree")

    @override
    def run_config(self, index: int, attempt: int) -> M4RunConfig:
        trial = self.trials[index]
        return (
            super()
            .run_config(index, attempt)
            .model_copy(
                update={
                    "output_dir": trial.trials_dir
                    / trial.trial_name
                    / "evograph"
                    / f"attempt-{attempt}",
                }
            )
        )

    @override
    def result_path(self, index: int, attempt: int) -> Path:
        trial = self.trials[index]
        return trial.trials_dir / trial.trial_name / "result.json"

    async def solve(self, run: M4RunConfig, **kwargs: Any) -> dict[str, Any]:
        index = next(
            i for i, item in enumerate(self.runs) if item.harbor_task == run.harbor_task
        )
        trial = self.trials[index]
        root = trial.trials_dir / trial.trial_name
        attempt = self.state["issues"][index]["attempt"]
        if attempt > 1:
            archive = root / "evograph" / f"attempt-{attempt - 1}" / "native"
            result_path = root / "result.json"
            if result_path.exists() and (
                TrialResult.model_validate_json(
                    result_path.read_bytes()
                ).verifier_result
                is not None
            ):
                raise ValueError("cannot retry a scored native trial")
            fact_path = root / "evograph/evaluation.json"
            archived_fact = archive / "evograph/evaluation.json"
            if fact_path.exists():
                previous_config = TrialConfig.model_validate_json(
                    (root / "config.json").read_bytes()
                )
                fact = read_evaluation(root, previous_config)
                if fact is not None and fact.verifier_result is not None:
                    raise ValueError("cannot retry a scored evaluation fact")
                materialize_evaluation(root, previous_config)
                if archived_fact.exists():
                    raise ValueError("previous attempt evaluation is already archived")
            for path in list(root.iterdir()) if root.exists() else []:
                if path.name == "evograph":
                    continue
                archive.mkdir(parents=True, exist_ok=True)
                if path.name == "config.json":
                    shutil.copy2(path, archive / path.name)
                else:
                    shutil.move(str(path), str(archive / path.name))
            if fact_path.exists():
                archived_fact.parent.mkdir(parents=True, exist_ok=True)
                fact_path.rename(archived_fact)
        atomic_write(root / "config.json", trial.model_dump_json(indent=4).encode())
        assert self.queue is not None
        try:
            return await run_solver(
                run, harbor_trial=trial, progress_hook=self.queue.notify, **kwargs
            )
        except Exception as error:
            atomic_write(
                run.output_dir / "failure.json",
                canonical_bytes(ExceptionInfo.from_exception(error)),
            )
            raise


class LearningQueue(RepositoryQueue):
    def __init__(self, coordinator: NativeMaintenance):
        super().__init__(n_concurrent=coordinator.config.concurrency)
        self._completed_notifications: set[str] = set()
        self.coordinator = coordinator
        coordinator.queue = self

    async def notify(self, event: TrialHookEvent) -> None:
        if event.event == TrialEvent.START:
            self._completed_notifications.discard(event.trial_id)
        elif event.event == TrialEvent.END:
            self._completed_notifications.add(event.trial_id)
        for hook in self._hooks[event.event]:
            await hook(event)

    @override
    async def _execute_trial_with_retries(
        self, trial_config: TrialConfig
    ) -> TrialResult:
        runner = self.coordinator
        index = next(
            i
            for i, config in enumerate(runner.trials)
            if config.trial_name == trial_config.trial_name
        )
        if runner.state["issues"][index]["status"] == "pending":
            await runner.execute(index)
        issue = runner.state["issues"][index]
        attempt = issue.get("attempt", 1)
        path = runner.result_path(index, attempt)
        native_result_exists = path.exists()
        if native_result_exists:
            result = TrialResult.model_validate_json(path.read_bytes())
            validate_native_result_identity(result, trial_config, path.parent)
        else:
            if any(
                (path.parent / "verifier" / name).is_file()
                for name in ("reward.txt", "reward.json")
            ):
                raise RuntimeError(
                    f"Archived verifier reward lacks a native result: {path.parent}. "
                    "Recover the historical evaluation before resuming; do not replace it with a preflight failure."
                )
            run = runner.run_config(index, attempt)
            failure_path = run.output_dir / "failure.json"
            failure = (
                ExceptionInfo.model_validate_json(failure_path.read_bytes())
                if failure_path.exists()
                else ExceptionInfo(
                    exception_type=issue.get("error_type", "LearningIncomplete"),
                    exception_message="Inspect the preserved method stage records",
                    exception_traceback="",
                    occurred_at=datetime.now(),
                )
            )
            config = trial_config
            try:
                task_input = TaskInput.model_validate_json(run.task_input.read_bytes())
                config = trial_config.model_copy(
                    update={
                        "agent": trial_config.agent.model_copy(
                            update={
                                "name": None,
                                "import_path": "evograph.claude.solver:EvoGraphClaudeCode",
                                "kwargs": {
                                    "benchmark": task_input.benchmark_profile_id,
                                    "runtime": {
                                        "model": run.model.model_dump(mode="json"),
                                        "installation": run.installation.model_dump(
                                            mode="json"
                                        ),
                                    },
                                },
                            }
                        )
                    }
                )
                trial = PreparationFailureTrial(
                    config, failure=failure, _task=Task(run.harbor_task)
                )
                self._setup_hooks(trial)
                result = await trial.run()
                self._completed_notifications.add(trial_config.trial_name)
            except Exception as prep_error:  # noqa: BLE001
                trial_dir = trial_config.trials_dir / trial_config.trial_name
                trial_dir.mkdir(parents=True, exist_ok=True)
                now = datetime.now()
                result = TrialResult(
                    task_name=trial_config.task.get_task_id().get_name(),
                    trial_name=trial_config.trial_name,
                    trial_uri=trial_dir.resolve().as_uri(),
                    task_id=trial_config.task.get_task_id(),
                    source=trial_config.task.source,
                    task_checksum="",
                    config=config,
                    agent_info=AgentInfo(
                        name=config.agent.name or "evograph-claude",
                        version="unknown",
                    ),
                    started_at=now,
                    finished_at=now,
                    exception_info=ExceptionInfo(
                        exception_type=failure.exception_type,
                        exception_message=(
                            f"{failure.exception_message}; "
                            f"fallback result after {type(prep_error).__name__}: {prep_error}"
                        ),
                        exception_traceback=failure.exception_traceback,
                        occurred_at=failure.occurred_at,
                    ),
                )
                atomic_write(
                    trial_dir / "config.json",
                    config.model_dump_json(indent=4).encode(),
                )
                atomic_write(
                    trial_dir / "result.json",
                    result.model_dump_json(indent=4).encode(),
                )
        if trial_config.trial_name in self._completed_notifications:
            return result
        await self.notify(
            TrialHookEvent(
                event=TrialEvent.END,
                trial_id=trial_config.trial_name,
                task_name=result.task_name,
                config=trial_config,
                result=result,
            )
        )
        return result


class LearningJob(ExperimentJob):
    _trial_queue: LearningQueue
    retry_failed_infrastructure: bool = False

    def __init__(self, config: ExperimentJobConfig, **kwargs: Any):
        if config.n_attempts != 1 or len(config.agents) != 1:
            raise ValueError(
                "Online learning requires one agent and one ordered pass per task"
            )
        super().__init__(config, **kwargs)
        try:
            self.maintenance = NativeMaintenance(
                JobConfig(
                    job_id=str(self.id),
                    job_dir=self.job_dir / "evograph/maintenance",
                    runs=tuple(Path(p) for p in config.evograph["runs"]),
                    concurrency=config.n_concurrent_trials,
                    retries=RetryConfig.model_validate(config.evograph["retries"]),
                ),
                self._trial_configs,
            )
            self._trial_queue = LearningQueue(self.maintenance)
            self._trial_queue.bind_repositories(
                {
                    trial.trial_name: TaskInput.model_validate_json(
                        run.task_input.read_bytes()
                    ).repo_id
                    for trial, run in zip(
                        self._trial_configs, self.maintenance.runs, strict=True
                    )
                }
            )
            self._trial_queue.add_hook(TrialEvent.START, self._on_trial_started)
            self._trial_queue.add_hook(TrialEvent.CANCEL, self._on_trial_cancelled)
            self._trial_queue.add_hook(TrialEvent.END, self._on_trial_completed)
            self.metadata["artifacts"].update(
                skill_bank="evograph/bank",
                maintenance="evograph/maintenance",
                checkpoint=str(
                    self.maintenance.store.checkpoint_path.relative_to(
                        self.job_dir.resolve()
                    )
                ),
            )
        except BaseException:
            self._close_logger_handlers()
            raise

    @override
    def _init_remaining_trial_configs(self) -> None:
        saved = {}
        for directory in self.job_dir.iterdir():
            path = directory / "config.json"
            if directory.name == "evograph" or not path.is_file():
                continue
            config = TrialConfig.model_validate_json(path.read_bytes())
            if config.job_id != self.id:
                raise ValueError("Cannot reuse a trial from another job")
            key = config.task.get_local_path().resolve()
            if key in saved:
                raise ValueError("Learning job contains duplicate task trials")
            saved[key] = config
        planned = []
        for config in self._trial_configs:
            old = saved.pop(config.task.get_local_path().resolve(), None)
            planned.append(
                config.model_copy(update={"trial_name": old.trial_name})
                if old
                else config
            )
        if saved:
            raise ValueError("Existing trials do not belong to the planned tasks")
        self._trial_configs = planned
        completed = {r.trial_name for r in self._existing_trial_results}
        self._remaining_trial_configs = [
            c for c in planned if c.trial_name not in completed
        ]

    @override
    def _write_job_result(self, *, exclude_trial_results: bool = False) -> None:
        if hasattr(self, "maintenance") and self.maintenance.state:
            state = self.maintenance.state
            self.metadata.update(
                head=state["head"],
                completed_maintenance_rounds=len(state["completed_receipts"]),
                maintenance_status=state["status"],
                maintenance_failed_trials=sum(
                    i["status"] == "failed" for i in state["issues"]
                ),
            )
            self._n_retries = sum(
                max(0, i.get("attempt", 0) - 1) for i in state["issues"]
            )
            self._job_result.stats.n_retries = self._n_retries
        super()._write_job_result(exclude_trial_results=exclude_trial_results)

    @override
    async def _run_trials_with_queue(
        self, loading_progress, loading_progress_task, running_progress=None
    ):
        runner = self.maintenance
        with job_lock(runner.bank / ".job.lock"):
            try:
                state_exists = (runner.root / "stream-job.json").exists()
                if self._existing_trial_results and not state_exists:
                    raise ValueError(
                        "Native results exist without their maintenance recovery state"
                    )
                await runner.initialize(
                    resume=state_exists,
                    retry_failed_infrastructure=self.retry_failed_infrastructure,
                )
                terminal = {
                    c.trial_name
                    for c, state in zip(
                        self._trial_configs, runner.state["issues"], strict=True
                    )
                    if state["status"] in {"complete", "failed"}
                }
                self._existing_trial_results = [
                    r for r in self._existing_trial_results if r.trial_name in terminal
                ]
                completed = {r.trial_name for r in self._existing_trial_results}
                self._existing_trial_configs = [
                    c for c in self._trial_configs if c.trial_name in completed
                ]
                self._remaining_trial_configs = [
                    c for c in self._trial_configs if c.trial_name not in completed
                ]
                self._previous_trial_results = {
                    r.trial_name: r for r in self._existing_trial_results
                }
                self._live_rewards = defaultdict(dict)
                for result in self._existing_trial_results:
                    key, _ = self._evals_key_for_result(result)
                    self._live_rewards[key][result.trial_name] = (
                        result.verifier_result.rewards
                        if result.verifier_result
                        else None
                    )
                self._job_result.stats = JobStats.from_trial_results(
                    self._existing_trial_results,
                    n_total_trials=len(self._trial_configs),
                    n_retries=self._n_retries,
                )
                loading_progress.update(loading_progress_task, completed=len(completed))
                results = []
                with temporary_queue_hooks(self._trial_queue):
                    for start, end in runner.intervals():
                        self._remaining_trial_configs = [
                            c
                            for c in self._trial_configs[start:end]
                            if c.trial_name not in completed
                        ]
                        if start == 0:
                            batch = await super()._run_trials_with_queue(
                                loading_progress,
                                loading_progress_task,
                                running_progress,
                            )
                        else:
                            batch = await collect_queue_batch(
                                self._trial_queue, self._remaining_trial_configs
                            )
                        results.extend(batch)
                        await runner.finish_interval(start, end)
                final = runner.store.load()
                if final.graph.snapshot_id != runner.state["head"]:
                    raise ValueError(
                        "Final bank HEAD differs from the maintenance journal"
                    )
                if self.config.evograph.get("build_skill_bank"):
                    from evograph.experiments.initialization import publish_initial_bank

                    publish_initial_bank(final, self.job_dir / "skill-bank")
                    self.metadata["artifacts"]["initial_skill_bank"] = "skill-bank"
                runner.state["status"] = (
                    "complete_with_failures"
                    if any(i["status"] == "failed" for i in runner.state["issues"])
                    else "complete"
                )
                runner.save()
                return results
            except BaseException:
                if runner.state:
                    runner.state["status"] = "interrupted"
                    runner.save()
                raise
