from collections.abc import Mapping
from pathlib import Path

from evograph.domain.graph import GraphSnapshot
from evograph.domain.skill import (
    AnySkillIdentity,
    UnscopedSkillIdentity,
    UnscopedSkillVersion,
)
from evograph.knowledge.generation import initializing_bank
from evograph.knowledge.io import digest
from evograph.knowledge.packages import validate_version_metadata
from evograph.knowledge.snapshots import BankSnapshot, SnapshotStore


def import_unscoped_history(
    store: SnapshotStore,
    graph: GraphSnapshot,
    identities: tuple[AnySkillIdentity, ...],
    package_sources: Mapping[str, Path],
) -> BankSnapshot:
    with initializing_bank(store.root):
        if store.packages.repository_scope:
            raise ValueError("unscoped import requires an independent unscoped store")
        if store.head() is not None or graph.parent_snapshot_id is not None:
            raise ValueError("unscoped import requires an empty store and root graph")
        required = {n.version.package_digest for n in graph.nodes}
        if set(package_sources) != required:
            raise ValueError("unscoped import requires every exact historical package")
        normalized = {}
        for expected, source in package_sources.items():
            if store.packages.inspect(source).package_digest != expected:
                raise ValueError(
                    "historical package bytes do not match the declared version"
                )
            normalized[expected] = store.packages.ingest(source).package_digest
        nodes = []
        for node in graph.nodes:
            values = node.version.model_dump(exclude={"scope"})
            values["package_digest"] = normalized[node.version.package_digest]
            version = UnscopedSkillVersion.model_validate(values)
            validate_version_metadata(
                version, store.packages.frontmatter(version.package_digest)
            )
            nodes.append(node.model_copy(update={"version": version}))
        converted = graph.model_copy(update={"nodes": tuple(nodes)})
        if converted != graph:
            converted = converted.model_copy(
                update={"snapshot_id": "import-" + digest(converted)}
            )
        return store.initialize(
            converted,
            tuple(
                UnscopedSkillIdentity.model_validate(i.model_dump(exclude={"scope"}))
                for i in identities
            ),
        )
