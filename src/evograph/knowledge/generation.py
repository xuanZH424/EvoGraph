from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from evograph.domain.base import relative_path

from evograph.knowledge.errors import KnowledgeIntegrityError, PublicationConflict
from evograph.knowledge.io import (
    atomic_write,
    canonical_bytes,
    digest,
    durable_mkdir,
    sync_directory,
    writer_lock,
)

if TYPE_CHECKING:
    from evograph.knowledge.snapshots import BankSnapshot, SnapshotStore

FORMATS = {"evograph-history-v2", "evograph-current-v2"}
_initializations = threading.local()


@contextmanager
def initializing_bank(root: Path):
    root = root.resolve()
    with writer_lock(root):
        active = getattr(_initializations, "roots", None)
        if active is None:
            active = _initializations.roots = {}
        if root in active:
            yield
            return
        if current_generation(root) is not None:
            raise ValueError("bank import cannot reset an initialized bank")
        token = uuid4().hex
        atomic_write(
            root / ".initialization.json",
            canonical_bytes({"phase": "preparing", "token": token}),
        )
        active[root] = token
        try:
            yield
        finally:
            del active[root]


@dataclass(frozen=True)
class LocalGeneration:
    identifier: str
    directory: Path
    payload: dict[str, Any]


def _catalog_digest(directory: Path) -> str:
    if not directory.is_dir() or directory.is_symlink():
        raise KnowledgeIntegrityError("publication catalog is unavailable")
    files, links, directories = {}, {}, []
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        if path.is_symlink():
            links[relative] = path.readlink().as_posix()
        elif path.is_dir():
            directories.append(relative)
        elif path.is_file():
            files[relative] = digest(path.read_bytes())
        else:
            raise KnowledgeIntegrityError("invalid publication catalog entry")
    if (
        not {"skills.json", "publication.json"} <= files.keys()
        or "active" not in directories
    ):
        raise KnowledgeIntegrityError("publication catalog is incomplete")
    return digest({"files": files, "links": links, "directories": directories})


def verify_readable_catalog(root: Path, generation: LocalGeneration) -> None:
    from evograph.knowledge.packages import PackageStore

    directory = generation.directory / "catalog"
    try:
        skills = json.loads((directory / "skills.json").read_bytes())
        publication = json.loads((directory / "publication.json").read_bytes())
        revision = generation.payload["head"]["snapshot_id"]
        if skills["snapshot_id"] != revision or publication["snapshot_id"] != revision:
            raise KnowledgeIntegrityError(
                "catalog and publication identify different knowledge views"
            )
        entries = [*skills["active"], *skills.get("historical", [])]
        historical = generation.payload["format"] == "evograph-history-v2"
        graph = None
        if historical:
            graph = json.loads((directory / "graph.json").read_bytes())
            if graph["snapshot_id"] != revision or len(entries) != len(graph["nodes"]):
                raise KnowledgeIntegrityError("catalog does not cover its graph view")
            expected = {
                node["version"]["node_id"]: node["version"]["package_digest"]
                for node in graph["nodes"]
            }
            actual = {entry["node_id"]: entry["package_digest"] for entry in entries}
        else:
            if "historical" in skills or (directory / "graph.json").exists():
                raise KnowledgeIntegrityError("current-only catalog exposes history")
            expected = {
                skill["skill_id"]: skill["package_digest"]
                for skill in generation.payload["current"]["skills"]
            }
            actual = {entry["skill_id"]: entry["package_digest"] for entry in entries}
        if actual != expected or len(actual) != len(entries):
            raise KnowledgeIntegrityError(
                "catalog package mapping disagrees with knowledge"
            )
        packages = PackageStore(
            root / "packages", repository_scope=generation.payload["repository_scope"]
        )
        checked: set[str] = set()
        links: set[str] = set()
        for entry in entries:
            relative = relative_path(entry["path"])
            path = directory / relative
            expected_content = root / "packages" / entry["package_digest"] / "content"
            if not path.is_symlink() or path.resolve() != expected_content.resolve():
                raise KnowledgeIntegrityError(
                    "catalog package link disagrees with its content identity"
                )
            links.add(relative.as_posix())
            if entry["package_digest"] not in checked:
                packages.load(entry["package_digest"])
                checked.add(entry["package_digest"])
        if links != {
            path.relative_to(directory).as_posix()
            for path in directory.rglob("*")
            if path.is_symlink()
        }:
            raise KnowledgeIntegrityError("catalog has an unindexed package link")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, KnowledgeIntegrityError):
            raise
        raise KnowledgeIntegrityError(
            "publication view or package failed integrity validation"
        ) from exc


