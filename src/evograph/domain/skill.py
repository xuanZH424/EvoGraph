from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, model_validator

from evograph.domain.base import (
    ContractModel,
    Identifier,
    NonEmptyStr,
    RelativePath,
    RepositoryId,
    SchemaVersion,
    Sha256,
)

SkillScope = Literal["general"] | RepositoryId
VersionNumber = Annotated[int, Field(strict=True, ge=1)]
FileMode = Annotated[int, Field(strict=True, ge=0, le=0o7777)]


def _version_node_id(value: str) -> str:
    skill_id, separator, number = value.rpartition("@")
    if (
        not separator
        or not skill_id
        or not number.isascii()
        or not number.isdecimal()
        or int(number) < 1
        or str(int(number)) != number
    ):
        raise ValueError(
            "version references must have the form skill_id@positive_version"
        )
    return value


VersionNodeId = Annotated[Identifier, AfterValidator(_version_node_id)]


class RoutingDescription(ContractModel):
    name: NonEmptyStr
    description: NonEmptyStr
    when_to_use: NonEmptyStr


class SkillFrontmatter(RoutingDescription):
    """Authorable metadata; native-interface conversion belongs to a later phase."""

    scope: SkillScope


class UnscopedSkillIdentity(ContractModel):
    scope: None = None
    skill_id: Identifier
    objective: NonEmptyStr
    created_commit_id: Identifier


class SkillIdentity(UnscopedSkillIdentity):
    scope: SkillScope


class UnscopedSkillFrontmatter(RoutingDescription):
    """The scope ablation has no scope field, including in its schema."""


AnySkillIdentity = SkillIdentity | UnscopedSkillIdentity
AnySkillFrontmatter = SkillFrontmatter | UnscopedSkillFrontmatter


def scope_fields(
    value: AnySkillIdentity | AnySkillFrontmatter | "AnySkillVersion",
) -> dict[str, str]:
    return (
        {"scope": value.scope}
        if isinstance(value, (SkillIdentity, SkillFrontmatter, SkillVersion))
        else {}
    )


def scope_key(
    value: AnySkillIdentity | AnySkillFrontmatter | "AnySkillVersion",
) -> str | None:
    return scope_fields(value).get("scope")


class PackageFile(ContractModel):
    kind: Literal["file"] = "file"
    relative_path: RelativePath
    content_digest: Sha256
    byte_count: Annotated[int, Field(strict=True, ge=0)]
    mode: FileMode


class PackageSymlink(ContractModel):
    kind: Literal["symlink"] = "symlink"
    relative_path: RelativePath
    link_target: Annotated[str, Field(min_length=1)]

    @model_validator(mode="after")
    def target_stays_in_package(self) -> Self:
        target = PurePosixPath(self.link_target)
        if (
            target.is_absolute()
            or "\\" in self.link_target
            or "\x00" in self.link_target
        ):
            raise ValueError("package links must use relative POSIX targets")
        parts = list(self.relative_path.parent.parts)
        for part in target.parts:
            if part == "..":
                if not parts:
                    raise ValueError("package link escapes the package")
                parts.pop()
            elif part != ".":
                parts.append(part)
        return self


class PackageDirectory(ContractModel):
    """An explicit directory, including empty directories, in a complete package."""

    kind: Literal["directory"] = "directory"
    relative_path: RelativePath


PackageEntry = Annotated[
    PackageFile | PackageSymlink | PackageDirectory, Field(discriminator="kind")
]


class SkillPackage(ContractModel):
    """Declared complete package tree; digest verification is not performed here."""

    schema_version: SchemaVersion = "1"
    package_digest: Sha256
    entries: tuple[PackageEntry, ...]

    @model_validator(mode="after")
    def validate_manifest(self) -> Self:
        paths = [entry.relative_path for entry in self.entries]
        if len(paths) != len(set(paths)):
            raise ValueError("package paths must be unique")
        if not any(
            isinstance(entry, PackageFile)
            and entry.relative_path == PurePosixPath("SKILL.md")
            for entry in self.entries
        ):
            raise ValueError("a package requires a regular SKILL.md file")
        nondirectory_paths = {
            entry.relative_path
            for entry in self.entries
            if not isinstance(entry, PackageDirectory)
        }
        for path in paths:
            if any(parent in nondirectory_paths for parent in path.parents):
                raise ValueError("a package entry cannot also be a parent directory")
        return self


class UnscopedSkillVersion(ContractModel):
    scope: None = None
    node_id: VersionNodeId
    skill_id: Identifier
    version_no: VersionNumber
    package_digest: Sha256
    routing: RoutingDescription
    created_commit_id: Identifier
    origin: Literal["seed", "maintenance", "consolidation"]

    @model_validator(mode="after")
    def exact_version_identity(self) -> Self:
        if self.node_id != f"{self.skill_id}@{self.version_no}":
            raise ValueError("node_id must identify the exact skill_id@version_no")
        return self


class SkillVersion(UnscopedSkillVersion):
    scope: SkillScope


AnySkillVersion = SkillVersion | UnscopedSkillVersion
