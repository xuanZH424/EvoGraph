from __future__ import annotations

from dataclasses import dataclass
from evograph.domain.graph import GraphSnapshot
from evograph.domain.skill import AnySkillIdentity
from pathlib import Path

from evograph.domain.operations import OperationIdentity
from evograph.domain.skill import SkillPackage, scope_key
from evograph.graph.view import GraphView, induced
from evograph.knowledge.bank import bank_writer
from evograph.knowledge.commit import CommitReceipt, maintenance_request_digest
from evograph.knowledge.contracts import (
    FrozenHistory,
    FrozenKnowledge,
    PublicationReceipt,
    SealedProposal,
    SkillMetadata,
    SkillReference,
)
from evograph.knowledge.diff import diff_workspace
from evograph.knowledge.errors import OperationConflict, PublicationConflict
from evograph.knowledge.flat import FlatReceipt
from evograph.knowledge.flat_view import FrozenCurrentBank, freeze_packages
from evograph.knowledge.io import digest, writer_lock
from evograph.knowledge.snapshots import BankSnapshot, SnapshotStore
from evograph.knowledge.workspace import MaintenanceWorkspace
from evograph.methods.policy import MethodPolicy


@dataclass(frozen=True)
class _PinnedKnowledge:
    view_id: str
    revision: str
    skills: tuple[SkillMetadata, ...]
    _contents: FrozenCurrentBank

    def _node(self, reference: SkillReference) -> str:
        if reference.view_id != self.view_id or not any(
            skill.reference == reference for skill in self.skills
        ):
            raise ValueError("package reference is outside the authorized frozen view")
        return reference.node_id

    def package(self, reference: SkillReference) -> SkillPackage:
        return self._contents.package(self._node(reference))

    def skill_text(self, reference: SkillReference) -> bytes:
        return self._contents.skill_text(self._node(reference))

    def materialize(
        self, reference: SkillReference, destination: Path, *, readonly: bool = False
    ) -> Path:
        return self._contents.materialize(
            self._node(reference), destination, readonly=readonly
        )


@dataclass(frozen=True)
class _PinnedHistory(_PinnedKnowledge):
    graph: GraphView


def _capture(
    snapshot: BankSnapshot, view: GraphView, repo_id: str, *, history: bool
) -> _PinnedKnowledge:
    identity = digest(
        {"revision": view.snapshot_id, "repo_id": repo_id, "history": history}
    )
    skills = tuple(
        SkillMetadata(
            reference=SkillReference(
                identity, node.version.node_id, node.version.package_digest
            ),
            skill_id=node.version.skill_id,
            objective=snapshot.identity(node.version.skill_id).objective,
            scope=scope_key(node.version),
            routing=node.version.routing,
        )
        for node in view.nodes
    )
    frozen = freeze_packages(snapshot, view.node_ids)
    if history:
        return _PinnedHistory(identity, view.snapshot_id, skills, frozen, view)
    return _PinnedKnowledge(identity, view.snapshot_id, skills, frozen)


@dataclass(frozen=True)
class _SealedMaintenance:
    operation: OperationIdentity
    request_digest: str
    base_revision: str
    _workspace: MaintenanceWorkspace
    _invoked: tuple[str, ...]
    _bank: Path
    _sealed_digest: str


def publication_receipt(
    receipt: CommitReceipt | FlatReceipt | PublicationReceipt,
) -> PublicationReceipt:
    if isinstance(receipt, PublicationReceipt):
        return receipt
    return PublicationReceipt(
        operation=receipt.operation,
        request_digest=receipt.request_digest,
        effect_digest=receipt.effect_digest,
        status=receipt.commit.status,
        before_revision=receipt.commit.base_snapshot_id,
        after_revision=receipt.commit.snapshot_id,
        publication_id=receipt.publication_id,
    )


