from __future__ import annotations

import asyncio
import json
import signal
import subprocess
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, cast, override
from uuid import uuid4

from pydantic import Field

from evograph.integrations.harbor.compat import validate_native_result_identity
from evograph.integrations.harbor.evaluation import materialize_evaluation
from evograph.runtime.usage import usage_scope
from evograph.integrations.harbor.resources import (
    ManagedDockerEnvironment,
    ResourceRegistry,
    normalize_release_policy,
)
from evograph.integrations.harbor.retry_queue import PreservingTrialQueue

from harbor.job import Job
from harbor.metrics.base import BaseMetric
from harbor.models.job.config import JobConfig
from harbor.models.job.result import JobResult, JobStats
from harbor.models.trial.config import TaskConfig, TrialConfig
from harbor.models.trial.paths import TrialPaths
from harbor.models.trial.result import ExceptionInfo, TrialResult
from harbor.utils.import_path import import_class


class ExperimentJobConfig(JobConfig):
    """All public configuration fields retain their Harbor names and meanings."""

    n_concurrent_trials: int = Field(default=10, strict=True, ge=1)
    evograph: dict[str, Any] = Field(default_factory=dict)


class ExperimentJobResult(JobResult):
    """The native result with additive project metadata only."""

    evograph: dict[str, Any] = Field(default_factory=dict)


def git_provenance(root: Path) -> dict[str, Any]:
    try:

        def read(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(root), *args],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.strip()

        return {
            "commit": read("rev-parse", "HEAD"),
            "dirty": bool(read("status", "--porcelain", "--untracked-files=normal")),
        }
    except (OSError, subprocess.SubprocessError) as error:
        return {"commit": None, "dirty": None, "error": str(error)}