def _directory(root: Path, identifier: str) -> Path:
    suffix = identifier.removeprefix("generation-")
    if (
        not identifier.startswith("generation-")
        or len(suffix) != 64
        or any(c not in "0123456789abcdef" for c in suffix)
    ):
        raise KnowledgeIntegrityError("invalid local publication identity")
    return root / "generations" / identifier


def load_generation(root: Path, identifier: str) -> LocalGeneration:
    directory = _directory(root, identifier)
    path = directory / "state.json"
    if directory.is_symlink() or path.is_symlink():
        raise KnowledgeIntegrityError("publication metadata cannot be a symlink")
    try:
        payload = json.loads(path.read_bytes())
        if not isinstance(payload, dict) or payload.get("format") not in FORMATS:
            raise KnowledgeIntegrityError("unrecognized publication state")
        if not isinstance(payload.get("repository_scope"), bool):
            raise KnowledgeIntegrityError("publication must identify its scope schema")
        if identifier != "generation-" + digest(payload):
            raise KnowledgeIntegrityError("publication state digest mismatch")
        if payload["catalog_digest"] != _catalog_digest(directory / "catalog"):
            raise KnowledgeIntegrityError("publication catalog digest mismatch")
        receipts = payload["receipts"]
        if not isinstance(receipts, list):
            raise KnowledgeIntegrityError("publication receipts must be ordered")
        operations, publications = set(), set()
        revision = payload["initial_revision"]
        for receipt in receipts:
            operation = digest(receipt["operation"])
            publication = receipt["publication_id"]
            if operation in operations or publication in publications:
                raise KnowledgeIntegrityError("duplicate publication operation")
            if receipt["commit"]["base_snapshot_id"] != revision:
                raise KnowledgeIntegrityError("publication receipt order is broken")
            revision = receipt["commit"]["snapshot_id"]
            operations.add(operation)
            publications.add(publication)
        if payload["head"]["snapshot_id"] != revision:
            raise KnowledgeIntegrityError("publication head disagrees with receipts")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, KnowledgeIntegrityError):
            raise
        raise KnowledgeIntegrityError("invalid local publication state") from exc
    return LocalGeneration(identifier, directory, payload)


def current_generation(root: Path) -> LocalGeneration | None:
    with writer_lock(root):
        pointer = root / ".current"
        if not pointer.is_symlink():
            if pointer.exists():
                raise KnowledgeIntegrityError("current publication must be a pointer")
            if any((root / name).exists() for name in ("HEAD.json", "current.json")):
                raise KnowledgeIntegrityError("legacy bank requires an explicit import")
            initialization = root / ".initialization.json"
            if initialization.exists() or initialization.is_symlink():
                record = _initialization_record(root)
                if record["phase"] in {"preparing", "prepared"}:
                    if (
                        getattr(_initializations, "roots", {}).get(root.resolve())
                        == record["token"]
                    ):
                        return None
                    raise KnowledgeIntegrityError(
                        "first initialization was interrupted; preserve the bank for explicit recovery"
                    )
                raise KnowledgeIntegrityError(
                    "current publication is missing after publication began; commit state is unknown"
                )
            if any(
                (root / name).exists() or (root / name).is_symlink()
                for name in (
                    "generations",
                    ".catalog",
                    "transactions",
                    "publication.json",
                )
            ):
                raise KnowledgeIntegrityError(
                    "existing bank has lost its current publication; refusing reinitialization"
                )
            if any(
                directory.is_symlink()
                or (directory.exists() and any(directory.iterdir()))
                for directory in (root / "packages", root / "snapshots")
            ):
                raise KnowledgeIntegrityError(
                    "unpublished bank contains seed data without initialization authority"
                )
            return None
        target = pointer.readlink()
        if target.parent != Path("generations"):
            raise KnowledgeIntegrityError("current publication escapes its bank")
        return load_generation(root, target.name)


