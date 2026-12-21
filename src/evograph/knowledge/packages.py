import errno
import hashlib
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, override

import yaml
from pydantic import TypeAdapter
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode

from evograph.domain.base import Sha256
from evograph.domain.skill import (
    PackageDirectory,
    PackageEntry,
    PackageFile,
    PackageSymlink,
    SkillFrontmatter,
    UnscopedSkillFrontmatter,
    AnySkillFrontmatter,
    AnySkillVersion,
    scope_key,
    SkillPackage,
)
from evograph.knowledge.io import durable_mkdir


def validate_version_metadata(
    version: AnySkillVersion, metadata: AnySkillFrontmatter
) -> None:
    if (
        scope_key(metadata) != scope_key(version)
        or metadata.name != version.routing.name
        or metadata.description != version.routing.description
        or metadata.when_to_use != version.routing.when_to_use
    ):
        raise ValueError("version routing/scope does not match its actual package")


class _FrontmatterLoader(yaml.SafeLoader):
    @override
    def construct_mapping(
        self, node: MappingNode, deep: bool = False
    ) -> dict[str, Any]:
        self.flatten_mapping(node)
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ConstructorError(
                    None,
                    None,
                    "frontmatter requires unique string keys",
                    key_node.start_mark,
                )
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def inspect_frontmatter(
    source: Path, *, repository_scope: bool = True
) -> AnySkillFrontmatter:
    skill_file = source / "SKILL.md"
    if skill_file.is_symlink() or not skill_file.is_file():
        raise ValueError("a package requires a regular SKILL.md file")
    lines = skill_file.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != "---":
        raise ValueError("SKILL.md must start with YAML frontmatter")
    try:
        end = lines.index("---", 1)
    except ValueError as error:
        raise ValueError("SKILL.md frontmatter has no closing delimiter") from error
    try:
        payload = yaml.load("\n".join(lines[1:end]), Loader=_FrontmatterLoader)
    except yaml.YAMLError as error:
        raise ValueError(f"invalid SKILL.md frontmatter: {error}") from error
    if not isinstance(payload, dict):
        raise ValueError("SKILL.md frontmatter must be a mapping")  # noqa: TRY004
    if not repository_scope:
        payload.pop("scope", None)
    model = SkillFrontmatter if repository_scope else UnscopedSkillFrontmatter
    return model.model_validate(payload)


def without_repository_scope(content: bytes) -> bytes:
    lines = content.splitlines(keepends=True)
    if not lines or lines[0].rstrip(b"\r\n") != b"---":
        raise ValueError("SKILL.md must start with YAML frontmatter")
    end = next(
        (i for i in range(1, len(lines)) if lines[i].rstrip(b"\r\n") == b"---"),
        None,
    )
    if end is None:
        raise ValueError("SKILL.md frontmatter has no closing delimiter")
    header = b"".join(lines[1:end]).decode("utf-8")
    payload = yaml.load(header, Loader=_FrontmatterLoader)
    if not isinstance(payload, dict):
        raise ValueError("SKILL.md frontmatter must be a mapping")
    has_scope = "scope" in payload
    payload.pop("scope", None)
    UnscopedSkillFrontmatter.model_validate(payload)
    if not has_scope:
        return content
    node = yaml.compose(header, Loader=_FrontmatterLoader)
    if (
        isinstance(node, MappingNode)
        and not node.flow_style
        and "&" not in header
        and "*" not in header
    ):
        for key, value in node.value:
            if key.value == "scope" and key.start_mark.column == 0:
                start = key.start_mark.index
                stop = value.end_mark.index
                if value.end_mark.column != 0:
                    while stop < len(header) and header[stop] != "\n":
                        stop += 1
                    stop = min(stop + 1, len(header))
                header = header[:start] + header[stop:]
                return lines[0] + header.encode("utf-8") + b"".join(lines[end:])
    header = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
    return lines[0] + header.encode("utf-8") + b"".join(lines[end:])


