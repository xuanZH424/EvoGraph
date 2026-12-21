from typing import Literal, Self

from pydantic import model_validator

from evograph.domain.base import (
    ContractModel,
    Identifier,
    NonEmptyStr,
    SchemaVersion,
    Sha256,
)
from evograph.domain.skill import SkillScope
from evograph.domain.evidence import SourceLocator


class SupportedStatement(ContractModel):
    statement: NonEmptyStr
    evidence_refs: tuple[Identifier, ...]
    id: Identifier | None = None


class KnowledgeBranch(ContractModel):
    condition: NonEmptyStr
    action_or_relation: NonEmptyStr
    evidence_refs: tuple[Identifier, ...]


class ContractValue(ContractModel):
    name: NonEmptyStr
    value: NonEmptyStr
    evidence_refs: tuple[Identifier, ...]


class AtomicExperience(ContractModel):
    experience_id: Identifier
    knowledge_kind: NonEmptyStr
    claim: NonEmptyStr
    trigger: NonEmptyStr | None = None
    subject_roles: tuple[NonEmptyStr, ...] = ()
    preconditions: tuple[SupportedStatement, ...] = ()
    exceptions: tuple[SupportedStatement, ...] = ()
    action_or_relation: NonEmptyStr | None = None
    validation_or_stop: NonEmptyStr | None = None
    evidence_refs: tuple[Identifier, ...] = ()
    source_locations: tuple[SourceLocator, ...] = ()
    uncertainty: NonEmptyStr | None = None
    unverified_parts: tuple[NonEmptyStr, ...] = ()
    scope_hint: SkillScope | None = None
    repo_dependencies: tuple[NonEmptyStr, ...] = ()
    future_inputs_required: tuple[NonEmptyStr, ...] = ()
    owner: NonEmptyStr | None = None
    direct_consumers: tuple[NonEmptyStr, ...] = ()
    branches: tuple[KnowledgeBranch, ...] = ()
    default_case: NonEmptyStr | None = None
    exact_contract_values: tuple[ContractValue, ...] = ()
    observations: tuple[SupportedStatement, ...] = ()
    interpretation: NonEmptyStr | None = None
    counterevidence: tuple[SupportedStatement, ...] = ()

    @model_validator(mode="after")
    def referenced_details_are_preserved(self) -> Self:
        references = set(self.evidence_refs)
        if len(references) != len(self.evidence_refs):
            raise ValueError("experience evidence references must be unique")
        statements = (
            *self.preconditions,
            *self.exceptions,
            *self.observations,
            *self.counterevidence,
        )
        statement_ids = [statement.id for statement in statements if statement.id]
        if len(statement_ids) != len(set(statement_ids)):
            raise ValueError("statement IDs must be unique within an experience")
        for detail in (*statements, *self.branches, *self.exact_contract_values):
            if not set(detail.evidence_refs) <= references:
                raise ValueError(
                    "detail references must appear in experience evidence_refs"
                )
        return self


class ExperienceBatch(ContractModel):
    schema_version: SchemaVersion = "1"
    batch_id: Identifier
    rollout_id: Identifier
    producer_session_id: Identifier
    evidence_manifest_digest: Sha256
    status: Literal["complete"]
    experiences: tuple[AtomicExperience, ...]
    no_experience_reason: NonEmptyStr | None = None

    @model_validator(mode="after")
    def explicit_complete_batch(self) -> Self:
        ids = [experience.experience_id for experience in self.experiences]
        if len(ids) != len(set(ids)):
            raise ValueError("experience IDs must be unique within a batch")
        if not self.experiences and self.no_experience_reason is None:
            raise ValueError("an empty complete batch requires no_experience_reason")
        if self.experiences and self.no_experience_reason is not None:
            raise ValueError("no_experience_reason is only valid for an empty batch")
        return self
