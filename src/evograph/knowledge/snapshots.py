import json
import os
import shutil
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from evograph.domain.base import ContractModel, Identifier, SchemaVersion, Sha256
from evograph.domain.graph import GraphSnapshot
from evograph.domain.skill import scope_key
from evograph.domain.skill import (
    AnySkillFrontmatter,
    AnySkillIdentity,
    SkillPackage,
    AnySkillVersion,
)
from evograph.graph.validation import validate_snapshot, validate_transition
from evograph.knowledge.errors import KnowledgeIntegrityError, PublicationConflict
from evograph.knowledge.generation import (
    current_generation,
    initializing_bank,
    prepare_generation,
    commit_generation,
)
from evograph.knowledge.io import (
    atomic_write,
    canonical_bytes,
    digest,
    durable_mkdir,
    sync_directory,
    writer_lock,
)
from evograph.knowledge.packages import PackageStore, validate_version_metadata

_identifier: TypeAdapter[str] = TypeAdapter(Identifier)


class SnapshotManifest(ContractModel):
    schema_version: SchemaVersion = "1"
    snapshot_id: Identifier
    parent_snapshot_id: Identifier | None
    commit_id: Identifier
    graph_digest: Sha256
    commit_digest: Sha256
    identities: tuple[AnySkillIdentity, ...]


class HeadRecord(ContractModel):
    snapshot_id: Identifier
    commit_id: Identifier
    graph_digest: Sha256
    manifest_digest: Sha256


@dataclass(frozen=True)
class BankSnapshot:
    graph: GraphSnapshot
    manifest: SnapshotManifest
    packages: PackageStore

    @property
    def active_by_skill_id(self) -> dict[str, str]:
        return {
            node.version.skill_id: node.version.node_id
            for node in self.graph.nodes
            if node.activity == "active"
        }

    def identity(self, skill_id: str) -> AnySkillIdentity:
        for identity in self.manifest.identities:
            if identity.skill_id == skill_id:
                return identity
        raise ValueError(f"unknown skill identity: {skill_id}")

    def _version(self, node_id: str) -> AnySkillVersion:
        for node in self.graph.nodes:
            if node.version.node_id == node_id:
                return node.version
        raise ValueError(f"unknown exact version: {node_id}")

    def package(self, node_id: str) -> SkillPackage:
        version = self._version(node_id)
        return self.packages.load(version.package_digest, expected_version=version)

    def skill_text(self, node_id: str) -> bytes:
        version = self._version(node_id)
        return (
            self.packages.root / version.package_digest / "content/SKILL.md"
        ).read_bytes()

    def materialize(
        self, node_id: str, destination: Path, *, readonly: bool = False
    ) -> Path:
        version = self._version(node_id)
        return self.packages.materialize(
            version.package_digest,
            destination,
            readonly=readonly,
            expected_version=version,
        )


