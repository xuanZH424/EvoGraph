from typing import Literal, Self

from pydantic import model_validator

from evograph.domain.base import (
    ContractModel,
    Identifier,
    RelativePath,
    SchemaVersion,
    Sha256,
)
from evograph.domain.graph import EvolutionEdge
from evograph.domain.skill import AnySkillVersion, VersionNodeId


class PackageDelta(ContractModel):
    package_key: Identifier
    action: Literal["create", "update", "unchanged"]
    base_node_id: VersionNodeId | None
    before_digest: Sha256 | None
    after_digest: Sha256
    changed_paths: tuple[RelativePath, ...]

    @model_validator(mode="after")
    def consistent_delta(self) -> Self:
        if len(self.changed_paths) != len(set(self.changed_paths)):
            raise ValueError("changed package paths must be unique")
        if self.action == "create":
            if self.base_node_id is not None or self.before_digest is not None:
                raise ValueError("create has no previous version or package")
        elif self.base_node_id is None or self.before_digest is None:
            raise ValueError("existing packages require their exact baseline")
        if self.action == "unchanged":
            if self.before_digest != self.after_digest or self.changed_paths:
                raise ValueError(
                    "unchanged packages must have equal digests and no changed paths"
                )
        elif self.before_digest == self.after_digest or not self.changed_paths:
            raise ValueError(
                "create/update require a changed package and its changed paths"
            )
        return self


class BankDelta(ContractModel):
    schema_version: SchemaVersion = "1"
    delta_id: Identifier
    workspace_id: Identifier
    base_snapshot_id: Identifier
    packages: tuple[PackageDelta, ...]

    @model_validator(mode="after")
    def unique_packages(self) -> Self:
        keys = [package.package_key for package in self.packages]
        bases = [
            package.base_node_id for package in self.packages if package.base_node_id
        ]
        if len(keys) != len(set(keys)) or len(bases) != len(set(bases)):
            raise ValueError("bank delta packages and baseline versions must be unique")
        return self


class OperationIdentity(ContractModel):
    """Stable logical identity: retries must reuse this record, not add attempt_id."""

    job_id: Identifier
    rollout_id: Identifier
    maintenance_round_id: Identifier
    operation_id: Identifier


class EvolutionCommit(ContractModel):
    schema_version: SchemaVersion = "1"
    commit_id: Identifier
    operation: OperationIdentity
    kind: Literal["maintenance", "consolidation"]
    consolidation_cycle_id: Identifier | None = None
    base_snapshot_id: Identifier
    snapshot_id: Identifier
    status: Literal["published", "noop"]
    new_versions: tuple[AnySkillVersion, ...]
    added_edges: tuple[EvolutionEdge, ...]
    bank_delta_digest: Sha256 | None

    @model_validator(mode="after")
    def commit_record_consistency(self) -> Self:
        if (self.kind == "consolidation") != (self.consolidation_cycle_id is not None):
            raise ValueError(
                "only consolidation commits identify a consolidation cycle"
            )
        if self.status == "noop":
            if (
                self.snapshot_id != self.base_snapshot_id
                or self.new_versions
                or self.added_edges
            ):
                raise ValueError(
                    "noop retains its snapshot and adds no versions or edges"
                )
        elif self.snapshot_id == self.base_snapshot_id or not self.new_versions:
            raise ValueError("published commits identify a new snapshot and versions")
        versions = {version.node_id: version for version in self.new_versions}
        if len(versions) != len(self.new_versions):
            raise ValueError("commit new versions must be unique")
        if any(
            version.created_commit_id != self.commit_id for version in self.new_versions
        ):
            raise ValueError("new versions must identify this creation commit")
        edges: set[tuple[str, str, str]] = set()
        relations_by_pair: dict[tuple[str, str], set[str]] = {}
        for edge in self.added_edges:
            if (
                edge.target_node_id not in versions
                or edge.evolution_commit_id != self.commit_id
            ):
                raise ValueError("new edges target a version created in this commit")
            key = (edge.source_node_id, edge.target_node_id, edge.relation)
            if key in edges:
                raise ValueError("duplicate commit edge")
            edges.add(key)
            pair = (edge.source_node_id, edge.target_node_id)
            relations = relations_by_pair.setdefault(pair, set())
            relations.add(edge.relation)
            if {"revision", "derivation"} <= relations:
                raise ValueError("revision must not be duplicated as derivation")
        return self
