from collections.abc import Mapping, Sequence
from pathlib import Path

from evograph.domain.base import ContractModel, Identifier, NonEmptyStr
from evograph.domain.graph import GraphNode, GraphSnapshot
from evograph.domain.skill import (
    AnySkillIdentity,
    RoutingDescription,
    SkillIdentity,
    SkillVersion,
    UnscopedSkillIdentity,
    UnscopedSkillVersion,
    scope_fields,
)
from evograph.knowledge.generation import initializing_bank
from evograph.knowledge.io import digest
from evograph.knowledge.snapshots import BankSnapshot, SnapshotStore
from evograph.methods.policy import MethodVariant


class InitialSkill(ContractModel):
    """Internal node construction data, never a user-supplied manifest."""

    skill_id: Identifier
    objective: NonEmptyStr
    source: Path


def initialize_isolated(
    store: SnapshotStore, skills: Sequence[InitialSkill]
) -> BankSnapshot:
    with initializing_bank(store.root):
        if store.head() is not None:
            raise ValueError("bank import cannot reset an initialized bank")
        if len({skill.skill_id for skill in skills}) != len(skills):
            raise ValueError("duplicate initial identity")
        collected = []
        for skill in sorted(skills, key=lambda item: item.skill_id):
            package = store.packages.ingest(skill.source)
            metadata = store.packages.frontmatter(package.package_digest)
            collected.append((skill, package, metadata))
        seed_digest = digest(
            {
                "skills": [
                    {
                        "skill_id": skill.skill_id,
                        "objective": skill.objective,
                        "package_digest": package.package_digest,
                    }
                    for skill, package, _ in collected
                ]
            }
        )
        commit_id, snapshot_id = (
            "seed-commit-" + seed_digest,
            "seed-snapshot-" + seed_digest,
        )
        identities, nodes = [], []
        identity_type = (
            SkillIdentity if store.packages.repository_scope else UnscopedSkillIdentity
        )
        version_type = (
            SkillVersion if store.packages.repository_scope else UnscopedSkillVersion
        )
        for skill, package, metadata in collected:
            identities.append(
                identity_type.model_validate(
                    dict(
                        skill_id=skill.skill_id,
                        objective=skill.objective,
                        **scope_fields(metadata),
                        created_commit_id=commit_id,
                    )
                )
            )
            version = version_type.model_validate(
                dict(
                    node_id=f"{skill.skill_id}@1",
                    skill_id=skill.skill_id,
                    version_no=1,
                    package_digest=package.package_digest,
                    routing=RoutingDescription(
                        name=metadata.name,
                        description=metadata.description,
                        when_to_use=metadata.when_to_use,
                    ),
                    **scope_fields(metadata),
                    created_commit_id=commit_id,
                    origin="seed",
                )
            )
            nodes.append(GraphNode(version=version, activity="active"))
        graph = GraphSnapshot(
            snapshot_id=snapshot_id,
            parent_snapshot_id=None,
            commit_id=commit_id,
            nodes=tuple(nodes),
            edges=(),
        )
        return store.initialize(graph, tuple(identities))


def import_history(
    store: SnapshotStore,
    graph: GraphSnapshot,
    identities: tuple[AnySkillIdentity, ...],
    package_sources: Mapping[str, Path],
) -> BankSnapshot:
    with initializing_bank(store.root):
        if store.head() is not None:
            raise ValueError("historical import cannot reset an initialized bank")
        if graph.parent_snapshot_id is not None:
            raise ValueError(
                "historical import requires a self-contained root snapshot, preserving all nodes and edges"
            )
        required = {node.version.package_digest for node in graph.nodes}
        if set(package_sources) != required:
            raise ValueError(
                "historical import requires exactly the complete package set; missing history cannot use latest content"
            )
        if not store.packages.repository_scope:
            from evograph.knowledge.unscoped_import import import_unscoped_history

            return import_unscoped_history(store, graph, identities, package_sources)
        for expected, source in package_sources.items():
            package = store.packages.ingest(source)
            if package.package_digest != expected:
                raise ValueError(
                    "historical package bytes do not match the declared version"
                )
        return store.initialize(graph, identities)


def _directory_packages(root: Path) -> list[Path]:
    found: list[Path] = []

    def visit(path: Path) -> None:
        if path.is_symlink():
            raise ValueError("bank directories cannot be symlinks")
        if (path / "SKILL.md").exists():
            found.append(path)
            return
        for child in sorted(path.iterdir()):
            if child.is_symlink():
                raise ValueError("bank entries outside packages cannot be symlinks")
            if child.is_dir():
                visit(child)

    visit(root)
    return found


