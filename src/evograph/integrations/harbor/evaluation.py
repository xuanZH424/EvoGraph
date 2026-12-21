from pathlib import Path
import json

from evograph.integrations.harbor.compat import validate_native_result_identity
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from harbor.models.trial.config import TrialConfig
from harbor.models.trial.result import TrialResult


def commit_evaluation(directory: Path, result: TrialResult) -> None:
    validate_native_result_identity(result, result.config, directory)
    if result.finished_at is None:
        raise ValueError("evaluation fact requires its observation time")
    payload = result.model_dump(mode="json")
    fact = {"schema_version": 1, "result": payload, "sha256": digest(payload)}
    path = directory / "evograph/evaluation.json"
    if path.exists():
        if json.loads(path.read_bytes()) != fact:
            raise ValueError("evaluation fact is immutable")
        return
    atomic_write(path, canonical_bytes(fact))


def read_evaluation(directory: Path, config: TrialConfig) -> TrialResult | None:
    path = directory / "evograph/evaluation.json"
    if not path.exists():
        return None
    fact = json.loads(path.read_bytes())
    if fact.get("schema_version") != 1 or digest(fact["result"]) != fact["sha256"]:
        raise ValueError("evaluation fact schema or digest mismatch")
    result = TrialResult.model_validate(fact["result"])
    validate_native_result_identity(result, config, directory)
    if result.finished_at is None:
        raise ValueError("evaluation fact is incomplete")
    return result


def materialize_evaluation(directory: Path, config: TrialConfig) -> TrialResult | None:
    result = read_evaluation(directory, config)
    if result is None:
        return None
    target = directory / "result.json"
    if target.exists():
        if TrialResult.model_validate_json(target.read_bytes()) != result:
            raise ValueError("native result disagrees with durable evaluation")
    else:
        atomic_write(target, result.model_dump_json(indent=4).encode())
    return result
