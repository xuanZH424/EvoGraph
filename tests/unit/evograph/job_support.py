from evograph.configuration import EvoGraphConfig
from evograph.domain.task import TaskInput
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.runtime.editing import EditingConfig
from evograph.runtime.extraction import ExtractionConfig
from evograph.runtime.job import JobConfig
from evograph.runtime.retries import RetryConfig
from tests.unit.evograph.test_solver import configured_run


def configuration(
    tmp_path, *, vanilla=False, concurrency=3, count=6, repositories=None
):
    template, _ = configured_run(tmp_path)
    template = template.model_copy(
        update={
            "extraction": None if vanilla else ExtractionConfig(),
            "editing": None if vanilla else EditingConfig(),
            "method_config": EvoGraphConfig(
                method={
                    "variant": "vanilla" if vanilla else "full",
                    "consolidation": {"enabled": False},
                }
            ),
        }
    )
    runs = tuple(tmp_path / f"run-{index}.json" for index in range(count))
    if repositories is not None:
        task = TaskInput.model_validate_json(template.task_input.read_bytes())
    for index, path in enumerate(runs):
        run = template
        if repositories is not None:
            task_path = tmp_path / f"task-{index}.json"
            atomic_write(
                task_path,
                canonical_bytes(
                    task.model_copy(update={"repo_id": repositories[index]})
                ),
            )
            run = template.model_copy(update={"task_input": task_path})
        atomic_write(path, canonical_bytes(run))
    return JobConfig(
        job_id="stream",
        job_dir=tmp_path / "job",
        runs=runs,
        concurrency=concurrency,
        retries=RetryConfig(delay_sec=0),
    )
