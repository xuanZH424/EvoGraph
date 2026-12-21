from __future__ import annotations

from evograph.runtime.cleanup import preserve_primary_cleanup

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from evograph.application.publication import (
    ConflictInput,
    PublicationCoordinator,
    revision_history as revision_history,
)
from evograph.domain.evidence import ArtifactEntry, ArtifactManifest
from evograph.methods.policy import MethodPolicy
from evograph.prompts.render import render_prompt
from evograph.prompts.roles import conflict_prompt
from evograph.domain.skill import scope_key
from evograph.knowledge.authoring import finalize_package
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.knowledge.packages import PackageStore
from evograph.knowledge.bank import open_bank
from evograph.runtime.bank_transfer import OutputTreeTransfer
from evograph.runtime.conflict_session import (
    ConflictRunner,
    merge_session,
)
from evograph.runtime.retries import RetryConfig
from evograph.runtime.budgets import StageBudget

if TYPE_CHECKING:
    from evograph.runtime.solver import SolverHooks
    from evograph.runtime.trial import EvoGraphSingleStepTrial


class ConflictResolutionError(RuntimeError):
    pass


async def merge_conflicts(
    hooks: SolverHooks,
    trial: EvoGraphSingleStepTrial,
    conflicts: tuple[ConflictInput, ...],
    archive: Path,
) -> dict[str, Path]:
    if (
        hooks.transport is None
        or hooks.isolation is None
        or hooks.config.editing is None
    ):
        raise RuntimeError("conflict resolution requires the original live environment")
    policy = hooks.retry_policy or RetryConfig()
    budget = StageBudget(
        archive / "budget.json",
        stage="conflict",
        limit=policy.effective_conflict_attempts,
    )
    for attempt in budget.remaining():
        attempt_dir = archive / f"attempt-{attempt}"
        try:
            with budget.invocation(attempt):
                return await _merge_attempt(
                    hooks, trial, conflicts, attempt_dir, attempt, policy
                )
        except Exception as error:
            atomic_write(
                attempt_dir / "failure.json",
                canonical_bytes({"error_type": type(error).__name__}),
            )
            if attempt == policy.effective_conflict_attempts or not policy.permits(
                type(error).__name__
            ):
                raise ConflictResolutionError(
                    "conflict merge failed; both proposals are retained"
                ) from error
            await asyncio.sleep(policy.backoff(attempt))
    raise RuntimeError("unreachable conflict attempt state")


def _write_conflict_inputs(tree, packages, conflicts, *, include_history):
    groups = []
    for conflict in conflicts:
        directory = tree / "input" / conflict.skill_id
        directory.mkdir()
        versions = dict(conflict.history)
        versions["proposal"] = conflict.proposed
        for name, source in versions.items():
            package = packages.ingest(source)
            packages.materialize(package.package_digest, directory / name)
        entry = {
            "skill_id": conflict.skill_id,
            "base_version": conflict.base_node_id,
            "current_version": conflict.current_node_id,
            "proposal": "proposal",
        }
        if include_history:
            entry["history"] = [name for name, _ in conflict.history]
        groups.append(entry)
    atomic_write(
        tree / "input" / "conflicts.json", canonical_bytes({"conflicts": groups})
    )


