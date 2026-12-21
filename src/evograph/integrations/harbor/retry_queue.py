import asyncio
from pathlib import Path
from typing import override
from uuid import uuid4

from evograph.integrations.harbor.queue import RepositoryQueue
from evograph.integrations.harbor.resources import (
    ResourceCleanupError,
    ResourceRegistry,
)
from harbor.models.job.config import RetryConfig
from harbor.models.trial.config import TrialConfig
from harbor.models.trial.result import TrialResult
from harbor.trial.hooks import HookCallback, TrialEvent
from harbor.trial.queue import TrialQueue


class PreservingTrialQueue(RepositoryQueue):
    def __init__(
        self,
        n_concurrent: int,
        *,
        retry_config: RetryConfig,
        hooks: dict[TrialEvent, list[HookCallback]],
        registry: ResourceRegistry,
        archive: Path,
    ) -> None:
        super().__init__(n_concurrent, retry_config=retry_config, hooks=hooks)
        self.registry = registry
        self.archive = archive

    @override
    async def _execute_trial_with_retries(
        self, trial_config: TrialConfig
    ) -> TrialResult:
        worker = TrialQueue(
            self._n_concurrent,
            retry_config=self._retry_config.model_copy(update={"max_retries": 0}),
            hooks=self._hooks,
        )
        for attempt in range(self._retry_config.max_retries + 1):
            result = await worker._execute_trial_with_retries(trial_config)
            if (
                result.exception_info is None
                or result.verifier_result is not None
                or attempt == self._retry_config.max_retries
                or not self._should_retry_exception(
                    result.exception_info.exception_type
                )
            ):
                return result
            try:
                self.registry.admit()
            except ResourceCleanupError:
                self._logger.warning(
                    "Not retrying %s: resource cleanup is unresolved; preserving its evidence",
                    trial_config.trial_name,
                )
                return result
            source = trial_config.trials_dir / trial_config.trial_name
            archived = self.archive / trial_config.trial_name / uuid4().hex
            archived.parent.mkdir(parents=True, exist_ok=True)
            source.rename(archived)
            delay = self._calculate_backoff_delay_sec(attempt)
            self._logger.debug(
                "Archived failed attempt for %s at %s; retrying in %.2f seconds",
                trial_config.trial_name,
                archived,
                delay,
            )
            await asyncio.sleep(delay)
        raise RuntimeError("trial retry loop produced no result")
