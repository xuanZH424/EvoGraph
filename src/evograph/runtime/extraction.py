from __future__ import annotations

from evograph.runtime.cleanup import preserve_primary_cleanup

import json
from importlib.resources import files
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated, Any
from uuid import uuid4

from pydantic import Field

from evograph.claude.extraction import ExtractionRunner
from evograph.claude.learning import LearningSessionTimeoutError
from evograph.claude.installation import python_command
from evograph.claude.session import AccessManifest, SessionSpec
from evograph.domain.base import ContractModel, NonEmptyStr, RelativePath
from evograph.domain.evidence import ArtifactEntry, ArtifactManifest
from evograph.domain.experience import AtomicExperience, ExperienceBatch
from evograph.domain.execution import SolverOutcome
from evograph.domain.task import TaskContract
from evograph.evidence.history import validate_history
from evograph.evidence.bundle import EvidenceBundle, build_bundle, validate_references
from evograph.evidence.reads import ReadAudit, audit_read_stream
from evograph.evidence.source import SourceSnapshot
from evograph.evidence.experience_format import experience_bytes
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.methods.policy import MethodVariant
from evograph.prompts.render import render_prompt
from evograph.prompts.roles import experience_schema, extraction_prompt
from evograph.runtime.transport import TransferEnvironment

if TYPE_CHECKING:
    from evograph.runtime.solver import SolverHooks
    from evograph.runtime.trial import EvoGraphSingleStepTrial


class ExtractionConfig(ContractModel):
    timeout_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 2400
    source_paths: tuple[RelativePath, ...] = ()
    trajectory_inline_chars: Annotated[int, Field(strict=True, gt=0)] = 4000
    max_source_bytes: Annotated[int, Field(strict=True, gt=0)] = 1_000_000
    max_feedback_bytes: Annotated[int, Field(strict=True, gt=0)] = 4_000_000


class RawExperienceOutput(ContractModel):
    experiences: tuple[AtomicExperience, ...]
    no_experience_reason: NonEmptyStr | None = None


async def freeze_history(
    environment: TransferEnvironment, contract: TaskContract, config: ExtractionConfig
) -> list[dict[str, Any]]:
    authorized = contract.history.authorized_range
    if authorized is None:
        return []
    if (
        contract.history.policy != "bounded_host_provided"
        or not authorized.source_paths
    ):
        raise ValueError(
            "SWESmith controlled history requires explicit authorized source_paths"
        )
    result = await environment.exec(
        python_command(
            (files("evograph.evidence") / "git_history.py").read_text(),
            {
                "operation": "freeze",
                "root": str(contract.repository.logical_root),
                "instance": contract.repository.initial_revision,
                "repo_id": contract.repository.repo_id,
                "history": authorized.model_dump(mode="json"),
                "limit": config.max_source_bytes,
            },
        ),
        user="root",
        timeout_sec=60,
    )
    if result.return_code:
        detail = (result.stderr or "Git observation failed").splitlines()[-1]
        raise ValueError(
            "authorized historical files could not be frozen before solver: " + detail
        )
    observations = json.loads(result.stdout or "[]")
    if not observations:
        raise ValueError("authorized history observation is empty")
    validate_history(observations, contract)
    return observations


_HIDE_PRIVATE = r"""
import json,os,pathlib,sys
p=json.loads(sys.argv[1])
for name in p['paths']:
    path=pathlib.Path(name)
    if path.is_symlink():raise ValueError('symlink in private feedback path')
    if path.exists():
        os.chown(path,0,0);path.chmod(0o700 if path.is_dir() else 0o600)
print(json.dumps({'private_feedback_hidden':True}))
"""