async def _merge_attempt(
    hooks, trial, conflicts, archive: Path, attempt, policy
) -> dict[str, Path]:
    await preserve_primary_cleanup(hooks.isolation.quiesce())
    store = open_bank(hooks.config.bank)
    packages = PackageStore(
        archive / "packages", repository_scope=store.packages.repository_scope
    )
    tree = archive / "workspace"
    (tree / "input").mkdir(parents=True)
    (tree / "output").mkdir()
    _write_conflict_inputs(
        tree,
        packages,
        conflicts,
        include_history=MethodPolicy(
            hooks.config.method_config.method.variant
        ).evolution,
    )
    remote = hooks.contract.paths.artifact_root / "conflicts" / uuid4().hex
    spec = merge_session(hooks, remote, attempt, policy)
    transfer = OutputTreeTransfer(hooks.transport, tree, remote)
    await transfer.publish(spec)
    manifest = ArtifactManifest(
        manifest_id="conflict-inputs",
        rollout_id=spec.rollout_id,
        entries=tuple(
            ArtifactEntry(
                artifact_id=f"conflict-input-{index}",
                environment_path=remote / path.relative_to(tree).as_posix(),
                sha256=digest(path.read_bytes()),
                byte_count=path.stat().st_size,
                media_type="application/json"
                if path.suffix == ".json"
                else "text/markdown",
                schema_version=None,
                produced_by_session=None,
                rollout_id=spec.rollout_id,
                attempt_id=spec.attempt_id,
                readable_by_roles=("consolidate",),
            )
            for index, path in enumerate(sorted((tree / "input").rglob("*")))
            if path.is_file() and not path.is_symlink()
        ),
    )
    await hooks.transport.probe_session(
        spec,
        manifest,
        readonly_paths=(remote / "input",),
        writable_paths=(remote / "output",),
    )
    await hooks._publish(
        "conflict-user.txt",
        render_prompt(
            (
                hooks.config.method_config.execution.prompt_bundle.conflict
                if getattr(hooks.config.method_config.execution, "prompt_bundle", None)
                is not None
                else conflict_prompt(hooks.config.method_config.method.variant)
            ),
            {
                "input": str(remote / "input"),
                "output": str(remote / "output"),
            },
        ).encode(),
        spec.user_prompt_path,
        media_type="text/plain",
    )
    runner = ConflictRunner(
        hooks.config.installation, hooks.config.model, archive / "session"
    )
    runner.quiesce = hooks.isolation.quiesce
    await runner.prepare(trial.agent_environment, spec)
    try:
        async with hooks.isolation.learning_phase(spec):
            await runner.run(trial.agent_environment, spec)
    finally:
        await preserve_primary_cleanup(hooks.isolation.quiesce())
    await transfer.collect(
        archive / "transfer",
        max_bytes=hooks.config.editing.max_output_bytes,
        max_entries=hooks.config.editing.max_output_entries,
    )
    output = tree / "output"
    if sorted(p.name for p in output.iterdir()) != sorted(
        c.skill_id for c in conflicts
    ):
        raise ValueError(
            "conflict resolution must produce exactly one package per conflict"
        )
    results = {}
    for conflict in conflicts:
        result = output / conflict.skill_id
        if result.is_symlink() or not result.is_dir():
            raise ValueError("merged Skill must be a package directory")
        finalize_package(result, hooks.config.method_config.method.variant)
        captured = packages.ingest(result)
        current_meta = packages.frontmatter(
            packages.inspect(conflict.current).package_digest
        )
        if scope_key(packages.frontmatter(captured.package_digest)) != scope_key(
            current_meta
        ):
            raise ValueError("conflict merge cannot change scope")
        results[conflict.skill_id] = result
    return results


class LiveConflictResolver:
    def __init__(self, hooks, trial):
        self.hooks, self.trial = hooks, trial

    async def resolve(self, conflicts, archive):
        return await merge_conflicts(self.hooks, self.trial, conflicts, archive)


async def publish_proposal(hooks, trial, operation, proposal, *, publication_lock=None):
    if hooks.invocations is None or hooks.experience_batch is None:
        raise ValueError(
            "publication requires sealed experiences and exact invocation audit"
        )
    coordinator = PublicationCoordinator(
        open_bank(hooks.config.bank),
        LiveConflictResolver(hooks, trial),
        publication_lock if publication_lock is not None else asyncio.Lock(),
    )
    publish = (
        coordinator.publish_locked
        if publication_lock is not None
        else coordinator.publish
    )
    return await publish(
        operation,
        proposal,
        experiences=hooks.experience_batch,
        invoked_node_ids=hooks.invocations.invoked_node_ids,
    )