def _initialization_record(root: Path) -> dict[str, Any]:
    path = root / ".initialization.json"
    try:
        if path.is_symlink():
            raise KnowledgeIntegrityError("initialization record cannot be a symlink")
        record = json.loads(path.read_bytes())
        if (
            not isinstance(record, dict)
            or record.get("phase") not in {"preparing", "prepared", "publishing"}
            or not isinstance(record.get("token"), str)
        ):
            raise KnowledgeIntegrityError("invalid initialization record")
        return record
    except (OSError, ValueError) as exc:
        if isinstance(exc, KnowledgeIntegrityError):
            raise
        raise KnowledgeIntegrityError("invalid initialization record") from exc


def _catalog_aliases(root: Path, *, history: bool) -> None:
    aliases = {".catalog": ".current/catalog"}
    aliases.update(
        {
            name: ".catalog/" + name
            for name in ("active", "skills.json", "publication.json")
        }
    )
    if history:
        aliases.update({name: ".catalog/" + name for name in ("history", "graph.json")})
    for name, target in aliases.items():
        path = root / name
        if path.is_symlink():
            if path.readlink() != Path(target):
                raise ValueError(f"refusing to replace a user-owned bank path: {path}")
        elif path.exists():
            raise ValueError(f"refusing to replace a user-owned bank path: {path}")
    for name, target in aliases.items():
        path = root / name
        if not path.is_symlink():
            path.symlink_to(target)
    sync_directory(root)


def prepare_generation(
    store: SnapshotStore, payload: dict[str, Any], snapshot: BankSnapshot
) -> str:
    from evograph.knowledge.catalog import publish_catalog

    initial = current_generation(store.root) is None
    initialization = _initialization_record(store.root) if initial else None
    parent = store.root / "generations"
    durable_mkdir(parent)
    _catalog_aliases(store.root, history=store.retains_history)
    temporary = Path(tempfile.mkdtemp(prefix=".candidate-", dir=parent))
    try:
        publish_catalog(store, snapshot, destination=temporary / "catalog")
        payload = {
            **payload,
            "repository_scope": store.packages.repository_scope,
            "catalog_digest": _catalog_digest(temporary / "catalog"),
        }
        identifier = "generation-" + digest(payload)
        target = _directory(store.root, identifier)
        atomic_write(temporary / "state.json", canonical_bytes(payload))
        sync_directory(temporary)
        if not target.exists():
            temporary.rename(target)
            sync_directory(target.parent)
        prepared = load_generation(store.root, identifier)
        verify_readable_catalog(store.root, prepared)
        if initialization is not None:
            atomic_write(
                store.root / ".initialization.json",
                canonical_bytes(
                    {**initialization, "phase": "prepared", "generation": identifier}
                ),
            )
        return identifier
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def commit_generation(
    root: Path, identifier: str, *, expected_generation: str | None
) -> None:
    record = None
    if expected_generation is None:
        record = _initialization_record(root)
        if record.get("phase") != "prepared" or record.get("generation") != identifier:
            raise KnowledgeIntegrityError(
                "initial publication does not match its preparation"
            )
        if (root / ".current").exists() or (root / ".current").is_symlink():
            raise PublicationConflict("bank was already initialized")
        current = None
    else:
        current = current_generation(root)
    if (current.identifier if current else None) != expected_generation:
        raise PublicationConflict(
            "publication changed since this candidate was prepared"
        )
    target = load_generation(root, identifier)
    verify_readable_catalog(root, target)
    if record is not None:
        atomic_write(
            root / ".initialization.json",
            canonical_bytes({**record, "phase": "publishing"}),
        )
    temporary = root / (".current-" + uuid4().hex)
    try:
        temporary.symlink_to(Path("generations") / identifier)
        os.replace(temporary, root / ".current")
        sync_directory(root)
    finally:
        temporary.unlink(missing_ok=True)


def collect_generations(root: Path, retained: set[str]) -> None:
    directory = root / "generations"
    if not directory.exists():
        return
    for path in directory.iterdir():
        if path.name not in retained:
            if path.is_symlink():
                raise KnowledgeIntegrityError(
                    "generation directory cannot be a symlink"
                )
            shutil.rmtree(path)
    sync_directory(directory)
