from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from evograph.domain.operations import OperationIdentity
from evograph.domain.task import TaskInput
from evograph.knowledge.bank import bank_writer
from evograph.knowledge.flat import FlatBankStore
from evograph.knowledge.import_bank import InitialSkill, initialize_isolated
from evograph.knowledge.snapshots import SnapshotStore
from evograph.knowledge.workspace import prepare_workspace
from evograph.runtime.job import JobConfig
from evograph.runtime.retries import RetryConfig
from evograph.runtime.solver import M4RunConfig
from evograph.runtime.streaming import StreamingJobRunner
from harbor.models.task.task import Task
from harbor.models.trial.config import AgentConfig, TaskConfig, TrialConfig
from harbor.models.trial.result import AgentInfo, TrialResult
from harbor.models.verifier.result import VerifierResult
from tests.unit.evograph.knowledge_support import experiences, package


def make_runner(
    root: Path,
    *,
    count: int = 5,
    repositories: tuple[str, ...] | None = None,
    interval: int = 3,
    enabled: bool = True,
    concurrency: int = 2,
    maintenance: bool = True,
    variant: str = "full",
    solver_callback=None,
) -> StreamingJobRunner:
    root.mkdir(parents=True, exist_ok=True)
    bank = root / "knowledge"
    store_type = FlatBankStore if variant == "no_evolution_relation" else SnapshotStore
    store = store_type(bank)
    initialize_isolated(
        store,
        ()
        if variant == "vanilla"
        else (
            InitialSkill(
                skill_id="A",
                objective="Preserve behavior",
                source=package(root / "seed"),
            ),
        ),
    )
    runs = []
    for index in range(count):
        task_dir = root / "inputs" / f"task-{index}"
        (task_dir / "environment").mkdir(parents=True)
        (task_dir / "tests").mkdir()
        (task_dir / "task.toml").write_text("")
        (task_dir / "instruction.md").write_text(f"Solve issue {index}.")
        (task_dir / "tests/test.sh").write_text("# external scorer fixture\n")
        task = TaskInput.model_validate(
            {
                "task_id": f"issue-{index}",
                "benchmark_profile_id": "swebench",
                "repo_id": repositories[index] if repositories else "owner/repo",
                "initial_revision": "a" * 40,
                "problem_statement": f"Solve issue {index}.",
                "runtime": {
                    "solver_user": "worker",
                    "maintenance_user": "author",
                    "verifier_mode": "shared",
                    "environment_config_ref": "offline",
                },
            }
        )
        task_input = root / "inputs" / f"task-{index}.json"
        task_input.write_text(task.model_dump_json())
        config = M4RunConfig.model_validate(
            {
                "task_input": task_input,
                "harbor_task": task_dir,
                "bank": bank,
                "output_dir": root / "unused-outputs" / str(index),
                "embedding_cache": root / "vectors",
                "embedding": {
                    "endpoint": "http://example.invalid/embeddings",
                    "model": "offline",
                },
                "installation": {
                    "sha256": "a" * 64,
                    "source_path": root / "unused-cli",
                },
                "model": {"model": "offline", "base_url": "http://example.invalid"},
                "method_config": {
                    "method": {
                        "variant": variant,
                        "maintenance_enabled": maintenance,
                        "consolidation": {"enabled": enabled, "interval": interval},
                    }
                },
                "extraction": {} if maintenance else None,
                "editing": {} if maintenance else None,
            }
        )
        path = root / "inputs" / f"run-{index}.json"
        path.write_text(config.model_dump_json())
        runs.append(path)
    return StreamingJobRunner(
        JobConfig(
            job_id="job",
            job_dir=root / "job",
            runs=tuple(runs),
            concurrency=concurrency,
            retries=RetryConfig(delay_sec=0),
        ),
        solver_callback=solver_callback,
        legacy_results=False,
    )


def reopen(runner, *, solver_callback=None):
    return StreamingJobRunner(
        runner.config, solver_callback=solver_callback, legacy_results=False
    )


def workspace(runner, operation: OperationIdentity, *, content: bytes | None):
    snapshot = runner.store.load()
    selected = (snapshot.active_by_skill_id["A"],)
    batch = experiences().model_copy(update={"rollout_id": operation.rollout_id})
    work = prepare_workspace(
        snapshot,
        repo_id="owner/repo",
        selected_node_ids=selected,
        destination=runner.root.parent / "proposals" / uuid4().hex,
        workspace_id="proposal",
        maintenance_round_id=operation.maintenance_round_id,
        experiences=batch,
        variant=runner.runs[0].method_config.method.variant,
    )
    if content is not None:
        (work.root / "output/A/resources/check.bin").write_bytes(content)
    return work


def publish(runner, index, *, content: bytes | None, operation=None):
    operation = operation or runner.operation(index)
    work = workspace(runner, operation, content=content)
    receipt = bank_writer(runner.store).maintenance(
        operation, work, invoked_node_ids=()
    )
    return receipt, work


def read_current_resource(runner, target: Path) -> bytes:
    snapshot = runner.store.load()
    snapshot.materialize(snapshot.active_by_skill_id["A"], target)
    return (target / "resources/check.bin").read_bytes()


def save_native_result(runner, index=0, attempt=1, *, reward=0.75) -> Path:
    path = runner.result_path(index, attempt)
    task = Task(runner.runs[index].harbor_task)
    config = TrialConfig(
        task=TaskConfig(path=task.task_dir),
        trials_dir=path.parent.parent,
        trial_name=path.parent.name,
        agent=AgentConfig(name="nop"),
    )
    result = TrialResult(
        task_name=task.name,
        trial_name=config.trial_name,
        trial_uri=path.parent.as_uri(),
        task_id=config.task.get_task_id(),
        task_checksum=task.checksum,
        config=config,
        agent_info=AgentInfo(name="offline", version="1"),
        verifier_result=VerifierResult(rewards={"reward": reward}),
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(result.model_dump_json())
    return path
