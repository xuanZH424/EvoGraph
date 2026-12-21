from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from evograph.domain.experience import ExperienceBatch
from evograph.domain.operations import BankDelta, OperationIdentity
from evograph.knowledge.commit import maintenance_request_digest
from evograph.knowledge.contracts import CurrentBankView, KnowledgeSnapshot
from evograph.knowledge.errors import PublicationConflict
from evograph.knowledge.contracts import PublicationReceipt
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.knowledge.packages import PackageStore
from evograph.methods.policy import MethodPolicy
from evograph.knowledge.workspace import (
    MaintenanceWorkspace,
    WorkspaceManifest,
    prepare_workspace,
    workspace_metadata,
)


@dataclass(frozen=True)
class ConflictInput:
    skill_id: str
    base_node_id: str
    current_node_id: str
    current: Path
    proposed: Path
    history: tuple[tuple[str, Path], ...]


def revision_history(snapshot: KnowledgeSnapshot, skill_id: str):
    return sorted(
        (n.version for n in snapshot.graph.nodes if n.version.skill_id == skill_id),
        key=lambda v: int(v.node_id.rsplit("@", 1)[1]),
    )


class ConflictResolver(Protocol):
    async def resolve(
        self, conflicts: tuple[ConflictInput, ...], archive: Path
    ) -> dict[str, Path]: ...


@dataclass(frozen=True)
class PublicationChange:
    package_key: str
    action: str
    current_node_id: str | None
    output_key: str


@dataclass(frozen=True)
class PublicationPlan:
    successors: tuple[tuple[str, str], ...]
    changes: tuple[PublicationChange, ...]

    @classmethod
    def build(
        cls, manifest: WorkspaceManifest, delta: BankDelta, latest: KnowledgeSnapshot
    ) -> PublicationPlan:
        mapping = {}
        active = latest.active_by_skill_id
        for package in manifest.editable:
            current = active.get(package.skill_id)
            if current is None:
                raise ValueError("Skill disappeared inside a rollout interval")
            mapping[package.node_id] = current
        nodes = {node.version.node_id: node.version for node in latest.graph.nodes}
        changes = []
        for index, change in enumerate(delta.packages):
            current = mapping.get(change.base_node_id)
            if change.action == "unchanged":
                action, output = "unchanged", change.package_key
            elif change.base_node_id is None:
                action, output = "create", f"proposal-new-{index}-{change.package_key}"
            else:
                if current is None:
                    raise ValueError("updated package has no current successor")
                version = nodes[current]
                output = version.skill_id
                if version.package_digest == change.after_digest:
                    action = "identical"
                elif (
                    current != change.base_node_id
                    or version.package_digest != change.before_digest
                ):
                    action = "conflict"
                else:
                    action = "update"
            changes.append(
                PublicationChange(change.package_key, action, current, output)
            )
        return cls(tuple(sorted(mapping.items())), tuple(changes))


class ExclusiveProposalPublisher:
    def __init__(self, store: CurrentBankView, invoked_node_ids: tuple[str, ...]):
        self.store, self.invoked_node_ids = store, invoked_node_ids

    async def __call__(
        self, operation: OperationIdentity, workspace: MaintenanceWorkspace
    ) -> PublicationReceipt:
        return _publish_workspace(
            self.store.publisher(), operation, workspace, self.invoked_node_ids
        )


class PublicationCoordinator:
    def __init__(
        self, store: CurrentBankView, resolver: ConflictResolver, lock: asyncio.Lock
    ):
        self.store, self.resolver, self.lock = store, resolver, lock

    async def publish(
        self,
        operation: OperationIdentity,
        proposal: MaintenanceWorkspace,
        *,
        experiences: ExperienceBatch,
        invoked_node_ids: tuple[str, ...],
    ) -> PublicationReceipt:
        async with self.lock:
            return await self.publish_locked(
                operation,
                proposal,
                experiences=experiences,
                invoked_node_ids=invoked_node_ids,
            )

    async def publish_locked(
        self,
        operation: OperationIdentity,
        proposal: MaintenanceWorkspace,
        *,
        experiences: ExperienceBatch,
        invoked_node_ids: tuple[str, ...],
    ) -> PublicationReceipt:
        if not self.lock.locked():
            raise RuntimeError("publication requires the job publication lock")
        return await _publish(
            self.store,
            self.resolver,
            operation,
            proposal,
            experiences,
            invoked_node_ids,
        )


