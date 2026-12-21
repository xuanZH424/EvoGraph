import argparse
import asyncio
import importlib
import json
import sys
from pathlib import Path
from typing import Annotated, Any

import yaml
from pydantic import Field, ValidationError

from evograph.benchmarks import get_profile, resolve_task_contract
from evograph.configuration import EvoGraphConfig, load_config
from evograph.domain.base import ContractModel
from evograph.domain.skill import VersionNodeId
from evograph.domain.task import TaskInput
from evograph.knowledge.import_bank import import_bank
from evograph.knowledge.bank import open_bank
from evograph.knowledge.snapshots import BankSnapshot, SnapshotStore
from evograph.knowledge.workspace import materialize_selected
from evograph.reuse.retrieval import retrieve

VectorComponent = Annotated[float, Field(strict=True, allow_inf_nan=False)]


class OfflineRetrievalInput(ContractModel):
    """Caller-supplied vectors; this CLI does not compute or infer embeddings."""

    query_vector: tuple[VectorComponent, ...]
    routing_vectors: dict[VersionNodeId, tuple[VectorComponent, ...]]


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_json(path: Path) -> Any:
    return json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_object
    )


def _bank(path: Path) -> SnapshotStore:
    if not path.is_dir() or not (path / "packages").is_dir():
        raise ValueError(f"bank directory does not exist or is incomplete: {path}")
    return open_bank(path)


def _bank_result(snapshot: BankSnapshot) -> dict[str, Any]:
    return {
        "graph": snapshot.graph.model_dump(mode="json"),
        "manifest": snapshot.manifest.model_dump(mode="json"),
        "active_by_skill_id": snapshot.active_by_skill_id,
    }