def extractor_session(hooks: SolverHooks) -> SessionSpec:
    config = hooks.config.extraction
    if config is None:
        raise ValueError("extraction is disabled")
    contract, solve = hooks.contract, hooks.session
    identity = str(uuid4())
    directory = contract.paths.session_directory("extract", identity)
    attempt = f"extract-{getattr(hooks, 'learning_attempt', 1)}"
    output = contract.paths.raw_experiences(attempt)
    return SessionSpec(
        role="extract",
        session_id=identity,
        rollout_id=solve.rollout_id,
        attempt_id=attempt,
        executable_path=solve.executable_path,
        cli_version=solve.cli_version,
        model_config_ref="solver-model",
        cwd=str(contract.paths.artifact_root / "evidence/source-view"),
        user=solve.user,
        group=solve.group,
        home=solve.home,
        claude_config_dir=directory / "config",
        tool_profile="extract-read-and-output",
        access_manifest=AccessManifest(
            read_paths=(
                contract.paths.artifact_root / "evidence",
                contract.paths.artifact_root / "input",
            ),
            write_paths=(output.parent,),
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
            ),
        ),
        user_prompt_path=directory / "user.txt",
        stdout_path=directory / "stdout.txt",
        stderr_path=directory / "stderr.txt",
        stream_path=directory / "stream.jsonl",
        timeout_sec=config.timeout_sec,
        expected_outputs=(output,),
    )


