from __future__ import annotations

import asyncio
from dataclasses import dataclass
from collections.abc import Awaitable, Callable
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Self
from uuid import uuid4

import yaml
from pydantic import Field, model_validator

from evograph.benchmarks import resolve_task_contract
from evograph.claude.execution import ClaudeModelSpec
from evograph.claude.solver import EvoGraphClaudeCode
from evograph.claude.installation import ClaudeInstallationSpec, python_command
from evograph.claude.invocation import (
    InvocationAudit,
    InvocationIssue,
    audit_skill_stream,
)
from evograph.claude.projection import ProjectionBundle, project_selected
from evograph.claude.session import AccessManifest, SessionSpec
from evograph.configuration import EvoGraphConfig, _UniqueKeyLoader
from evograph.domain.base import ContractModel, EnvironmentPath, NonEmptyStr, Identifier
from evograph.domain.evidence import ArtifactEntry
from evograph.domain.experience import ExperienceBatch
from evograph.domain.skill import scope_fields
from evograph.domain.task import TaskContract, TaskInput
from evograph.evidence.feedback import normalize_feedback
from evograph.evidence.source import (
    SourceSnapshot,
    capture_sources,
    observe_sources,
    source_changes,
)
from evograph.knowledge.contracts import ProposalPublisher, KnowledgeSnapshot
from evograph.knowledge.contracts import PublicationReceipt
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.knowledge.bank import open_bank
from evograph.knowledge.flat_view import FrozenCurrentBank
from evograph.methods.binding import bind_bank
from evograph.reuse.embedding import (
    CachedEmbedder,
    EmbeddingConfig,
    make_embedding_backend,
)
from evograph.reuse.pipeline import ReuseResult, retrieve_and_route
from evograph.reuse.strategy import resolve_strategy
from evograph.runtime.session_backend import validate_backend
from evograph.claude.execution import SOLVER_TOOLS
from evograph.runtime.routing import ClaudeCodeRouterBackend, RouterConfig
from evograph.runtime.editing import EditingConfig, edit_skills
from evograph.runtime.extraction import (
    ExtractionConfig,
    extract_experiences,
    freeze_history,
)
from evograph.runtime.feedback import (
    NativeOutputCapture,
    build_minimal_test_report,
    collect_native_outputs,
)
from evograph.runtime.isolation import (
    GuardedDockerEnvironment,
    LeakagePolicy,
    PhaseIsolation,
)
from evograph.runtime.journal import JournalWriter
from evograph.runtime.network import BridgeDockerEnvironment, BridgeNetworkConfig
from evograph.runtime.paths import native_trial_paths
from evograph.runtime.budgets import StageBudget
from evograph.runtime.retries import RetryConfig, learning_attempts
from evograph.runtime.transport import ArtifactTransport
from evograph.integrations.harbor.trial import (
    EvoGraphSingleStepTrial,
    IsolatedSolverTrial,
)
from harbor.environments.base import BaseEnvironment
from harbor.models.task.config import NetworkMode
from harbor.models.task.task import Task
from harbor.models.task.verifier_mode import resolve_task_verifier_mode
from harbor.models.trial.config import (
    AgentConfig,
    EnvironmentConfig,
    TaskConfig,
    TrialConfig,
)
from harbor.trial.hooks import HookCallback, TrialEvent


class RunConfig(ContractModel):
    task_input: Path
    harbor_task: Path
    bank: Path
    output_dir: Path
    resource_registry: Path | None = None
    embedding_cache: Path
    method_config: EvoGraphConfig = Field(default_factory=EvoGraphConfig)
    embedding: EmbeddingConfig
    router: RouterConfig = Field(default_factory=RouterConfig)
    installation: ClaudeInstallationSpec
    model: ClaudeModelSpec
    session_backend: Identifier = "claude-code"
    session_backend_version: Identifier = "1"
    network: BridgeNetworkConfig = Field(default_factory=BridgeNetworkConfig)
    isolation: LeakagePolicy = Field(default_factory=LeakagePolicy)
    solver_group: NonEmptyStr = "evograph"
    solver_home: EnvironmentPath = PurePosixPath("/home/evograph")
    solver_timeout_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 600
    transfer_timeout_sec: Annotated[int, Field(strict=True, gt=0)] = 60
    extra_docker_compose: tuple[Path, ...] = ()
    cpus: int = Field(default=20, strict=True, gt=0)
    memory_mb: int = Field(default=8192, strict=True, gt=0)
    extraction: ExtractionConfig | None = None
    editing: EditingConfig | None = None

    @model_validator(mode="after")
    def separate_archive(self) -> Self:
        if not self.method_config.method.maintenance_enabled and (
            self.editing is not None or self.extraction is not None
        ):
            raise ValueError(
                "frozen-bank inference cannot enable extraction or editing"
            )
        if self.editing is not None and self.extraction is None:
            raise ValueError("editing requires extraction in the same live environment")
        output = self.output_dir.resolve()
        for source in (self.bank, self.harbor_task, self.embedding_cache):
            path = source.resolve()
            if output.is_relative_to(path) or path.is_relative_to(output):
                raise ValueError(
                    "run archive must be separate from bank, task and vector cache"
                )
        return self


