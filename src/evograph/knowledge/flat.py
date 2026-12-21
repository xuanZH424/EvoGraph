from collections.abc import Callable
from typing import Literal, override

from evograph.domain.base import ContractModel, Identifier, NonEmptyStr, Sha256
from evograph.domain.graph import GraphNode, GraphSnapshot
from evograph.domain.operations import OperationIdentity
from evograph.domain.skill import (
    RoutingDescription,
    SkillIdentity,
    AnySkillIdentity,
    scope_fields,
    SkillScope,
    SkillVersion,
)
from evograph.knowledge.commit import (
    PublishedState,
    _identity,
    maintenance_request_digest,
)
from evograph.knowledge.diff import diff_workspace
from evograph.knowledge.errors import (
    KnowledgeIntegrityError,
    OperationConflict,
    PublicationConflict,
)
from evograph.knowledge.generation import (
    current_generation,
    initializing_bank,
    load_generation,
    prepare_generation,
    commit_generation,
    collect_generations,
)
from evograph.knowledge.io import atomic_write, canonical_bytes, digest, writer_lock
from evograph.knowledge.packages import _remove_tree
from evograph.knowledge.snapshots import (
    BankSnapshot,
    HeadRecord,
    SnapshotManifest,
    SnapshotStore,
)
from evograph.knowledge.workspace import MaintenanceWorkspace, WorkspacePackage
from evograph.methods.policy import MethodPolicy


class CurrentSkill(ContractModel):
    skill_id: Identifier
    objective: NonEmptyStr
    scope: SkillScope
    routing: RoutingDescription
    package_digest: Sha256


class FlatCommit(ContractModel):
    commit_id: Identifier
    kind: Literal["maintenance"] = "maintenance"
    base_snapshot_id: Identifier
    snapshot_id: Identifier
    status: Literal["published", "noop"]


class FlatReceipt(ContractModel):
    operation: OperationIdentity
    request_digest: Sha256
    effect_digest: Sha256
    publication_id: str
    commit: FlatCommit


class CurrentBank(ContractModel):
    revision: Identifier
    skills: tuple[CurrentSkill, ...]