async def extract_experiences(
    hooks: SolverHooks, trial: EvoGraphSingleStepTrial
) -> ExperienceBatch | None:
    config, transport = hooks.config.extraction, hooks.transport
    if config is None or transport is None or hooks.isolation is None:
        raise RuntimeError("extraction requires prepared transport and isolation")
    if not isinstance(trial.solver_outcome, SolverOutcome):
        raise ValueError("extraction requires an observed Solver outcome")
    if trial.solver_outcome.termination in {"not_started", "cancelled"}:
        raise ValueError("this Solver termination does not permit extraction")
    environment = trial.agent_environment
    await preserve_primary_cleanup(hooks.isolation.quiesce())
    private = [
        "/tests",
        "/solution",
        "/logs",
        "/tmp/output.json",
        "/tmp/test_patch.diff",
    ]
    hidden = await environment.exec(
        python_command(_HIDE_PRIVATE, {"paths": private}), user="root", timeout_sec=30
    )
    if hidden.return_code:
        raise RuntimeError("private verifier feedback could not be isolated")
    archive = hooks.root / "extraction"
    if hooks.source_snapshot is None:
        raise RuntimeError("learning requires a pre-Verifier Solver source snapshot")
    source_root = hooks.contract.paths.artifact_root / "evidence/source-view"
    if not hooks.source_materialized:
        await transport.upload_tree(hooks.source_snapshot.root, source_root)
        hooks.source_materialized = True
    spec = extractor_session(hooks)
    with hooks.journal.stage("build_evidence"):
        bundle = await build_bundle(
            environment,
            hooks.contract,
            hooks.session,
            stream=trial.paths.agent_dir / "stream.jsonl",
            report=hooks.root / "public/test-report.json",
            destination=archive / "evidence",
            history=hooks.history,
            solver_outcome=trial.solver_outcome,
            trajectory_inline_chars=config.trajectory_inline_chars,
            capture=hooks.capture,
            source_snapshot=hooks.source_snapshot,
        )
        hooks.evidence_contents = {
            artifact.entry.artifact_id: artifact.source for artifact in bundle.artifacts
        }
        for artifact in bundle.artifacts:
            if not artifact.entry.environment_path.is_relative_to(source_root):
                await transport.upload_file(artifact.source, artifact.entry)
        await hooks._publish(
            "evidence-manifest.json",
            canonical_bytes(bundle.manifest),
            hooks.contract.paths.artifact_root / "evidence/manifest.json",
        )
    schema_path = (
        hooks.contract.paths.artifact_root / "evidence/experience-output-schema.json"
    )
    await hooks._publish(
        "experience-output-schema.json",
        canonical_bytes(
            experience_schema(
                RawExperienceOutput.model_json_schema(),
                hooks.config.method_config.method.variant,
            )
        ),
        schema_path,
    )
    prompt = {
        "public_problem": str(hooks.contract.paths.artifact_root / "input/issue.json"),
        "evidence_manifest": str(
            hooks.contract.paths.artifact_root / "evidence/manifest.json"
        ),
        "evidence_inventory": str(
            hooks.contract.paths.artifact_root / "evidence/inventory.json"
        ),
        "test_report": str(hooks.contract.paths.test_report),
        "solver_outcome": str(
            hooks.contract.paths.artifact_root / "evidence/solver-outcome.json"
        ),
        "evaluation_reports": str(
            hooks.contract.paths.artifact_root / "evidence/reports/index.json"
        ),
        "trajectory_index": str(
            hooks.contract.paths.artifact_root / "evidence/trajectory/index.json"
        ),
        "trajectory": str(
            hooks.contract.paths.artifact_root / "evidence/trajectory/trajectory.md"
        ),
        "repository": spec.cwd,
        "source_index": str(
            hooks.contract.paths.artifact_root / "evidence/source-index.json"
        ),
        "output_schema": str(schema_path),
        "output_file": str(spec.expected_outputs[0]),
    }
    await hooks._publish(
        "extract-user.txt",
        render_prompt(
            hooks.config.method_config.execution.extraction_prompt_template
            or extraction_prompt(hooks.config.method_config.method.variant),
            prompt,
        ).encode(),
        spec.user_prompt_path,
        media_type="text/plain",
    )
    runner = ExtractionRunner(
        hooks.config.installation, hooks.config.model, archive / "session"
    )
    runner.quiesce = hooks.isolation.quiesce
    with hooks.journal.stage("extract"):
        await runner.prepare(environment, spec)
        probe = await transport.probe_session(
            spec, bundle.manifest, readonly_paths=(source_root,)
        )
        atomic_write(
            archive / "access.json",
            canonical_bytes(
                {
                    "session_id": probe.session_id,
                    "effective_uid": probe.effective_uid,
                    "checked_artifact_ids": probe.checked_artifact_ids,
                }
            ),
        )
        try:
            hooks.extraction_started = True
            async with hooks.isolation.learning_phase(spec):
                await runner.run(environment, spec)
        except LearningSessionTimeoutError:
            hooks.extraction_timed_out = True
        finally:
            await preserve_primary_cleanup(hooks.isolation.quiesce())
    raw = archive / "experiences.raw.json"
    entry = await transport.download_output(
        spec.expected_outputs[0], raw, spec=spec, missing_ok=True
    )
    atomic_write(
        archive / "handoff.json",
        canonical_bytes(
            {
                "session_id": spec.session_id,
                "timed_out": hooks.extraction_timed_out,
                "output_present": entry is not None,
                "skip_reason": "extraction_output_missing" if entry is None else None,
            }
        ),
    )
    if entry is None:
        return None
    read_audit = audit_read_stream(
        archive / "session/stream.jsonl",
        spec,
        bundle.manifest,
        allow_truncated_tail=hooks.extraction_timed_out,
        artifact_contents={a.entry.artifact_id: a.source for a in bundle.artifacts},
    )
    atomic_write(
        archive / "read-receipts.json",
        canonical_bytes(read_audit),
    )
    with hooks.journal.stage("seal_experiences"):
        batch = seal_output(
            raw.read_bytes(),
            spec,
            bundle,
            variant=hooks.config.method_config.method.variant,
            source_snapshot=hooks.source_snapshot,
            read_audit=read_audit,
        )
        data = experience_bytes(batch, hooks.config.method_config.method.variant)
        source = archive / "experiences.json"
        atomic_write(source, data)
        entry = ArtifactEntry(
            artifact_id="experiences",
            environment_path=hooks.contract.paths.experiences,
            sha256=digest(data),
            byte_count=len(data),
            media_type="application/json",
            schema_version="1",
            produced_by_session=spec.session_id,
            rollout_id=spec.rollout_id,
            attempt_id=spec.attempt_id,
            readable_by_roles=("extract", "edit"),
        )
        await transport.upload_file(source, entry)
        editor_id = str(uuid4())
        editor = spec.model_copy(
            update={
                "role": "edit",
                "session_id": editor_id,
                "expected_outputs": (),
                "access_manifest": spec.access_manifest.model_copy(
                    update={
                        "read_paths": (
                            *spec.access_manifest.read_paths,
                            hooks.contract.paths.experiences.parent,
                        )
                    }
                ),
            }
        )
        manifest = ArtifactManifest(
            manifest_id="sealed-learning-inputs",
            rollout_id=spec.rollout_id,
            entries=(*bundle.manifest.entries, entry),
        )
        atomic_write(archive / "sealed-inputs.json", canonical_bytes(manifest))
        readback = await transport.probe_session(editor, manifest)
        await hooks._publish(
            "experience-ready.json",
            canonical_bytes(
                {
                    "status": "sealed",
                    "batch_id": batch.batch_id,
                    "sha256": entry.sha256,
                    "evidence_manifest_digest": batch.evidence_manifest_digest,
                    "readback_session_id": readback.session_id,
                    "readback_kind": "os_access_probe_not_model_consumption",
                    "checked_artifact_ids": readback.checked_artifact_ids,
                }
            ),
            hooks.contract.paths.artifact_root / "experience/ready.json",
        )
        atomic_write(
            archive / "experience-ready.json",
            (hooks.root / "public/experience-ready.json").read_bytes(),
        )
        return batch


