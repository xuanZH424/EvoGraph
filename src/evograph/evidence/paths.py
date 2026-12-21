from pathlib import PurePosixPath
from typing import Literal

from pydantic import TypeAdapter, field_validator

from evograph.domain.base import (
    ContractModel,
    EnvironmentPath,
    Identifier,
    environment_path,
    relative_path,
)

SessionRole = Literal["solve", "extract", "edit", "router", "consolidate"]
_identifier: TypeAdapter[str] = TypeAdapter(Identifier)


class PathRegistry(ContractModel):
    artifact_root: EnvironmentPath = PurePosixPath("/evograph")

    @field_validator("artifact_root")
    @classmethod
    def separate_from_native_directories(cls, value: PurePosixPath) -> PurePosixPath:
        for native in ("/testbed", "/app", "/tests", "/logs", "/solution"):
            root = PurePosixPath(native)
            if value.is_relative_to(root) or root.is_relative_to(value):
                raise ValueError(
                    "artifact root must be separate from repository and Harbor directories"
                )
        return value

    @property
    def context(self) -> PurePosixPath:
        return self.artifact_root / "context.json"

    @property
    def experiences(self) -> PurePosixPath:
        return self.artifact_root / "experience/experiences.json"

    @property
    def test_report(self) -> PurePosixPath:
        return self.artifact_root / "evidence/test-report.json"

    @property
    def bank_input(self) -> PurePosixPath:
        return self.artifact_root / "bank/input"

    @property
    def bank_output(self) -> PurePosixPath:
        return self.artifact_root / "bank/output"

    def source_path(
        self, repo_root: str | PurePosixPath, source: str | PurePosixPath
    ) -> PurePosixPath:
        root = environment_path(repo_root)
        if root not in (PurePosixPath("/testbed"), PurePosixPath("/app")):
            raise ValueError(
                "source root must be /testbed or /app; /tests contains verifier inputs"
            )
        return root / relative_path(source)

    def trajectory_step(self, step_id: str) -> PurePosixPath:
        return (
            self.artifact_root
            / "evidence/trajectory/steps"
            / f"{_identifier.validate_python(step_id)}.json"
        )

    def raw_experiences(self, attempt_id: str) -> PurePosixPath:
        return (
            self.artifact_root
            / "experience/attempts"
            / _identifier.validate_python(attempt_id)
            / "experiences.raw.json"
        )

    def history_package(self, node_id: str) -> PurePosixPath:
        return (
            self.artifact_root / "bank/history" / _identifier.validate_python(node_id)
        )

    def session_directory(self, role: SessionRole, session_id: str) -> PurePosixPath:
        if role not in ("solve", "extract", "edit", "router", "consolidate"):
            raise ValueError("unsupported session role")
        return (
            self.artifact_root
            / "sessions"
            / role
            / _identifier.validate_python(session_id)
        )

    def environment_paths(
        self, *, include_retrospective: bool = False
    ) -> dict[str, str]:
        entries = {
            "context": "context.json",
            "issue": "input/issue.json",
            "selection": "input/selection.json",
            "solve_skills": "input/solve-skills",
            "evidence_manifest": "evidence/manifest.json",
            "evidence_inventory": "evidence/inventory.json",
            "source_observations": "evidence/source",
            "experience_output_schema": "evidence/experience-output-schema.json",
            "trajectory_index": "evidence/trajectory/index.json",
            "trajectory_steps": "evidence/trajectory/steps",
            "test_report": "evidence/test-report.json",
            "source_index": "evidence/source-index.json",
            "experiences": "experience/experiences.json",
            "experience_attempts": "experience/attempts",
            "experience_ready": "experience/ready.json",
            "bank_context": "bank/context.json",
            "bank_graph": "bank/graph.json",
            "bank_input": "bank/input",
            "bank_history": "bank/history",
            "bank_output": "bank/output",
            "setup_receipt": "receipts/setup.json",
            "evidence_ready": "receipts/evidence-ready.json",
            "editor_input_ready": "receipts/editor-input-ready.json",
            "read_receipts": "receipts/reads.jsonl",
            "commit_receipt": "receipts/commit.json",
            "sessions": "sessions",
        }
        if include_retrospective:
            entries["retrospective"] = "evidence/retrospective.json"
        return {
            key: str(self.artifact_root / suffix) for key, suffix in entries.items()
        }
