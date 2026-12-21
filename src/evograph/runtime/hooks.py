from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from evograph.claude.session import SessionSpec
from evograph.domain.evidence import AgentRole, ArtifactEntry, ArtifactManifest
from evograph.domain.task import TaskContract
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.runtime.feedback import (
    NativeOutputCapture,
    build_minimal_test_report,
    collect_native_outputs,
)
from evograph.runtime.handoff import FileHandoff, LocalArtifact
from evograph.runtime.journal import JournalWriter
from evograph.runtime.transport import ArtifactTransport
from evograph.runtime.trial import EvoGraphSingleStepTrial
from harbor.environments.base import BaseEnvironment
from harbor.models.task.verifier_mode import resolve_task_verifier_mode


@dataclass(frozen=True)
class PreparedSolverInputs:
    converted_skills: Path
    artifacts: tuple[LocalArtifact, ...] = ()


ConfigureSolver = Callable[
    [EvoGraphSingleStepTrial, ArtifactTransport], Awaitable[None]
]
ReflectionInputs = Callable[
    [EvoGraphSingleStepTrial], Awaitable[tuple[LocalArtifact, ...]]
]
HandoffFactory = Callable[[ArtifactTransport, JournalWriter], FileHandoff]


class EvoGraphRuntimeHooks:
    def __init__(
        self,
        *,
        contract: TaskContract,
        solve: SessionSpec,
        solver_inputs: PreparedSolverInputs,
        archive_root: Path,
        configure_solver: ConfigureSolver,
        reflection_inputs: ReflectionInputs,
        handoff_factory: HandoffFactory,
        admin_user: str = "root",
        transfer_timeout_sec: int = 60,
    ) -> None:
        if solve.role != "solve" or solve.cwd != str(contract.repository.logical_root):
            raise ValueError("solver session does not match the task repository")
        if solve.user != contract.runtime.solver_user:
            raise ValueError("solver user does not match the runtime binding")
        session_directory = contract.paths.session_directory("solve", solve.session_id)
        for path in (
            solve.stdout_path,
            solve.stderr_path,
            solve.stream_path,
            solve.claude_config_dir,
        ):
            if not path.is_relative_to(session_directory):
                raise ValueError(
                    "solver logs and configuration must use its private directory"
                )
        if transfer_timeout_sec <= 0:
            raise ValueError("transfer timeout must be positive")
        self.contract = contract
        self.solve = solve
        self.solver_inputs = solver_inputs
        self.archive_root = archive_root
        self.configure_solver = configure_solver
        self.reflection_inputs = reflection_inputs
        self.handoff_factory = handoff_factory
        self.admin_user = admin_user
        self.transfer_timeout_sec = transfer_timeout_sec
        self.journal = JournalWriter(
            archive_root / "stages.json",
            rollout_id=solve.rollout_id,
            attempt_id=solve.attempt_id,
        )
        self.capture = NativeOutputCapture(entries=())
        self.transport: ArtifactTransport | None = None
        self.handoff: FileHandoff | None = None

    async def prepare(self, trial: EvoGraphSingleStepTrial) -> None:
        mode = resolve_task_verifier_mode(trial.task.config).value
        if mode != self.contract.runtime.verifier_mode:
            raise ValueError(
                "Harbor verifier mode differs from the normalized task contract"
            )
        if trial.task.config.agent.user != self.solve.user:
            raise ValueError(
                "native solver user differs from the session specification"
            )
        transport = ArtifactTransport(
            trial.agent_environment,
            self.contract.paths,
            admin_user=self.admin_user,
            timeout_sec=self.transfer_timeout_sec,
        )
        self.transport = transport
        handoff = self.handoff_factory(transport, self.journal)
        for spec in (handoff.extract, handoff.edit):
            if (spec.rollout_id, spec.attempt_id, spec.cwd) != (
                self.solve.rollout_id,
                self.solve.attempt_id,
                self.solve.cwd,
            ):
                raise ValueError(
                    "all three sessions must share the task and native repository"
                )
            if spec.user != self.contract.runtime.maintenance_user:
                raise ValueError(
                    "maintenance user differs from the task runtime binding"
                )
            if (
                spec.session_id == self.solve.session_id
                or spec.claude_config_dir == self.solve.claude_config_dir
            ):
                raise ValueError(
                    "solver and learning sessions must have separate fresh identities"
                )
        if handoff.transport is not transport:
            raise ValueError(
                "handoff must use the original solver environment transport"
            )
        self.handoff = handoff
        with self.journal.stage("upload_solver_inputs"):
            public_context = self._artifact(
                "public-context",
                canonical_bytes(self.contract.public_environment_context()),
                self.contract.paths.context,
                roles=("solve", "extract", "edit"),
            )
            all_files = (public_context, *self.solver_inputs.artifacts)
            ArtifactManifest(
                manifest_id="solver-inputs",
                rollout_id=self.solve.rollout_id,
                entries=tuple(item.entry for item in all_files),
            )
            for item in all_files:
                if item.entry.attempt_id != self.solve.attempt_id:
                    raise ValueError("solver input belongs to a different attempt")
                await transport.upload_file(item.source, item.entry)
            await transport.upload_tree(
                self.solver_inputs.converted_skills,
                self.contract.paths.environment_paths()["solve_skills"],
            )
        with self.journal.stage("configure_solver"):
            await asyncio.wait_for(
                self.configure_solver(trial, transport), self.solve.timeout_sec
            )

    async def collect_verifier_outputs(
        self, trial: EvoGraphSingleStepTrial, environment: BaseEnvironment
    ) -> None:
        with self.journal.stage("collect_native_feedback"):
            self.capture = await asyncio.wait_for(
                collect_native_outputs(
                    environment, self.contract, self.archive_root / "native-private"
                ),
                self.transfer_timeout_sec
                * len(self.contract.native_verifier.artifacts),
            )

    async def after_verification(
        self, trial: EvoGraphSingleStepTrial, *, verification_error: Exception | None
    ) -> None:
        if self.handoff is None or self.transport is None:
            raise RuntimeError("runtime was not prepared")
        if trial.agent_environment is not self.transport.environment:
            raise RuntimeError("the solver environment was replaced")
        with self.journal.stage("prepare_reflection_inputs"):
            report = build_minimal_test_report(
                self.capture,
                report_id="native-report",
                rewards=trial.result.verifier_result.rewards
                if trial.result.verifier_result
                else None,
                verification_error=verification_error,
            )
            feedback = self._artifact(
                "test-report",
                canonical_bytes(report),
                self.contract.paths.test_report,
                roles=("extract", "edit"),
            )
            inputs = await asyncio.wait_for(
                self.reflection_inputs(trial), self.transfer_timeout_sec
            )
        await self.handoff.run((feedback, *inputs))

    async def archive(self, trial: EvoGraphSingleStepTrial) -> None:
        specs = [self.solve]
        if self.handoff is not None:
            specs.extend((self.handoff.extract, self.handoff.edit))
        failures: list[dict[str, str]] = []
        with self.journal.stage("archive_sessions"):
            for spec in specs:
                source = self.contract.paths.session_directory(
                    spec.role, spec.session_id
                )
                destination = (
                    self.archive_root / "sessions" / spec.role / spec.session_id
                )
                destination.parent.mkdir(parents=True, exist_ok=True)
                try:
                    await asyncio.wait_for(
                        trial.agent_environment.download_dir(str(source), destination),
                        self.transfer_timeout_sec,
                    )
                except Exception as error:  # noqa: BLE001
                    failures.append(
                        {"role": spec.role, "error_type": type(error).__name__}
                    )
            atomic_write(
                self.archive_root / "archive-status.json",
                canonical_bytes(
                    {
                        "complete": not failures,
                        "missing_or_failed_sessions": failures,
                    }
                ),
            )

    def _artifact(
        self,
        name: str,
        data: bytes,
        path: PurePosixPath,
        *,
        roles: tuple[AgentRole, ...],
    ) -> LocalArtifact:
        source = self.archive_root / "public" / f"{name}.json"
        atomic_write(source, data)
        return LocalArtifact(
            source,
            ArtifactEntry(
                artifact_id=name,
                environment_path=path,
                sha256=digest(data),
                byte_count=len(data),
                media_type="application/json",
                schema_version="1",
                produced_by_session=None,
                rollout_id=self.solve.rollout_id,
                attempt_id=self.solve.attempt_id,
                readable_by_roles=roles,
            ),
        )
