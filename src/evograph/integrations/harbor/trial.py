from __future__ import annotations

import asyncio
import contextlib
import math
import time
import sys
from pathlib import PurePosixPath
from collections.abc import AsyncGenerator
from typing import Protocol, cast, override

from evograph.domain.execution import SolverOutcome
from evograph.runtime.cleanup import complete_cleanup, preserve_primary_cleanup
from evograph.integrations.harbor.evaluation import (
    commit_evaluation,
    materialize_evaluation,
)
from evograph.integrations.harbor.resources import normalize_release_policy
from harbor.agents.installed.base import NonZeroAgentExitCodeError
from harbor.trial.errors import AgentTimeoutError

from harbor.environments.base import BaseEnvironment
from harbor.models.task.config import EnvironmentConfig, StepConfig
from harbor.models.task.task import Task
from harbor.models.trial.config import TrialConfig
from harbor.models.trial.result import ExceptionInfo, TrialResult
from evograph.knowledge.io import atomic_write, canonical_bytes
from harbor.models.verifier.result import VerifierResult
from harbor.trial.network_policy import TrialNetworkPlan
from harbor.trial.hooks import TrialEvent
from harbor.trial.single_step import SingleStepTrial
from harbor.trial.trial import Trial
from harbor.verifier.factory import VerifierFactory
from evograph.integrations.harbor.verifier_execution import (
    VerifierQuiescenceError,
    supervised_verification,
)


class EvoGraphTrialHooks(Protocol):
    async def prepare(self, trial: EvoGraphSingleStepTrial) -> None: ...

    async def collect_verifier_outputs(
        self, trial: EvoGraphSingleStepTrial, environment: BaseEnvironment
    ) -> None: ...

    async def after_verification(
        self,
        trial: EvoGraphSingleStepTrial,
        *,
        verification_error: Exception | None,
    ) -> None: ...

    async def archive(self, trial: EvoGraphSingleStepTrial) -> None: ...