def seal_output(
    raw: bytes,
    spec: SessionSpec,
    bundle: EvidenceBundle,
    *,
    variant: MethodVariant = "full",
    source_snapshot: SourceSnapshot | None = None,
    read_audit: ReadAudit | None = None,
) -> ExperienceBatch:
    document = json.loads(raw)
    if isinstance(document, dict) and isinstance(document.get("experiences"), list):
        for experience in document["experiences"]:
            if not isinstance(experience, dict):
                continue
            if variant == "no_repository_scope":
                experience["scope_hint"] = None
            refs = experience.get("evidence_refs", [])
            if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
                continue
            refs = list(refs)
            for key in (
                "preconditions",
                "exceptions",
                "observations",
                "counterevidence",
                "branches",
                "exact_contract_values",
            ):
                details = experience.get(key, [])
                if not isinstance(details, list):
                    continue
                for detail in details:
                    ids = (
                        detail.get("evidence_refs", [])
                        if isinstance(detail, dict)
                        else None
                    )
                    if isinstance(ids, list) and all(isinstance(r, str) for r in ids):
                        refs.extend(ids)
            experience["evidence_refs"] = list(dict.fromkeys(refs))
    parsed = RawExperienceOutput.model_validate(document)
    sealed = []
    for experience in parsed.experiences:
        if not experience.evidence_refs and not experience.source_locations:
            raise ValueError(
                "an experience requires an evidence reference or current source location"
            )
        validate_references(bundle, experience.evidence_refs)
        for location in experience.source_locations:
            if (
                source_snapshot is None
                or location.observation_id != source_snapshot.observation_id
            ):
                raise ValueError("source reference has no matching Solver snapshot")
            content = source_snapshot.file(location.repo_relative_path).read_bytes()
            if digest(content) != location.blob_digest:
                raise ValueError("source reference digest mismatch")
            try:
                lines = content.decode("utf-8").splitlines()
            except UnicodeDecodeError as error:
                raise ValueError("line references require text source") from error
            if location.line_range.end > len(lines):
                raise ValueError("source reference line range exceeds file")
            artifact_id = "source-" + digest(str(location.repo_relative_path).encode())
            if read_audit is None or not any(
                r.session_id == spec.session_id
                and r.artifact_id == artifact_id
                and r.expected_digest == location.blob_digest
                and r.result_status == "success"
                and r.returned_range is not None
                and r.returned_range.unit == "lines"
                and r.returned_range.start <= location.line_range.start
                and r.returned_range.end >= location.line_range.end
                for r in read_audit.receipts
            ):
                raise ValueError("source reference has no successful covering read")
        references = {r.evidence_id: r for r in bundle.inventory.references}
        unread = [
            name
            for name in experience.evidence_refs
            if read_audit is None
            or not any(
                r.session_id == spec.session_id
                and r.artifact_id == references[name].artifact_id
                and r.expected_digest == references[name].content_digest
                and r.result_status == "success"
                and not r.truncated
                for r in read_audit.receipts
            )
        ]
        sealed.append(
            experience.model_copy(
                update={
                    "unverified_parts": (
                        *experience.unverified_parts,
                        *(
                            (
                                "Complete evidence read not observed: "
                                + ", ".join(unread),
                            )
                            if unread
                            else ()
                        ),
                    ),
                }
            )
        )
    batch = ExperienceBatch(
        batch_id=f"batch-{uuid4().hex}",
        rollout_id=spec.rollout_id,
        producer_session_id=spec.session_id,
        evidence_manifest_digest=digest(bundle.manifest),
        status="complete",
        experiences=tuple(sealed),
        no_experience_reason=parsed.no_experience_reason,
    )
    return batch
