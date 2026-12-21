import json
import re
from pathlib import Path
from textwrap import dedent
from typing import Any, Literal

import yaml
from pydantic import Field, TypeAdapter

from evograph.benchmarks.swebenchpro import decode_public_text
from evograph.configuration import EvoGraphConfig, _UniqueKeyLoader
from evograph.version import runtime_identity
from evograph.domain.base import ContractModel
from evograph.domain.task import BenchmarkProfileId, TaskInput
from evograph.knowledge.import_bank import import_bank
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.prompts.bundle import freeze_prompts
from evograph.runtime.harbor_job import ExperimentJobConfig
from evograph.runtime.retries import RetryConfig
from evograph.runtime.solver import M4RunConfig
from harbor.models.task.config import TaskConfig
from harbor.models.task.verifier_mode import resolve_task_verifier_mode
from harbor.models.job.config import RetryConfig as HarborRetryConfig
from harbor.models.trial.config import (
    AgentConfig,
    EnvironmentConfig,
    TaskConfig as HarborTaskConfig,
    VerifierConfig,
)
from harbor.utils.env import resolve_env_vars


class ExperimentPreset(ContractModel):
    benchmark: BenchmarkProfileId
    runtime: Path
    skill_bank: str | None = None
    build_skill_bank: bool = Field(default=False, strict=True)
    bank_initialization: Literal["optional", "preloaded", "empty"] = "optional"
    concurrency: int = Field(default=10, strict=True, ge=1)
    solver_timeout_sec: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    verifier_timeout_sec: float = Field(default=1200, gt=0, allow_inf_nan=False)
    method_config: EvoGraphConfig = Field(default_factory=EvoGraphConfig)
    retries: RetryConfig = Field(default_factory=RetryConfig)


def _mapping(path: Path) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = item
        return result

    value = (
        json.loads(path.read_text(), object_pairs_hook=unique)
        if path.suffix == ".json"
        else yaml.load(path.read_text(), Loader=_UniqueKeyLoader)
    )
    if not isinstance(value, dict):
        raise ValueError(f"expected a configuration mapping: {path}")  # noqa: TRY004
    return value


def _text_items(value: object) -> tuple[str, ...]:
    if value is None or value == "":
        return ()
    return TypeAdapter(tuple[str, ...]).validate_python(
        (value,) if isinstance(value, str) else value
    )


def normalized_task(path: Path, benchmark: BenchmarkProfileId, user: str) -> TaskInput:
    raw = _mapping(path / "tests/config.json")
    config = TaskConfig.model_validate_toml((path / "task.toml").read_text())
    if config.steps:
        raise ValueError("EvoGraph experiments require single-issue tasks")
    repo = (
        raw.get("repo")
        or config.metadata.get("repository")
        or config.metadata.get("repo")
    )
    initial = (
        raw.get("instance_id") if benchmark == "swesmith" else raw.get("base_commit")
    )
    if benchmark == "swebenchpro":
        for field in ("problem_statement", "requirements", "interface"):
            value = raw.get(field)
            if isinstance(value, str):
                text = decode_public_text(value)
                raw[field] = (
                    dedent(text).strip() if field == "problem_statement" else text
                )
    return TaskInput.model_validate(
        {
            "task_id": raw.get("instance_id"),
            "benchmark_profile_id": benchmark,
            "repo_id": repo,
            "initial_revision": initial,
            "problem_statement": raw.get("problem_statement"),
            "requirements": _text_items(raw.get("requirements"))
            if benchmark == "swebenchpro"
            else (),
            "interface": _text_items(raw.get("interface"))
            if benchmark == "swebenchpro"
            else (),
            "runtime": {
                "solver_user": user,
                "maintenance_user": user,
                "verifier_mode": resolve_task_verifier_mode(config).value,
                "environment_config_ref": "harbor-task",
            },
        }
    )


def _initial_bank(
    preset: ExperimentPreset, preset_dir: Path, override: str | Path | None
) -> Path | None:
    if override is None:
        path = preset_dir / preset.skill_bank if preset.skill_bank else None
    else:
        path = Path(override) if override else None
    if path is None:
        return None
    if (
        preset.bank_initialization == "empty"
        or preset.method_config.method.variant == "vanilla"
    ):
        raise ValueError("empty initialization cannot accept a Skill bank")
    if not path.exists() or (path.is_dir() and not any(path.iterdir())):
        return None
    return path


