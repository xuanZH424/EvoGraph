from typing import Literal, Self

from pydantic import model_validator

from evograph.domain.base import ContractModel, Identifier, SchemaVersion
from evograph.domain.skill import AnySkillVersion, VersionNodeId, scope_key


class GraphNode(ContractModel):
    version: AnySkillVersion
    activity: Literal["active", "inactive"]


class EvolutionEdge(ContractModel):
    source_node_id: VersionNodeId
    target_node_id: VersionNodeId
    relation: Literal["revision", "derivation", "consolidation"]
    evolution_commit_id: Identifier

    @model_validator(mode="after")
    def distinct_endpoints(self) -> Self:
        if self.source_node_id == self.target_node_id:
            raise ValueError("an evolution edge cannot point to its source")
        return self


class GraphSnapshot(ContractModel):
    schema_version: SchemaVersion = "1"
    snapshot_id: Identifier
    parent_snapshot_id: Identifier | None
    commit_id: Identifier
    nodes: tuple[GraphNode, ...]
    edges: tuple[EvolutionEdge, ...]

    @model_validator(mode="after")
    def local_consistency(self) -> Self:
        if self.parent_snapshot_id == self.snapshot_id:
            raise ValueError("a snapshot cannot be its own parent")
        nodes = {node.version.node_id: node for node in self.nodes}
        if len(nodes) != len(self.nodes):
            raise ValueError("node IDs must be unique within a snapshot")
        active_skills: set[str] = set()
        scopes: dict[str, str | None] = {}
        for node in self.nodes:
            version = node.version
            if scopes.setdefault(version.skill_id, scope_key(version)) != scope_key(
                version
            ):
                raise ValueError("versions of one skill must preserve scope")
            if node.activity == "active":
                if version.skill_id in active_skills:
                    raise ValueError("one skill cannot have multiple active versions")
                active_skills.add(version.skill_id)

        edge_keys: set[tuple[str, str, str]] = set()
        pair_relations: dict[tuple[str, str], set[str]] = {}
        revision_targets: set[str] = set()
        consolidation_sources: dict[str, set[str]] = {}
        for edge in self.edges:
            source = nodes.get(edge.source_node_id)
            target = nodes.get(edge.target_node_id)
            if source is None or target is None:
                raise ValueError("edge endpoints must exist in the snapshot")
            key = (edge.source_node_id, edge.target_node_id, edge.relation)
            if key in edge_keys:
                raise ValueError("duplicate evolution edge")
            edge_keys.add(key)
            pair = (edge.source_node_id, edge.target_node_id)
            relations = pair_relations.setdefault(pair, set())
            relations.add(edge.relation)
            if {"revision", "derivation"} <= relations:
                raise ValueError("revision must not be duplicated as derivation")
            if edge.evolution_commit_id != target.version.created_commit_id:
                raise ValueError("an edge must belong to its target's creation commit")
            if edge.relation == "revision":
                if (
                    source.version.skill_id != target.version.skill_id
                    or scope_key(source.version) != scope_key(target.version)
                    or target.version.version_no != source.version.version_no + 1
                ):
                    raise ValueError(
                        "revision must link consecutive versions of one skill"
                    )
                if target.version.node_id in revision_targets:
                    raise ValueError(
                        "a revised version has exactly one revision parent"
                    )
                revision_targets.add(target.version.node_id)
            elif edge.relation == "consolidation":
                if (
                    scope_key(source.version) != scope_key(target.version)
                    or source.version.skill_id == target.version.skill_id
                    or target.version.version_no != 1
                    or target.version.origin != "consolidation"
                ):
                    raise ValueError(
                        "consolidation creates a new identity in the same scope"
                    )
                consolidation_sources.setdefault(target.version.node_id, set()).add(
                    source.version.node_id
                )
            if (
                edge.relation in {"revision", "consolidation"}
                and source.activity != "inactive"
            ):
                raise ValueError("a replaced source must be inactive in the snapshot")
        if any(len(sources) < 2 for sources in consolidation_sources.values()):
            raise ValueError(
                "consolidation requires at least two distinct source versions"
            )
        return self
