from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import override

from evograph.domain.task import TaskInput
from harbor.models.trial.config import TrialConfig
from harbor.models.trial.result import TrialResult
from harbor.trial.queue import TrialQueue


class RepositoryQueue(TrialQueue):
    def __init__(self, n_concurrent: int, **kwargs):
        super().__init__(n_concurrent, **kwargs)
        self._repositories: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def bind_repositories(self, repositories: dict[str, str]) -> None:
        self._repositories = repositories

    @override
    async def _run_trial(self, trial_config: TrialConfig) -> TrialResult:
        if not self._repositories:
            return await super()._run_trial(trial_config)
        repo = self._repositories[trial_config.trial_name]
        async with self._locks[repo]:
            return await super()._run_trial(trial_config)


class CoordinatorQueue(TrialQueue):
    def __init__(self, coordinator):
        super().__init__(n_concurrent=coordinator.config.concurrency)
        self.coordinator = coordinator
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def submit_index(self, index: int):
        task = TaskInput.model_validate_json(
            self.coordinator.runs[index].task_input.read_bytes()
        )
        async with self._locks[task.repo_id], self._semaphore:
            return await self.coordinator.execute(index)
