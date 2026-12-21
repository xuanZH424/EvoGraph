from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import NAMESPACE_URL, uuid5

from evograph.domain.base import ContractModel, SchemaVersion, Sha256
from evograph.domain.graph import EvolutionEdge, GraphNode, GraphSnapshot
from evograph.domain.operations import BankDelta, EvolutionCommit, OperationIdentity
from evograph.domain.skill import (
    AnySkillIdentity,
    AnySkillVersion,
    RoutingDescription,
    SkillIdentity,
    SkillVersion,
    UnscopedSkillIdentity,
    UnscopedSkillVersion,
    scope_fields,
    scope_key,
)
from evograph.graph import validate_selection
from evograph.knowledge.diff import diff_workspace
from evograph.knowledge.errors import (
    KnowledgeIntegrityError,
    OperationConflict,
    PublicationConflict,
)
from evograph.knowledge.generation import (
    current_generation,
    load_generation,
    commit_generation,
)
from evograph.knowledge.io import atomic_write, canonical_bytes, digest, writer_lock
from evograph.knowledge.snapshots import BankSnapshot, SnapshotStore
from evograph.knowledge.workspace import (
    MaintenanceWorkspace,
    WorkspaceManifest,
    WorkspacePackage,
)
from evograph.methods.policy import MethodPolicy

if TYPE_CHECKING:
    from evograph.knowledge.flat import FlatReceipt


class CommitReceipt(ContractModel):
    schema_version: SchemaVersion = "1"
    operation: OperationIdentity
    request_digest: Sha256
    effect_digest: Sha256
    publication_id: str
    commit: EvolutionCommit


@dataclass(frozen=True)
class PublishedState:
    head: str
    receipts: tuple[CommitReceipt | FlatReceipt, ...]


def maintenance_request_digest(
    operation: OperationIdentity,
    manifest: WorkspaceManifest,
    delta: BankDelta,
    invoked_node_ids: tuple[str, ...],
) -> str:
    return digest(
        {
            "operation": operation.model_dump(mode="json"),
            "workspace": manifest.model_dump(mode="json"),
            "delta": delta.model_dump(mode="json"),
            "invoked_node_ids": sorted(set(invoked_node_ids)),
        }
    )


class TransactionState(ContractModel):
    schema_version: SchemaVersion = "1"
    phase: Literal["prepared", "committed"]
    receipt: CommitReceipt
    expected_generation: str
    target_generation: str


def _identity(operation_key: str, output_key: str) -> str:
    return "skill-" + uuid5(NAMESPACE_URL, f"evograph:{operation_key}:{output_key}").hex


def _version(
    store: SnapshotStore,
    *,
    skill_id: str,
    version_no: int,
    package_digest: str,
    commit_id: str,
    origin: Literal["maintenance", "consolidation"],
) -> AnySkillVersion:
    metadata = store.packages.frontmatter(package_digest)
    version_type = (
        SkillVersion if store.packages.repository_scope else UnscopedSkillVersion
    )
    return version_type.model_validate(
        dict(
            node_id=f"{skill_id}@{version_no}",
            skill_id=skill_id,
            version_no=version_no,
            package_digest=package_digest,
            **scope_fields(metadata),
            created_commit_id=commit_id,
            origin=origin,
            routing=RoutingDescription(
                name=metadata.name,
                description=metadata.description,
                when_to_use=metadata.when_to_use,
            ),
        )
    )