def _import_into(store: SnapshotStore, source: Path | None) -> BankSnapshot:
    with initializing_bank(store.root):
        import json

        from evograph.knowledge.bank import open_bank
        from evograph.knowledge.flat import FlatBankStore
        from evograph.knowledge.packages import inspect_frontmatter

        if store.head() is not None:
            raise ValueError("bank import cannot reset an initialized bank")
        if source is None:
            return initialize_isolated(store, ())
        if source.is_symlink() or not source.is_dir():
            raise ValueError("skill bank must be a real directory")
        source = source.resolve()
        if (
            store.root == source
            or store.root.is_relative_to(source)
            or source.is_relative_to(store.root)
        ):
            raise ValueError("input and output bank directories must not overlap")
        markers = [source / "HEAD.json", source / "current.json", source / "graph.json"]
        native = (source / ".current").is_symlink()
        if any(path.exists() or path.is_symlink() for path in markers[:2]):
            raise ValueError(
                "legacy native bank format requires an explicit conversion"
            )
        if markers[2].is_symlink() and not (
            native
            and markers[2].readlink() == Path(".catalog/graph.json")
            and (source / ".catalog").is_symlink()
            and (source / ".catalog").readlink() == Path(".current/catalog")
        ):
            raise ValueError("bank graph metadata cannot be an external symlink")
        if native:
            if not (source / "packages").is_dir() or (source / "packages").is_symlink():
                raise ValueError("native bank requires a real packages directory")
            original = open_bank(source).load()
            graph, identities = original.graph, original.manifest.identities
            packages = {
                n.version.package_digest: original.packages.root
                / n.version.package_digest
                / "content"
                for n in graph.nodes
            }
        elif markers[2].exists():

            def unique(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("duplicate graph JSON key")
                    result[key] = value
                return result

            graph = GraphSnapshot.model_validate(
                json.loads(markers[2].read_text(), object_pairs_hook=unique)
            )
            first = {}
            for node in sorted(graph.nodes, key=lambda n: n.version.version_no):
                first.setdefault(node.version.skill_id, node.version)
            identities = tuple(
                (
                    SkillIdentity if scope_fields(v) else UnscopedSkillIdentity
                ).model_validate(
                    dict(
                        skill_id=v.skill_id,
                        objective=v.routing.description,
                        created_commit_id=v.created_commit_id,
                        **scope_fields(v),
                    )
                )
                for v in first.values()
            )
            packages = {
                n.version.package_digest: source
                / "packages"
                / n.version.package_digest
                / "content"
                for n in graph.nodes
            }
        else:
            if any(
                (source / name).exists()
                for name in ("snapshots", "generations", ".current", "method.json")
            ):
                raise ValueError("bank metadata missing from a native store")
            skills = []
            for package in _directory_packages(source):
                relative = package.relative_to(source).as_posix()
                name = (
                    package.name
                    if package.parent == source
                    else "skill-" + digest(relative.encode())
                )
                metadata = inspect_frontmatter(
                    package, repository_scope=store.packages.repository_scope
                )
                skills.append(
                    InitialSkill(
                        skill_id=name, objective=metadata.description, source=package
                    )
                )
            return initialize_isolated(store, skills)

        from evograph.graph.validation import validate_snapshot
        from evograph.knowledge.packages import validate_version_metadata

        validate_snapshot(graph)
        if isinstance(store, FlatBankStore):
            for node in graph.nodes:
                if node.activity == "active":
                    version = node.version
                    package = store.packages.ingest(packages[version.package_digest])
                    if package.package_digest != version.package_digest:
                        raise ValueError("current package digest does not match graph")
                    validate_version_metadata(
                        version, store.packages.frontmatter(package.package_digest)
                    )
            objectives = {item.skill_id: item.objective for item in identities}
            return initialize_isolated(
                store,
                [
                    InitialSkill(
                        skill_id=n.version.skill_id,
                        objective=objectives[n.version.skill_id],
                        source=packages[n.version.package_digest],
                    )
                    for n in graph.nodes
                    if n.activity == "active"
                ],
            )
        imported = graph.model_copy(
            update={
                "parent_snapshot_id": None,
                "snapshot_id": "import-" + digest(graph),
            }
        )
        return import_history(store, imported, identities, packages)


def import_bank(
    destination: Path,
    source: Path | None,
    *,
    variant: MethodVariant = "full",
    consolidation: bool = True,
) -> BankSnapshot:
    import os
    import tempfile

    from evograph.knowledge.flat import FlatBankStore
    from evograph.methods.binding import bind_bank
    from evograph.methods.policy import MethodPolicy

    if variant not in {"full", "no_repository_scope", "no_evolution_relation"}:
        raise ValueError("only learning variants accept a Skill bank")
    policy = MethodPolicy(variant)
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise ValueError("bank import cannot reset an existing directory")
    if source is not None:
        if source.is_symlink() or not source.is_dir():
            raise ValueError("skill bank must be a real directory")
        resolved = source.resolve()
        target = destination.resolve()
        if (
            target == resolved
            or target.is_relative_to(resolved)
            or resolved.is_relative_to(target)
        ):
            raise ValueError("input and output bank directories must not overlap")
    store_type = SnapshotStore if policy.evolution or consolidation else FlatBankStore
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".bank-import-", dir=destination.parent
    ) as temporary:
        staged = store_type(
            Path(temporary) / "bank", repository_scope=policy.repository_scope
        )
        if source is not None and (source / ".current").is_symlink():
            from evograph.knowledge.io import writer_lock

            with writer_lock(source):
                _import_into(staged, source)
        else:
            _import_into(staged, source)
        bind_bank(staged, variant, allow_history=True)
        os.rename(staged.root, destination)
    return store_type(destination, repository_scope=policy.repository_scope).load()
