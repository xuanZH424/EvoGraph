from typing import Any, Literal, Self

from pydantic import model_validator

from evograph.domain.base import ContractModel, Identifier, RelativePath, RepositoryId
from evograph.domain.evidence import RevisionPair
from evograph.domain.task import ControlledHistoryRange, RevisionObjectId, TaskContract


class HistoryRevisions(ContractModel):
    correct_revision: RevisionObjectId
    injection_revision: RevisionObjectId
    direction: Literal["correct_to_defective"]
    logical_inverse: RevisionPair
    basis: Literal[
        "swesmith-instance-single-parent-v1", "swesmith-test-hiding-parent-v1"
    ]

    @model_validator(mode="after")
    def check_direction(self) -> Self:
        if (
            self.correct_revision == self.injection_revision
            or self.logical_inverse.before != self.injection_revision
            or self.logical_inverse.after != self.correct_revision
        ):
            raise ValueError("invalid historical direction or inverse")
        return self


class HistoryIdentity(HistoryRevisions):
    source_paths: tuple[RelativePath, ...]

    @model_validator(mode="after")
    def bounded_paths(self) -> Self:
        if not self.source_paths:
            raise ValueError("history requires changed source paths")
        ControlledHistoryRange(
            authorization_ref="validation",
            from_revision=self.correct_revision,
            to_revision=self.injection_revision,
            source_paths=self.source_paths,
        )
        return self


class LegacyHistoryFile(ContractModel):
    revision: RevisionObjectId
    path: RelativePath
    content: str


class HistoryFile(HistoryRevisions):
    schema_version: Literal["2"]
    revision: RevisionObjectId
    path: RelativePath
    presence: Literal["present", "absent"]
    content: str | None
    authorization_ref: Identifier
    repo_id: RepositoryId

    @model_validator(mode="after")
    def check_presence(self) -> Self:
        if (self.presence == "absent") != (self.content is None):
            raise ValueError("only absent historical files have null content")
        if self.revision not in (self.correct_revision, self.injection_revision):
            raise ValueError("historical revision is outside its pair")
        return self


def validate_history(items: list[dict[str, Any]], contract: TaskContract) -> None:
    pair = contract.history.authorized_range
    if pair is None or contract.history.policy != "bounded_host_provided":
        raise ValueError("unauthorized history")
    seen = set()
    versions = set()
    for item in items:
        version = item.get("schema_version", "1")
        versions.add(version)
        if version == "1" and "schema_version" not in item:
            record = LegacyHistoryFile.model_validate(item)
        else:
            record = HistoryFile.model_validate(item)
            if (
                record.authorization_ref != pair.authorization_ref
                or record.repo_id != contract.repository.repo_id
                or record.correct_revision != pair.from_revision
                or record.injection_revision != pair.to_revision
            ):
                raise ValueError("historical provenance differs from authorization")
        key = (record.revision, record.path)
        if (
            record.revision not in (pair.from_revision, pair.to_revision)
            or record.path not in pair.source_paths
            or key in seen
        ):
            raise ValueError("historical file is duplicate or outside authorization")
        seen.add(key)
    if len(versions) > 1:
        raise ValueError("cannot mix historical record versions")
    if versions == {"2"}:
        expected = {
            (r, p)
            for r in (pair.from_revision, pair.to_revision)
            for p in pair.source_paths
        }
        if seen != expected:
            raise ValueError("incomplete authorized historical observation")
        for path in pair.source_paths:
            if all(
                item["presence"] == "absent"
                for item in items
                if item["path"] == str(path)
            ):
                raise ValueError("authorized path absent from both revisions")
