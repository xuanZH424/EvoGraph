from typing import Annotated, Literal, Self

from pydantic import Field, model_serializer, model_validator
from hashlib import sha256

from evograph.domain.base import (
    ContractModel,
    EnvironmentPath,
    Identifier,
    NonEmptyStr,
    RelativePath,
    SchemaVersion,
    Sha256,
)

EvidenceKind = Literal[
    "task", "trajectory", "source", "test_report", "retrospective", "execution"
]
EvidenceAvailability = Literal["complete", "truncated", "missing"]
AgentRole = Literal["solve", "extract", "edit", "router", "consolidate"]
TestPhase = Literal["setup", "compile", "collect", "execute", "assertion", "unknown"]
NonNegativeInt = Annotated[int, Field(strict=True, ge=0)]


class LineRange(ContractModel):
    start: Annotated[int, Field(strict=True, ge=1)]
    end: Annotated[int, Field(strict=True, ge=1)]

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end < self.start:
            raise ValueError("line range end precedes its start")
        return self


class ContentRange(ContractModel):
    unit: Literal["lines", "characters"]
    start: NonNegativeInt
    end: NonNegativeInt

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end < self.start:
            raise ValueError("content range end precedes its start")
        if self.unit == "lines" and self.start == 0:
            raise ValueError("line ranges are one-based")
        return self


class TaskLocator(ContractModel):
    clause_id: Identifier


class TrajectoryLocator(ContractModel):
    solve_session_id: Identifier
    step_id: Identifier
    tool_call_id: Identifier | None = None
    content_range: ContentRange


class SourceLocator(ContractModel):
    repo_relative_path: RelativePath
    observation_id: Identifier
    blob_digest: Sha256
    line_range: LineRange


class TestReportLocator(ContractModel):
    finding_id: Identifier
    section_pointer: NonEmptyStr


class ExecutionLocator(ContractModel):
    session_id: Identifier
    phase: Literal["solve"]


class RevisionPair(ContractModel):
    before: NonEmptyStr
    after: NonEmptyStr


class RetrospectiveLocator(ContractModel):
    history_artifact_id: Identifier
    authorized_revision_pair: RevisionPair
    revision: NonEmptyStr
    repo_relative_path: RelativePath
    blob_digest: Sha256 | None
    line_range: LineRange | None
    presence: Literal["present", "absent"] = "present"

    @model_validator(mode="after")
    def revision_is_in_authorized_pair(self) -> Self:
        pair = self.authorized_revision_pair
        if self.revision not in {pair.before, pair.after}:
            raise ValueError("history location must use an authorized revision")
        if "presence" not in self.model_fields_set:
            if self.blob_digest is None or self.line_range is None:
                raise ValueError("legacy history location requires digest and range")
        elif self.presence == "absent":
            if self.blob_digest is not None or self.line_range is not None:
                raise ValueError("absent history has no blob or source lines")
        elif self.blob_digest is None:
            raise ValueError("present history requires a blob digest")
        elif self.blob_digest == sha256(b"").hexdigest():
            if self.line_range is not None:
                raise ValueError("empty historical file has no source lines")
        elif self.line_range is None:
            raise ValueError("nonempty historical file requires source lines")
        return self

    @model_serializer(mode="wrap")
    def preserve_legacy_shape(self, handler):
        data = handler(self)
        if "presence" not in self.model_fields_set:
            data.pop("presence", None)
        return data


EvidenceLocator = (
    TaskLocator
    | TrajectoryLocator
    | SourceLocator
    | TestReportLocator
    | RetrospectiveLocator
    | ExecutionLocator
)


class EvidenceRef(ContractModel):
    evidence_id: Identifier
    artifact_id: Identifier
    content_digest: Sha256 | None
    kind: EvidenceKind
    locator: EvidenceLocator
    supports: tuple[NonEmptyStr, ...]
    availability: EvidenceAvailability

    @model_validator(mode="after")
    def matching_locator(self) -> Self:
        expected = {
            "task": TaskLocator,
            "trajectory": TrajectoryLocator,
            "source": SourceLocator,
            "test_report": TestReportLocator,
            "retrospective": RetrospectiveLocator,
            "execution": ExecutionLocator,
        }[self.kind]
        if not isinstance(self.locator, expected):
            raise ValueError("evidence kind does not match its locator")  # noqa: TRY004
        if self.availability != "missing" and self.content_digest is None:
            raise ValueError("available evidence requires a content digest")
        return self


