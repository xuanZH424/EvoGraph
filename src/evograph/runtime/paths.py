import hashlib
from pathlib import Path

from harbor.models.trial.paths import TrialPaths


def native_trial_paths(output_dir: Path, task_dir: Path) -> TrialPaths:
    identity = hashlib.sha256(str(output_dir.resolve()).encode()).hexdigest()[:16]
    return TrialPaths(output_dir / "harbor" / f"{task_dir.name[:48]}__{identity}")


def native_result_path(output_dir: Path, task_dir: Path) -> Path:
    path = native_trial_paths(output_dir, task_dir).result_path
    if path.exists() or (path.parent / "evograph/evaluation.json").exists():
        return path
    legacy = output_dir / "harbor/solver/result.json"
    return legacy if legacy.exists() else path
