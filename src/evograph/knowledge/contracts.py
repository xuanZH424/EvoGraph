from __future__ import annotations

from pathlib import Path
from typing import Protocol, override, Literal, runtime_checkable
from dataclasses import dataclass
from evograph.domain.skill import RoutingDescription
from evograph.graph.view import GraphView

from evograph.domain.operations import OperationIdentity, BankDelta
from evograph.domain.base import ContractModel
from evograph.domain.graph import GraphSnapshot
from evograph.domain.skill import SkillPackage, AnySkillIdentity
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from evograph.knowledge.workspace import MaintenanceWorkspace


class KnowledgeSnapshot(Protocol):
    @property
    def graph(self) -> GraphSnapshot: ...

    @property
    def active_by_skill_id(self) -> dict[str, str]: ...

    def identity(self, skill_id: str) -> AnySkillIdentity: ...

    def package(self, node_id: str) -> SkillPackage: ...

    def skill_text(self, node_id: str) -> bytes: ...

    def materialize(
        self, node_id: str, destination: Path, *, readonly: bool = False
    ) -> Path: ...


class CurrentBankView(Protocol):
    @property
    def retains_history(self) -> bool: ...

    @property
    def repository_scope(self) -> bool: ...

    def load(self) -> KnowledgeSnapshot: ...

    def task_view(
        self, repo_id: str, snapshot_id: str | None = None
    ) -> KnowledgeSnapshot: ...

    def owns_view(self, snapshot: KnowledgeSnapshot) -> bool: ...

    def inspect_proposal(self, workspace: MaintenanceWorkspace) -> BankDelta: ...

    def publisher(self) -> PublicationBackend: ...


class PublicationBackend(Protocol):
    def seal_maintenance(
        self,
        operation: OperationIdentity,
        workspace: MaintenanceWorkspace,
        *,
        invoked_node_ids: tuple[str, ...],
        request_digest: str | None = None,
    ) -> SealedProposal: ...

    def publish(
        self, proposal: SealedProposal, *, expected_revision: str
    ) -> PublicationReceipt: ...

    def query_operation(
        self, operation: OperationIdentity, request_digest: str | None = None
    ) -> PublicationReceipt | None: ...

    def recover_operation(
        self, operation: OperationIdentity, request_digest: str | None = None
    ) -> PublicationReceipt | None: ...


class ProposalPublisher(Protocol):
    async def __call__(
        self, operation: OperationIdentity, workspace: MaintenanceWorkspace
    ) -> PublicationReceipt: ...


class HistoricalBankView(CurrentBankView, Protocol):
    @override
    def load(self, snapshot_id: str | None = None) -> KnowledgeSnapshot: ...


@dataclass(frozen=True)
class SkillReference:
    view_id: str
    node_id: str
    package_digest: str


@dataclass(frozen=True)
class SkillMetadata:
    reference: SkillReference
    skill_id: str
    objective: str
    scope: str | None
    routing: RoutingDescription


@runtime_checkable
class FrozenKnowledge(Protocol):
    @property
    def view_id(self) -> str: ...

    @property
    def revision(self) -> str: ...

    @property
    def skills(self) -> tuple[SkillMetadata, ...]: ...

    def package(self, reference: SkillReference) -> SkillPackage: ...

    def skill_text(self, reference: SkillReference) -> bytes: ...

    def materialize(
        self, reference: SkillReference, destination: Path, *, readonly: bool = False
    ) -> Path: ...


@runtime_checkable
class CurrentKnowledge(Protocol):
    def freeze(self, repo_id: str) -> FrozenKnowledge: ...


@runtime_checkable
class FrozenHistory(FrozenKnowledge, Protocol):
    @property
    def graph(self) -> GraphView: ...


@runtime_checkable
class HistoricalKnowledge(CurrentKnowledge, Protocol):
    def freeze_history(
        self, repo_id: str, *, revision: str | None = None
    ) -> FrozenHistory: ...


class SealedProposal(Protocol):
    @property
    def operation(self) -> OperationIdentity: ...

    @property
    def request_digest(self) -> str: ...

    @property
    def base_revision(self) -> str: ...


class PublicationReceipt(ContractModel):
    operation: OperationIdentity
    request_digest: str
    effect_digest: str
    status: Literal["published", "noop"]
    before_revision: str
    after_revision: str
    publication_id: str


@runtime_checkable
class KnowledgePublisher(Protocol):
    def publish(
        self, proposal: SealedProposal, *, expected_revision: str
    ) -> PublicationReceipt: ...

    def query_operation(
        self, operation: OperationIdentity, request_digest: str | None = None
    ) -> PublicationReceipt | None: ...

    def recover_operation(
        self, operation: OperationIdentity, request_digest: str | None = None
    ) -> PublicationReceipt | None: ...