M4RunConfig = RunConfig


def load_run_config(path: Path) -> RunConfig:
    if path.suffix.lower() not in {".json", ".yaml", ".yml"}:
        raise ValueError("run configuration must be JSON or YAML")
    raw = yaml.load(path.read_text(), Loader=_UniqueKeyLoader)
    if not isinstance(raw, dict):
        raise ValueError("run configuration must be a mapping")  # noqa: TRY004
    base = path.resolve().parent
    for name in (
        "task_input",
        "harbor_task",
        "bank",
        "output_dir",
        "embedding_cache",
        "resource_registry",
    ):
        if isinstance(raw.get(name), (str, Path)):
            raw[name] = (base / raw[name]).resolve()
    extras = raw.get("extra_docker_compose", ())
    if isinstance(extras, (list, tuple)):
        raw["extra_docker_compose"] = tuple(
            (base / item).resolve() if isinstance(item, (str, Path)) else item
            for item in extras
        )
    installation = raw.get("installation")
    if isinstance(installation, dict) and isinstance(
        installation.get("source_path"), (str, Path)
    ):
        installation["source_path"] = (base / installation["source_path"]).resolve()
    return RunConfig.model_validate(raw)


def solver_prompt(contract: TaskContract) -> str:
    return (
        "Solve the repository issue below. Work in "
        f"{contract.repository.logical_root}. Use the registered Skills when relevant. "
        "Inspect and modify repository code and run appropriate repository tests.\n\n"
        + canonical_bytes(contract.public_projection()).decode()
    )


def make_solver_session(
    config: RunConfig, contract: TaskContract, rollout_id: str
) -> SessionSpec:
    session_id = str(uuid4())
    directory = contract.paths.session_directory("solve", session_id)
    root = contract.repository.logical_root
    return SessionSpec(
        role="solve",
        session_id=session_id,
        rollout_id=rollout_id,
        attempt_id="solve-1",
        executable_path=config.installation.executable_path,
        cli_version=config.installation.version,
        model_config_ref="solver-model",
        cwd="/app" if str(root) == "/app" else "/testbed",
        user=contract.runtime.solver_user,
        group=config.solver_group,
        home=config.solver_home,
        claude_config_dir=PurePosixPath("/logs/agent/sessions"),
        tool_profile="solver-minimal",
        access_manifest=AccessManifest(
            read_paths=(root, contract.paths.artifact_root),
            write_paths=(root, directory),
            denied_paths=(PurePosixPath("/tests"), PurePosixPath("/solution")),
        ),
        user_prompt_path=directory / "user.txt",
        stdout_path=directory / "stdout.txt",
        stderr_path=directory / "stderr.txt",
        stream_path=PurePosixPath("/logs/agent/claude-code.txt"),
        timeout_sec=config.solver_timeout_sec,
        expected_outputs=(),
    )


@dataclass(frozen=True)
class RolloutContext:
    retry_policy: RetryConfig | None = None
    maintenance_handler: (
        Callable[[SolverHooks, EvoGraphSingleStepTrial], Awaitable[None]] | None
    ) = None
    on_maintenance: (
        Callable[[SolverHooks, EvoGraphSingleStepTrial], Awaitable[None]] | None
    ) = None
    retry_verification: bool = False
    flat_snapshot: FrozenCurrentBank | None = None
    publisher: ProposalPublisher | None = None