class ExperimentJob(Job):
    config: ExperimentJobConfig

    @staticmethod
    @override
    async def _resolve_metrics(
        config: JobConfig, task_configs: list[TaskConfig]
    ) -> dict[str, list[BaseMetric[Any]]]:
        metrics = await Job._resolve_metrics(config, task_configs)
        for task in task_configs:
            if task.source and not metrics.get(task.source):
                metrics[task.source] = list(metrics["adhoc"])
        return metrics

    def __init__(self, config: ExperimentJobConfig, **kwargs: Any):
        config = config.model_copy(
            update={"environment": normalize_release_policy(config.environment)}
        )
        result_path = config.jobs_dir / config.job_name / "result.json"
        previous = json.loads(result_path.read_text()) if result_path.exists() else {}
        self.metadata = previous.get("evograph", {}).copy()
        self.metadata.setdefault("method", config.evograph.get("variant", "full"))
        self.metadata.setdefault("benchmark", config.evograph.get("benchmark"))
        self.metadata.setdefault("seed", config.evograph.get("seed"))
        if "git" not in self.metadata:
            self.metadata["git"] = git_provenance(Path(__file__).resolve().parents[4])
        self.metadata.setdefault("artifacts", {})
        try:
            super().__init__(config, **kwargs)
            registry = config.environment.kwargs.get("resource_registry")
            if (
                config.evograph.get("variant") == "vanilla"
                and registry
                and config.environment.import_path
                and issubclass(
                    import_class(config.environment.import_path, label="environment"),
                    ManagedDockerEnvironment,
                )
            ):
                from evograph.experiments.prepare import normalized_task

                self._trial_queue = PreservingTrialQueue(
                    config.n_concurrent_trials,
                    retry_config=config.retry,
                    hooks=self._trial_queue._hooks,
                    registry=ResourceRegistry(Path(registry)),
                    archive=self.job_dir / "evograph/infrastructure-retries",
                )
                self._trial_queue.bind_repositories(
                    {
                        trial.trial_name: normalized_task(
                            trial.task.get_local_path(),
                            config.evograph["benchmark"],
                            trial.agent.kwargs["runtime"]["isolation"]["agent_user"],
                        ).repo_id
                        for trial in self._trial_configs
                    }
                )
        except BaseException:
            if hasattr(self, "_log_file_handler"):
                self._close_logger_handlers()
            raise

    @override
    def _maybe_init_existing_job(self) -> None:
        self._existing_trial_configs = []
        self._existing_trial_results = []
        self._previous_trial_results = {}
        self._existing_rewards = defaultdict(dict)
        self._existing_stats = JobStats()
        if not self._job_config_path.exists():
            return
        existing = ExperimentJobConfig.model_validate_json(
            self._job_config_path.read_text()
        )
        existing.environment = normalize_release_policy(existing.environment)
        if existing != self.config:
            raise FileExistsError("Cannot resume a job with a different configuration")
        for directory in sorted(self.job_dir.iterdir()):
            if not directory.is_dir() or directory.name == "evograph":
                continue
            paths = TrialPaths(directory)
            if not paths.config_path.is_file():
                continue
            trial_config = TrialConfig.model_validate_json(
                paths.config_path.read_text()
            )
            materialize_evaluation(directory, trial_config)
            if not paths.result_path.is_file():
                continue
            result = TrialResult.model_validate_json(paths.result_path.read_text())
            if result.config.job_id != self.id or trial_config.job_id != self.id:
                raise ValueError(f"Trial belongs to another job: {directory.name}")
            validate_native_result_identity(result, trial_config, directory)
            self._existing_trial_configs.append(trial_config)
            self._existing_trial_results.append(result)
            key, _ = self._evals_key_for_result(result)
            self._existing_rewards[key][result.trial_name] = (
                result.verifier_result.rewards if result.verifier_result else None
            )
            self._previous_trial_results[result.trial_name] = result
        self._existing_stats = JobStats.from_trial_results(self._existing_trial_results)

    def requeue_vanilla_infrastructure_failures(self) -> None:
        if self.config.evograph.get("variant") != "vanilla":
            raise ValueError("learning failures require maintenance-aware recovery")
        eligible = {
            "AgentSetupError",
            "CancelledError",
            "EnvironmentBuildError",
            "EnvironmentStartError",
            "ClaudeInstallationError",
            "GitIsolationError",
            "IsolationError",
            "NetworkContractError",
            "ResourceCleanupError",
            "SubnetAllocationError",
            "TransportError",
        } - (self.config.retry.exclude_exceptions or set())
        archived = False
        for result in self._existing_trial_results:
            if (
                result.exception_info is None
                or result.exception_info.exception_type not in eligible
                or result.verifier_result is not None
            ):
                continue
            source = self.job_dir / result.trial_name
            if source.parent != self.job_dir or source.is_symlink():
                raise ValueError("invalid native trial directory for recovery")
            archive = (
                self.job_dir / "evograph/infrastructure-retries" / result.trial_name
            )
            archive.mkdir(parents=True, exist_ok=True)
            source.rename(archive / uuid4().hex)
            archived = True
        if archived:
            self.metadata["artifacts"]["infrastructure_retries"] = (
                "evograph/infrastructure-retries"
            )
            self._maybe_init_existing_job()
            self._init_progress_tracking()
            self._init_remaining_trial_configs()
            self._live_rewards = self._existing_rewards.copy()

    @override
    def _write_job_result(self, *, exclude_trial_results: bool = False) -> None:
        self.metadata["concurrency"] = self.config.n_concurrent_trials
        if (self.job_dir / "evograph/infrastructure-retries").is_dir():
            self.metadata["artifacts"]["infrastructure_retries"] = (
                "evograph/infrastructure-retries"
            )
        if not isinstance(self._job_result, ExperimentJobResult):
            self._job_result = ExperimentJobResult(**self._job_result.model_dump())
        self._job_result.evograph = self.metadata
        super()._write_job_result(exclude_trial_results=exclude_trial_results)

    @override
    async def run(self) -> JobResult:
        with usage_scope(self.job_dir / "evograph/invocations"):
            return await self._run_with_usage()

    async def _run_with_usage(self) -> JobResult:
        self.metadata.update(status="running", exception_info=None)
        try:
            if self.config.evograph.get("variant") == "vanilla":
                root = self.config.environment.kwargs.get("resource_registry")
                if root:
                    await ResourceRegistry(Path(root)).recover()
            result = await super().run()
        except BaseException as error:
            self.metadata.update(
                status="interrupted"
                if isinstance(error, (asyncio.CancelledError, KeyboardInterrupt))
                else "failed",
                exception_info=ExceptionInfo.from_exception(error).model_dump(
                    mode="json"
                ),
            )
            if hasattr(self, "_job_result"):
                now = datetime.now()
                self._job_result.finished_at = now
                self._running_trial_ids.clear()
                self._refresh_job_progress(updated_at=now)
                self._write_job_result(exclude_trial_results=True)
            raise
        self.metadata["status"] = (
            "interrupted"
            if result.stats.n_cancelled_trials
            else "failed"
            if result.stats.n_errored_trials
            else "completed"
        )
        self._write_job_result(exclude_trial_results=True)
        return result


async def run_native_job(
    config: ExperimentJobConfig,
    *,
    resume: bool = False,
    retry_failed_infrastructure: bool = False,
) -> JobResult:
    from evograph.runtime.job import job_lock

    if retry_failed_infrastructure and not resume:
        raise ValueError("--retry-failed-infrastructure requires --resume")
    root = config.jobs_dir / config.job_name
    with job_lock(root / ".evograph.lock"):
        if (root / "result.json").exists() and not resume:
            raise ValueError("job already exists; use --resume")
        if config.evograph.get("variant") == "vanilla":
            job = cast(ExperimentJob, await ExperimentJob.create(config))
            if retry_failed_infrastructure:
                try:
                    job.requeue_vanilla_infrastructure_failures()
                except BaseException:
                    job._close_logger_handlers()
                    raise
        elif config.evograph.get("variant") in {
            "full",
            "no_repository_scope",
            "no_evolution_relation",
        }:
            from evograph.runtime.learning_job import LearningJob

            job = cast(LearningJob, await LearningJob.create(config))
            job.retry_failed_infrastructure = retry_failed_infrastructure
        else:
            raise ValueError("Unknown experiment variant")
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        previous_sigterm = signal.getsignal(signal.SIGTERM)
        if task is not None:
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
        try:
            with usage_scope(root / "evograph/invocations"):
                return await job.run()
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
            signal.signal(signal.SIGTERM, previous_sigterm)