class EvidenceInventory(ContractModel):
    schema_version: Literal["1", "2"] = "1"
    inventory_id: Identifier
    artifact_manifest_digest: Sha256
    references: tuple[EvidenceRef, ...]

    @model_validator(mode="after")
    def unique_references(self) -> Self:
        ids = [reference.evidence_id for reference in self.references]
        if len(ids) != len(set(ids)):
            raise ValueError("evidence IDs must be unique")
        for reference in self.references:
            locator = reference.locator
            if isinstance(locator, RetrospectiveLocator):
                explicit = "presence" in locator.model_fields_set
                if explicit != (self.schema_version == "2"):
                    raise ValueError("history locator does not match inventory version")
        return self


class ArtifactEntry(ContractModel):
    artifact_id: Identifier
    environment_path: EnvironmentPath
    sha256: Sha256
    byte_count: NonNegativeInt
    media_type: NonEmptyStr
    schema_version: NonEmptyStr | None
    produced_by_session: Identifier | None
    rollout_id: Identifier
    attempt_id: Identifier
    completion: Literal["sealed"] = "sealed"
    readable_by_roles: tuple[AgentRole, ...]
    source_references: tuple[Identifier, ...] = ()


class ArtifactManifest(ContractModel):
    schema_version: SchemaVersion = "1"
    manifest_id: Identifier
    rollout_id: Identifier
    entries: tuple[ArtifactEntry, ...]

    @model_validator(mode="after")
    def unique_artifacts(self) -> Self:
        ids = [entry.artifact_id for entry in self.entries]
        paths = [entry.environment_path for entry in self.entries]
        if len(ids) != len(set(ids)) or len(paths) != len(set(paths)):
            raise ValueError("artifact IDs and environment paths must be unique")
        if any(entry.rollout_id != self.rollout_id for entry in self.entries):
            raise ValueError("manifest entries must belong to its rollout")
        return self


class ReadReceipt(ContractModel):
    session_id: Identifier
    role: AgentRole
    delivery: Literal["tool_result", "context"]
    tool_call_id: Identifier | None
    artifact_id: Identifier
    resolved_path: EnvironmentPath
    expected_digest: Sha256
    returned_range: ContentRange | None
    result_status: Literal[
        "success", "permission_denied", "missing", "tool_error", "digest_mismatch"
    ]
    truncated: bool

    @model_validator(mode="after")
    def identify_delivery(self) -> Self:
        if self.delivery == "tool_result" and self.tool_call_id is None:
            raise ValueError("tool delivery requires a tool_call_id")
        if self.delivery == "context" and self.tool_call_id is not None:
            raise ValueError("context delivery does not have a tool_call_id")
        return self


class TestExecution(ContractModel):
    command_started: bool | None
    exit_code: Annotated[int, Field(strict=True)] | None
    termination: Literal[
        "completed", "timeout", "cancelled", "failed_to_start", "unknown"
    ]
    phases_observed: tuple[TestPhase, ...]


class TestCounts(ContractModel):
    basis: (
        Literal["native_test_status", "evaluation_membership", "runner_summary"] | None
    ) = None
    level: Literal["repository_tests", "grading_wrapper", "unknown"]
    passed: NonNegativeInt | None
    failed: NonNegativeInt | None
    skipped: NonNegativeInt | None
    errors: NonNegativeInt | None


class TestOutcome(ContractModel):
    overall: Literal["passed", "failed", "unknown"]
    counts: TestCounts


class TestFinding(ContractModel):
    finding_id: Identifier
    stage: TestPhase
    category: NonEmptyStr
    observation: NonEmptyStr
    allowed_source_locations: tuple[SourceLocator, ...]
    evidence_refs: tuple[Identifier, ...]
    certainty: Literal["observed", "inferred", "unknown"]


class ReportAvailability(ContractModel):
    raw_logs_available: bool
    structured_report_available: bool
    parser_status: Literal["parsed", "partial", "failed", "unavailable"]
    truncation: bool
    omitted_private_detail_categories: tuple[
        Literal[
            "private_test_identity", "hidden_assertion_expectation", "reference_patch"
        ],
        ...,
    ]


class TestReport(ContractModel):
    schema_version: SchemaVersion = "1"
    report_id: Identifier
    verification_state: Literal["complete", "partial", "unavailable"]
    execution: TestExecution
    outcome: TestOutcome
    findings: tuple[TestFinding, ...]
    availability: ReportAvailability

    @model_validator(mode="after")
    def unique_findings(self) -> Self:
        ids = [finding.finding_id for finding in self.findings]
        if len(ids) != len(set(ids)):
            raise ValueError("test finding IDs must be unique")
        return self
