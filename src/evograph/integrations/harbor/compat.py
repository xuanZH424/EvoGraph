from __future__ import annotations

import asyncio
import shlex
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from harbor.models.trial.config import TrialConfig
from harbor.models.trial.result import TrialResult
from harbor.trial.queue import TrialQueue


class HarborCompatibilityError(RuntimeError):
    pass


async def collect_queue_batch(
    queue: TrialQueue, configs: list[TrialConfig]
) -> list[TrialResult]:
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(coro) for coro in queue.submit_batch(configs)]
    return [task.result() for task in tasks]


def validate_native_result_identity(
    result: TrialResult, config: TrialConfig, directory: Path
) -> None:
    if (
        result.trial_name != config.trial_name
        or result.config.trial_name != config.trial_name
        or directory.name != config.trial_name
        or result.config.job_id != config.job_id
        or result.config.task != config.task
        or result.task_id != config.task.get_task_id()
    ):
        raise ValueError(
            f"Native result identity disagrees with its trial: {directory.name}"
        )


def redirect_claude_stream(
    command: str, stream_path: PurePosixPath
) -> tuple[str, bool]:
    destination = "| tee /logs/agent/claude-code.txt"
    native_invocation = "claude --verbose --output-format=stream-json " in command
    if not native_invocation:
        if command.endswith(destination):
            raise HarborCompatibilityError(
                "Unexpected command targets the native Claude stream"
            )
        return command, False
    if not command.endswith(destination):
        raise HarborCompatibilityError(
            "Harbor Claude launcher stream destination changed"
        )
    if (
        not stream_path.is_absolute()
        or str(stream_path) == "/logs/agent/claude-code.txt"
    ):
        raise ValueError("Learning sessions require an absolute, separate stream path")
    return command[: -len(destination)] + "| tee " + shlex.quote(str(stream_path)), True


@contextmanager
def temporary_queue_hooks(queue: TrialQueue) -> Iterator[None]:
    lengths = {event: len(callbacks) for event, callbacks in queue._hooks.items()}
    try:
        yield
    finally:
        for event, callbacks in queue._hooks.items():
            del callbacks[lengths.get(event, 0) :]


def native_session_directory(agent):
    return agent._get_session_dir()


def convert_preserved_events(agent, directory):
    return agent._convert_events_to_trajectory(directory)