class EvoGraphSingleStepTrial(SingleStepTrial):
    def __init__(
        self,
        config: TrialConfig,
        *,
        hooks: EvoGraphTrialHooks,
        archive_timeout_sec: float = 60.0,
        _task: Task | None = None,
    ) -> None:
        if config.verifier.disable:
            raise ValueError("EvoGraph requires Harbor's native verification phase")
        if not math.isfinite(archive_timeout_sec) or archive_timeout_sec <= 0:
            raise ValueError("archive_timeout_sec must be finite and positive")
        self.evograph_hooks = hooks
        self.archive_timeout_sec = archive_timeout_sec
        self.lifecycle_errors: list[Exception] = []
        self._evograph_has_run = False
        self._evograph_archived = False
        self._native_phase_finished = False
        self._native_result_finalized = False
        self._retain_agent_environment = False
        self._verification_error: Exception | None = None
        self.verifier_quiescent = True
        self._solver_outcome_persisted = False
        self.method_exception: ExceptionInfo | None = None
        self._primary_failure: BaseException | None = None
        config = config.model_copy(
            update={"environment": normalize_release_policy(config.environment)}
        )
        super().__init__(config, _task=_task)
        self.solver_outcome = SolverOutcome(
            trial_id=self.config.trial_name,
            termination="not_started",
            budget_sec=self._agent_timeout_sec,
            elapsed_sec=None,
        )

    def _save_solver_outcome(self, primary: BaseException | None = None) -> None:
        self._solver_outcome_persisted = False
        try:
            atomic_write(
                self.paths.trial_dir / "evograph" / "solver-outcome.json",
                canonical_bytes(self.solver_outcome),
            )
            self._solver_outcome_persisted = True
        except OSError as error:
            if primary is None:
                raise
            primary.add_note(
                f"Solver outcome persistence failed: {type(error).__name__}"
            )

    @override
    async def _run_agent_phase(self, **kwargs) -> None:
        started = time.monotonic()
        failure = None
        termination = "completed"
        try:
            await super()._run_agent_phase(**kwargs)
        except BaseException as error:
            failure = error
            if isinstance(error, asyncio.CancelledError):
                termination = "cancelled"
            elif isinstance(error, AgentTimeoutError):
                termination = "timeout"
            elif getattr(self.agent, "cli_execution_requested", None) is False:
                termination = "failed_to_start"
            elif isinstance(error, NonZeroAgentExitCodeError):
                termination = "nonzero_exit"
            else:
                termination = "failed"
            raise
        finally:
            exit_code = getattr(self.agent, "cli_return_code", None)
            session = getattr(self.agent, "session", None)
            self.solver_outcome = SolverOutcome(
                trial_id=self.config.trial_name,
                session_id=getattr(session, "session_id", None),
                termination=termination,
                budget_sec=kwargs.get("timeout_sec"),
                elapsed_sec=time.monotonic() - started,
                exit_code=exit_code,
                error_type=type(failure).__name__ if failure is not None else None,
            )
            self._save_solver_outcome(failure)

    @override
    def _resolve_effective_skills_dir(self) -> str | None:
        projection_root = self.config.agent.kwargs.get("projection_root")
        if projection_root:
            return str(PurePosixPath(projection_root) / "skills")
        return super()._resolve_effective_skills_dir()

    def _record_method_exception(self, error: BaseException) -> None:
        if self.method_exception is None:
            self.method_exception = ExceptionInfo.from_exception(error)
        try:
            atomic_write(
                self.paths.trial_dir / "evograph" / "maintenance-result.json",
                canonical_bytes(
                    {
                        "status": "interrupted"
                        if isinstance(error, asyncio.CancelledError)
                        else "failed",
                        "exception_info": self.method_exception.model_dump(mode="json"),
                    }
                ),
            )
        except Exception as secondary:
            error.add_note(
                f"Method diagnostic persistence failed: {type(secondary).__name__}"
            )
            self.logger.warning(
                "Method diagnostic persistence failed: %s", type(secondary).__name__
            )

    @override
    def _record_exception(self, exc: BaseException) -> None:
        if self._primary_failure is None or (
            isinstance(exc, asyncio.CancelledError)
            and not isinstance(self._primary_failure, asyncio.CancelledError)
        ):
            self._primary_failure = exc
        if self._native_phase_finished:
            self._record_method_exception(exc)
        else:
            super()._record_exception(exc)

    @override
    async def _emit(self, event: TrialEvent) -> None:
        if event == TrialEvent.CANCEL and self._native_result_finalized:
            return
        await super()._emit(event)

    @override
    async def run(self) -> TrialResult:
        if self._evograph_has_run:
            raise RuntimeError("An EvoGraph trial can run only once")
        self._evograph_has_run = True
        try:
            return await super().run()
        except BaseException as error:
            if self._primary_failure is not None and error is not self._primary_failure:
                raise self._primary_failure from error
            raise
        finally:
            self._close_logger_handler()

    @override
    async def _prepare(self) -> None:
        self._save_solver_outcome()
        try:
            await super()._prepare()
            await self.evograph_hooks.prepare(self)
        except BaseException as error:
            self.solver_outcome = self.solver_outcome.model_copy(
                update={
                    "termination": "cancelled"
                    if isinstance(error, asyncio.CancelledError)
                    else "failed_to_start",
                    "error_type": type(error).__name__,
                }
            )
            self._save_solver_outcome(error)
            raise

    @override
    async def _run(self) -> None:
        self._retain_agent_environment = True
        try:
            await super()._run()
            self._native_phase_finished = True
            self.result.finished_at = self._now()
            commit_evaluation(self.paths.trial_dir, self.result)
            materialize_evaluation(self.paths.trial_dir, self.config)
            self._native_result_finalized = True
            self._record_lifecycle_errors()
            if not self.verifier_quiescent:
                raise VerifierQuiescenceError(
                    "verification did not establish a stopped execution scope"
                )
            if not self._solver_outcome_persisted:
                raise RuntimeError(
                    "Solver outcome was not persisted; learning is blocked"
                )
            await self.evograph_hooks.after_verification(
                self, verification_error=self._verification_error
            )
        finally:
            self._retain_agent_environment = False

    @override
    async def _stop_agent_environment(self) -> None:
        if (
            not self._retain_agent_environment
            and not self._is_agent_environment_stopped
        ):
            await self.agent_environment.stop(delete=self.config.environment.delete)
            self._is_agent_environment_stopped = True

    @override
    async def _collect_artifacts(
        self, *, stop_main_before_sidecars: bool = False
    ) -> None:
        await super()._collect_artifacts(
            stop_main_before_sidecars=stop_main_before_sidecars
            and not self._retain_agent_environment
        )

    @override
    async def _run_verifier(self) -> None:
        try:
            await super()._run_verifier()
        except Exception as exc:  # noqa: BLE001
            self._verification_error = exc
            self._record_exception(exc)

    @override
    async def _run_shared_verifier(
        self,
        *,
        timeout_sec: float | None,
        user: str | int | None,
        env: dict[str, str] | None = None,
        step_name: str | None = None,
        step_cfg: StepConfig | None = None,
    ) -> VerifierResult:
        self.verifier_quiescent = False
        supervised = None
        try:
            plan = self._network_plan(step_cfg)
            with self.agent_environment.with_default_user(user):
                async with supervised_verification(
                    self.agent_environment,
                    self.paths.trial_dir / "evograph" / "verifier-processes",
                ) as supervised:
                    verifier = VerifierFactory.create_verifier_from_config(
                        self.config.verifier,
                        task=self.task,
                        trial_paths=self.paths,
                        environment=cast(BaseEnvironment, supervised),
                        override_env=self.config.verifier.env or None,
                        logger=self.logger,
                        verifier_env=env,
                        step_name=step_name,
                    )
                    async with self._phase_network_policy(
                        self.agent_environment,
                        baseline_policy=plan.agent_env_baseline,
                        phase_policy=plan.verifier_phase,
                    ):
                        with self._log_context(
                            "verification", self.agent_environment, step_name
                        ):
                            return await asyncio.wait_for(
                                verifier.verify(), timeout=timeout_sec
                            )
        finally:
            self.verifier_quiescent = (
                supervised is not None and supervised.verifier_quiescent
            )
            if self.verifier_quiescent:
                await self._collect_verifier_outputs(self.agent_environment)

    @override
    @contextlib.asynccontextmanager
    async def _separate_verifier_env(
        self,
        env_config: EnvironmentConfig,
        *,
        key: str,
        plan: TrialNetworkPlan,
        step_cfg: StepConfig | None = None,
    ) -> AsyncGenerator[BaseEnvironment, None]:
        manager = super()._separate_verifier_env(
            env_config, key=key, plan=plan, step_cfg=step_cfg
        )
        environment = await manager.__aenter__()
        try:
            self.verifier_quiescent = False
            supervised = None
            try:
                async with supervised_verification(
                    environment,
                    self.paths.trial_dir / "evograph" / "verifier-processes",
                ) as supervised:
                    yield cast(BaseEnvironment, supervised)
            finally:
                self.verifier_quiescent = (
                    supervised is not None and supervised.verifier_quiescent
                )
                if self.verifier_quiescent:
                    await self._collect_verifier_outputs(environment)

        finally:
            primary = sys.exc_info()

            async def finish_separate():
                await manager.__aexit__(*primary)
                resource = getattr(environment, "resource", None)
                if resource is not None and resource["status"] not in {
                    "released",
                    "retained",
                }:
                    self.verifier_quiescent = False
                    raise VerifierQuiescenceError(
                        "separate verifier resource release is unconfirmed"
                    )

            await preserve_primary_cleanup(finish_separate(), timeout_sec=180)

    async def _collect_verifier_outputs(self, environment: BaseEnvironment) -> None:
        try:
            await self.evograph_hooks.collect_verifier_outputs(self, environment)
        except Exception as exc:  # noqa: BLE001
            self._remember_lifecycle_error(exc)

    def _remember_lifecycle_error(self, exc: Exception) -> None:
        self.lifecycle_errors.append(exc)
        self.logger.debug("EvoGraph lifecycle output collection failed", exc_info=exc)

    def _record_lifecycle_errors(self) -> None:
        for error in self.lifecycle_errors:
            self._record_method_exception(error)

    @override
    async def _recover_outputs(self) -> None:
        try:
            await self._collect_artifacts(stop_main_before_sidecars=False)
        except Exception as exc:  # noqa: BLE001
            self._remember_lifecycle_error(exc)

    async def _finish_evograph_outputs(self) -> None:
        try:
            self._are_agent_logs_downloaded = False
            await self._sync_agent_output(self.result)
        except Exception as exc:  # noqa: BLE001
            self._remember_lifecycle_error(exc)
        try:
            if not self._evograph_archived:
                self._evograph_archived = True
                await self.evograph_hooks.archive(self)
        except Exception as exc:  # noqa: BLE001
            self._remember_lifecycle_error(exc)
        self._record_lifecycle_errors()

    @override
    async def _finalize(self) -> None:
        failure = None
        release_error = None
        archive_confirmed = True
        try:
            await complete_cleanup(
                self._finish_evograph_outputs(), timeout_sec=self.archive_timeout_sec
            )
        except BaseException as error:
            failure = error
            self._record_exception(error)
            archive_confirmed = (
                isinstance(error, asyncio.CancelledError) and error.__cause__ is None
            )
        try:
            await complete_cleanup(self._stop_agent_environment(), timeout_sec=180)
        except BaseException as error:
            release_error = error
            self._record_exception(error)
            if failure is None:
                failure = error
            else:
                failure.add_note(f"Lifecycle cleanup failed: {type(error).__name__}")
        try:
            if self._native_phase_finished:
                restored = materialize_evaluation(self.paths.trial_dir, self.config)
                if restored is None:
                    raise RuntimeError("evaluation fact was not committed")
                self._native_result_finalized = True
            else:
                self.result.finished_at = self._now()
                atomic_write(
                    self.paths.result_path,
                    self.result.model_dump_json(indent=4).encode(),
                )
            cleanup_confirmed = archive_confirmed and self._is_agent_environment_stopped
            atomic_write(
                self.paths.trial_dir / "evograph/lifecycle.json",
                canonical_bytes(
                    {
                        "status": "finished"
                        if cleanup_confirmed
                        else "cleanup_unconfirmed",
                        "finished_at": self._now().isoformat()
                        if cleanup_confirmed
                        else None,
                        "environment_stopped": self._is_agent_environment_stopped,
                        "release_exception": ExceptionInfo.from_exception(
                            release_error
                        ).model_dump(mode="json")
                        if release_error is not None
                        else None,
                        "method_exception": self.method_exception.model_dump(
                            mode="json"
                        )
                        if self.method_exception
                        else None,
                    }
                ),
            )
            if cleanup_confirmed or self._native_result_finalized:
                await self._emit(TrialEvent.END)
        except BaseException as error:
            self._record_exception(error)
            if failure is None:
                failure = error
            else:
                failure.add_note(f"Lifecycle cleanup failed: {type(error).__name__}")
        if failure is not None:
            raise failure