async def _publish(store, resolver, operation, proposal, experiences, invoked_node_ids):
    delta = store.inspect_proposal(proposal)
    request_digest = maintenance_request_digest(
        operation, proposal.manifest, delta, invoked_node_ids
    )
    writer = store.publisher()
    previous = writer.query_operation(operation, request_digest)
    if previous is not None:
        return previous
    try:
        previous = writer.recover_operation(operation, request_digest)
    except PublicationConflict:
        previous = None
    if previous is not None:
        return previous
    latest = store.task_view(proposal.manifest.repo_id)
    if latest.graph.snapshot_id == proposal.manifest.base_snapshot_id:
        return _publish_workspace(
            writer, operation, proposal, invoked_node_ids, request_digest
        )
    attempt_root = proposal.root.parent / ("publication-" + uuid4().hex)
    root = attempt_root / "workspace"
    plan = PublicationPlan.build(proposal.manifest, delta, latest)
    mapping = dict(plan.successors)
    work = prepare_workspace(
        latest,
        repo_id=proposal.manifest.repo_id,
        selected_node_ids=proposal.manifest.selected_node_ids,
        destination=root,
        workspace_id=proposal.manifest.workspace_id,
        maintenance_round_id=proposal.manifest.maintenance_round_id,
        experiences=experiences,
        paths=proposal.manifest.paths,
        variant=proposal.manifest.variant,
    )
    nodes = {n.version.node_id: n for n in latest.graph.nodes}
    conflicts = set()
    groups = []
    replacements = []
    deltas = {change.package_key: change for change in delta.packages}
    for decision in plan.changes:
        if decision.action in {"unchanged", "identical"}:
            continue
        change = deltas[decision.package_key]
        source = proposal.root / "output" / change.package_key
        target = root / "output" / decision.output_key
        if decision.current_node_id is not None:
            current_id = decision.current_node_id
            skill_id = nodes[current_id].version.skill_id
            if decision.action == "conflict":
                if change.base_node_id is None:
                    raise ValueError("conflicting update requires a baseline")
                history = []
                if MethodPolicy(proposal.manifest.variant).evolution:
                    base_label, current_label = change.base_node_id, current_id
                    history_root = attempt_root / "history" / skill_id
                    history_root.mkdir(parents=True)
                    for version in revision_history(latest, skill_id):
                        path = history_root / version.node_id
                        latest.materialize(version.node_id, path)
                        history.append((version.node_id, path))
                else:
                    base_label, current_label = "base", "current"
                    history.append((base_label, proposal.root / "input" / skill_id))
                    history.append((current_label, target))
                groups.append(
                    ConflictInput(
                        skill_id,
                        base_label,
                        current_label,
                        target,
                        source,
                        tuple(history),
                    )
                )
                conflicts.add(current_id)
                continue
        replacements.append((source, target))
    if groups:
        merged = await resolver.resolve(tuple(groups), attempt_root / "conflicts")
        if set(merged) != {g.skill_id for g in groups}:
            raise ValueError("conflict result does not cover the complete proposal")
        replacements.extend(
            (merged[g.skill_id], root / "output" / g.skill_id) for g in groups
        )
    staging = PackageStore(
        attempt_root / "packages",
        repository_scope=store.repository_scope,
    )
    for source, target in replacements:
        captured = staging.ingest(source)
        if target.exists():
            import shutil

            shutil.rmtree(target)
        staging.materialize(captured.package_digest, target)
    manifest = work.manifest.model_copy(
        update={
            "invocation_snapshot_id": proposal.manifest.invocation_provenance.snapshot_id,
            "invocation_selected_node_ids": proposal.manifest.invocation_provenance.selected_node_ids,
            "conflict_parent_node_ids": tuple(sorted(conflicts)),
        }
    )
    work = MaintenanceWorkspace(work.root, manifest)
    for name, data in workspace_metadata(manifest).items():
        atomic_write(root / name, data)
    atomic_write(
        attempt_root / "proposal-provenance.json",
        canonical_bytes(
            {
                "original_snapshot": proposal.manifest.base_snapshot_id,
                "publication_snapshot": latest.graph.snapshot_id,
                "successors": mapping,
                "conflict_parents": sorted(conflicts),
                "request_digest": request_digest,
            }
        ),
    )
    return _publish_workspace(writer, operation, work, invoked_node_ids, request_digest)


def _publish_workspace(
    publisher, operation, workspace, invoked_node_ids, request_digest=None
):
    sealed = publisher.seal_maintenance(
        operation,
        workspace,
        invoked_node_ids=invoked_node_ids,
        request_digest=request_digest,
    )
    return publisher.publish(sealed, expected_revision=sealed.base_revision)