def prepare_experiment(
    preset_path: Path,
    dataset: Path,
    output: Path,
    *,
    skill_bank: str | Path | None = None,
    task_list: Path | None = None,
) -> dict[str, object]:
    preset_path, dataset, output = (
        preset_path.resolve(),
        dataset.resolve(),
        output.absolute(),
    )
    if output.exists() or output.is_symlink():
        raise ValueError(
            "experiment output must be a new directory; resume with evograph job"
        )
    if output.resolve().is_relative_to(dataset):
        raise ValueError("experiment output must be outside the dataset")
    preset = ExperimentPreset.model_validate(_mapping(preset_path))
    method = preset.method_config.method
    if preset.build_skill_bank and not (
        preset.benchmark == "swesmith"
        and preset.bank_initialization == "empty"
        and method.variant == "full"
        and method.maintenance_enabled
    ):
        raise ValueError("Skill bank construction requires an empty full SWE-smith run")
    preset = preset.model_copy(
        update={
            "method_config": preset.method_config.model_copy(
                update={
                    "method": method.model_copy(
                        update={
                            "consolidation": method.consolidation.model_copy(
                                update={"count": "task_instances"}
                            )
                        }
                    ),
                }
            )
        }
    )
    bundle = freeze_prompts(
        preset.method_config.method.variant,
        preset.benchmark,
        maintenance=preset.method_config.method.maintenance_enabled,
        consolidation=preset.method_config.method.consolidation.enabled,
    )
    preset = preset.model_copy(
        update={
            "method_config": preset.method_config.model_copy(
                update={
                    "execution": preset.method_config.execution.model_copy(
                        update={
                            "prompt_bundle": bundle,
                            "extraction_prompt_template": bundle.extraction,
                            "editor_prompt_template": bundle.editor,
                            "solver_prompt_components": bundle.solver,
                        }
                    ),
                }
            ),
        }
    )
    skill_bank = _initial_bank(preset, preset_path.parent, skill_bank)
    if preset.bank_initialization == "preloaded" and (
        skill_bank is None or not skill_bank.is_dir()
    ):
        raise ValueError(
            "preloaded experiment requires a Skill bank directory; supply skill-bank/ or --skill-bank"
        )
    runtime_path = (preset_path.parent / preset.runtime).resolve()
    runtime = _mapping(runtime_path)
    embedding = runtime.get("embedding", {})
    model = runtime.get("model", {})
    if "base_url" in model:
        model.update(resolve_env_vars({"base_url": model["base_url"]}))
    if preset.method_config.method.variant != "vanilla" and "endpoint" in embedding:
        embedding.update(resolve_env_vars({"endpoint": embedding["endpoint"]}))
    for service in (model, embedding):
        if "api_key" not in service:
            continue
        reference = service.pop("api_key")
        match = re.fullmatch(r"\${([A-Za-z_][A-Za-z0-9_]*)\}", str(reference))
        if not match:
            raise ValueError(
                "supply credentials via api_key_env or api_key: ${VARIABLE}"
            )
        if "api_key_env" in service:
            raise ValueError("specify only one of api_key and api_key_env")
        service["api_key_env"] = match.group(1)
    if isinstance(runtime.get("resource_registry"), str):
        runtime["resource_registry"] = str(
            (runtime_path.parent / runtime["resource_registry"]).resolve()
        )
    reserved = {
        "task_input",
        "harbor_task",
        "bank",
        "output_dir",
        "embedding_cache",
        "method_config",
    }
    if reserved & runtime.keys():
        raise ValueError(
            "shared runtime cannot override experiment-owned paths or method"
        )
    if preset.solver_timeout_sec is not None:
        runtime["solver_timeout_sec"] = preset.solver_timeout_sec
    installation = runtime.get("installation", {})
    if "source_path" in installation:
        installation["source_path"] = str(
            (runtime_path.parent / installation["source_path"]).resolve()
        )
    if "extra_docker_compose" in runtime:
        runtime["extra_docker_compose"] = [
            str((runtime_path.parent / p).resolve())
            for p in runtime["extra_docker_compose"]
        ]
    from evograph.experiments.task_order import ordered_tasks

    tasks, order_metadata = ordered_tasks(dataset, preset.benchmark, task_list)
    if not tasks:
        raise ValueError("no Harbor tasks found")
    if any(p.is_symlink() or not p.is_dir() for p in tasks):
        raise ValueError("tasks must be real directories")
    if preset.method_config.method.variant == "vanilla":
        from evograph.experiments.vanilla import prepare_vanilla

        return prepare_vanilla(
            preset, runtime, tasks, output, order_metadata=order_metadata
        )
    if preset.method_config.method.maintenance_enabled:
        runtime.setdefault("editing", {})
        runtime.setdefault("extraction", {})
    else:
        runtime["editing"] = None
        runtime["extraction"] = None
    user = runtime.get("isolation", {}).get("agent_user", "evograph")
    prepared = []
    history_authorizations = []
    for index, task in enumerate(tasks):
        normalized = normalized_task(task, preset.benchmark, user)
        if preset.benchmark == "swesmith":
            from evograph.experiments.smith_history import authorize_smith_history

            normalized, authorization = authorize_smith_history(task, normalized)
            history_authorizations.append((index, authorization))
        task_file = output / "evograph/inputs" / f"{index:06d}.json"
        run_file = output / "evograph/runs" / f"{index:06d}.yaml"
        raw = {
            **runtime,
            "task_input": str(task_file),
            "harbor_task": str(task),
            "bank": str(output / "evograph/bank"),
            "embedding_cache": str(output / "evograph/vector-cache"),
            "output_dir": str(output / "evograph/standalone" / f"{index:06d}"),
            "method_config": preset.method_config.model_dump(mode="json"),
        }
        M4RunConfig.model_validate(raw)
        prepared.append((task_file, normalized, run_file, raw))
    settings = M4RunConfig.model_validate(prepared[0][3])
    job = ExperimentJobConfig(
        job_name=output.name,
        jobs_dir=output.parent,
        n_concurrent_trials=preset.concurrency,
        verifier=VerifierConfig(override_timeout_sec=preset.verifier_timeout_sec),
        retry=HarborRetryConfig(
            max_retries=preset.retries.max_retries,
            exclude_exceptions=set(preset.retries.exclude_exceptions),
            wait_multiplier=preset.retries.wait_multiplier,
            min_wait_sec=0
            if preset.retries.delay_sec == 0
            else preset.retries.min_wait_sec,
            max_wait_sec=preset.retries.max_wait_sec,
        ),
        tasks=[HarborTaskConfig(path=p, source=preset.benchmark) for p in tasks],
        agents=[
            AgentConfig(
                import_path="evograph.claude.solver:EvoGraphClaudeCode",
                model_name=settings.model.model,
                override_timeout_sec=settings.solver_timeout_sec,
                override_setup_timeout_sec=settings.installation.timeout_sec + 60,
            )
        ],
        environment=EnvironmentConfig(
            import_path="evograph.runtime.isolation:GuardedDockerEnvironment",
            extra_docker_compose=list(settings.extra_docker_compose),
            override_cpus=settings.cpus,
            override_memory_mb=settings.memory_mb,
            kwargs={"bridge": settings.network.model_dump(mode="json")},
        ),
        evograph={
            **({"build_skill_bank": True} if preset.build_skill_bank else {}),
            "variant": preset.method_config.method.variant,
            "benchmark": preset.benchmark,
            "runtime_identity": runtime_identity(),
            "task_order": order_metadata,
            "seed": None,
            "runtime": runtime,
            "method_config": preset.method_config.model_dump(mode="json"),
            "runs": [str(p[2]) for p in prepared],
            "retries": preset.retries.model_dump(mode="json"),
            "skill_bank": str(skill_bank.resolve()) if skill_bank else None,
        },
    )
    output.mkdir(parents=True)
    try:
        snapshot = import_bank(
            output / "evograph/bank",
            skill_bank,
            variant=preset.method_config.method.variant,
            consolidation=preset.method_config.method.consolidation.enabled,
        )
        if preset.bank_initialization == "preloaded" and not snapshot.graph.nodes:
            raise ValueError("preloaded experiment requires a nonempty Skill bank")
    except Exception:
        import shutil

        shutil.rmtree(output)
        raise
    for index, authorization in history_authorizations:
        atomic_write(
            output / "evograph/history-authorizations" / f"{index:06d}.json",
            canonical_bytes(authorization),
        )
    for task_file, normalized, run_file, raw in prepared:
        atomic_write(task_file, canonical_bytes(normalized))
        atomic_write(run_file, yaml.safe_dump(raw, sort_keys=False).encode())
    job_path = output / "config.json"
    job.evograph["initial_snapshot"] = snapshot.graph.snapshot_id
    atomic_write(job_path, canonical_bytes(job))
    atomic_write(
        output / "evograph/experiment.json",
        canonical_bytes(
            {
                "preset": preset.model_dump(mode="json"),
                "runtime_sha256": digest(runtime),
                "ordered_tasks": [p.name for p in tasks],
                "task_order": order_metadata,
                "initial_snapshot": snapshot.graph.snapshot_id,
                "normalized_inputs_sha256": digest(
                    {"tasks": [p[1].model_dump(mode="json") for p in prepared]}
                ),
            }
        ),
    )
    return {
        "job_config": str(job_path),
        "task_count": len(tasks),
        "variant": preset.method_config.method.variant,
        "initial_snapshot": snapshot.graph.snapshot_id,
    }
