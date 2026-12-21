from pathlib import Path
from tempfile import TemporaryDirectory

from evograph.graph.scope import scoped
from evograph.knowledge.import_bank import import_history
from evograph.knowledge.io import digest
from evograph.knowledge.snapshots import BankSnapshot, SnapshotStore


def publish_initial_bank(source: BankSnapshot, destination: Path) -> None:
    general = scoped(source.graph, None)
    if not general.active_node_ids:
        raise ValueError("SWE-smith produced no active General Skills")
    graph = source.graph.model_copy(
        update={
            "snapshot_id": "general-" + digest(general),
            "parent_snapshot_id": None,
            "nodes": general.nodes,
            "edges": general.edges,
        }
    )
    if destination.exists():
        if (
            not destination.is_symlink()
            and SnapshotStore(destination).load().graph == graph
        ):
            return
        raise ValueError(
            f"Refusing to replace a different initial bank at {destination}"
        )

    retained = {node.version.skill_id for node in general.nodes}
    identities = tuple(
        item for item in source.manifest.identities if item.skill_id in retained
    )
    packages = {
        node.version.package_digest: source.packages.root
        / node.version.package_digest
        / "content"
        for node in general.nodes
    }
    with TemporaryDirectory(dir=destination.parent) as temp:
        staged = SnapshotStore(Path(temp) / "bank")
        import_history(staged, graph, identities, packages)
        staged.root.rename(destination)
