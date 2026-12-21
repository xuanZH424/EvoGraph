from dataclasses import dataclass
from collections.abc import Iterable
from pathlib import Path
from typing import override

from evograph.domain.skill import (
    PackageDirectory,
    PackageFile,
    PackageSymlink,
    SkillPackage,
)
from evograph.knowledge.io import digest, writer_lock
from evograph.knowledge.packages import _set_permissions
from evograph.knowledge.snapshots import BankSnapshot, SnapshotStore
from evograph.methods.policy import MethodPolicy


@dataclass(frozen=True)
class FrozenCurrentBank(BankSnapshot):
    contents: dict[str, tuple[SkillPackage, dict[str, bytes]]]

    @override
    def package(self, node_id: str) -> SkillPackage:
        return self.contents[node_id][0]

    @override
    def skill_text(self, node_id: str) -> bytes:
        return self.contents[node_id][1]["SKILL.md"]

    @override
    def materialize(
        self, node_id: str, destination: Path, *, readonly: bool = False
    ) -> Path:
        manifest, files = self.contents[node_id]
        destination.mkdir()
        for entry in manifest.entries:
            path = destination / entry.relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(entry, PackageDirectory):
                path.mkdir(exist_ok=True)
            elif isinstance(entry, PackageSymlink):
                path.symlink_to(entry.link_target)
            else:
                path.write_bytes(files[str(entry.relative_path)])
                path.chmod(entry.mode)
        _set_permissions(destination, manifest, readonly=readonly)
        return destination


def freeze_current(store: SnapshotStore, repo_id: str) -> FrozenCurrentBank:
    with writer_lock(store.root):
        snapshot = store.load()
        view = MethodPolicy("no_evolution_relation").visible(snapshot.graph, repo_id)
        return freeze_packages(snapshot, view.node_ids)


def freeze_packages(
    snapshot: BankSnapshot, node_ids: Iterable[str]
) -> FrozenCurrentBank:
    contents = {}
    for node_id in node_ids:
        manifest = snapshot.package(node_id)
        files = {}
        root = snapshot.packages.root / manifest.package_digest / "content"
        for entry in manifest.entries:
            if isinstance(entry, PackageFile):
                data = (root / entry.relative_path).read_bytes()
                if (
                    digest(data) != entry.content_digest
                    or len(data) != entry.byte_count
                ):
                    raise ValueError("Skill changed while freezing a knowledge view")
                files[str(entry.relative_path)] = data
        contents[node_id] = manifest, files
    return FrozenCurrentBank(
        snapshot.graph, snapshot.manifest, snapshot.packages, contents
    )