def contract_schemas() -> dict[str, dict[str, Any]]:
    schemas = {}
    for suffix in (
        "configuration",
        "domain.task",
        "domain.skill",
        "domain.graph",
        "domain.evidence",
        "domain.experience",
        "domain.operations",
        "claude.session",
        "evidence.paths",
        "graph.view",
        "knowledge.snapshots",
        "knowledge.import_bank",
        "knowledge.workspace",
        "knowledge.commit",
        "reuse.retrieval",
        "runtime.feedback",
        "runtime.journal",
        "cli",
    ):
        module = importlib.import_module(f"evograph.{suffix}")
        for name, value in vars(module).items():
            if (
                isinstance(value, type)
                and issubclass(value, ContractModel)
                and value.__module__ == module.__name__
            ):
                schemas[name] = value.model_json_schema()
    return dict(sorted(schemas.items()))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="EvoGraph: versioned banks, retrieval, and single-issue solving"
    )
    from evograph.version import runtime_identity

    parser.add_argument(
        "--version",
        action="version",
        version=json.dumps(runtime_identity(), sort_keys=True),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser(
        "prepare-experiment",
        help="prepare an independent ordered experiment without running models",
    )
    prepare.add_argument("config", type=Path)
    prepare.add_argument("--dataset", type=Path, required=True)
    prepare.add_argument("--output", type=Path, required=True)
    prepare.add_argument("--skill-bank")
    prepare.add_argument("--task-list", type=Path)
    prepare.add_argument(
        "--quiet", action="store_true", help="do not print preparation metadata"
    )
    solve = commands.add_parser(
        "solve",
        help="retrieve Skills and solve one issue with native Claude and Harbor",
    )
    solve.add_argument(
        "config", type=Path, help="explicit single-issue run configuration"
    )
    job = commands.add_parser(
        "job", help="run or resume an ordered online learning job"
    )
    job.add_argument("config", type=Path)
    report = commands.add_parser(
        "report-job", help="index preserved Skill bank and trial calls for inspection"
    )
    report.add_argument("directory", type=Path)
    job.add_argument("--resume", action="store_true")
    job.add_argument(
        "--retry-failed-infrastructure",
        action="store_true",
        help="on resume, retry failed pre-learning trials caused by infrastructure",
    )
    validate = commands.add_parser(
        "validate-config", help="validate and show the effective configuration"
    )
    validate.add_argument("config", type=Path)
    task = commands.add_parser(
        "task-contract", help="resolve an explicit normalized task JSON"
    )
    task.add_argument("task", type=Path)
    task.add_argument("--config", type=Path)
    task.add_argument(
        "--public", action="store_true", help="emit only the agent-visible context"
    )
    paths = commands.add_parser("paths", help="show canonical environment paths")
    paths.add_argument("--config", type=Path)
    paths.add_argument(
        "--benchmark", choices=("swesmith", "swebench", "swebenchpro"), required=True
    )
    paths.add_argument("--source", help="resolve one repository-relative source path")
    schemas = commands.add_parser("schemas", help="export JSON Schema documents")
    schemas.add_argument("--output-dir", type=Path, required=True)
    initialize = commands.add_parser(
        "bank-init", help="import a Skill bank directory into a new independent bank"
    )
    initialize.add_argument("bank", type=Path)
    initialize.add_argument(
        "source",
        type=Path,
        help="input directory containing graph metadata and/or Skill packages",
    )
    initialize.add_argument(
        "--variant",
        choices=("full", "no_repository_scope", "no_evolution_relation"),
        default="full",
    )
    inspect = commands.add_parser(
        "bank-inspect",
        help="verify and show graph metadata without reading Skill packages",
    )
    inspect.add_argument("bank", type=Path)
    inspect.add_argument("--snapshot", help="exact snapshot ID; defaults to HEAD")
    inspect.add_argument(
        "--verify-packages",
        action="store_true",
        help="also read and verify every referenced complete package",
    )
    export = commands.add_parser(
        "bank-export",
        help="copy selected active canonical packages locally; no conversion or upload",
    )
    export.add_argument("bank", type=Path)
    export.add_argument("destination", type=Path)
    export.add_argument("--repo-id", required=True)
    export.add_argument(
        "--node",
        action="append",
        default=[],
        help="exact active node ID; repeat to select",
    )
    export.add_argument("--snapshot", help="exact snapshot ID; defaults to HEAD")
    export.add_argument("--config", type=Path, help="use the configured Router K limit")
    retrieval = commands.add_parser(
        "bank-retrieve", help="retrieve using supplied vectors without calling a model"
    )
    retrieval.add_argument("bank", type=Path)
    retrieval.add_argument(
        "vectors", type=Path, help="JSON object with query_vector and routing_vectors"
    )
    retrieval.add_argument(
        "--repo-id", help="current owner/repo; omitted means general-scope skills only"
    )
    retrieval.add_argument("--snapshot", help="exact snapshot ID; defaults to HEAD")
    retrieval.add_argument("--config", type=Path, help="use configured anchor_top_n")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "prepare-experiment":
            from evograph.experiments.prepare import prepare_experiment

            result = prepare_experiment(
                args.config,
                args.dataset,
                args.output,
                skill_bank=args.skill_bank,
                task_list=args.task_list,
            )
        elif args.command == "report-job":
            from evograph.reporting.job import write_job_report

            result = write_job_report(args.directory)
        elif args.command == "solve":
            from evograph.runtime.solver import load_run_config, run_solver

            result = asyncio.run(run_solver(load_run_config(args.config)))
        elif args.command == "job":
            from evograph.configuration import _UniqueKeyLoader

            raw_job = yaml.load(args.config.read_text(), Loader=_UniqueKeyLoader)
            if isinstance(raw_job, dict) and "evograph" in raw_job:
                from evograph.runtime.harbor_job import (
                    ExperimentJobConfig,
                    ExperimentJobResult,
                    run_native_job,
                )
                from harbor.cli.jobs import print_job_results_tables

                native_config = ExperimentJobConfig.model_validate(raw_job)
                native_result = asyncio.run(
                    run_native_job(
                        native_config,
                        resume=args.resume,
                        retry_failed_infrastructure=args.retry_failed_infrastructure,
                    )
                )
                print_job_results_tables(native_result)
                if (
                    native_result.stats.n_errored_trials
                    or native_result.stats.n_cancelled_trials
                ):
                    return 1
                if isinstance(
                    native_result, ExperimentJobResult
                ) and native_result.evograph.get("maintenance_failed_trials"):
                    print(
                        "evograph: Skill maintenance failed. See result.json",
                        file=sys.stderr,
                    )
                    return 1
                return 0
            from evograph.runtime.job import load_job_config
            from evograph.runtime.streaming import StreamingJobRunner

            runner = StreamingJobRunner(load_job_config(args.config))
            result = asyncio.run(
                runner.run(
                    resume=args.resume,
                    display=True,
                    retry_failed_infrastructure=args.retry_failed_infrastructure,
                )
            )
        elif args.command == "validate-config":
            config = load_config(args.config)
            result = {
                "effective_config": config.model_dump(mode="json"),
                "sha256": config.digest(),
            }
        elif args.command == "task-contract":
            config = load_config(args.config) if args.config else EvoGraphConfig()
            task = TaskInput.model_validate_json(args.task.read_text(encoding="utf-8"))
            contract = resolve_task_contract(task, paths=config.execution.paths)
            result = (
                contract.public_environment_context()
                if args.public
                else contract.model_dump(mode="json")
            )
        elif args.command == "paths":
            config = load_config(args.config) if args.config else EvoGraphConfig()
            profile = get_profile(args.benchmark)
            result = {
                "repository_root": str(profile.repository_root),
                "paths": config.execution.paths.environment_paths(
                    include_retrospective=args.benchmark == "swesmith"
                ),
            }
            if args.source is not None:
                result["source_path"] = str(
                    config.execution.paths.source_path(
                        profile.repository_root, args.source
                    )
                )
        elif args.command == "bank-init":
            result = _bank_result(
                import_bank(args.bank, args.source, variant=args.variant)
            )
        elif args.command == "bank-inspect":
            store = _bank(args.bank)
            snapshot = (
                store.audit(args.snapshot)
                if args.verify_packages
                else store.load(args.snapshot)
            )
            result = _bank_result(snapshot)
        elif args.command == "bank-export":
            config = load_config(args.config) if args.config else EvoGraphConfig()
            snapshot = _bank(args.bank).load(args.snapshot)
            result = materialize_selected(
                snapshot,
                repo_id=args.repo_id,
                selected_node_ids=tuple(args.node),
                destination=args.destination,
                max_selected=config.method.routing.max_selected_nodes,
                variant=config.method.variant,
            ).model_dump(mode="json")
        elif args.command == "bank-retrieve":
            config = load_config(args.config) if args.config else EvoGraphConfig()
            vectors = OfflineRetrievalInput.model_validate(_read_json(args.vectors))
            snapshot = _bank(args.bank).load(args.snapshot)
            result = retrieve(
                snapshot.graph,
                args.repo_id,
                vectors.query_vector,
                vectors.routing_vectors,
                anchor_top_n=(
                    config.method.retrieval.active_top_k
                    if config.method.variant == "no_evolution_relation"
                    else config.method.retrieval.anchor_top_n
                ),
                variant=config.method.variant,
            ).model_dump(mode="json")
        else:
            schemas = contract_schemas()
            args.output_dir.mkdir(parents=True, exist_ok=True)
            for name, schema in schemas.items():
                (args.output_dir / f"{name}.schema.json").write_text(
                    json.dumps(schema, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            result = {"schema_count": len(schemas), "output_dir": str(args.output_dir)}
    except (OSError, ValueError, RuntimeError, ValidationError, yaml.YAMLError) as exc:
        if isinstance(exc, ValidationError):
            message = "; ".join(
                f"{'.'.join(map(str, error['loc']))}: {error['msg']}"
                for error in exc.errors(include_input=False, include_url=False)
            )
        else:
            message = str(exc)
        print(f"evograph: {message}", file=sys.stderr)
        return 2
    if args.command != "job" and not (
        args.command == "prepare-experiment" and args.quiet
    ):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if args.command == "solve" and result.get("error_type") else 0