class FlatBankStore(SnapshotStore):
    retains_history = False

    @override
    def task_view(self, repo_id: str, snapshot_id: str | None = None):
        return super().task_view(repo_id, snapshot_id)

    @override
    def owns_view(self, snapshot) -> bool:
        from evograph.knowledge.flat_view import FrozenCurrentBank
        from evograph.knowledge.capabilities import MethodKnowledgeView

        return isinstance(
            snapshot, (FrozenCurrentBank, MethodKnowledgeView)
        ) and super().owns_view(snapshot)

    def _record(self) -> CurrentBank:
        generation = current_generation(self.root)
        if generation is None or generation.payload["format"] != "evograph-current-v2":
            raise KnowledgeIntegrityError("bank has no current-only publication state")
        record = CurrentBank.model_validate(generation.payload["current"])
        if len({s.skill_id for s in record.skills}) != len(record.skills):
            raise KnowledgeIntegrityError("duplicate current Skill identity")
        if (
            self._head_for_record(record).model_dump(mode="json")
            != generation.payload["head"]
        ):
            raise KnowledgeIntegrityError(
                "current content disagrees with its publication head"
            )
        return record

    def _head_for_record(self, record: CurrentBank) -> HeadRecord:
        checksum = digest(record)
        return HeadRecord(
            snapshot_id=record.revision,
            commit_id=record.revision,
            graph_digest=checksum,
            manifest_digest=checksum,
        )

    @override
    def head(self) -> HeadRecord | None:
        if current_generation(self.root) is None:
            return None
        return self._head_for_record(self._record())

    @override
    def load(self, snapshot_id: str | None = None) -> BankSnapshot:
        record = self._record()
        if snapshot_id is not None and snapshot_id != record.revision:
            raise ValueError(
                "flat bank retains only its current state, not historical snapshots"
            )
        return self._snapshot(record)

    def _snapshot(self, record: CurrentBank) -> BankSnapshot:
        graph = GraphSnapshot(
            snapshot_id=record.revision,
            parent_snapshot_id=None,
            commit_id=record.revision,
            edges=(),
            nodes=tuple(
                GraphNode(
                    activity="active",
                    version=SkillVersion(
                        node_id=f"{s.skill_id}@1",
                        skill_id=s.skill_id,
                        version_no=1,
                        package_digest=s.package_digest,
                        routing=s.routing,
                        scope=s.scope,
                        created_commit_id=record.revision,
                        origin="seed",
                    ),
                )
                for s in record.skills
            ),
        )
        manifest = SnapshotManifest(
            snapshot_id=record.revision,
            parent_snapshot_id=None,
            commit_id=record.revision,
            graph_digest=digest(graph),
            commit_digest=digest(record),
            identities=tuple(
                SkillIdentity(
                    skill_id=s.skill_id,
                    objective=s.objective,
                    scope=s.scope,
                    created_commit_id=record.revision,
                )
                for s in record.skills
            ),
        )
        return BankSnapshot(graph, manifest, self.packages)

    @override
    def initialize(
        self, graph: GraphSnapshot, identities: tuple[AnySkillIdentity, ...]
    ) -> BankSnapshot:
        with initializing_bank(self.root):
            if self.head() is not None or (self.root / "HEAD.json").exists():
                raise ValueError("flat import cannot replace an existing bank")
            if graph.edges or any(
                n.activity != "active" or n.version.version_no != 1 for n in graph.nodes
            ):
                raise ValueError(
                    "flat seeds must contain only current Skills without history"
                )
            self._validate_metadata(graph, identities)
            self._verify_packages(n.version for n in graph.nodes)
            objectives = {i.skill_id: i.objective for i in identities}
            skills = tuple(
                CurrentSkill(
                    skill_id=n.version.skill_id,
                    objective=objectives[n.version.skill_id],
                    **scope_fields(n.version),
                    routing=n.version.routing,
                    package_digest=n.version.package_digest,
                )
                for n in graph.nodes
            )
            record = CurrentBank(revision=graph.snapshot_id, skills=skills)
            payload = {
                "format": "evograph-current-v2",
                "initial_revision": record.revision,
                "head": self._head_for_record(record).model_dump(mode="json"),
                "current": record.model_dump(mode="json"),
                "receipts": [],
            }
            candidate = prepare_generation(self, payload, self._snapshot(record))
            commit_generation(self.root, candidate, expected_generation=None)
            self._collect_unreferenced()
            return self.load()

    def _collect_unreferenced(self) -> None:
        current = current_generation(self.root)
        if current is None:
            return
        retained_generations = {current.identifier}
        retained_packages = {
            item["package_digest"] for item in current.payload["current"]["skills"]
        }
        for path in (self.root / "transactions").glob("*/state.json"):
            state = FlatTransaction.model_validate_json(path.read_bytes())
            if (
                state.phase == "prepared"
                and state.expected_generation == current.identifier
            ):
                candidate = load_generation(self.root, state.target_generation)
                retained_generations.add(candidate.identifier)
                retained_packages.update(
                    item["package_digest"]
                    for item in candidate.payload["current"]["skills"]
                )
        collect_generations(self.root, retained_generations)
        for directory in self.packages.root.iterdir():
            if (
                len(directory.name) == 64
                and all(c in "0123456789abcdef" for c in directory.name)
                and directory.name not in retained_packages
            ):
                if directory.is_symlink():
                    raise KnowledgeIntegrityError(
                        "flat content object cannot be a symlink"
                    )
                _remove_tree(directory)

    @override
    def write_snapshot(self, *args, **kwargs):
        raise ValueError("flat banks cannot persist snapshots")

    @override
    def publish(self, *args, **kwargs):
        raise ValueError("use the current-only bank publisher")


class FlatTransaction(ContractModel):
    phase: Literal["prepared", "committed"]
    receipt: FlatReceipt
    expected_generation: str
    target_generation: str