class SolverHooks:
    def __init__(
        self,
        *,
        config: RunConfig,
        contract: TaskContract,
        session: SessionSpec,
        projection: ProjectionBundle,
        reuse: ReuseResult,
        journal: JournalWriter,
        context: RolloutContext | None = None,
    ):
        context = context or RolloutContext()
        self.config, self.contract, self.session = config, contract, session
        self.projection, self.reuse, self.journal = projection, reuse, journal
        self.root = config.output_dir
        self.transport: ArtifactTransport | None = None
        self.capture = NativeOutputCapture(entries=())
        self.invocations: InvocationAudit | None = None
        self.isolation: PhaseIsolation | None = None
        self.history: list[dict[str, Any]] = []
        self.source_snapshot: SourceSnapshot | None = None
        self.source_materialized = False
        self.experience_batch: ExperienceBatch | None = None
        self.evidence_contents: dict[str, Path] = {}
        self.extraction_started = False
        self.extraction_timed_out = False
        self.maintenance_skip_reason: str | None = None
        self.learning_phase_entered = False
        self.editing_started = False
        self.maintenance_receipt: PublicationReceipt | None = None
        self.publish_workspace: ProposalPublisher | None = context.publisher
        self.retry_policy: RetryConfig | None = context.retry_policy
        self.learning_attempt = 1
        self.flat_snapshot: FrozenCurrentBank | None = context.flat_snapshot
        self.maintenance_handler: (
            Callable[[SolverHooks, EvoGraphSingleStepTrial], Awaitable[None]] | None
        ) = context.maintenance_handler
        self.retry_verification = context.retry_verification
        self.on_maintenance: (
            Callable[[SolverHooks, EvoGraphSingleStepTrial], Awaitable[None]] | None
        ) = context.on_maintenance

    async def _publish(
        self,
        name: str,
        data: bytes,
        destination: PurePosixPath,
        *,
        media_type: str = "application/json",
    ) -> None:
        if self.transport is None:
            raise RuntimeError("solver transport is not ready")
        source = self.root / "public" / name
        atomic_write(source, data)
        entry = ArtifactEntry(
            artifact_id=name.replace(".", "-"),
            environment_path=destination,
            sha256=digest(data),
            byte_count=len(data),
            media_type=media_type,
            schema_version=None,
            produced_by_session=None,
            rollout_id=self.session.rollout_id,
            attempt_id=self.session.attempt_id,
            readable_by_roles=("solve", "extract", "edit"),
        )
        await self.transport.upload_file(source, entry)

    async def prepare(self, trial: EvoGraphSingleStepTrial) -> None:
        environment = trial.agent_environment
        installation_receipt = getattr(trial.agent, "installation_receipt", None)
        if installation_receipt is not None:
            self.config = self.config.model_copy(
                update={
                    "installation": self.config.installation.model_copy(
                        update={"sha256": installation_receipt.sha256}
                    )
                }
            )
        if (
            not isinstance(environment, BridgeDockerEnvironment)
            or environment.network_receipt is None
        ):
            raise RuntimeError("solver requires a verified Docker bridge environment")
        main = [
            v
            for v in environment.network_receipt["containers"]
            if v["service"] == "main"
        ]
        if not main or any(v["network_mode"] == "none" for v in main):
            raise ValueError("solver requires bridge access to its model endpoint")
        if not isinstance(environment, GuardedDockerEnvironment):
            raise TypeError("solver requires enforced phase isolation")
        if self.config.extraction is not None:
            with self.journal.stage("freeze_authorized_history"):
                self.history = await freeze_history(
                    environment, self.contract, self.config.extraction
                )
                atomic_write(
                    self.root / "history-private.json",
                    canonical_bytes({"files": self.history}),
                )
        with self.journal.stage("prepare_isolation"):
            self.isolation = PhaseIsolation(
                environment,
                policy=self.config.isolation,
                repository=self.contract.repository.logical_root,
                repo_id=self.contract.repository.repo_id,
                home=self.session.home,
                model_urls=(self.config.model.base_url,),
                archive_root=self.root / "isolation-private",
            )
            await self.isolation.prepare()
        self.transport = ArtifactTransport(
            environment,
            self.contract.paths,
            timeout_sec=self.config.transfer_timeout_sec,
        )
        with self.journal.stage("upload_solver_inputs"):
            self.projection.verify()
            paths = self.contract.paths.environment_paths()
            await self._publish(
                "context.json",
                canonical_bytes(self.contract.public_environment_context()),
                self.contract.paths.context,
            )
            await self._publish(
                "issue.json",
                canonical_bytes(self.contract.public_problem),
                PurePosixPath(paths["issue"]),
            )
            await self._publish(
                "selection.json",
                canonical_bytes(self.reuse.routing.decision),
                PurePosixPath(paths["selection"]),
            )
        with self.journal.stage("configure_solver"):
            probe = await environment.exec(
                python_command(
                    "import json,os,pathlib,sys; p=json.loads(sys.argv[1]); "
                    "valid=pathlib.Path(p['home']).is_dir() and "
                    "os.access(p['home'],os.R_OK|os.W_OK|os.X_OK) and "
                    "os.access(p['cwd'],os.R_OK|os.W_OK|os.X_OK); sys.exit(0 if valid else 1)",
                    {"home": str(self.session.home), "cwd": self.session.cwd},
                ),
                cwd=self.session.cwd,
                user=self.session.user,
                timeout_sec=30,
            )
            if probe.return_code:
                raise ValueError(
                    "configured solver account cannot access its home or native repository"
                )
            if not isinstance(trial.agent, EvoGraphClaudeCode):
                raise TypeError(
                    "solver hooks require the native EvoGraph Claude adapter"
                )
            trial.agent.isolation = self.isolation
            await trial.agent.configure(environment)
        with self.journal.stage("restrict_solver_egress"):
            await self.isolation.restrict()

    async def collect_verifier_outputs(
        self, trial: EvoGraphSingleStepTrial, environment: BaseEnvironment
    ) -> None:
        with self.journal.stage("collect_native_feedback"):
            self.capture = await asyncio.wait_for(
                collect_native_outputs(
                    environment, self.contract, self.root / "native-private"
                ),
                self.config.transfer_timeout_sec
                * len(self.contract.native_verifier.artifacts),
            )

    async def freeze_solver_sources(self, trial: EvoGraphSingleStepTrial) -> None:
        if self.config.extraction is not None:
            if self.source_snapshot is not None:
                raise RuntimeError("Solver source boundary may only be captured once")
            with self.journal.stage("freeze_solver_sources"):
                self.source_snapshot = await capture_sources(
                    trial.agent_environment,
                    self.contract.repository.logical_root,
                    self.root / "solver-source",
                    reader_user=self.contract.runtime.solver_user,
                )

    async def record_verifier_source_changes(
        self, trial: EvoGraphSingleStepTrial
    ) -> None:
        if self.source_snapshot is not None:
            after = await observe_sources(
                trial.agent_environment,
                self.contract.repository.logical_root,
                reader_user=self.contract.runtime.solver_user,
            )
            atomic_write(
                self.root / "verifier-source-changes.json",
                canonical_bytes(source_changes(self.source_snapshot, after)),
            )

    def _audit(
        self, trial: EvoGraphSingleStepTrial, *, require_stream: bool = False
    ) -> None:
        if self.invocations is not None:
            return
        path = trial.paths.agent_dir / "stream.jsonl"
        if not path.is_file():
            if require_stream:
                raise FileNotFoundError(
                    "solver stream is missing; invocation provenance cannot be established"
                )
            return
        report = audit_skill_stream(
            path,
            self.projection.manifest,
            session_id=self.session.session_id,
            strict=False,
        )
        execution = getattr(getattr(trial, "agent", None), "execution_receipt", None)
        if getattr(execution, "projection_verified", None) is not True:
            report = report.model_copy(
                update={
                    "issues": (
                        *report.issues,
                        InvocationIssue(
                            kind="projection_integrity_unverified",
                            detail="The final selected projection and executable integrity were not verified.",
                            fatal=True,
                        ),
                    )
                }
            )
        atomic_write(self.root / "invocation-audit.json", canonical_bytes(report))
        report.require_valid()
        self.invocations = report

    async def after_verification(
        self, trial: EvoGraphSingleStepTrial, *, verification_error: Exception | None
    ) -> None:
        if (
            verification_error is not None
            and self.retry_verification
            and self.retry_policy
            and self.retry_policy.permits(type(verification_error).__name__)
        ):
            raise verification_error
        if self.isolation is not None and (
            self.isolation.git.verifier_open or not self.isolation.restricted
        ):
            raise RuntimeError(
                "verifier visibility was not closed; learning cannot start"
            )
        with self.journal.stage("publish_test_report"):
            report = build_minimal_test_report(
                self.capture,
                report_id="native-report",
                rewards=trial.result.verifier_result.rewards
                if trial.result.verifier_result
                else None,
                verification_error=verification_error,
            )
            if self.config.extraction is not None:
                report = normalize_feedback(
                    self.capture,
                    self.contract,
                    rewards=trial.result.verifier_result.rewards
                    if trial.result.verifier_result
                    else None,
                    verification_error=verification_error,
                    max_bytes=self.config.extraction.max_feedback_bytes,
                )
            await self._publish(
                "test-report.json",
                canonical_bytes(report),
                self.contract.paths.test_report,
            )
        with self.journal.stage("audit_skill_invocations"):
            self._audit(trial, require_stream=True)
        if self.config.extraction is not None:
            self.learning_phase_entered = True
            self.experience_batch = await learning_attempts(
                self, "extraction", lambda: extract_experiences(self, trial)
            )
            if self.experience_batch is None:
                self.maintenance_skip_reason = "extraction_output_missing"
                return
        if self.config.editing is not None:
            if self.maintenance_handler is not None:
                await self.maintenance_handler(self, trial)
            else:
                await learning_attempts(
                    self, "editing", lambda: edit_skills(self, trial)
                )
        if self.on_maintenance is not None:
            await self.on_maintenance(self, trial)

    async def archive(self, trial: EvoGraphSingleStepTrial) -> None:
        with self.journal.stage("archive_solver"):
            if self.isolation is not None:
                await self.isolation.quiesce()
            if isinstance(trial.agent_environment, BridgeDockerEnvironment):
                atomic_write(
                    self.root / "network.json",
                    canonical_bytes(
                        {"receipt": trial.agent_environment.network_receipt}
                    ),
                )
            self._audit(trial)
            atomic_write(
                self.root / "completion.json",
                canonical_bytes(
                    {
                        "milestone": "M6"
                        if self.config.editing
                        else ("M5" if self.config.extraction else "M4"),
                        "learning_sessions_executed": self.extraction_started,
                        "editing_session_executed": self.editing_started,
                        "graph_changed": self.maintenance_receipt is not None
                        and self.maintenance_receipt.status == "published",
                        "maintenance_commit_id": self.maintenance_receipt.publication_id
                        if self.maintenance_receipt
                        else None,
                        "session_id": self.session.session_id,
                        "selected_node_ids": list(
                            self.projection.manifest.selected_node_ids
                        ),
                        "invocation_audit_available": self.invocations is not None,
                    }
                ),
            )


