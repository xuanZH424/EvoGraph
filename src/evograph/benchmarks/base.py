from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Protocol

from evograph.domain.task import (
    BenchmarkProfileId,
    HistoryContract,
    HistoryPolicy,
    NativeFeedbackArtifact,
    NativeVerifierContract,
    RepositoryIdentity,
    TaskContract,
    TaskInput,
    TaskRuntimeBinding,
)
from evograph.evidence.paths import PathRegistry


class BenchmarkProfile(Protocol):
    @property
    def profile_id(self) -> BenchmarkProfileId: ...

    @property
    def repository_root(self) -> PurePosixPath: ...

    def resolve_task_contract(
        self,
        task: TaskInput,
        *,
        physical_root: PurePosixPath | None = None,
        paths: PathRegistry | None = None,
    ) -> TaskContract: ...


@dataclass(frozen=True)
class StaticBenchmarkProfile:
    profile_id: BenchmarkProfileId
    repository_root: PurePosixPath
    history_policy: HistoryPolicy
    native_verifier: NativeVerifierContract

    def resolve_task_contract(
        self,
        task: TaskInput,
        *,
        physical_root: PurePosixPath | None = None,
        paths: PathRegistry | None = None,
    ) -> TaskContract:

        if task.benchmark_profile_id != self.profile_id:
            raise ValueError(
                "task benchmark profile does not match the selected profile"
            )
        return TaskContract(
            task_identity=task.task_id,
            repository=RepositoryIdentity(
                repo_id=task.repo_id,
                logical_root=self.repository_root,
                physical_root=physical_root,
                initial_revision=task.initial_revision,
            ),
            public_problem=task.to_public_problem(),
            runtime=TaskRuntimeBinding(
                **task.runtime.model_dump(), benchmark_profile_id=self.profile_id
            ),
            history=HistoryContract(
                policy=self.history_policy, authorized_range=task.history
            ),
            native_verifier=self.native_verifier,
            paths=paths if paths is not None else PathRegistry(),
        )


def common_feedback_artifacts() -> tuple[NativeFeedbackArtifact, ...]:
    return (
        NativeFeedbackArtifact(
            artifact_id="native-reward",
            environment_path=PurePosixPath("/logs/verifier/reward.txt"),
            format="numeric_reward",
            required_for_complete_run=True,
        ),
        NativeFeedbackArtifact(
            artifact_id="verifier-console",
            environment_path=PurePosixPath("/logs/verifier/test-stdout.txt"),
            format="text",
        ),
    )