def _digest(entries: tuple[PackageEntry, ...]) -> str:
    payload = {
        "format": "evograph-package-v1",
        "entries": [entry.model_dump(mode="json") for entry in entries],
    }
    encoded = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _file_digest(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    byte_count = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            byte_count += len(chunk)
            digest.update(chunk)
    return digest.hexdigest(), byte_count


def _validate_links(root: Path, entries: tuple[PackageEntry, ...]) -> None:
    directory_edges: dict[Path, set[Path]] = {root: set()}
    for entry in entries:
        path = root / entry.relative_path
        if isinstance(entry, PackageDirectory):
            directory_edges.setdefault(path, set())
            directory_edges.setdefault(path.parent, set()).add(path)
        elif isinstance(entry, PackageSymlink):
            try:
                target = path.resolve(strict=True)
            except (OSError, RuntimeError) as error:
                raise ValueError(
                    f"broken or cyclic package link: {entry.relative_path}"
                ) from error
            if not target.is_relative_to(root):
                raise ValueError(f"package link escapes the package: {path}")
            if target.is_dir():
                directory_edges.setdefault(path.parent, set()).add(target)

    visited: set[Path] = set()
    active: set[Path] = set()

    def visit(directory: Path) -> None:
        if directory in active:
            raise ValueError("package links create a directory cycle")
        if directory in visited:
            return
        active.add(directory)
        for target in directory_edges.get(directory, set()):
            visit(target)
        active.remove(directory)
        visited.add(directory)

    visit(root)


def _inspect(source: Path, *, repository_scope: bool = True) -> SkillPackage:
    if source.is_symlink() or not source.is_dir():
        raise ValueError("package source must be a regular directory")
    root = source.resolve(strict=True)
    inspect_frontmatter(root, repository_scope=repository_scope)
    entries: list[PackageEntry] = []

    def scan(directory: Path) -> None:
        for path in sorted(directory.iterdir()):
            relative = PurePosixPath(path.relative_to(root).as_posix())
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                entries.append(
                    PackageSymlink(
                        relative_path=relative, link_target=os.readlink(path)
                    )
                )
            elif stat.S_ISDIR(mode):
                entries.append(PackageDirectory(relative_path=relative))
                scan(path)
            elif stat.S_ISREG(mode):
                content_digest, byte_count = _file_digest(path)
                entries.append(
                    PackageFile(
                        relative_path=relative,
                        content_digest=content_digest,
                        byte_count=byte_count,
                        mode=0o755 if mode & 0o111 else 0o644,
                    )
                )
            else:
                raise ValueError(
                    f"special files are not allowed in packages: {relative}"
                )

    scan(root)
    ordered = tuple(sorted(entries, key=lambda entry: str(entry.relative_path)))
    _validate_links(root, ordered)
    return SkillPackage(package_digest=_digest(ordered), entries=ordered)


def _copy_tree(source: Path, destination: Path, manifest: SkillPackage) -> None:
    destination.mkdir()
    for entry in manifest.entries:
        target = destination / entry.relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(entry, PackageDirectory):
            target.mkdir(exist_ok=True)
        elif isinstance(entry, PackageSymlink):
            target.symlink_to(entry.link_target)
        else:
            shutil.copyfile(source / entry.relative_path, target, follow_symlinks=False)
            if target.is_symlink():
                raise ValueError("package source changed while it was being copied")
            target.chmod(entry.mode)


def _set_permissions(root: Path, manifest: SkillPackage, *, readonly: bool) -> None:
    for entry in manifest.entries:
        path = root / entry.relative_path
        if isinstance(entry, PackageFile):
            path.chmod(entry.mode & ~0o222 if readonly else entry.mode)
    directories = [
        root / entry.relative_path
        for entry in manifest.entries
        if isinstance(entry, PackageDirectory)
    ]
    for path in reversed(directories):
        path.chmod(0o555 if readonly else 0o755)
    root.chmod(0o555 if readonly else 0o755)


def _remove_tree(root: Path) -> None:
    if not root.exists():
        return
    for directory, _, _ in os.walk(root, followlinks=False):
        Path(directory).chmod(0o755)
    shutil.rmtree(root)


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class PackageStore:
    def __init__(self, root: Path, *, repository_scope: bool = True):
        self.repository_scope = repository_scope
        self.root = root.resolve()
        durable_mkdir(self.root)

    def inspect(self, source: Path) -> SkillPackage:
        return _inspect(source, repository_scope=self.repository_scope)

    def ingest(self, source: Path) -> SkillPackage:
        manifest = self.inspect(source)
        if not self.repository_scope:
            original = (source / "SKILL.md").read_bytes()
            normalized = without_repository_scope(original)
            if normalized != original:
                staging = Path(tempfile.mkdtemp(prefix=".unscoped-", dir=self.root))
                try:
                    content = staging / "content"
                    _copy_tree(source, content, manifest)
                    if self.inspect(content) != manifest:
                        raise ValueError(
                            "package source changed while it was being copied"
                        )
                    (content / "SKILL.md").write_bytes(normalized)
                    return self.ingest(content)
                finally:
                    _remove_tree(staging)
        object_path = self.root / manifest.package_digest
        if object_path.exists() or object_path.is_symlink():
            return self.load(manifest.package_digest)
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=self.root))
        try:
            content = staging / "content"
            _copy_tree(source, content, manifest)
            if self.inspect(content) != manifest:
                raise ValueError("package source changed while it was being copied")
            manifest_path = staging / "manifest.json"
            manifest_path.write_text(
                manifest.model_dump_json(indent=2), encoding="utf-8"
            )
            _set_permissions(content, manifest, readonly=True)
            manifest_path.chmod(0o444)
            staging.chmod(0o555)
            for entry in manifest.entries:
                if isinstance(entry, PackageFile):
                    with (content / entry.relative_path).open("rb") as stream:
                        os.fsync(stream.fileno())
            with manifest_path.open("rb") as stream:
                os.fsync(stream.fileno())
            for entry in reversed(manifest.entries):
                if isinstance(entry, PackageDirectory):
                    _sync_directory(content / entry.relative_path)
            _sync_directory(content)
            _sync_directory(staging)
            try:
                staging.rename(object_path)
            except OSError as error:
                if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
                return self.load(manifest.package_digest)
            _sync_directory(self.root)
            return manifest
        finally:
            _remove_tree(staging)

    def load(
        self, digest: str, *, expected_version: AnySkillVersion | None = None
    ) -> SkillPackage:
        checked_digest = TypeAdapter(Sha256).validate_python(digest)
        if (
            expected_version is not None
            and expected_version.package_digest != checked_digest
        ):
            raise ValueError("version package digest differs from requested package")
        object_path = self.root / checked_digest
        manifest_path = object_path / "manifest.json"
        content = object_path / "content"
        if (
            object_path.is_symlink()
            or manifest_path.is_symlink()
            or content.is_symlink()
        ):
            raise ValueError("package object paths must not be symlinks")
        manifest = SkillPackage.model_validate_json(
            manifest_path.read_text(encoding="utf-8")
        )
        actual = self.inspect(content)
        if manifest.package_digest != checked_digest or actual != manifest:
            raise ValueError(f"package object failed integrity validation: {digest}")
        if expected_version is not None:
            validate_version_metadata(
                expected_version,
                inspect_frontmatter(content, repository_scope=self.repository_scope),
            )
        return manifest

    def materialize(
        self,
        digest: str,
        dest: Path,
        readonly: bool = False,
        *,
        expected_version: AnySkillVersion | None = None,
    ) -> Path:
        manifest = self.load(digest, expected_version=expected_version)
        if dest.exists() or dest.is_symlink():
            raise FileExistsError(f"materialization destination already exists: {dest}")
        if not dest.parent.is_dir():
            raise FileNotFoundError(
                f"materialization parent does not exist: {dest.parent}"
            )
        staging = Path(tempfile.mkdtemp(prefix=".materializing-", dir=dest.parent))
        try:
            content = staging / "content"
            _copy_tree(self.root / digest / "content", content, manifest)
            if self.inspect(content) != manifest:
                raise ValueError("stored package changed during materialization")
            dest.mkdir()
            try:
                for path in content.iterdir():
                    path.rename(dest / path.name)
                _set_permissions(dest, manifest, readonly=readonly)
            except BaseException:
                _remove_tree(dest)
                raise
            return dest
        finally:
            _remove_tree(staging)

    def frontmatter(self, digest: str) -> AnySkillFrontmatter:
        self.load(digest)
        return inspect_frontmatter(
            self.root / digest / "content", repository_scope=self.repository_scope
        )
