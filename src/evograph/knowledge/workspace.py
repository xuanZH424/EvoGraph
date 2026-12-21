from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from evograph.domain.base import (
    ContractModel,
    Identifier,
    RepositoryId,
    SchemaVersion,
    Sha256,
)
from evograph.domain.experience import ExperienceBatch
from evograph.domain.skill import VersionNodeId
from evograph.evidence.paths import PathRegistry
from evograph.graph import validate_selection
from evograph.graph.view import GraphView
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.knowledge.contracts import KnowledgeSnapshot
from evograph.methods.policy import MethodPolicy, MethodVariant

_identifier: TypeAdapter[str] = TypeAdapter(Identifier)


class WorkspacePackage(ContractModel):
    skill_id: Identifier
    node_id: VersionNodeId
    package_digest: Sha256


@dataclass(frozen=True)
class EditingBaseline:
    snapshot_id: str
    selected_node_ids: tuple[str, ...]
    editable: tuple[WorkspacePackage, ...]
    history: tuple[WorkspacePackage, ...]


@dataclass(frozen=True)
class InvocationProvenance:
    snapshot_id: str
    selected_node_ids: tuple[str, ...]


class WorkspaceManifest(ContractModel):
    variant: MethodVariant = "full"
    schema_version: SchemaVersion = "1"
    workspace_id: Identifier
    base_snapshot_id: Identifier
    repo_id: RepositoryId
    selected_node_ids: tuple[VersionNodeId, ...]
    invocation_snapshot_id: Identifier | None = None
    invocation_selected_node_ids: tuple[VersionNodeId, ...] = ()
    conflict_parent_node_ids: tuple[VersionNodeId, ...] = ()
    rollout_id: Identifier
    maintenance_round_id: Identifier
    experience_batch_id: Identifier
    experience_batch_digest: Sha256
    graph: GraphView
    editable: tuple[WorkspacePackage, ...]
    history: tuple[WorkspacePackage, ...]
    paths: PathRegistry

    @property
    def editing_baseline(self) -> EditingBaseline:
        return EditingBaseline(
            self.base_snapshot_id, self.selected_node_ids, self.editable, self.history
        )

    @property
    def invocation_provenance(self) -> InvocationProvenance:
        return InvocationProvenance(
            self.invocation_snapshot_id or self.base_snapshot_id,
            self.invocation_selected_node_ids
            if self.invocation_snapshot_id
            else self.selected_node_ids,
        )


@dataclass(frozen=True)
class MaintenanceWorkspace:
    root: Path
    manifest: WorkspaceManifest


def prepare_workspace(
    snapshot: KnowledgeSnapshot,
    *,
    repo_id: str,
    selected_node_ids: tuple[str, ...],
    destination: Path,
    workspace_id: str,
    maintenance_round_id: str,
    experiences: ExperienceBatch,
    paths: PathRegistry | None = None,
    variant: MethodVariant = "full",
) -> MaintenanceWorkspace:
    view = MethodPolicy(variant).maintenance(snapshot.graph, repo_id, selected_node_ids)
    _identifier.validate_python(workspace_id)
    if destination.exists() or destination.is_symlink():
        raise ValueError("workspace destination must not already exist")
    root = destination.absolute()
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
    manifest = WorkspaceManifest(
        variant=variant,
        workspace_id=workspace_id,
        base_snapshot_id=snapshot.graph.snapshot_id,
        repo_id=repo_id,
        selected_node_ids=selected_node_ids,
        rollout_id=experiences.rollout_id,
        maintenance_round_id=maintenance_round_id,
        experience_batch_id=experiences.batch_id,
        experience_batch_digest=digest(experiences),
        graph=view,
        editable=editable,
        history=history,
        paths=paths or PathRegistry(),
    )
    root.mkdir(parents=True)
    for name in ("input", "output", "history"):
        (root / name).mkdir()
    for package in editable:
        snapshot.materialize(
            package.node_id, root / "input" / package.skill_id, readonly=True
        )
        snapshot.materialize(package.node_id, root / "output" / package.skill_id)
    for package in history:
        snapshot.materialize(
            package.node_id, root / "history" / package.node_id, readonly=True
        )
    for name, data in workspace_metadata(manifest).items():
        atomic_write(root / name, data)
        (root / name).chmod(0o444)
    (root / "input").chmod(0o555)
    (root / "history").chmod(0o555)
    return MaintenanceWorkspace(root, manifest)


def workspace_metadata(manifest: WorkspaceManifest) -> dict[str, bytes]:
    policy = MethodPolicy(manifest.variant)
    if policy.evolution:
        selected = set(manifest.selected_node_ids)
        mode = "selected_neighborhood" if selected else "empty_selection"
        return {
            "context.json": canonical_bytes(
                {
                    "workspace_id": manifest.workspace_id,
                    "base_snapshot_id": manifest.base_snapshot_id,
                    **(
                        {"repo_id": manifest.repo_id} if policy.repository_scope else {}
                    ),
                    "maintenance_view": mode,
                    "selected_node_ids": manifest.selected_node_ids,
                    "editable_packages": [
                        {
                            "skill_id": item.skill_id,
                            "node_id": item.node_id,
                            "input_directory": f"input/{item.skill_id}",
                            "output_directory": f"output/{item.skill_id}",
                        }
                        for item in manifest.editable
                    ],
                    "historical_packages": [
                        {
                            "skill_id": item.skill_id,
                            "node_id": item.node_id,
                            "directory": f"history/{item.node_id}",
                        }
                        for item in manifest.history
                    ],
                }
            ),
            "graph.json": canonical_bytes(_agent_graph(manifest, mode)),
        }
    return {
        "context.json": canonical_bytes(
            {
                "repo_id": manifest.repo_id,
                "current_skills": [
                    {"directory": p.skill_id, "node_id": p.node_id}
                    for p in manifest.editable
                ],
            }
        )
    }