async def create_evograph_trial(
    config: TrialConfig,
    *,
    hooks: EvoGraphTrialHooks,
    archive_timeout_sec: float = 60.0,
) -> EvoGraphSingleStepTrial:
    task = await Trial._load_task(config)
    if task.has_steps:
        raise ValueError("EvoGraph supports single-step tasks only")
    return EvoGraphSingleStepTrial(
        config, hooks=hooks, archive_timeout_sec=archive_timeout_sec, _task=task
    )


class PreparationFailureTrial(SingleStepTrial):
    def __init__(self, config: TrialConfig, *, failure: ExceptionInfo, _task: Task):
        self.failure = failure
        super().__init__(config, _task=_task)
        self._is_agent_environment_stopped = True

    @override
    async def _prepare(self) -> None:
        raise RuntimeError(self.failure.exception_message)

    @override
    def _record_exception(self, exc: BaseException) -> None:
        super()._record_exception(exc)
        self.result.exception_info = self.failure
        self.paths.exception_message_path.write_text(self.failure.exception_traceback)

    @override
    async def _recover_outputs(self) -> None:
        pass


class IsolatedSolverTrial(EvoGraphSingleStepTrial):
    @override
    async def _run_verifier(self) -> None:
        from evograph.runtime.solver import SolverHooks

        hooks = self.evograph_hooks
        if not isinstance(hooks, SolverHooks) or hooks.isolation is None:
            raise RuntimeError("isolation must be prepared before native verification")
        if not hooks.isolation.git.verifier_open:
            await hooks.isolation.trusted_verifier_start()
        failure = None
        try:
            await hooks.freeze_solver_sources(self)
            await super()._run_verifier()
        except BaseException as error:
            failure = error
            raise
        finally:
            if self.verifier_quiescent:
                try:
                    await hooks.isolation.trusted_verifier_end()
                    if failure is None:
                        await hooks.record_verifier_source_changes(self)
                except BaseException as error:
                    if isinstance(failure, asyncio.CancelledError):
                        raise failure from error
                    raise