class LocalKnowledge:
    def __init__(self, store: SnapshotStore):
        self._store = store
        self._writer = bank_writer(store)

    def freeze(self, repo_id: str) -> FrozenKnowledge:
        with writer_lock(self._store.root):
            snapshot = self._store.load()
            policy = MethodPolicy(
                "full"
                if self._store.packages.repository_scope
                else "no_repository_scope"
            )
            visible = policy.visible(snapshot.graph, repo_id)
            return _capture(
                snapshot,
                induced(visible, visible.active_node_ids),
                repo_id,
                history=False,
            )

    def seal_maintenance(
        self,
        operation: OperationIdentity,
        workspace: MaintenanceWorkspace,
        *,
        invoked_node_ids: tuple[str, ...],
        request_digest: str | None = None,
    ) -> SealedProposal:
        request = maintenance_request_digest(
            operation,
            workspace.manifest,
            diff_workspace(self._store.packages, workspace),
            invoked_node_ids,
        )
        return _SealedMaintenance(
            operation,
            request_digest or request,
            workspace.manifest.base_snapshot_id,
            workspace,
            invoked_node_ids,
            self._store.root,
            request,
        )

    def publish(
        self, proposal: SealedProposal, *, expected_revision: str
    ) -> PublicationReceipt:
        if not isinstance(proposal, _SealedMaintenance) or (
            proposal._bank != self._store.root
        ):
            raise ValueError("proposal was not sealed for this local bank")
        with writer_lock(self._store.root):
            previous = self._writer.receipt(proposal.operation, proposal.request_digest)
            if previous is not None:
                return publication_receipt(previous)
            if expected_revision != proposal.base_revision:
                raise PublicationConflict(
                    "condition does not match the sealed proposal"
                )
            head = self._store.head()
            if head is None or head.snapshot_id != expected_revision:
                raise PublicationConflict(
                    "knowledge no longer has the expected revision"
                )
            actual = maintenance_request_digest(
                proposal.operation,
                proposal._workspace.manifest,
                diff_workspace(self._store.packages, proposal._workspace),
                proposal._invoked,
            )
            if actual != proposal._sealed_digest:
                raise OperationConflict(
                    "workspace changed after its request was sealed"
                )
            return publication_receipt(
                self._writer.maintenance(
                    proposal.operation,
                    proposal._workspace,
                    invoked_node_ids=proposal._invoked,
                    request_digest=proposal.request_digest,
                )
            )

    def query_operation(
        self, operation: OperationIdentity, request_digest: str | None = None
    ) -> PublicationReceipt | None:
        receipt = self._writer.receipt(operation, request_digest)
        return None if receipt is None else publication_receipt(receipt)

    def recover_operation(
        self, operation: OperationIdentity, request_digest: str | None = None
    ) -> PublicationReceipt | None:
        receipt = self._writer.recover(operation, request_digest)
        return None if receipt is None else publication_receipt(receipt)


class LocalHistoricalKnowledge(LocalKnowledge):
    def __init__(self, store: SnapshotStore):
        if not store.retains_history:
            raise ValueError("current-only banks do not provide historical reading")
        super().__init__(store)

    def freeze_history(
        self, repo_id: str, *, revision: str | None = None
    ) -> FrozenHistory:
        with writer_lock(self._store.root):
            if revision is not None and not self._store.is_published(revision):
                raise ValueError("historical revision was never published")
            snapshot = self._store.load(revision)
            policy = MethodPolicy(
                "full"
                if self._store.packages.repository_scope
                else "no_repository_scope"
            )
            view = policy.visible(snapshot.graph, repo_id)
            frozen = _capture(snapshot, view, repo_id, history=True)
            assert isinstance(frozen, _PinnedHistory)
            return frozen


def knowledge_capabilities(store: SnapshotStore) -> LocalKnowledge:
    if store.retains_history:
        return LocalHistoricalKnowledge(store)
    return LocalKnowledge(store)


@dataclass(frozen=True)
class MethodKnowledgeView:
    graph: "GraphSnapshot"
    _identities: tuple["AnySkillIdentity", ...]
    _reader: FrozenKnowledge
    _owner: Path

    @property
    def active_by_skill_id(self) -> dict[str, str]:
        return {
            n.version.skill_id: n.version.node_id
            for n in self.graph.nodes
            if n.activity == "active"
        }

    def identity(self, skill_id: str) -> "AnySkillIdentity":
        for identity in self._identities:
            if identity.skill_id == skill_id:
                return identity
        raise ValueError("Skill identity is outside the authorized view")

    def _reference(self, node_id: str) -> SkillReference:
        for skill in self._reader.skills:
            if skill.reference.node_id == node_id:
                return skill.reference
        raise ValueError("Skill reference is outside the authorized view")

    def package(self, node_id: str) -> SkillPackage:
        return self._reader.package(self._reference(node_id))

    def skill_text(self, node_id: str) -> bytes:
        return self._reader.skill_text(self._reference(node_id))

    def materialize(
        self, node_id: str, destination: Path, *, readonly: bool = False
    ) -> Path:
        return self._reader.materialize(
            self._reference(node_id), destination, readonly=readonly
        )


def method_view(
    store: SnapshotStore, repo_id: str, revision: str | None = None
) -> MethodKnowledgeView:
    with writer_lock(store.root):
        caps = knowledge_capabilities(store)
        if isinstance(caps, LocalHistoricalKnowledge):
            reader = caps.freeze_history(repo_id, revision=revision)
            snapshot = store.load(reader.revision)
            view = reader.graph
        else:
            reader = caps.freeze(repo_id)
            if revision is not None and revision != reader.revision:
                raise ValueError("current-only bank cannot recreate an older task view")
            snapshot = store.load()
            view = MethodPolicy("no_evolution_relation").visible(
                snapshot.graph, repo_id
            )
        graph = snapshot.graph.model_copy(
            update={"nodes": view.nodes, "edges": view.edges}
        )
        identities = tuple(
            snapshot.identity(skill_id)
            for skill_id in sorted({n.version.skill_id for n in view.nodes})
        )
        return MethodKnowledgeView(graph, identities, reader, store.root)
