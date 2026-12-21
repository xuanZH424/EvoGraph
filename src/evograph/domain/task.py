from __future__ import annotations

from typing import Annotated, Literal, Self, cast

from pydantic import Field, StringConstraints, field_validator, model_validator

from evograph.domain.base import (
    ContractModel,
    EnvironmentPath,
    Identifier,
    NonEmptyStr,
    RelativePath,
    RepositoryId,
    SchemaVersion,
)
from evograph.evidence.paths import PathRegistry

BenchmarkProfileId = Literal["swesmith", "swebench", "swebenchpro"]
HistoryPolicy = Literal["disabled", "bounded_host_provided"]
VerifierMode = Literal["shared", "separate"]
RevisionObjectId = Annotated[
    str, StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
]


def normalize_repository_id(value: object) -> object:

    if not isinstance(value, str):
        return value
    normalized = value.strip().lower()
    normalized = normalized.removesuffix(".git")
    return normalized


class TaskRuntimeInput(ContractModel):
    """Opaque execution bindings; the referenced configuration remains on Host."""

    solver_user: NonEmptyStr
    maintenance_user: NonEmptyStr
    verifier_mode: VerifierMode
    environment_config_ref: Identifier


class ControlledHistoryRange(ContractModel):
    """Host-authorized fixed revisions, not commands or relative HEAD selectors."""

    authorization_ref: Identifier
    from_revision: RevisionObjectId
    to_revision: RevisionObjectId
    source_paths: tuple[RelativePath, ...] = ()

    @model_validator(mode="after")
    def validate_distinct_revisions(self) -> Self:
        if self.from_revision == self.to_revision:
            raise ValueError("controlled history requires two distinct revisions")
        if len(self.source_paths) != len(set(self.source_paths)):
            raise ValueError("controlled history source paths must be unique")
        if any(".git" in path.parts for path in self.source_paths):
            raise ValueError(
                "controlled history source paths cannot expose Git metadata"
            )
        return self


class PublicProblem(ContractModel):
    issue: NonEmptyStr
    requirements: tuple[NonEmptyStr, ...] = ()
    interface: tuple[NonEmptyStr, ...] = ()
    allowed_actions: tuple[NonEmptyStr, ...] = ()
    prepared_test_claim: NonEmptyStr | None = None

    def retrieval_text(self) -> str:

        sections = [self.issue]
        if self.requirements:
            sections.append("Requirements:\n" + "\n".join(self.requirements))
        if self.interface:
            sections.append("Interfaces:\n" + "\n".join(self.interface))
        return "\n\n".join(sections)


class TaskInput(ContractModel):
    """Explicit normalized JSON; this is not a parser for benchmark raw records."""

    schema_version: SchemaVersion = "1"
    task_id: NonEmptyStr
    benchmark_profile_id: BenchmarkProfileId
    repo_id: RepositoryId
    initial_revision: NonEmptyStr
    problem_statement: NonEmptyStr
    requirements: tuple[NonEmptyStr, ...] = ()
    interface: tuple[NonEmptyStr, ...] = ()
    allowed_actions: tuple[NonEmptyStr, ...] = ()
    prepared_test_claim: NonEmptyStr | None = None
    runtime: TaskRuntimeInput
    history: ControlledHistoryRange | None = None

    _normalize_repository = field_validator("repo_id", mode="before")(
        normalize_repository_id
    )

    @model_validator(mode="after")
    def validate_history_permission(self) -> Self:
        if self.benchmark_profile_id != "swesmith" and self.history is not None:
            raise ValueError("controlled history is permitted only for swesmith")
        return self

    def to_public_problem(self) -> PublicProblem:
        return PublicProblem(
            issue=self.problem_statement,
            requirements=self.requirements,
            interface=self.interface,
            allowed_actions=self.allowed_actions,
            prepared_test_claim=self.prepared_test_claim,
        )


class RepositoryIdentity(ContractModel):
    repo_id: RepositoryId
    logical_root: EnvironmentPath
    physical_root: EnvironmentPath | None = None
    initial_revision: NonEmptyStr

    @model_validator(mode="after")
    def validate_native_root(self) -> Self:
        if str(self.logical_root) not in {"/testbed", "/app"}:
            raise ValueError("repository root must be /testbed or /app")
        if self.physical_root is not None and self.physical_root != self.logical_root:
            raise ValueError("physical root must equal the declared native root")
        return self


