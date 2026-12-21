from pathlib import Path, PurePosixPath

from pydantic import TypeAdapter

from evograph.domain.base import Identifier
from evograph.domain.skill import scope_key
from evograph.domain.operations import BankDelta, PackageDelta
from evograph.knowledge.io import digest
from evograph.knowledge.packages import PackageStore, inspect_frontmatter
from evograph.knowledge.workspace import MaintenanceWorkspace, workspace_metadata

_identifier: TypeAdapter[str] = TypeAdapter(Identifier)


def _directories(path: Path) -> dict[str, Path]:
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"workspace directory is missing or replaced: {path.name}")
    found = {}
    for child in path.iterdir():
        if child.is_symlink() or not child.is_dir():
            raise ValueError("bank entries must be actual package directories")
        _identifier.validate_python(child.name)
        found[child.name] = child
    return found


def diff_workspace(
    packages: PackageStore,
    workspace: MaintenanceWorkspace,
) -> BankDelta:
    root, manifest = workspace.root, workspace.manifest
    if root.is_symlink() or not root.is_dir():
        raise ValueError("workspace root has been replaced")
    allowed = {
        "context.json",
        "graph.json",
        "input",
        "history",
        "output",
    }
    if any(child.name not in allowed for child in root.iterdir()):
        raise ValueError("unexpected entry outside the editor output area")
    if manifest.variant == "no_evolution_relation" and (root / "graph.json").exists():
        raise ValueError("flat authoring workspace cannot contain graph metadata")
    for name, expected in workspace_metadata(manifest).items():
        path = root / name
        if path.is_symlink() or path.read_bytes() != expected:
            raise ValueError(f"read-only workspace metadata changed: {name}")
    baseline = {entry.skill_id: entry for entry in manifest.editable}
    for name, entries in (
        ("input", {entry.skill_id: entry for entry in manifest.editable}),
        ("history", {entry.node_id: entry for entry in manifest.history}),
    ):
        directories = _directories(root / name)
        if set(directories) != set(entries):
            raise ValueError(f"read-only {name} package set changed")
        for key, entry in entries.items():
            if (
                packages.inspect(directories[key]).package_digest
                != entry.package_digest
            ):
                raise ValueError(f"read-only {name} package changed: {key}")
    output = _directories(root / "output")
    if not set(baseline) <= set(output):
        raise ValueError("ordinary maintenance cannot delete baseline packages")
    nodes = {node.version.node_id: node for node in manifest.graph.nodes}
    deltas = []
    for key, path in sorted(output.items()):
        after = packages.inspect(path)
        metadata = inspect_frontmatter(path, repository_scope=packages.repository_scope)
        if (manifest.variant != "no_repository_scope") != packages.repository_scope:
            raise ValueError("workspace and bank scope contracts differ")
        previous = baseline.get(key)
        before = packages.inspect(root / "input" / key) if previous else None
        before_entries = (
            {str(entry.relative_path): entry for entry in before.entries}
            if before
            else {}
        )
        after_entries = {str(entry.relative_path): entry for entry in after.entries}
        changed = tuple(
            sorted(
                path
                for path in set(before_entries) | set(after_entries)
                if before_entries.get(path) != after_entries.get(path)
            )
        )
        action = (
            "create" if previous is None else ("update" if changed else "unchanged")
        )
        if previous is not None:
            if scope_key(metadata) != scope_key(nodes[previous.node_id].version):
                raise ValueError("Update cannot change the stable skill scope")
        elif packages.repository_scope and scope_key(metadata) not in (
            "general",
            manifest.repo_id,
        ):
            raise ValueError(
                "Create scope must be general or the current task repository"
            )
        deltas.append(
            PackageDelta(
                package_key=key,
                action=action,
                base_node_id=previous.node_id if previous else None,
                before_digest=previous.package_digest if previous else None,
                after_digest=after.package_digest,
                changed_paths=tuple(PurePosixPath(p) for p in changed),
            )
        )
    payload = {
        "workspace_id": manifest.workspace_id,
        "base_snapshot_id": manifest.base_snapshot_id,
        "packages": [item.model_dump(mode="json") for item in deltas],
    }
    return BankDelta(
        delta_id="delta-" + digest(payload),
        workspace_id=manifest.workspace_id,
        base_snapshot_id=manifest.base_snapshot_id,
        packages=tuple(deltas),
    )
