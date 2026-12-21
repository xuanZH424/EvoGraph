from __future__ import annotations

from evograph.runtime.cleanup import preserve_primary_cleanup

from pathlib import PurePosixPath
from threading import Event
from typing import TYPE_CHECKING, Annotated
from uuid import uuid4

from pydantic import Field

from evograph.application.publication import ExclusiveProposalPublisher
from evograph.claude.editing import EditingRunner
from evograph.claude.session import AccessManifest, SessionSpec
from evograph.domain.base import ContractModel, Identifier
from evograph.domain.evidence import ArtifactManifest
from evograph.evidence.experience_format import read_experience_batch
from evograph.evidence.blocking import check_cancelled, run_blocking
from evograph.domain.operations import OperationIdentity
from evograph.evidence.reads import audit_reads
from evograph.knowledge.authoring import finalize_output
from evograph.knowledge.contracts import PublicationReceipt
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.knowledge.bank import open_bank
from evograph.knowledge.workspace import (
    prepare_workspace,
    MaintenanceWorkspace,
    workspace_metadata,
)
from evograph.methods.policy import MethodPolicy
from evograph.prompts.render import render_prompt
from evograph.prompts.roles import editor_prompt
from evograph.runtime.bank_transfer import BankTransfer

if TYPE_CHECKING:
    from evograph.runtime.solver import SolverHooks
    from evograph.runtime.trial import EvoGraphSingleStepTrial


class EditingConfig(ContractModel):
    job_id: Identifier = "evograph"
    max_output_bytes: Annotated[int, Field(strict=True, gt=0)] = 128 * 1024 * 1024
    max_output_entries: Annotated[int, Field(strict=True, gt=0)] = 20000


def editor_session(hooks: SolverHooks) -> SessionSpec:
    solve, contract = hooks.session, hooks.contract
    identity = str(uuid4())
    root = contract.paths.artifact_root
    directory = contract.paths.session_directory("edit", identity)
    return SessionSpec(
        role="edit",
        session_id=identity,
        rollout_id=solve.rollout_id,
        attempt_id=f"edit-{hooks.learning_attempt}",
        executable_path=solve.executable_path,
        cli_version=solve.cli_version,
        model_config_ref="solver-model",
        cwd=str(contract.paths.artifact_root / "evidence/source-view"),
        user=solve.user,
        group=solve.group,
        home=solve.home,
        claude_config_dir=directory / "config",
        tool_profile="edit-bank-only",
        access_manifest=AccessManifest(
            read_paths=(
                contract.paths.artifact_root / "evidence/source-view",
                root / "evidence",
                root / "input",
                root / "experience",
                root / "bank",
            ),
            write_paths=(contract.paths.bank_output,),
            denied_paths=tuple(
                PurePosixPath(p)
                for p in (
                    "/tests",
                    "/solution",
                    "/logs",
                    "/tmp",
                    "/proc",
                    "/root",
                    str(contract.repository.logical_root),
                )
            )
            + (
                ()
                if MethodPolicy(hooks.config.method_config.method.variant).evolution
                else (
                    contract.paths.bank_input.parent / "history",
                    contract.paths.bank_input.parent / "graph.json",
                )
            ),
        ),
        user_prompt_path=directory / "user.txt",
        stdout_path=directory / "stdout.txt",
        stderr_path=directory / "stderr.txt",
        stream_path=directory / "stream.jsonl",
        timeout_sec=hooks.config.method_config.execution.skill_edit_timeout_sec,
        expected_outputs=(),
    )