async def run_solver(
    config: RunConfig,
    *,
    rollout_id: str | None = None,
    retry_policy: RetryConfig | None = None,
    maintenance_handler: Callable[
        [SolverHooks, EvoGraphSingleStepTrial], Awaitable[None]
    ]
    | None = None,
    retry_verification: bool = False,
    progress_hook: HookCallback | None = None,
    harbor_trial: TrialConfig | None = None,
    bank_snapshot: KnowledgeSnapshot | None = None,
    on_maintenance: Callable[[SolverHooks, EvoGraphSingleStepTrial], Awaitable[None]]
    | None = None,
) -> dict[str, Any]:
    from evograph.runtime.usage import usage_scope

    with usage_scope(config.output_dir / "invocations"):
        return await _run_solver(
            config,
            rollout_id=rollout_id,
            retry_policy=retry_policy,
            maintenance_handler=maintenance_handler,
            retry_verification=retry_verification,
            progress_hook=progress_hook,
            harbor_trial=harbor_trial,
            bank_snapshot=bank_snapshot,
            on_maintenance=on_maintenance,
        )


async def _run_solver(
    config: RunConfig,
    *,
    rollout_id: str | None = None,
    retry_policy: RetryConfig | None = None,
    maintenance_handler: Callable[
        [SolverHooks, EvoGraphSingleStepTrial], Awaitable[None]
    ]
    | None = None,
    retry_verification: bool = False,
    progress_hook: HookCallback | None = None,
    harbor_trial: TrialConfig | None = None,
    bank_snapshot: KnowledgeSnapshot | None = None,
    on_maintenance: Callable[[SolverHooks, EvoGraphSingleStepTrial], Awaitable[None]]
    | None = None,
) -> dict[str, Any]:
    roles = {"solve", "router"}
    if config.extraction is not None:
        roles.add("extract")
    if config.editing is not None:
        roles.update({"edit", "consolidate"})
    validate_backend(
        config.session_backend, config.session_backend_version, roles, set(SOLVER_TOOLS)
    )
    retrieval_config = config.method_config.method.retrieval
    resolve_strategy(
        retrieval_config.strategy,
        retrieval_config.strategy_version,
        retrieval_config.parameters,
    )
    if harbor_trial is not None:
        artifact_root = harbor_trial.trials_dir / harbor_trial.trial_name / "evograph"
        if (
            harbor_trial.job_id is None
            or harbor_trial.task.get_local_path().resolve()
            != config.harbor_task.resolve()
            or not config.output_dir.resolve().is_relative_to(artifact_root.resolve())
        ):
            raise ValueError(
                "native trial identity, task and method artifact directory must agree"
            )
    bind_bank(open_bank(config.bank), config.method_config.method.variant)
    task_input = TaskInput.model_validate_json(config.task_input.read_bytes())
    bundle = config.method_config.execution.prompt_bundle
    if bundle is not None and bundle.benchmark != task_input.benchmark_profile_id:
        raise ValueError("frozen prompts belong to another benchmark")
    contract = resolve_task_contract(
        task_input, paths=config.method_config.execution.paths
    )
    if (
        contract.runtime.solver_user != config.isolation.agent_user
        or config.solver_group != config.isolation.agent_user
    ):
        raise ValueError(
            "solver user/group must match the dedicated non-root isolation account"
        )
    if config.isolation.agent_user == "root" or str(config.solver_home).startswith(
        "/root"
    ):
        raise ValueError("Agent home and account must be separate from root")
    if (
        config.extraction is not None
        and contract.runtime.maintenance_user != contract.runtime.solver_user
    ):
        raise ValueError(
            "Learning maintenance_user must match the isolated Agent account"
        )
    native_task = Task(config.harbor_task)
    if native_task.config.steps:
        raise ValueError("Solver supports single-issue Harbor tasks only")
    if (
        resolve_task_verifier_mode(native_task.config).value
        != contract.runtime.verifier_mode
    ):
        raise ValueError("native verifier mode differs from normalized task input")
    if (
        native_task.config.environment.network_mode == NetworkMode.NO_NETWORK
        or native_task.config.agent.network_mode == NetworkMode.NO_NETWORK
    ):
        raise ValueError(
            "model solver requires network access; native task disables it"
        )
    if (
        native_task.config.agent.user is not None
        and str(native_task.config.agent.user) != contract.runtime.solver_user
    ):
        raise ValueError("native solver user differs from normalized task input")
    native_task.config.agent.user = contract.runtime.solver_user
    store = open_bank(config.bank)
    if bank_snapshot is not None:
        if not store.owns_view(bank_snapshot):
            raise ValueError(
                "frozen task view belongs to another bank or lacks frozen package bytes"
            )
        snapshot = bank_snapshot
    else:
        snapshot = store.task_view(contract.repository.repo_id)
    vanilla = config.method_config.method.variant == "vanilla"
    if vanilla and (
        snapshot.graph.nodes
        or config.extraction is not None
        or config.editing is not None
    ):
        raise ValueError("Vanilla requires no Skill content or learning stages")
    if config.output_dir.exists() or config.output_dir.is_symlink():
        raise ValueError("run output already exists; implicit retries are disabled")
    config.output_dir.mkdir(parents=True, mode=0o700)
    rollout_id = rollout_id or f"rollout-{uuid4().hex}"
    session = make_solver_session(config, contract, rollout_id)
    journal = JournalWriter(
        config.output_dir / "stages.json",
        rollout_id=rollout_id,
        attempt_id=session.attempt_id,
    )
    atomic_write(config.output_dir / "run-config.json", canonical_bytes(config))
    atomic_write(config.output_dir / "task-contract.json", canonical_bytes(contract))
    atomic_write(config.output_dir / "session.json", canonical_bytes(session))
    reuse: ReuseResult | None = None
    retrieval_attempts = retry_policy.retrieval_attempts if retry_policy else 1
    routing_budget = StageBudget(
        config.output_dir / "budgets/routing.json",
        stage="routing",
        limit=retrieval_attempts,
    )
    for attempt in routing_budget.remaining():
        try:
            with (
                routing_budget.invocation(attempt),
                journal.stage(
                    "retrieve_and_route"
                    if attempt == 1
                    else f"retrieve_and_route-{attempt}"
                ),
            ):
                if vanilla:
                    from evograph.reuse.pipeline import empty_reuse

                    reuse = empty_reuse(snapshot, contract.repository.repo_id)
                else:
                    reuse = await retrieve_and_route(
                        snapshot,
                        contract.repository.repo_id,
                        contract.public_problem,
                        CachedEmbedder(
                            config.embedding_cache,
                            make_embedding_backend(
                                config.embedding,
                                usage_directory=config.output_dir
                                / "api-usage/embedding",
                            ),
                            batch_size=config.embedding.batch_size,
                        ),
                        ClaudeCodeRouterBackend(
                            config,
                            archive=config.output_dir
                            / "routing"
                            / f"session-{attempt}",
                            rollout_id=rollout_id,
                            attempt_id=f"router-{attempt}",
                        ),
                        anchor_top_n=config.method_config.method.retrieval.anchor_top_n,
                        max_selected=config.method_config.method.routing.max_selected_nodes,
                        variant=config.method_config.method.variant,
                        active_top_k=config.method_config.method.retrieval.active_top_k,
                        strategy_name=retrieval_config.strategy,
                        strategy_version=retrieval_config.strategy_version,
                        strategy_parameters=retrieval_config.parameters,
                        max_candidates=retrieval_config.max_candidates,
                        router_prompt_template=(
                            config.method_config.execution.prompt_bundle.router
                            if config.method_config.execution.prompt_bundle
                            else None
                        ),
                        record_audit=lambda audit: atomic_write(
                            config.output_dir / "routing" / f"attempt-{attempt}.json",
                            canonical_bytes(audit),
                        ),
                    )
                    atomic_write(
                        config.output_dir / "reuse.json", canonical_bytes(reuse)
                    )
            break
        except Exception:
            if retry_policy is None or attempt == retry_policy.retrieval_attempts:
                raise
            await asyncio.sleep(retry_policy.backoff(attempt))
    if reuse is None:
        raise RuntimeError("retrieval exhausted without a result")
    with journal.stage("project_selected"):
        projection = project_selected(
            snapshot,
            repo_id=contract.repository.repo_id,
            selected_node_ids=reuse.selected_node_ids,
            destination=config.output_dir / "projection",
            max_selected=config.method_config.method.routing.max_selected_nodes,
            plugin_namespace=None,
            variant=config.method_config.method.variant,
        )
    snapshot_id = snapshot.graph.snapshot_id
    versions = {node.version.node_id: node.version for node in snapshot.graph.nodes}
    decisions = {item.node_id: item for item in reuse.routing.decision.selections}
    selected_guidance = [
        {
            "invocation_name": package.invocation_name,
            **(
                scope_fields(versions[package.node_id])
                if config.method_config.method.variant != "no_repository_scope"
                else {}
            ),
            "reason": decisions[package.node_id].reason,
            "preconditions": list(decisions[package.node_id].preconditions),
        }
        for package in projection.manifest.packages
    ]
    hooks = SolverHooks(
        config=config,
        contract=contract,
        session=session,
        projection=projection,
        reuse=reuse,
        journal=journal,
        context=RolloutContext(
            retry_policy=retry_policy,
            maintenance_handler=maintenance_handler,
            on_maintenance=on_maintenance,
            retry_verification=retry_verification,
            flat_snapshot=snapshot if isinstance(snapshot, FrozenCurrentBank) else None,
        ),
    )
    del snapshot
    native_paths = native_trial_paths(config.output_dir, config.harbor_task)
    trial_config = TrialConfig(
        task=TaskConfig(path=config.harbor_task),
        trial_name=native_paths.trial_dir.name,
        trials_dir=native_paths.trial_dir.parent,
        agent=AgentConfig(
            import_path="evograph.claude.solver:EvoGraphClaudeCode",
            skills=[
                projection.root / p.package_directory
                for p in projection.manifest.packages
            ],
            override_timeout_sec=config.solver_timeout_sec,
            override_setup_timeout_sec=config.installation.timeout_sec + 60,
            kwargs={
                "prompt_components": config.method_config.execution.solver_prompt_components,
                "prompt_inputs": {"selected_skills": selected_guidance},
                "session": session.model_dump(mode="json"),
                "benchmark": contract.runtime.benchmark_profile_id,
                "runtime": {
                    "installation": config.installation.model_dump(mode="json"),
                    "model": config.model.model_dump(mode="json"),
                    "network": config.network.model_dump(mode="json"),
                    "isolation": config.isolation.model_dump(mode="json"),
                    "solver_home": str(config.solver_home),
                    "solver_timeout_sec": config.solver_timeout_sec,
                },
                "projection_manifest": projection.manifest.model_dump(mode="json"),
                "projection_root": contract.paths.environment_paths()["solve_skills"],
            },
        ),
        environment=EnvironmentConfig(
            import_path="evograph.runtime.isolation:GuardedDockerEnvironment",
            extra_docker_compose=list(config.extra_docker_compose),
            override_cpus=config.cpus,
            override_memory_mb=config.memory_mb,
            kwargs={
                "bridge": config.network.model_dump(mode="json"),
                "resource_registry": str(
                    config.resource_registry or config.output_dir / "resources"
                ),
                "resource_scope": str(config.output_dir),
                "resource_archive": str(config.output_dir),
            },
        ),
    )
    if harbor_trial is not None:
        agent = harbor_trial.agent.model_copy(
            update={
                "name": None,
                "import_path": trial_config.agent.import_path,
                "skills": trial_config.agent.skills,
                "override_timeout_sec": config.solver_timeout_sec,
                "kwargs": {**harbor_trial.agent.kwargs, **trial_config.agent.kwargs},
            }
        )
        environment = harbor_trial.environment.model_copy(
            update={
                "import_path": trial_config.environment.import_path,
                "override_cpus": harbor_trial.environment.override_cpus
                if harbor_trial.environment.override_cpus is not None
                else config.cpus,
                "override_memory_mb": harbor_trial.environment.override_memory_mb
                if harbor_trial.environment.override_memory_mb is not None
                else config.memory_mb,
                "kwargs": {
                    **harbor_trial.environment.kwargs,
                    **trial_config.environment.kwargs,
                },
            }
        )
        trial_config = harbor_trial.model_copy(
            update={"agent": agent, "environment": environment}
        )
    trial = IsolatedSolverTrial(
        trial_config,
        hooks=hooks,
        _task=native_task,
        archive_timeout_sec=config.transfer_timeout_sec,
    )
    if progress_hook is not None:
        for event in TrialEvent:
            trial.add_hook(event, progress_hook)
    result = await trial.run()
    summary = {
        "output_dir": str(config.output_dir),
        "snapshot_id": snapshot_id,
        "selected_node_ids": list(reuse.selected_node_ids),
        "invoked_node_ids": list(hooks.invocations.invoked_node_ids)
        if hooks.invocations
        else None,
        "rewards": result.verifier_result.rewards if result.verifier_result else None,
        "error_type": result.exception_info.exception_type
        if result.exception_info
        else trial.method_exception.exception_type
        if trial.method_exception
        else None,
        "method_exception_info": trial.method_exception.model_dump(mode="json")
        if trial.method_exception
        else None,
        "learning_sessions_executed": hooks.extraction_started,
        "learning_phase_entered": hooks.learning_phase_entered,
        "maintenance_skip_reason": hooks.maintenance_skip_reason,
        "experience_batch_id": hooks.experience_batch.batch_id
        if hooks.experience_batch
        else None,
        "editing_session_executed": hooks.editing_started,
        "maintenance_status": hooks.maintenance_receipt.status
        if hooks.maintenance_receipt
        else None,
        "result_snapshot_id": hooks.maintenance_receipt.after_revision
        if hooks.maintenance_receipt
        else snapshot_id,
    }
    recorded = (
        {
            key: value
            for key, value in summary.items()
            if key not in {"rewards", "error_type"}
        }
        if harbor_trial is not None
        else summary
    )
    atomic_write(config.output_dir / "summary.json", canonical_bytes(recorded))
    return summary