class EvolutionWriter:
    def __init__(
        self,
        store: SnapshotStore,
        *,
        fault_injector: Callable[[str], None] | None = None,
    ) -> None:
        self.store = store
        self.fault_injector = fault_injector

    def _fault(self, stage: str) -> None:
        if self.fault_injector is not None:
            self.fault_injector(stage)

    def _transaction(self, operation: OperationIdentity) -> Path:
        return self.store.root / "transactions" / ("commit-" + digest(operation))

    def committed_publications(self) -> PublishedState:
        with writer_lock(self.store.root):
            generation = current_generation(self.store.root)
            if generation is None:
                raise KnowledgeIntegrityError("bank has no publication state")
            try:
                receipts = tuple(
                    CommitReceipt.model_validate(item)
                    for item in generation.payload["receipts"]
                )
            except ValueError as exc:
                raise KnowledgeIntegrityError(
                    "invalid committed operation receipt"
                ) from exc
            return PublishedState(generation.payload["head"]["snapshot_id"], receipts)

    def _state(self, operation: OperationIdentity) -> TransactionState | None:
        path = self._transaction(operation) / "state.json"
        if not path.exists():
            return None
        if path.is_symlink():
            raise KnowledgeIntegrityError("transaction metadata cannot be a symlink")
        try:
            state = TransactionState.model_validate_json(path.read_bytes())
        except ValueError as exc:
            raise KnowledgeIntegrityError("invalid prepared transaction") from exc
        if state.receipt.operation != operation:
            raise KnowledgeIntegrityError("transaction identity mismatch")
        return state

    def _previous(
        self, operation: OperationIdentity, request_digest: str | None = None
    ) -> CommitReceipt | None:
        published = self.committed_publications()
        receipt = next(
            (item for item in published.receipts if item.operation == operation), None
        )
        if receipt is None:
            state = self._state(operation)
            if state is not None:
                if (
                    request_digest is not None
                    and state.receipt.request_digest != request_digest
                ):
                    raise OperationConflict(
                        "logical operation already used for different inputs"
                    )
                if state.phase == "committed":
                    raise KnowledgeIntegrityError(
                        "committed transaction is absent from the publication index"
                    )
            return None
        if not isinstance(receipt, CommitReceipt):
            raise KnowledgeIntegrityError(
                "historical operation has a current-only receipt"
            )
        if request_digest is not None and receipt.request_digest != request_digest:
            raise OperationConflict(
                "logical operation already used for different inputs"
            )
        path = self._transaction(operation) / "receipt.json"
        if path.exists():
            try:
                recorded = CommitReceipt.model_validate_json(path.read_bytes())
            except ValueError as exc:
                raise KnowledgeIntegrityError("invalid receipt projection") from exc
            if recorded != receipt:
                raise KnowledgeIntegrityError(
                    "receipt projection disagrees with committed state"
                )
        else:
            atomic_write(path, canonical_bytes(receipt))
        return receipt

    def receipt(
        self, operation: OperationIdentity, request_digest: str | None = None
    ) -> CommitReceipt | None:
        with writer_lock(self.store.root):
            return self._previous(operation, request_digest)

    def recover(
        self, operation: OperationIdentity, request_digest: str | None = None
    ) -> CommitReceipt | None:
        with writer_lock(self.store.root):
            previous = self._previous(operation, request_digest)
            if previous is not None:
                return previous
            state = self._state(operation)
            if state is None:
                return None
            current = current_generation(self.store.root)
            if current is None or current.identifier != state.expected_generation:
                raise PublicationConflict(
                    "prepared operation has a stale publication condition"
                )
            target = load_generation(self.store.root, state.target_generation)
            if target.payload["receipts"] != [
                *current.payload["receipts"],
                state.receipt.model_dump(mode="json"),
            ]:
                raise KnowledgeIntegrityError(
                    "prepared candidate does not preserve the committed receipt index"
                )
            commit_generation(
                self.store.root,
                state.target_generation,
                expected_generation=state.expected_generation,
            )
            self._complete(state)
            return state.receipt

    def _complete(self, state: TransactionState) -> None:
        directory = self._transaction(state.receipt.operation)
        atomic_write(
            directory / "state.json",
            canonical_bytes(state.model_copy(update={"phase": "committed"})),
        )
        self._fault("after_commit_mark")
        atomic_write(directory / "receipt.json", canonical_bytes(state.receipt))

    def _finish(
        self,
        receipt: CommitReceipt,
        graph: GraphSnapshot | None,
        identities: tuple[AnySkillIdentity, ...],
    ) -> CommitReceipt:
        current = self.store.head()
        if current is None or current.snapshot_id != receipt.commit.base_snapshot_id:
            raise PublicationConflict(
                "stale snapshot: maintenance must use the current knowledge revision"
            )
        target = (
            self.store.write_snapshot(
                graph, identities, canonical_bytes(receipt.commit)
            )
            if graph is not None
            else current
        )
        target_generation, expected_generation = self.store.prepare_publication(
            target, receipt.model_dump(mode="json")
        )
        if expected_generation is None:
            raise KnowledgeIntegrityError("maintenance cannot initialize an empty bank")
        state = TransactionState(
            phase="prepared",
            receipt=receipt,
            expected_generation=expected_generation,
            target_generation=target_generation,
        )
        atomic_write(
            self._transaction(receipt.operation) / "state.json", canonical_bytes(state)
        )
        self._fault("after_prepare")
        commit_generation(
            self.store.root, target_generation, expected_generation=expected_generation
        )
        self._fault("after_head")
        self._complete(state)
        return receipt

    def _validate_workspace(
        self, snapshot: BankSnapshot, workspace: MaintenanceWorkspace
    ) -> None:
        manifest = workspace.manifest
        view = MethodPolicy(manifest.variant).maintenance(
            snapshot.graph, manifest.repo_id, manifest.selected_node_ids
        )
        editable = tuple(
            WorkspacePackage(
                skill_id=node.version.skill_id,
                node_id=node.version.node_id,
                package_digest=node.version.package_digest,
            )
            for node in view.nodes
            if node.activity == "active"
        )
        history = tuple(
            WorkspacePackage(
                skill_id=node.version.skill_id,
                node_id=node.version.node_id,
                package_digest=node.version.package_digest,
            )
            for node in view.nodes
            if node.activity == "inactive"
        )
        if (
            view != manifest.graph
            or editable != manifest.editable
            or history != manifest.history
        ):
            raise ValueError(
                "workspace is not the complete maintenance view of its frozen snapshot"
            )

    def maintenance(
        self,
        operation: OperationIdentity,
        workspace: MaintenanceWorkspace,
        *,
        invoked_node_ids: tuple[str, ...],
        request_digest: str | None = None,
    ) -> CommitReceipt:
        if (operation.rollout_id, operation.maintenance_round_id) != (
            workspace.manifest.rollout_id,
            workspace.manifest.maintenance_round_id,
        ):
            raise ValueError("operation identity does not match the maintenance round")
        with writer_lock(self.store.root):
            delta = diff_workspace(self.store.packages, workspace)
            effect_request = maintenance_request_digest(
                operation, workspace.manifest, delta, invoked_node_ids
            )
            request_digest = (
                effect_request if request_digest is None else request_digest
            )
            previous = self._previous(operation, request_digest)
            if previous is not None:
                return previous
            state = self._state(operation)
            generation = current_generation(self.store.root)
            if (
                state is not None
                and generation is not None
                and state.expected_generation == generation.identifier
            ):
                recovered = self.recover(operation, request_digest)
                assert recovered is not None
                return recovered
            head = self.store.head()
            if head is None or head.snapshot_id != workspace.manifest.base_snapshot_id:
                raise PublicationConflict(
                    "stale snapshot: maintenance must use the current knowledge revision"
                )
            snapshot = self.store.load(workspace.manifest.base_snapshot_id)
            self._validate_workspace(snapshot, workspace)
            invoked = tuple(sorted(set(invoked_node_ids)))
            manifest = workspace.manifest
            selected = manifest.selected_node_ids
            if manifest.invocation_snapshot_id is not None:
                invocation_snapshot = self.store.load(manifest.invocation_snapshot_id)
                selected = validate_selection(
                    MethodPolicy(manifest.variant).visible(
                        invocation_snapshot.graph, manifest.repo_id
                    ),
                    manifest.invocation_selected_node_ids,
                    max_selected=len(manifest.invocation_selected_node_ids),
                )
            elif manifest.invocation_selected_node_ids:
                raise ValueError("invocation selection requires its exact snapshot")
            else:
                selected = validate_selection(
                    MethodPolicy(manifest.variant).visible(
                        snapshot.graph, manifest.repo_id
                    ),
                    selected,
                    max_selected=len(selected),
                )
            if not set(manifest.conflict_parent_node_ids) <= {
                p.node_id for p in manifest.editable
            }:
                raise ValueError("conflict parents must be current editable versions")
            if not set(invoked) <= set(selected):
                raise ValueError(
                    "actual invocation versions must belong to the selected exact versions"
                )
            key = digest(operation)
            commit_id, snapshot_id = "commit-" + key, "snapshot-" + effect_request
            nodes = {node.version.node_id: node for node in snapshot.graph.nodes}
            identities = list(snapshot.manifest.identities)
            versions, edges, replaced = [], [], set()
            for change in delta.packages:
                if change.action == "unchanged":
                    continue
                package = self.store.packages.ingest(
                    workspace.root / "output" / change.package_key
                )
                if package.package_digest != change.after_digest:
                    raise ValueError("editor output changed while capturing the commit")
                if change.action == "update":
                    if change.base_node_id is None:
                        raise ValueError("update is missing its baseline")
                    base_version = nodes[change.base_node_id].version
                    skill_id, number = (
                        base_version.skill_id,
                        base_version.version_no + 1,
                    )
                    replaced.add(base_version.node_id)
                else:
                    skill_id, number = _identity(key, change.package_key), 1
                    metadata = self.store.packages.frontmatter(package.package_digest)
                    identities.append(
                        (
                            SkillIdentity
                            if self.store.packages.repository_scope
                            else UnscopedSkillIdentity
                        ).model_validate(
                            dict(
                                skill_id=skill_id,
                                objective=metadata.description,
                                **scope_fields(metadata),
                                created_commit_id=commit_id,
                            )
                        )
                    )
                version = _version(
                    self.store,
                    skill_id=skill_id,
                    version_no=number,
                    package_digest=package.package_digest,
                    commit_id=commit_id,
                    origin="maintenance",
                )
                versions.append(version)
                if change.base_node_id is not None:
                    edges.append(
                        EvolutionEdge(
                            source_node_id=change.base_node_id,
                            target_node_id=version.node_id,
                            relation="revision",
                            evolution_commit_id=commit_id,
                        )
                    )
                for source in invoked:
                    if nodes[source].version.skill_id != skill_id:
                        edges.append(
                            EvolutionEdge(
                                source_node_id=source,
                                target_node_id=version.node_id,
                                relation="derivation",
                                evolution_commit_id=commit_id,
                            )
                        )
            status = "published" if versions else "noop"
            commit = EvolutionCommit(
                commit_id=commit_id,
                operation=operation,
                kind="maintenance",
                base_snapshot_id=snapshot.graph.snapshot_id,
                snapshot_id=snapshot_id if versions else snapshot.graph.snapshot_id,
                status=status,
                new_versions=tuple(versions),
                added_edges=tuple(edges),
                bank_delta_digest=digest(delta),
            )
            receipt = CommitReceipt(
                operation=operation,
                request_digest=request_digest,
                effect_digest=digest(commit),
                publication_id="publication-" + key,
                commit=commit,
            )
            graph = self._next_graph(snapshot, commit, replaced) if versions else None
            return self._finish(receipt, graph, tuple(identities))

    def _next_graph(
        self, snapshot: BankSnapshot, commit: EvolutionCommit, replaced: set[str]
    ) -> GraphSnapshot:
        nodes = tuple(
            node.model_copy(update={"activity": "inactive"})
            if node.version.node_id in replaced
            else node
            for node in snapshot.graph.nodes
        )
        return GraphSnapshot(
            snapshot_id=commit.snapshot_id,
            parent_snapshot_id=snapshot.graph.snapshot_id,
            commit_id=commit.commit_id,
            nodes=nodes
            + tuple(
                GraphNode(version=version, activity="active")
                for version in commit.new_versions
            ),
            edges=snapshot.graph.edges + commit.added_edges,
        )

    def consolidate(
        self,
        operation: OperationIdentity,
        *,
        base_snapshot_id: str,
        source_node_ids: tuple[str, ...],
        merged_package: Path,
        objective: str,
        consolidation_cycle_id: str,
        request_digest: str | None = None,
    ) -> CommitReceipt:
        with writer_lock(self.store.root):
            snapshot = self.store.load(base_snapshot_id)
            nodes = {node.version.node_id: node for node in snapshot.graph.nodes}
            if len(source_node_ids) < 2 or len(set(source_node_ids)) != len(
                source_node_ids
            ):
                raise ValueError(
                    "a consolidation operation requires at least two distinct sources"
                )
            sources = [nodes.get(node_id) for node_id in source_node_ids]
            if any(node is None or node.activity != "active" for node in sources):
                raise ValueError("consolidation sources must be exact active versions")
            scopes = {scope_key(nodes[node_id].version) for node_id in source_node_ids}
            if len(scopes) != 1:
                raise ValueError("consolidation sources must share scope")
            package = self.store.packages.ingest(merged_package)
            metadata = self.store.packages.frontmatter(package.package_digest)
            if scope_key(metadata) not in scopes:
                raise ValueError("merged package must preserve source scope")
            effect_request = digest(
                {
                    "operation": operation.model_dump(mode="json"),
                    "base_snapshot_id": base_snapshot_id,
                    "sources": sorted(source_node_ids),
                    "package_digest": package.package_digest,
                    "objective": objective,
                    "cycle_id": consolidation_cycle_id,
                }
            )
            request_digest = (
                effect_request if request_digest is None else request_digest
            )
            previous = self._previous(operation, request_digest)
            if previous is not None:
                return previous
            key = digest(operation)
            skill_id, commit_id = _identity(key, "consolidated"), "commit-" + key
            version = _version(
                self.store,
                skill_id=skill_id,
                version_no=1,
                package_digest=package.package_digest,
                commit_id=commit_id,
                origin="consolidation",
            )
            edges = tuple(
                EvolutionEdge(
                    source_node_id=source,
                    target_node_id=version.node_id,
                    relation="consolidation",
                    evolution_commit_id=commit_id,
                )
                for source in sorted(source_node_ids)
            )
            commit = EvolutionCommit(
                commit_id=commit_id,
                operation=operation,
                kind="consolidation",
                consolidation_cycle_id=consolidation_cycle_id,
                base_snapshot_id=base_snapshot_id,
                snapshot_id="snapshot-" + effect_request,
                status="published",
                new_versions=(version,),
                added_edges=edges,
                bank_delta_digest=None,
            )
            identity = (
                SkillIdentity
                if self.store.packages.repository_scope
                else UnscopedSkillIdentity
            ).model_validate(
                dict(
                    skill_id=skill_id,
                    objective=objective,
                    **scope_fields(version),
                    created_commit_id=commit_id,
                )
            )
            graph = self._next_graph(snapshot, commit, set(source_node_ids))
            receipt = CommitReceipt(
                operation=operation,
                request_digest=request_digest,
                effect_digest=digest(commit),
                publication_id="publication-" + key,
                commit=commit,
            )
            return self._finish(
                receipt, graph, (*snapshot.manifest.identities, identity)
            )
