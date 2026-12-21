from pathlib import Path


from evograph.domain.experience import (
    AtomicExperience,
    ExperienceBatch,
    SupportedStatement,
)


from evograph.domain.operations import OperationIdentity


from evograph.knowledge.import_bank import InitialSkill, initialize_isolated


from evograph.knowledge.snapshots import SnapshotStore


from evograph.knowledge.workspace import (
    MaintenanceWorkspace,
    prepare_workspace,
)


def package(path: Path, *, scope: str = "general") -> Path:
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(
        f"---\nname: inspect-overrides\ndescription: Check subclass behavior.\nwhen_to_use: A parent signature changes.\nscope: {scope}\n---\nOnly inspect overrides when the subclass implements the relevant method.\n"
    )
    (path / "resources").mkdir()
    (path / "resources/check.bin").write_bytes(b"original\x00resource")
    return path


def experiences(count: int = 1) -> ExperienceBatch:
    items = tuple(
        AtomicExperience(
            experience_id=f"exp-{number}",
            knowledge_kind="conditional-procedure",
            claim="Check overriding methods when extending the parent API.",
            trigger="A parent signature changes.",
            subject_roles=("subclass",),
            preconditions=(
                SupportedStatement(
                    statement="The subclass overrides the relevant method.",
                    evidence_refs=("source-1",),
                ),
            ),
            exceptions=(),
            action_or_relation="Inspect the override and its callers.",
            validation_or_stop="Stop if there is no relevant override.",
            evidence_refs=("source-1",),
            uncertainty=None,
            unverified_parts=(),
            scope_hint="general",
            repo_dependencies=(),
            future_inputs_required=("current subclass code",),
        )
        for number in range(count)
    )
    return ExperienceBatch(
        batch_id="batch",
        rollout_id="rollout",
        producer_session_id="extract-session",
        evidence_manifest_digest="a" * 64,
        status="complete",
        experiences=items,
        no_experience_reason="No supported reusable experience." if not items else None,
    )


def setup(tmp_path: Path, *, selected: tuple[str, ...] = ("A@1",), count: int = 1):
    store = SnapshotStore(tmp_path / "bank")
    seeds = tuple(
        InitialSkill(
            skill_id=name,
            objective=f"Maintain {name} behavior",
            source=package(tmp_path / name),
        )
        for name in ("A", "B")
    )
    snapshot = initialize_isolated(store, seeds)
    batch = experiences(count)
    workspace = prepare_workspace(
        snapshot,
        repo_id="owner/repo",
        selected_node_ids=selected,
        destination=tmp_path / "workspace",
        workspace_id="workspace",
        maintenance_round_id="round",
        experiences=batch,
    )
    return (store, snapshot, batch, workspace)


def operation(name: str = "maintain") -> OperationIdentity:
    return OperationIdentity(
        job_id="job",
        rollout_id="rollout",
        maintenance_round_id="round",
        operation_id=name,
    )


def change_resource(workspace: MaintenanceWorkspace, name: str = "A") -> None:
    (workspace.root / "output" / name / "resources/check.bin").write_bytes(
        b"new\x00resource"
    )
