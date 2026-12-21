from pathlib import PurePosixPath

from evograph.benchmarks.base import BenchmarkProfile
from evograph.benchmarks.swebench import SWEBenchProfile
from evograph.benchmarks.swebenchpro import SWEBenchProProfile
from evograph.benchmarks.swesmith import SWESmithProfile
from evograph.domain.task import TaskContract, TaskInput
from evograph.evidence.paths import PathRegistry

__all__ = [
    "BenchmarkProfile",
    "SWEBenchProProfile",
    "SWEBenchProfile",
    "SWESmithProfile",
    "get_profile",
    "resolve_task_contract",
]


def get_profile(profile_id: str) -> BenchmarkProfile:
    constructors = {
        "swesmith": SWESmithProfile,
        "swebench": SWEBenchProfile,
        "swebenchpro": SWEBenchProProfile,
    }
    try:
        constructor = constructors[profile_id]
    except KeyError:
        raise ValueError(f"unsupported benchmark profile: {profile_id}") from None
    return constructor()


def resolve_task_contract(
    task: TaskInput,
    *,
    physical_root: PurePosixPath | None = None,
    paths: PathRegistry | None = None,
) -> TaskContract:
    return get_profile(task.benchmark_profile_id).resolve_task_contract(
        task, physical_root=physical_root, paths=paths
    )