async def edit_skills(
    hooks: SolverHooks, trial: EvoGraphSingleStepTrial
) -> PublicationReceipt:
    config, transport, batch = (
        hooks.config.editing,
        hooks.transport,
        hooks.experience_batch,
    )
    if (
        config is None
        or transport is None
        or batch is None
        or hooks.isolation is None
        or hooks.invocations is None
    ):
        raise RuntimeError(
            "editing requires sealed experiences, isolation and invocation provenance"
        )
    if hooks.isolation.git.verifier_open or not hooks.isolation.restricted:
        raise RuntimeError("cannot edit while verifier privileges are exposed")
    await preserve_primary_cleanup(hooks.isolation.quiesce())
    archive = hooks.root / "editing"
    archive.mkdir(parents=True, exist_ok=False)
    experience_file = hooks.root / "extraction/experiences.json"

    def verify_inputs(stop: Event) -> ArtifactManifest:
        check_cancelled(stop)
        sealed = read_experience_batch(
            experience_file.read_bytes(), hooks.config.method_config.method.variant
        )
        if sealed != batch:
            raise ValueError("sealed experience batch changed before Editor handoff")
        check_cancelled(stop)
        manifest = ArtifactManifest.model_validate_json(
            (hooks.root / "extraction/sealed-inputs.json").read_bytes()
        )
        entries = [e for e in manifest.entries if e.artifact_id == "experiences"]
        if (
            len(entries) != 1
            or entries[0].sha256 != digest(experience_file.read_bytes())
            or entries[0].environment_path != hooks.contract.paths.experiences
        ):
            raise ValueError(
                "Editor handoff does not bind the canonical experience bytes"
            )
        check_cancelled(stop)
        evidence = ArtifactManifest.model_validate_json(
            (hooks.root / "extraction/evidence/manifest.json").read_bytes()
        )
        if batch.evidence_manifest_digest != digest(evidence) or manifest.entries != (
            *evidence.entries,
            entries[0],
        ):
            raise ValueError("Editor evidence differs from the extraction evidence")
        check_cancelled(stop)
        return manifest

    manifest = await run_blocking(verify_inputs)
    spec = editor_session(hooks)
    operation = OperationIdentity(
        job_id=config.job_id,
        rollout_id=hooks.session.rollout_id,
        maintenance_round_id="maintenance-" + hooks.session.rollout_id,
        operation_id="edit-bank",
    )
    atomic_write(archive / "operation.json", canonical_bytes(operation))
    store = open_bank(hooks.config.bank)
    snapshot = store.task_view(hooks.contract.repository.repo_id)
    with hooks.journal.stage("prepare_editor", inputs=(digest(batch),)):
        workspace = prepare_workspace(
            snapshot,
            repo_id=hooks.contract.repository.repo_id,
            selected_node_ids=hooks.reuse.selected_node_ids,
            destination=archive / "workspace",
            workspace_id="workspace-" + hooks.session.rollout_id,
            maintenance_round_id=operation.maintenance_round_id,
            experiences=batch,
            paths=hooks.contract.paths,
            variant=hooks.config.method_config.method.variant,
        )
        provenance = workspace.manifest.model_copy(
            update={
                "invocation_snapshot_id": hooks.reuse.routing.decision.snapshot_id,
                "invocation_selected_node_ids": hooks.reuse.selected_node_ids,
            }
        )
        workspace = MaintenanceWorkspace(workspace.root, provenance)
        for name, data in workspace_metadata(provenance).items():
            atomic_write(workspace.root / name, data)
        transfer = BankTransfer(transport, workspace)
        await transfer.publish(spec)
        readonly = tuple(
            hooks.contract.paths.bank_input.parent / name
            for name in ("input", "history", "context.json", "graph.json")
            if (workspace.root / name).exists()
            and (
                name != "history" or MethodPolicy(workspace.manifest.variant).evolution
            )
        )
        probe = await transport.probe_session(
            spec,
            manifest,
            readonly_paths=readonly,
            writable_paths=(hooks.contract.paths.bank_output,),
        )
        atomic_write(
            archive / "access.json",
            canonical_bytes(
                {
                    "session_id": spec.session_id,
                    "effective_uid": probe.effective_uid,
                    "checked_artifact_ids": probe.checked_artifact_ids,
                    "readonly_paths": probe.readonly_paths,
                    "writable_paths": probe.writable_paths,
                }
            ),
        )
        inputs = {
            "experiences": str(hooks.contract.paths.experiences),
            "public_problem": str(
                hooks.contract.paths.artifact_root / "input/issue.json"
            ),
            "evidence_manifest": str(
                hooks.contract.paths.artifact_root / "evidence/manifest.json"
            ),
            "evidence_inventory": str(
                hooks.contract.paths.artifact_root / "evidence/inventory.json"
            ),
            "test_report": str(hooks.contract.paths.test_report),
            "evaluation_reports": str(
                hooks.contract.paths.artifact_root / "evidence/reports/index.json"
            ),
            "trajectory": str(
                hooks.contract.paths.artifact_root / "evidence/trajectory/trajectory.md"
            ),
            "repository": spec.cwd,
            "repo_id": hooks.contract.repository.repo_id,
            "bank_context": str(
                hooks.contract.paths.bank_input.parent / "context.json"
            ),
            "input": str(hooks.contract.paths.bank_input),
            "output": str(hooks.contract.paths.bank_output),
        }
        if MethodPolicy(workspace.manifest.variant).evolution:
            inputs.update(
                history=str(hooks.contract.paths.bank_input.parent / "history"),
                bank_graph=str(hooks.contract.paths.bank_input.parent / "graph.json"),
            )
        await hooks._publish(
            "editor-user.txt",
            render_prompt(
                hooks.config.method_config.execution.editor_prompt_template
                or editor_prompt(workspace.manifest.variant),
                inputs,
            ).encode(),
            spec.user_prompt_path,
            media_type="text/plain",
        )
    if batch.experiences:
        runner = EditingRunner(
            hooks.config.installation, hooks.config.model, archive / "session"
        )
        runner.quiesce = hooks.isolation.quiesce
        with hooks.journal.stage("edit", inputs=(digest(manifest),)):
            await runner.prepare(trial.agent_environment, spec)
            try:
                hooks.editing_started = True
                async with hooks.isolation.learning_phase(spec):
                    await runner.run(trial.agent_environment, spec)
            finally:
                await preserve_primary_cleanup(hooks.isolation.quiesce())
        reads = audit_reads(
            archive / "session/stream.jsonl",
            spec,
            manifest,
            artifact_contents={
                **hooks.evidence_contents,
                "experiences": experience_file,
            },
        )
        atomic_write(
            archive / "read-receipts.json",
            canonical_bytes({"receipts": [r.model_dump(mode="json") for r in reads]}),
        )
    else:
        atomic_write(
            archive / "editor-skipped.json",
            canonical_bytes(
                {"reason": "sealed_empty_experience_batch", "batch_id": batch.batch_id}
            ),
        )
    with hooks.journal.stage("validate_bank_output"):
        await transport.probe_session(spec, manifest, readonly_paths=readonly)
        await transfer.collect(
            archive / "transfer",
            max_bytes=config.max_output_bytes,
            max_entries=config.max_output_entries,
        )
        finalize_output(workspace.root / "output", workspace.manifest.variant)
        delta = store.inspect_proposal(workspace)
        atomic_write(archive / "delta.json", canonical_bytes(delta))
    with hooks.journal.stage("commit_maintenance", inputs=(digest(delta),)):
        publisher = hooks.publish_workspace or ExclusiveProposalPublisher(
            store,
            hooks.invocations.invoked_node_ids,
        )
        receipt = await publisher(operation, workspace)
        if not isinstance(receipt, PublicationReceipt):
            raise TypeError("publisher must return a commit receipt")
        hooks.maintenance_receipt = receipt
        atomic_write(archive / "commit-receipt.json", canonical_bytes(receipt))
        await hooks._publish(
            "commit-receipt.json",
            canonical_bytes(receipt),
            PurePosixPath(hooks.contract.paths.environment_paths()["commit_receipt"]),
        )
    return receipt
