from pathlib import Path
from typing import Any

from evograph.claude.vanilla import VanillaRuntime
from evograph.version import runtime_identity
from evograph.knowledge.io import atomic_write
from evograph.runtime.harbor_job import ExperimentJobConfig
from harbor.models.job.config import RetryConfig
from harbor.models.trial.config import (
    AgentConfig,
    EnvironmentConfig,
    TaskConfig,
    VerifierConfig,
)


def prepare_vanilla(
    preset: Any,
    runtime: dict[str, Any],
    tasks: list[Path],
    output: Path,
    *,
    order_metadata: dict[str, object] | None = None,
) -> dict[str, object]:
    from evograph.experiments.prepare import normalized_task

    settings = VanillaRuntime.model_validate(
        {k: v for k, v in runtime.items() if k in VanillaRuntime.model_fields}
    )
    for task in tasks:
        normalized_task(task, preset.benchmark, settings.isolation.agent_user)
    config = ExperimentJobConfig(
        jobs_dir=output.parent,
        job_name=output.name,
        n_concurrent_trials=preset.concurrency,
        verifier=VerifierConfig(override_timeout_sec=preset.verifier_timeout_sec),
        retry=RetryConfig(
            max_retries=preset.retries.max_retries,
            exclude_exceptions=set(preset.retries.exclude_exceptions),
            wait_multiplier=preset.retries.wait_multiplier,
            min_wait_sec=0
            if preset.retries.delay_sec == 0
            else preset.retries.min_wait_sec,
            max_wait_sec=preset.retries.max_wait_sec,
        ),
        tasks=[TaskConfig(path=p, source=preset.benchmark) for p in tasks],
        agents=[
            AgentConfig(
                import_path="evograph.claude.vanilla:IsolatedClaudeCode",
                model_name=settings.model.model,
                override_timeout_sec=settings.solver_timeout_sec,
                override_setup_timeout_sec=settings.installation.timeout_sec
                + settings.isolation.transition_timeout_sec,
                kwargs={
                    "benchmark": preset.benchmark,
                    "runtime": settings.model_dump(mode="json"),
                },
            )
        ],
        environment=EnvironmentConfig(
            import_path="evograph.runtime.isolation:GuardedDockerEnvironment",
            extra_docker_compose=list(settings.extra_docker_compose),
            override_cpus=settings.cpus,
            override_memory_mb=settings.memory_mb,
            kwargs={
                "bridge": settings.network.model_dump(mode="json"),
                "resource_registry": str(output / "evograph/resources"),
            },
        ),
        evograph={
            "variant": "vanilla",
            "benchmark": preset.benchmark,
            "seed": None,
            "task_order": order_metadata,
            "runtime_identity": runtime_identity(),
        },
    )
    output.mkdir(parents=True)
    path = output / "config.json"
    atomic_write(path, (config.model_dump_json(indent=4) + "\n").encode())
    return {
        "job_config": str(path),
        "job_dir": str(output),
        "variant": "vanilla",
        "n_tasks": len(tasks),
    }
