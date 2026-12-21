import hashlib
import os
import re
import stat
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Self

import yaml
from pydantic import StringConstraints, model_validator

from evograph.domain.base import (
    ContractModel,
    Identifier,
    RelativePath,
    RepositoryId,
    SchemaVersion,
    Sha256,
)
from evograph.domain.skill import (
    PackageDirectory,
    PackageEntry,
    PackageFile,
    PackageSymlink,
    SkillPackage,
    VersionNodeId,
)
from evograph.graph import validate_selection
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.knowledge.packages import inspect_frontmatter
from evograph.knowledge.contracts import KnowledgeSnapshot
from evograph.methods.policy import MethodPolicy, MethodVariant

NativeSkillName = Annotated[
    str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
]


class ProjectedSkill(ContractModel):
    node_id: VersionNodeId
    skill_id: Identifier
    alias: NativeSkillName
    invocation_name: str
    package_directory: RelativePath
    canonical_package_digest: Sha256
    projection_package_digest: Sha256
    entries: tuple[PackageEntry, ...]

    @model_validator(mode="after")
    def validate_package(self) -> Self:
        if self.node_id.rpartition("@")[0] != self.skill_id:
            raise ValueError("projected node must identify its canonical Skill")
        if self.package_directory != PurePosixPath("skills") / self.alias:
            raise ValueError("projected package directory must match its native alias")
        SkillPackage(
            package_digest=self.projection_package_digest, entries=self.entries
        )
        if self.projection_package_digest != _projection_digest(self.entries):
            raise ValueError("projection digest does not match its declared entries")
        return self


class ProjectionManifest(ContractModel):
    schema_version: SchemaVersion = "1"
    snapshot_id: Identifier
    repo_id: RepositoryId
    plugin_namespace: NativeSkillName | None = None
    selected_node_ids: tuple[VersionNodeId, ...]
    packages: tuple[ProjectedSkill, ...]

    @property
    def plugin_metadata(self) -> dict[str, str] | None:
        if self.plugin_namespace is None:
            return None
        return {"name": self.plugin_namespace, "version": "1.0.0"}

    @model_validator(mode="after")
    def exact_selection_and_aliases(self) -> Self:
        if (
            tuple(package.node_id for package in self.packages)
            != self.selected_node_ids
        ):
            raise ValueError(
                "native projection must contain the exact selected versions"
            )
        for field in ("node_id", "alias", "invocation_name", "package_directory"):
            values = [getattr(package, field) for package in self.packages]
            if len(values) != len(set(values)):
                raise ValueError(f"native projection has duplicate {field}")
        for package in self.packages:
            expected = (
                f"{self.plugin_namespace}:{package.alias}"
                if self.plugin_namespace
                else package.alias
            )
            if package.invocation_name != expected:
                raise ValueError("invocation name must match the native registration")
        return self


@dataclass(frozen=True)
class ProjectionBundle:
    root: Path
    manifest: ProjectionManifest

    def verify(self) -> None:
        verify_projection(self.root, self.manifest)


def native_alias(name: str, node_id: str) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:35].rstrip("-")
    suffix = hashlib.sha256(node_id.encode("utf-8")).hexdigest()[:20]
    return f"evg-{stem or 'skill'}-{suffix}"


def _native_names(versions, selected: tuple[str, ...]) -> dict[str, str]:
    counts = Counter(versions[node_id].routing.name for node_id in selected)
    names = {
        node_id: versions[node_id].routing.name
        for node_id in selected
        if counts[versions[node_id].routing.name] == 1
        and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", versions[node_id].routing.name)
    }
    used = set(names.values())
    for node_id in sorted(set(selected) - names.keys()):
        name = versions[node_id].routing.name
        alias = native_alias(name, node_id)
        counter = 0
        while alias in used:
            counter += 1
            alias = native_alias(name, f"{node_id}:{counter}")
        names[node_id] = alias
        used.add(alias)
    return names


def _body_bytes(content: bytes) -> bytes:
    lines = content.splitlines(keepends=True)
    if not lines or lines[0].rstrip(b"\r\n") != b"---":
        raise ValueError("canonical Skill has no frontmatter")
    for index, line in enumerate(lines[1:], start=1):
        if line.rstrip(b"\r\n") == b"---":
            return b"".join(lines[index + 1 :])
    raise ValueError("canonical Skill frontmatter has no closing delimiter")


def _projection_digest(entries: tuple[PackageEntry, ...]) -> str:
    return digest(
        {
            "format": "evograph-claude-projection-v1",
            "entries": [entry.model_dump(mode="json") for entry in entries],
        }
    )


