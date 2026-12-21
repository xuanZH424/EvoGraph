from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    StringConstraints,
)


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, validate_default=True)


SchemaVersion = Literal["1"]
NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Identifier = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@+-]*$")
]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


def _canonical_repository(value: str) -> str:
    if value.endswith(".git") or value != value.lower():
        raise ValueError("repository ID must be lowercase owner/repo without .git")
    return value


RepositoryId = Annotated[
    str,
    StringConstraints(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$"
    ),
    AfterValidator(_canonical_repository),
]


def _posix_path(value: object, *, absolute: bool) -> PurePosixPath:
    if not isinstance(value, (str, PurePosixPath)):
        raise ValueError("expected a POSIX path string")  # noqa: TRY004
    raw = str(value)
    if not raw or "\\" in raw or "\x00" in raw:
        raise ValueError("path must be nonempty and use POSIX separators")
    if any(part in (".", "..") for part in raw.split("/")):
        raise ValueError("path must not contain dot or parent traversal segments")
    path = PurePosixPath(raw)
    if path.is_absolute() != absolute or raw.startswith("//"):
        raise ValueError(
            "expected an absolute path" if absolute else "expected a relative path"
        )
    if not absolute and (path == PurePosixPath(".") or ":" in path.parts[0]):
        raise ValueError("expected a nonempty relative POSIX path, not a drive path")
    return path


def environment_path(value: object) -> PurePosixPath:
    return _posix_path(value, absolute=True)


def relative_path(value: object) -> PurePosixPath:
    return _posix_path(value, absolute=False)


def _environment_path_input(value: object) -> str:
    return str(environment_path(value))


def _relative_path_input(value: object) -> str:
    return str(relative_path(value))


EnvironmentPath = Annotated[PurePosixPath, BeforeValidator(_environment_path_input)]
RelativePath = Annotated[PurePosixPath, BeforeValidator(_relative_path_input)]