class SnapshotStore:
    retains_history = True

    @property
    def repository_scope(self) -> bool:
        return self.packages.repository_scope

    def task_view(self, repo_id: str, snapshot_id: str | None = None):
        from evograph.knowledge.capabilities import method_view

        return method_view(self, repo_id, snapshot_id)

    def owns_view(self, snapshot) -> bool:
        from evograph.knowledge.capabilities import MethodKnowledgeView

        if isinstance(snapshot, MethodKnowledgeView):
            return snapshot._owner == self.root
        return (
            isinstance(snapshot, BankSnapshot)
            and snapshot.packages.root.resolve() == self.packages.root.resolve()
        )

    def inspect_proposal(self, workspace):
        from evograph.knowledge.diff import diff_workspace

        return diff_workspace(self.packages, workspace)

    def publisher(self):
        from evograph.knowledge.capabilities import knowledge_capabilities

        return knowledge_capabilities(self)

    def __init__(self, root: Path, *, repository_scope: bool | None = None) -> None:
        self.root = root.resolve()
        binding = self.root / "method.json"
        if binding.is_symlink():
            raise ValueError("bank method binding must be a regular file")
        bound_scope = (
            (json.loads(binding.read_bytes())["variant"] != "no_repository_scope")
            if binding.exists()
            else None
        )
        published = current_generation(self.root)
        published_scope = published.payload["repository_scope"] if published else None
        if (
            bound_scope is not None
            and published_scope is not None
            and bound_scope != published_scope
        ):
            raise KnowledgeIntegrityError(
                "method binding disagrees with published scope schema"
            )
        if bound_scope is None:
            bound_scope = published_scope
        if repository_scope is None:
            repository_scope = bound_scope if bound_scope is not None else True
        elif bound_scope is not None and bound_scope != repository_scope:
            raise ValueError("bank is already bound to a different scope contract")
        self.packages = PackageStore(
            self.root / "packages", repository_scope=repository_scope
        )

    def head(self) -> HeadRecord | None:
        current = current_generation(self.root)
        if current is None:
            return None
        if current.payload["format"] != "evograph-history-v2":
            raise KnowledgeIntegrityError(
                "historical store opened with current-only state"
            )
        return HeadRecord.model_validate(current.payload["head"])

    @property
    def checkpoint_path(self) -> Path:
        return self.root / ".current/state.json"

    def _snapshot_path(self, snapshot_id: str) -> Path:
        return self.root / "snapshots" / _identifier.validate_python(snapshot_id)

    def _validate_metadata(
        self, graph: GraphSnapshot, identities: tuple[AnySkillIdentity, ...]
    ) -> None:
        validate_snapshot(graph)
        identity_map = {item.skill_id: item for item in identities}
        if len(identity_map) != len(identities):
            raise ValueError("duplicate skill identity")
        if set(identity_map) != {node.version.skill_id for node in graph.nodes}:
            raise ValueError(
                "snapshot identities must match all historical and active skills"
            )
        for node in graph.nodes:
            version = node.version
            identity = identity_map[version.skill_id]
            if scope_key(identity) != scope_key(version):
                raise ValueError("version scope differs from its stable identity")
            if (
                version.version_no == 1
                and identity.created_commit_id != version.created_commit_id
            ):
                raise ValueError("skill identity must originate with its first version")

    def _verify_packages(self, versions: Iterable[AnySkillVersion]) -> None:
        checked: dict[str, AnySkillFrontmatter] = {}
        for version in versions:
            if version.package_digest not in checked:
                checked[version.package_digest] = self.packages.frontmatter(
                    version.package_digest
                )
            validate_version_metadata(version, checked[version.package_digest])

    def _validate_new_contents(
        self,
        graph: GraphSnapshot,
        identities: tuple[AnySkillIdentity, ...],
        parent: BankSnapshot | None,
    ) -> None:
        self._validate_metadata(graph, identities)
        old_ids: set[str] = set()
        if parent is not None:
            validate_transition(parent.graph, graph)
            old_ids = {node.version.node_id for node in parent.graph.nodes}
            identity_map = {identity.skill_id: identity for identity in identities}
            if any(
                identity_map.get(identity.skill_id) != identity
                for identity in parent.manifest.identities
            ):
                raise ValueError(
                    "published skill identities cannot be removed or changed"
                )
        self._verify_packages(
            node.version for node in graph.nodes if node.version.node_id not in old_ids
        )

    def audit(self, snapshot_id: str | None = None) -> BankSnapshot:
        from evograph.knowledge.generation import verify_readable_catalog

        with writer_lock(self.root):
            snapshot = self.load(snapshot_id)
            self._verify_packages(node.version for node in snapshot.graph.nodes)
            if snapshot_id is None:
                generation = current_generation(self.root)
                if generation is None:
                    raise KnowledgeIntegrityError("bank has no publication state")
                verify_readable_catalog(self.root, generation)
            return snapshot

    def load(self, snapshot_id: str | None = None) -> BankSnapshot:
        head = self.head() if snapshot_id is None else None
        if snapshot_id is None:
            if head is None:
                raise ValueError(
                    "bank has no published HEAD; initialize or import a Skill bank first"
                )
            snapshot_id = head.snapshot_id
        directory = self._snapshot_path(snapshot_id)
        if directory.is_symlink():
            raise ValueError("snapshot directory cannot be a symlink")
        if any(
            (directory / name).is_symlink()
            for name in ("graph.json", "manifest.json", "commit.json")
        ):
            raise ValueError("snapshot metadata files cannot be symlinks")
        graph_data = (directory / "graph.json").read_bytes()
        manifest_data = (directory / "manifest.json").read_bytes()
        commit_data = (directory / "commit.json").read_bytes()
        manifest = SnapshotManifest.model_validate_json(manifest_data)
        graph = GraphSnapshot.model_validate_json(graph_data)
        if manifest.snapshot_id != snapshot_id or graph.snapshot_id != snapshot_id:
            raise ValueError("snapshot identity mismatch")
        if manifest.graph_digest != digest(graph_data):
            raise ValueError("snapshot graph digest mismatch")
        if manifest.commit_digest != digest(commit_data):
            raise ValueError("snapshot commit digest mismatch")
        if (manifest.commit_id, manifest.parent_snapshot_id) != (
            graph.commit_id,
            graph.parent_snapshot_id,
        ):
            raise ValueError("snapshot manifest and graph lineage disagree")
        if head is not None and (
            head.manifest_digest != digest(manifest_data)
            or head.graph_digest != manifest.graph_digest
            or head.commit_id != graph.commit_id
        ):
            raise ValueError("HEAD does not match the immutable snapshot")
        self._validate_metadata(graph, manifest.identities)
        return BankSnapshot(graph, manifest, self.packages)

    def write_snapshot(
        self,
        graph: GraphSnapshot,
        identities: tuple[AnySkillIdentity, ...],
        commit_bytes: bytes,
    ) -> HeadRecord:
        parent = (
            self.load(graph.parent_snapshot_id) if graph.parent_snapshot_id else None
        )
        self._validate_new_contents(graph, identities, parent)
        graph_data = canonical_bytes(graph)
        ordered_identities = tuple(sorted(identities, key=lambda item: item.skill_id))
        manifest = SnapshotManifest(
            snapshot_id=graph.snapshot_id,
            parent_snapshot_id=graph.parent_snapshot_id,
            commit_id=graph.commit_id,
            graph_digest=digest(graph_data),
            commit_digest=digest(commit_bytes),
            identities=ordered_identities,
        )
        manifest_data = canonical_bytes(manifest)
        target = self._snapshot_path(graph.snapshot_id)
        durable_mkdir(target.parent)
        contents = {
            "graph.json": graph_data,
            "manifest.json": manifest_data,
            "commit.json": commit_bytes,
        }
        if target.exists():
            if target.is_symlink() or any(
                (target / name).read_bytes() != data for name, data in contents.items()
            ):
                raise ValueError(
                    "an immutable snapshot ID cannot be reused for different contents"
                )
        else:
            temporary = Path(tempfile.mkdtemp(prefix=".snapshot-", dir=target.parent))
            try:
                for name, data in contents.items():
                    atomic_write(temporary / name, data)
                    (temporary / name).chmod(0o444)
                sync_directory(temporary)
                os.rename(temporary, target)
                sync_directory(target.parent)
            finally:
                if temporary.exists():
                    shutil.rmtree(temporary)
        return HeadRecord(
            snapshot_id=graph.snapshot_id,
            commit_id=graph.commit_id,
            graph_digest=manifest.graph_digest,
            manifest_digest=digest(manifest_data),
        )

    def prepare_publication(
        self, head: HeadRecord, receipt: dict[str, Any] | None
    ) -> tuple[str, str | None]:
        generation = current_generation(self.root)
        current = self.head()
        expected_parent = current.snapshot_id if current else None
        if receipt is None and current is not None:
            raise ValueError("non-initial publication requires an operation receipt")
        if (
            receipt is not None
            and receipt["commit"]["base_snapshot_id"] != expected_parent
        ):
            raise PublicationConflict(
                "publication no longer has its expected knowledge revision"
            )
        target = self.load(head.snapshot_id)
        if (
            head.snapshot_id != expected_parent
            and target.graph.parent_snapshot_id != expected_parent
        ):
            raise ValueError("published snapshot must name the current HEAD as parent")
        prior = self.load(current.snapshot_id) if current is not None else None
        if head.snapshot_id != expected_parent:
            self._validate_new_contents(target.graph, target.manifest.identities, prior)
        expected = self._head_for(target)
        if head != expected:
            raise ValueError("publication pointer does not match snapshot contents")
        payload = {
            "format": "evograph-history-v2",
            "head": head.model_dump(mode="json"),
            "initial_revision": generation.payload["initial_revision"]
            if generation
            else head.snapshot_id,
            "receipts": [*generation.payload["receipts"], receipt]
            if generation and receipt is not None
            else [],
        }
        return prepare_generation(
            self, payload, target
        ), generation.identifier if generation else None

    def publish(self, head: HeadRecord, *, expected_parent: str | None) -> None:
        if expected_parent is not None:
            raise ValueError("non-initial publication requires an operation receipt")
        target, expected_generation = self.prepare_publication(head, None)
        commit_generation(self.root, target, expected_generation=expected_generation)

    def _head_for(self, snapshot: BankSnapshot) -> HeadRecord:
        return HeadRecord(
            snapshot_id=snapshot.graph.snapshot_id,
            commit_id=snapshot.graph.commit_id,
            graph_digest=snapshot.manifest.graph_digest,
            manifest_digest=digest(canonical_bytes(snapshot.manifest)),
        )

    def initialize(
        self, graph: GraphSnapshot, identities: tuple[AnySkillIdentity, ...]
    ) -> BankSnapshot:
        if graph.parent_snapshot_id is not None:
            raise ValueError("imported seed must be a self-contained root snapshot")
        with initializing_bank(self.root):
            if self.head() is not None:
                raise ValueError(
                    "bank already initialized; seed import cannot reset HEAD"
                )
            record = canonical_bytes(
                {
                    "kind": "seed",
                    "commit_id": graph.commit_id,
                    "snapshot_id": graph.snapshot_id,
                }
            )
            head = self.write_snapshot(graph, identities, record)
            self.publish(head, expected_parent=None)
        return self.load()

    def is_published(self, snapshot_id: str) -> bool:
        generation = current_generation(self.root)
        return generation is not None and (
            generation.payload["initial_revision"] == snapshot_id
            or any(
                item["commit"]["snapshot_id"] == snapshot_id
                for item in generation.payload["receipts"]
            )
        )