def _inspect_projection(root: Path) -> tuple[PackageEntry, ...]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("native package must be a regular directory")
    resolved_root = root.resolve(strict=True)
    entries: list[PackageEntry] = []

    def scan(directory: Path) -> None:
        for path in sorted(directory.iterdir()):
            relative = PurePosixPath(path.relative_to(root).as_posix())
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                entry = PackageSymlink(
                    relative_path=relative, link_target=os.readlink(path)
                )
                try:
                    target = path.resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise ValueError(
                        "broken or cyclic projected package link"
                    ) from error
                if not target.is_relative_to(resolved_root):
                    raise ValueError("projected link escapes its package")
                entries.append(entry)
            elif stat.S_ISDIR(mode):
                entries.append(PackageDirectory(relative_path=relative))
                scan(path)
            elif stat.S_ISREG(mode):
                hasher = hashlib.sha256()
                count = 0
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        hasher.update(chunk)
                        count += len(chunk)
                entries.append(
                    PackageFile(
                        relative_path=relative,
                        content_digest=hasher.hexdigest(),
                        byte_count=count,
                        mode=0o755 if mode & 0o111 else 0o644,
                    )
                )
            else:
                raise ValueError("special files are not allowed in projected packages")

    scan(root)
    return tuple(sorted(entries, key=lambda entry: str(entry.relative_path)))


def verify_projection(root: Path, manifest: ProjectionManifest) -> None:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("projection root must be a regular directory")
    manifest_path = root / "projection-manifest.json"
    if manifest_path.is_symlink() or manifest_path.read_bytes() != canonical_bytes(
        manifest
    ):
        raise ValueError("projection manifest differs from Host-owned metadata")
    expected_root_names = {"skills", "projection-manifest.json"}
    if manifest.plugin_metadata is not None:
        expected_root_names.add(".claude-plugin")
        plugin_dir = root / ".claude-plugin"
        metadata_path = plugin_dir / "plugin.json"
        if (
            plugin_dir.is_symlink()
            or not plugin_dir.is_dir()
            or {path.name for path in plugin_dir.iterdir()} != {"plugin.json"}
            or metadata_path.is_symlink()
            or metadata_path.read_bytes() != canonical_bytes(manifest.plugin_metadata)
        ):
            raise ValueError("native plugin metadata differs from Host projection")
    if {path.name for path in root.iterdir()} != expected_root_names:
        raise ValueError("unexpected native plugin components in selected projection")
    skills = root / "skills"
    if skills.is_symlink() or not skills.is_dir():
        raise ValueError("projection skills directory must be a regular directory")
    if {path.name for path in skills.iterdir()} != {
        package.alias for package in manifest.packages
    }:
        raise ValueError("projection contains missing or unselected Skill directories")
    for package in manifest.packages:
        if _inspect_projection(root / package.package_directory) != package.entries:
            raise ValueError(
                f"projected package failed integrity validation: {package.node_id}"
            )


def project_selected(
    snapshot: KnowledgeSnapshot,
    *,
    repo_id: str,
    selected_node_ids: tuple[str, ...],
    destination: Path,
    max_selected: int = 5,
    plugin_namespace: str | None = "evograph",
    variant: MethodVariant = "full",
) -> ProjectionBundle:
    selected = validate_selection(
        MethodPolicy(variant).visible(snapshot.graph, repo_id),
        selected_node_ids,
        max_selected=max_selected,
    )
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("projection destination must not already exist")
    versions = {node.version.node_id: node.version for node in snapshot.graph.nodes}
    native_names = _native_names(versions, selected) if plugin_namespace is None else {}
    destination.mkdir(parents=True)
    (destination / "skills").mkdir()
    packages = []
    aliases: set[str] = set()
    for node_id in selected:
        version = versions[node_id]
        alias = (
            native_names[node_id]
            if plugin_namespace is None
            else native_alias(version.routing.name, node_id)
        )
        if alias in aliases:
            raise ValueError(
                "duplicate Skill name; Harbor registration would overwrite a selected package"
            )
        aliases.add(alias)
        relative = PurePosixPath("skills") / alias
        directory = destination / relative
        snapshot.materialize(node_id, directory)
        metadata = inspect_frontmatter(
            directory, repository_scope=MethodPolicy(variant).repository_scope
        )
        skill_file = directory / "SKILL.md"
        native = {
            "name": alias,
            "description": f"{metadata.description}\nWhen to use: {metadata.when_to_use}",
        }
        header = yaml.safe_dump(native, allow_unicode=True, sort_keys=False).encode(
            "utf-8"
        )
        if plugin_namespace is not None or alias != metadata.name:
            skill_file.write_bytes(
                b"---\n" + header + b"---\n" + _body_bytes(skill_file.read_bytes())
            )
        entries = _inspect_projection(directory)
        packages.append(
            ProjectedSkill(
                node_id=node_id,
                skill_id=version.skill_id,
                alias=alias,
                invocation_name=f"{plugin_namespace}:{alias}"
                if plugin_namespace
                else alias,
                package_directory=relative,
                canonical_package_digest=version.package_digest,
                projection_package_digest=_projection_digest(entries),
                entries=entries,
            )
        )
    manifest = ProjectionManifest(
        snapshot_id=snapshot.graph.snapshot_id,
        repo_id=repo_id,
        plugin_namespace=plugin_namespace,
        selected_node_ids=selected,
        packages=tuple(packages),
    )
    if manifest.plugin_metadata is not None:
        (destination / ".claude-plugin").mkdir()
        atomic_write(
            destination / ".claude-plugin/plugin.json",
            canonical_bytes(manifest.plugin_metadata),
        )
    atomic_write(destination / "projection-manifest.json", canonical_bytes(manifest))
    bundle = ProjectionBundle(destination.absolute(), manifest)
    bundle.verify()
    return bundle
