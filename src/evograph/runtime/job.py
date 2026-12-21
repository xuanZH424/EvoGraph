from __future__ import annotations

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import Field

from evograph.configuration import _UniqueKeyLoader
from evograph.domain.base import ContractModel, Identifier
from evograph.knowledge.io import digest
from evograph.runtime.retries import RetryConfig
from evograph.runtime.solver import M4RunConfig


class JobConfig(ContractModel):
    concurrency: int = Field(default=10, strict=True, ge=1)
    job_id: Identifier
    job_dir: Path
    runs: Annotated[tuple[Path, ...], Field(min_length=1)]
    retries: RetryConfig = Field(default_factory=RetryConfig)


def load_job_config(path: Path) -> JobConfig:
    raw = yaml.load(path.read_text(), Loader=_UniqueKeyLoader)
    if not isinstance(raw, dict):
        raise ValueError("job configuration must be a mapping")  # noqa: TRY004
    base = path.resolve().parent
    if isinstance(raw.get("job_dir"), str):
        raw["job_dir"] = (base / raw["job_dir"]).resolve()
    if isinstance(raw.get("runs"), (list, tuple)):
        raw["runs"] = [(base / p).resolve() for p in raw["runs"]]
    return JobConfig.model_validate(raw)


@contextmanager
def job_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("job lock must not be a symlink")
    with path.open("a+b") as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another process owns this job or bank") from None
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def input_fingerprint(configs: tuple[M4RunConfig, ...]) -> str:
    inputs = []
    for config in configs:
        task_files = []
        for path in sorted(config.harbor_task.rglob("*")):
            if path.is_symlink():
                raise ValueError("job task inputs must not contain symlinks")
            if path.is_file():
                task_files.append(
                    (
                        path.relative_to(config.harbor_task).as_posix(),
                        digest(path.read_bytes()),
                    )
                )
        inputs.append(
            {
                "config": config.model_dump(mode="json"),
                "task_input": digest(config.task_input.read_bytes()),
                "task_files": task_files,
                "compose_files": [
                    (str(p), digest(p.read_bytes()))
                    for p in config.extra_docker_compose
                ],
            }
        )
    return digest({"inputs": inputs})
