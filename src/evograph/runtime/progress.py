from collections import defaultdict
from contextlib import contextmanager

from rich.console import Group
from rich.live import Live
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)


from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from harbor.metrics.mean import Mean
from harbor.models.job.result import JobResult, JobStats
from harbor.models.trial.result import TrialResult
from harbor.trial.hooks import HookCallback, TrialEvent, TrialHookEvent
from harbor.utils.pass_at_k import compute_pass_at_k_by_evals


class NativeProgress:
    def __init__(self, loading, task, running):
        self.hooks: dict[TrialEvent, list[HookCallback]] = defaultdict(list)
        self._metrics = defaultdict(lambda: [Mean()])
        self._live_rewards = defaultdict(dict)
        self.results: dict[str, TrialResult] = {}
        self.started_at = datetime.now(UTC)
        self.loading, self.task, self.running = loading, task, running
        register_trial_progress(
            lambda event, hook: self.hooks[event].append(hook),
            loading,
            task,
            running,
            lambda event, progress, task_id: update_metric_display(
                self, event, progress, task_id
            ),
        )

    def record(self, result: TrialResult) -> None:
        dataset = result.source or "adhoc"
        self._metrics[dataset]
        key = JobStats.format_agent_evals_key(
            result.agent_info.name,
            result.agent_info.model_info.name if result.agent_info.model_info else None,
            dataset,
        )
        self.results[result.trial_name] = result
        self._live_rewards[key][result.trial_name] = (
            result.verifier_result.rewards if result.verifier_result else None
        )

    def callback(self, name: str) -> HookCallback:
        async def on_event(event: TrialHookEvent) -> None:
            result = event.result
            if result is not None:
                result = result.model_copy(update={"trial_name": name})
                self.record(result)
            event = event.model_copy(update={"trial_id": name, "result": result})
            for hook in self.hooks[event.event]:
                await hook(event)

        return on_event

    def finish(self, root: Path, total: int, retries: int) -> None:
        from harbor.cli.jobs import console, print_job_results_tables

        results = list(self.results.values())
        stats = JobStats.from_trial_results(
            results, n_total_trials=total, n_retries=retries
        )
        for key, rewards in self._live_rewards.items():
            stats.evals[key].metrics = [Mean().compute(list(rewards.values()))]
        for key, values in compute_pass_at_k_by_evals(results).items():
            stats.evals[key].pass_at_k = values
        result = JobResult(
            id=uuid4(),
            started_at=self.started_at,
            finished_at=datetime.now(UTC),
            n_total_trials=total,
            stats=stats,
            trial_results=results,
        )
        path = root / "harbor-result.json"
        path.write_text(result.model_dump_json(indent=4))
        print_job_results_tables(result)
        console.print(f"Results written to {path}")


@contextmanager
def trial_progress(total: int, *, completed: int = 0, quiet: bool = False):
    loading = Progress(
        SpinnerColumn(),
        MofNCompleteColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        redirect_stdout=False,
        redirect_stderr=False,
    )
    running = (
        None
        if quiet
        else Progress(
            SpinnerColumn(),
            TimeElapsedColumn(),
            TextColumn("[progress.description]{task.description}"),
            redirect_stdout=False,
            redirect_stderr=False,
        )
    )
    display = (
        loading
        if running is None
        else Live(
            Group(loading, running),
            refresh_per_second=10,
            redirect_stdout=False,
            redirect_stderr=False,
        )
    )
    with display:
        task = loading.add_task("Running trials...", total=total, completed=completed)
        yield loading, task, running


def register_trial_progress(
    add_hook, loading_progress, loading_progress_task, running_progress, update_metric
):
    trial_progress_tasks: dict[str, TaskID] = {}
    advanced_trials: set[str] = set()

    if running_progress is not None:

        async def on_start(event: TrialHookEvent):
            if event.trial_id not in trial_progress_tasks:
                task_id = running_progress.add_task(
                    f"{event.trial_id}: running trial...", total=None
                )
                trial_progress_tasks[event.trial_id] = task_id

        async def on_environment_start(event: TrialHookEvent):
            if event.trial_id in trial_progress_tasks:
                running_progress.update(
                    trial_progress_tasks[event.trial_id],
                    description=f"{event.trial_id}: starting environment...",
                )

        async def on_agent_start(event: TrialHookEvent):
            if event.trial_id in trial_progress_tasks:
                running_progress.update(
                    trial_progress_tasks[event.trial_id],
                    description=f"{event.trial_id}: running agent...",
                )

        async def on_verification_start(event: TrialHookEvent):
            if event.trial_id in trial_progress_tasks:
                running_progress.update(
                    trial_progress_tasks[event.trial_id],
                    description=f"{event.trial_id}: running verifier...",
                )

        async def on_cancel(event: TrialHookEvent):
            if event.trial_id in trial_progress_tasks:
                running_progress.update(
                    trial_progress_tasks[event.trial_id],
                    description=f"{event.trial_id}: canceling trial; "
                    "this may take up to a minute...",
                )

        async def on_end_progress(event: TrialHookEvent):
            if event.trial_id in trial_progress_tasks:
                running_progress.remove_task(trial_progress_tasks.pop(event.trial_id))
            if event.trial_id not in advanced_trials:
                advanced_trials.add(event.trial_id)
                loading_progress.advance(loading_progress_task)
                update_metric(event, loading_progress, loading_progress_task)

        add_hook(TrialEvent.START, on_start)
        add_hook(TrialEvent.ENVIRONMENT_START, on_environment_start)
        add_hook(TrialEvent.AGENT_START, on_agent_start)
        add_hook(TrialEvent.VERIFICATION_START, on_verification_start)
        add_hook(TrialEvent.CANCEL, on_cancel)
        add_hook(TrialEvent.END, on_end_progress)
    else:

        async def on_end_quiet(event: TrialHookEvent):
            if event.trial_id not in advanced_trials:
                advanced_trials.add(event.trial_id)
                loading_progress.advance(loading_progress_task)
                update_metric(event, loading_progress, loading_progress_task)

        add_hook(TrialEvent.END, on_end_quiet)


def update_metric_display(
    self, event: TrialHookEvent, loading_progress, loading_progress_task
):
    if not self._metrics or event.result is None:
        return
    dataset_name = event.config.task.source or "adhoc"
    if dataset_name not in self._metrics:
        return

    rewards = list(
        self._live_rewards.get(
            JobStats.format_agent_evals_key(
                event.result.agent_info.name,
                event.result.agent_info.model_info.name
                if event.result.agent_info.model_info
                else None,
                dataset_name,
            ),
            {},
        ).values()
    )

    if rewards:
        metric_result = self._metrics[dataset_name][0].compute(rewards)
        first_metric_name, first_metric_value = next(iter(metric_result.items()))
        loading_progress.update(
            loading_progress_task,
            description=f"{first_metric_name.title()}: {first_metric_value:.3f}",
        )