class TaskRuntimeBinding(TaskRuntimeInput):
    benchmark_profile_id: BenchmarkProfileId


class HistoryContract(ContractModel):
    policy: HistoryPolicy
    authorized_range: ControlledHistoryRange | None = None

    @model_validator(mode="after")
    def validate_disabled_history(self) -> Self:
        if self.policy == "disabled" and self.authorized_range is not None:
            raise ValueError("disabled history cannot contain an authorized range")
        return self


class NativeFeedbackArtifact(ContractModel):
    """Expected native output shape; no existence or successful parsing is implied."""

    artifact_id: Identifier
    environment_path: EnvironmentPath
    format: Literal[
        "numeric_reward",
        "text",
        "ctrf_grading_wrapper",
        "swebench_report",
        "swebenchpro_test_results",
    ]
    required_for_complete_run: bool = False
    visibility: Literal["host_private"] = "host_private"


class NativeVerifierContract(ContractModel):
    engine: Literal["harbor_native"] = "harbor_native"
    entrypoint: EnvironmentPath
    report_format: Literal[
        "swesmith_profile_log_and_ctrf",
        "swebench_tests_status",
        "swebenchpro_tests_array",
    ]
    repository_test_detail_source: Literal[
        "profile_log_parser", "report_tests_status", "tests_array"
    ]
    artifacts: tuple[NativeFeedbackArtifact, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_unique_outputs(self) -> Self:
        ids = [artifact.artifact_id for artifact in self.artifacts]
        paths = [artifact.environment_path for artifact in self.artifacts]
        if len(ids) != len(set(ids)) or len(paths) != len(set(paths)):
            raise ValueError(
                "native feedback artifact identities and paths must be unique"
            )
        expected_detail_source = {
            "swesmith_profile_log_and_ctrf": "profile_log_parser",
            "swebench_tests_status": "report_tests_status",
            "swebenchpro_tests_array": "tests_array",
        }[self.report_format]
        if self.repository_test_detail_source != expected_detail_source:
            raise ValueError(
                "repository test detail source does not match the report format"
            )
        return self


class PublicTaskContext(ContractModel):
    """Allowlisted agent context; excludes task IDs, history provenance and config."""

    repository_id: RepositoryId
    repository_root: EnvironmentPath
    problem: PublicProblem


class TaskContract(ContractModel):
    schema_version: SchemaVersion = "1"
    task_identity: NonEmptyStr
    repository: RepositoryIdentity
    public_problem: PublicProblem
    runtime: TaskRuntimeBinding
    evidence_policy_id: Literal[
        "native_reports_and_compact_trajectory",
        "stages_outcomes_and_allowed_source_hints",
    ] = "native_reports_and_compact_trajectory"
    history: HistoryContract
    native_verifier: NativeVerifierContract
    paths: PathRegistry

    @model_validator(mode="after")
    def validate_profile_consistency(self) -> Self:
        profile = self.runtime.benchmark_profile_id
        expected_root = "/app" if profile == "swebenchpro" else "/testbed"
        if str(self.repository.logical_root) != expected_root:
            raise ValueError("repository root does not match the benchmark profile")
        expected_history = (
            "bounded_host_provided" if profile == "swesmith" else "disabled"
        )
        if self.history.policy != expected_history:
            raise ValueError("history policy does not match the benchmark profile")
        expected_report = {
            "swesmith": "swesmith_profile_log_and_ctrf",
            "swebench": "swebench_tests_status",
            "swebenchpro": "swebenchpro_tests_array",
        }[profile]
        if self.native_verifier.report_format != expected_report:
            raise ValueError(
                "native report format does not match the benchmark profile"
            )
        return self

    def public_projection(self) -> PublicTaskContext:
        return PublicTaskContext(
            repository_id=self.repository.repo_id,
            repository_root=self.repository.logical_root,
            problem=self.public_problem,
        )

    def public_environment_context(self) -> dict[str, object]:

        context = cast(
            "dict[str, object]", self.public_projection().model_dump(mode="json")
        )
        context["paths"] = self.paths.environment_paths(
            include_retrospective=self.runtime.benchmark_profile_id == "swesmith"
        )
        return context