def _agent_graph(manifest: WorkspaceManifest, mode: str) -> dict[str, object]:
    nodes = {node.version.node_id: node for node in manifest.graph.nodes}
    incoming: dict[str, list[dict[str, str]]] = {node_id: [] for node_id in nodes}
    outgoing: dict[str, list[dict[str, str]]] = {node_id: [] for node_id in nodes}
    relationships = []
    meanings = {
        "revision": (
            "The source is an older version of the same Skill and the target is its "
            "next version. Compare them before editing the active target so an older "
            "supported case is not accidentally removed."
        ),
        "derivation": (
            "The target was published after a recorded invocation of the source. Use "
            "this only to find possibly related capabilities; it does not prove that "
            "the source caused success or that the target replaces it."
        ),
        "consolidation": (
            "The source was one of the capabilities combined into the target. Compare "
            "the supplied parent text with the target when checking whether a condition "
            "or branch was lost."
        ),
    }
    for edge in manifest.graph.edges:
        item = {
            "from_node_id": edge.source_node_id,
            "to_node_id": edge.target_node_id,
            "relation": edge.relation,
            "meaning": meanings[edge.relation],
        }
        relationships.append(item)
        outgoing[edge.source_node_id].append(
            {"to_node_id": edge.target_node_id, "relation": edge.relation}
        )
        incoming[edge.target_node_id].append(
            {"from_node_id": edge.source_node_id, "relation": edge.relation}
        )

    active = []
    historical = []
    for node_id, node in sorted(nodes.items()):
        version = node.version
        record: dict[str, Any] = {
            "skill_id": version.skill_id,
            "node_id": node_id,
            "version": version.version_no,
            "name": version.routing.name,
            "description": version.routing.description,
            "when_to_use": version.routing.when_to_use,
            "incoming_relationships": incoming[node_id],
            "outgoing_relationships": outgoing[node_id],
        }
        if getattr(version, "scope", None) is not None:
            record["scope"] = version.scope
        if node.activity == "active":
            record.update(
                editable_directory=f"output/{version.skill_id}",
                original_directory=f"input/{version.skill_id}",
            )
            active.append(record)
        else:
            record["read_only_directory"] = f"history/{node_id}"
            historical.append(record)

    chains: dict[str, list[str]] = {}
    for record in (*active, *historical):
        chains.setdefault(record["skill_id"], []).append(record["node_id"])
    for chain in chains.values():
        chain.sort(key=lambda node_id: nodes[node_id].version.version_no)

    return {
        "snapshot_id": manifest.graph.snapshot_id,
        "maintenance_view": mode,
        "selected_node_ids": manifest.selected_node_ids,
        "reading_order": [
            "Find an active Skill whose capability can absorb the verified experience.",
            "Read that active package from its original_directory and edit only its editable_directory.",
            "Use version_chains and revision/consolidation relationships to compare older conditions before changing the active package.",
            "Use derivation relationships only to inspect possible overlap; read both packages before deciding update, create, or skip.",
        ],
        "relation_definitions": meanings,
        "active_skills": active,
        "historical_versions": historical,
        "version_chains": [
            {"skill_id": skill_id, "oldest_to_newest": chain}
            for skill_id, chain in sorted(chains.items())
        ],
        "relationships": relationships,
    }


class SelectedPackage(ContractModel):
    node_id: VersionNodeId
    skill_id: Identifier
    package_digest: Sha256
    package_directory: str


class SelectedBundle(ContractModel):
    schema_version: SchemaVersion = "1"
    snapshot_id: Identifier
    repo_id: RepositoryId
    packages: tuple[SelectedPackage, ...]


def materialize_selected(
    snapshot: KnowledgeSnapshot,
    *,
    repo_id: str,
    selected_node_ids: tuple[str, ...],
    destination: Path,
    max_selected: int = 5,
    variant: MethodVariant = "full",
) -> SelectedBundle:
    selected = validate_selection(
        MethodPolicy(variant).visible(snapshot.graph, repo_id),
        selected_node_ids,
        max_selected=max_selected,
    )
    if destination.exists() or destination.is_symlink():
        raise ValueError("selected bundle destination must not already exist")
    destination.mkdir(parents=True)
    (destination / "skills").mkdir()
    nodes = {node.version.node_id: node for node in snapshot.graph.nodes}
    packages = []
    for node_id in selected:
        version = nodes[node_id].version
        relative = f"skills/{version.skill_id}"
        snapshot.materialize(version.node_id, destination / relative, readonly=True)
        packages.append(
            SelectedPackage(
                node_id=node_id,
                skill_id=version.skill_id,
                package_digest=version.package_digest,
                package_directory=relative,
            )
        )
    bundle = SelectedBundle(
        snapshot_id=snapshot.graph.snapshot_id,
        repo_id=repo_id,
        packages=tuple(packages),
    )
    atomic_write(destination / "selection.json", canonical_bytes(bundle))
    return bundle
