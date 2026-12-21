from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from evograph.knowledge.io import atomic_write, digest, sync_directory

if TYPE_CHECKING:
    from evograph.knowledge.snapshots import BankSnapshot, SnapshotStore


def _json(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def publish_catalog(
    store: SnapshotStore, snapshot: BankSnapshot, *, destination: Path
) -> None:
    destination.mkdir()
    (destination / "active").mkdir()
    if store.retains_history:
        (destination / "history").mkdir()
    active, historical = [], []
    paths: set[Path] = set()
    for node in sorted(snapshot.graph.nodes, key=lambda item: item.version.node_id):
        version = node.version
        identity = "skill-" + digest(version.skill_id.encode())
        relative = (
            Path("active") / identity
            if node.activity == "active"
            else Path("history") / identity / str(version.version_no)
        )
        if relative in paths:
            raise ValueError("catalog has duplicate identity paths")
        paths.add(relative)
        link = destination / relative
        link.parent.mkdir(parents=True, exist_ok=True)
        source = snapshot.packages.root / version.package_digest / "content"
        if not source.is_dir() or source.is_symlink():
            raise ValueError("catalog package content is unavailable")
        link.symlink_to(os.path.relpath(source, link.parent))
        item: dict[str, Any] = {
            "name": version.routing.name,
            "description": version.routing.description,
            "skill_id": version.skill_id,
            "path": relative.as_posix(),
            "package_digest": version.package_digest,
        }
        if getattr(version, "scope", None) is not None:
            item["repo"] = None if version.scope == "general" else version.scope
        if store.retains_history:
            item.update(node_id=version.node_id, version=version.version_no)
        (active if node.activity == "active" else historical).append(item)
    atomic_write(
        destination / "skills.json",
        _json(
            {
                "snapshot_id": snapshot.graph.snapshot_id,
                "active": active,
                **({"historical": historical} if store.retains_history else {}),
            }
        ),
    )
    if store.retains_history:
        atomic_write(
            destination / "graph.json", _json(snapshot.graph.model_dump(mode="json"))
        )
    atomic_write(
        destination / "publication.json",
        _json(
            {
                "snapshot_id": snapshot.graph.snapshot_id,
                "format": "evograph-readable-bank-v2",
            }
        ),
    )
    for path in sorted(
        destination.rglob("*"), key=lambda item: len(item.parts), reverse=True
    ):
        if path.is_dir() and not path.is_symlink():
            sync_directory(path)
    sync_directory(destination)


def refresh_catalog(root: Path) -> str:
    from evograph.knowledge.bank import open_bank

    return open_bank(Path(root)).audit().graph.snapshot_id