class FlatWriter:
    def __init__(
        self, store: FlatBankStore, *, fault: Callable[[str], None] | None = None
    ):
        self.store = store
        self.fault = fault or (lambda stage: None)

    def _transaction(self, operation: OperationIdentity):
        return self.store.root / "transactions" / ("commit-" + digest(operation))

    def committed_publications(self) -> PublishedState:
        with writer_lock(self.store.root):
            current = current_generation(self.store.root)
            if current is None:
                raise KnowledgeIntegrityError("bank has no publication state")
            try:
                receipts = tuple(
                    FlatReceipt.model_validate(item)
                    for item in current.payload["receipts"]
                )
            except ValueError as exc:
                raise KnowledgeIntegrityError(
                    "invalid current-only operation receipt"
                ) from exc
            return PublishedState(current.payload["head"]["snapshot_id"], receipts)

    def _state(self, operation: OperationIdentity) -> FlatTransaction | None:
        path = self._transaction(operation) / "state.json"
        if not path.exists():
            return None
        if path.is_symlink():
            raise KnowledgeIntegrityError("transaction metadata cannot be a symlink")
        try:
            state = FlatTransaction.model_validate_json(path.read_bytes())
        except ValueError as exc:
            raise KnowledgeIntegrityError(
                "invalid current-only prepared transaction"
            ) from exc
        if state.receipt.operation != operation:
            raise KnowledgeIntegrityError("transaction identity mismatch")
        return state

    def _previous(
        self, operation: OperationIdentity, request_digest: str | None = None
    ) -> FlatReceipt | None:
        receipt = next(
            (
                item
                for item in self.committed_publications().receipts
                if item.operation == operation
            ),
            None,
        )
        if receipt is None:
            state = self._state(operation)
            if state is not None:
                if (
                    request_digest is not None
                    and state.receipt.request_digest != request_digest
                ):
                    raise OperationConflict(
                        "flat operation was already used for a different request"
                    )
                if state.phase == "committed":
                    raise KnowledgeIntegrityError(
                        "committed operation is absent from the publication index"
                    )
            return None
        if not isinstance(receipt, FlatReceipt):
            raise KnowledgeIntegrityError(
                "current-only operation has a historical receipt"
            )
        if request_digest is not None and receipt.request_digest != request_digest:
            raise OperationConflict(
                "flat operation was already used for a different request"
            )
        path = self._transaction(operation) / "receipt.json"
        if path.exists():
            try:
                recorded = FlatReceipt.model_validate_json(path.read_bytes())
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
    ) -> FlatReceipt | None:
        with writer_lock(self.store.root):
            receipt = self._previous(operation, request_digest)
            if receipt is not None:
                self.store._collect_unreferenced()
            return receipt

    def recover(
        self, operation: OperationIdentity, request_digest: str | None = None
    ) -> FlatReceipt | None:
        with writer_lock(self.store.root):
            previous = self._previous(operation, request_digest)
            if previous is not None:
                self.store._collect_unreferenced()
                return previous
            state = self._state(operation)
            if state is None:
                self.store._collect_unreferenced()
                return None
            current = current_generation(self.store.root)
            if current is None or current.identifier != state.expected_generation:
                self.store._collect_unreferenced()
                raise PublicationConflict(
                    "prepared operation has a stale publication condition"
                )
            target = load_generation(self.store.root, state.target_generation)
            if target.payload["receipts"] != [
                *current.payload["receipts"],
                state.receipt.model_dump(mode="json"),
            ]:
                raise KnowledgeIntegrityError(
                    "prepared candidate does not preserve committed receipts"
                )
            commit_generation(
                self.store.root,
                state.target_generation,
                expected_generation=state.expected_generation,
            )
            self._complete(state)
            return state.receipt

    def _complete(self, state: FlatTransaction) -> None:
        root = self._transaction(state.receipt.operation)
        atomic_write(
            root / "state.json",
            canonical_bytes(state.model_copy(update={"phase": "committed"})),
        )
        atomic_write(root / "receipt.json", canonical_bytes(state.receipt))
        self.store._collect_unreferenced()

    def maintenance(
        self,
        operation: OperationIdentity,
        workspace: MaintenanceWorkspace,
        *,
        invoked_node_ids: tuple[str, ...],
        request_digest: str | None = None,
    ) -> FlatReceipt:
        manifest = workspace.manifest
        if manifest.variant != "no_evolution_relation" or (
            operation.rollout_id,
            operation.maintenance_round_id,
        ) != (manifest.rollout_id, manifest.maintenance_round_id):
            raise ValueError("flat operation does not match its maintenance workspace")
        delta = diff_workspace(self.store.packages, workspace)
        effect_request = maintenance_request_digest(
            operation, manifest, delta, invoked_node_ids
        )
        request_digest = effect_request if request_digest is None else request_digest
        with writer_lock(self.store.root):
            previous = self._previous(operation, request_digest)
            if previous is not None:
                self.store._collect_unreferenced()
                return previous
            generation = current_generation(self.store.root)
            if generation is None:
                raise KnowledgeIntegrityError(
                    "bank has no current-only publication state"
                )
            state = self._state(operation)
            if state is not None and state.expected_generation == generation.identifier:
                recovered = self.recover(operation, request_digest)
                assert recovered is not None
                return recovered
            current = self.store._record()
            if current.revision != manifest.base_snapshot_id:
                raise PublicationConflict(
                    "flat maintenance must use the current bank snapshot"
                )
            snapshot = self.store.load()
            view = MethodPolicy(manifest.variant).maintenance(
                snapshot.graph, manifest.repo_id, manifest.selected_node_ids
            )
            expected = tuple(
                WorkspacePackage(
                    skill_id=n.version.skill_id,
                    node_id=n.version.node_id,
                    package_digest=n.version.package_digest,
                )
                for n in view.nodes
            )
            if (
                manifest.graph != view
                or manifest.editable != expected
                or manifest.history
            ):
                raise ValueError(
                    "flat workspace must match its selected current packages"
                )
            selected = (
                manifest.invocation_selected_node_ids
                if manifest.invocation_snapshot_id is not None
                else manifest.selected_node_ids
            )
            if not set(invoked_node_ids) <= set(selected):
                raise ValueError(
                    "actual invocation versions must belong to selected exact versions"
                )
            skills = {s.skill_id: s for s in current.skills}
            changed = False
            key = digest(operation)
            for change in delta.packages:
                if change.action == "unchanged":
                    continue
                package = self.store.packages.ingest(
                    workspace.root / "output" / change.package_key
                )
                if package.package_digest != change.after_digest:
                    raise ValueError("flat output changed while publishing")
                metadata = self.store.packages.frontmatter(package.package_digest)
                skill_id = (
                    change.package_key
                    if change.action == "update"
                    else _identity(key, change.package_key)
                )
                skills[skill_id] = CurrentSkill(
                    skill_id=skill_id,
                    objective=skills[skill_id].objective
                    if skill_id in skills
                    else metadata.description,
                    **scope_fields(metadata),
                    routing=RoutingDescription(
                        name=metadata.name,
                        description=metadata.description,
                        when_to_use=metadata.when_to_use,
                    ),
                    package_digest=package.package_digest,
                )
                changed = True
            revision = "current-" + effect_request if changed else current.revision
            target = CurrentBank(
                revision=revision, skills=tuple(skills[k] for k in sorted(skills))
            )
            receipt = FlatReceipt(
                operation=operation,
                request_digest=request_digest,
                effect_digest=digest(
                    {
                        "before": current.revision,
                        "after": target.model_dump(mode="json"),
                    }
                ),
                publication_id="publication-" + key,
                commit=FlatCommit(
                    commit_id="maintenance-" + key,
                    base_snapshot_id=current.revision,
                    snapshot_id=revision,
                    status="published" if changed else "noop",
                ),
            )
            payload = {
                "format": "evograph-current-v2",
                "initial_revision": generation.payload["initial_revision"],
                "head": self.store._head_for_record(target).model_dump(mode="json"),
                "current": target.model_dump(mode="json"),
                "receipts": [
                    *generation.payload["receipts"],
                    receipt.model_dump(mode="json"),
                ],
            }
            self.fault("before_publish")
            candidate = prepare_generation(
                self.store, payload, self.store._snapshot(target)
            )
            state = FlatTransaction(
                phase="prepared",
                receipt=receipt,
                expected_generation=generation.identifier,
                target_generation=candidate,
            )
            atomic_write(
                self._transaction(operation) / "state.json", canonical_bytes(state)
            )
            self.fault("after_prepare")
            commit_generation(
                self.store.root, candidate, expected_generation=generation.identifier
            )
            self.fault("after_publish")
            self._complete(state)
            return receipt
