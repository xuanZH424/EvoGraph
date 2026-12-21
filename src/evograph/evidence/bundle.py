from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from threading import Event
from typing import Any

from pydantic import BaseModel

from evograph.claude.session import SessionSpec
from evograph.domain.evidence import (
    ArtifactEntry,
    ArtifactManifest,
    EvidenceInventory,
    EvidenceRef,
)
from evograph.domain.task import TaskContract
from evograph.domain.execution import SolverOutcome
from evograph.evidence.blocking import check_cancelled, run_blocking
from evograph.evidence.history import validate_history
from evograph.evidence.trajectory import compact_trajectory
from evograph.evidence.source import SourceSnapshot
from evograph.knowledge.io import atomic_write, canonical_bytes, digest
from evograph.runtime.feedback import NativeOutputCapture
from evograph.runtime.handoff import LocalArtifact
from evograph.runtime.transport import TransferEnvironment


@dataclass(frozen=True)
class EvidenceBundle:
    manifest: ArtifactManifest
    inventory: EvidenceInventory
    artifacts: tuple[LocalArtifact, ...]


async def build_bundle(
    environment: TransferEnvironment,
    contract: TaskContract,
    solve: SessionSpec,
    *,
    stream: Path,
    report: Path,
    destination: Path,
    history: list[dict[str, Any]],
    solver_outcome: SolverOutcome,
    capture: NativeOutputCapture | None = None,
    trajectory_inline_chars: int = 4000,
    source_snapshot: SourceSnapshot | None = None,
) -> EvidenceBundle:
    return await run_blocking(
        lambda stop_event: _build_bundle(
            contract,
            solve,
            stream=stream,
            report=report,
            destination=destination,
            history=history,
            solver_outcome=solver_outcome,
            capture=capture,
            trajectory_inline_chars=trajectory_inline_chars,
            source_snapshot=source_snapshot,
            stop_event=stop_event,
        )
    )


def _build_bundle(
    contract: TaskContract,
    solve: SessionSpec,
    *,
    stream: Path,
    report: Path,
    destination: Path,
    history: list[dict[str, Any]],
    solver_outcome: SolverOutcome,
    capture: NativeOutputCapture | None,
    trajectory_inline_chars: int,
    source_snapshot: SourceSnapshot | None,
    stop_event: Event,
) -> EvidenceBundle:
    check_cancelled(stop_event)
    if solver_outcome.session_id != solve.session_id:
        raise ValueError("Solver outcome belongs to a different session")
    if history:
        validate_history(history, contract)
    history_version = (
        "2" if history and history[0].get("schema_version") == "2" else "1"
    )
    artifacts: list[LocalArtifact] = []
    references: list[EvidenceRef] = []
    root = contract.paths.artifact_root

    def add(
        name: str,
        value: BaseModel | dict[str, Any] | str | bytes,
        path: PurePosixPath,
        *,
        readable_json: bool = False,
        schema_version: str = "1",
    ) -> ArtifactEntry:
        check_cancelled(stop_event)
        is_text = isinstance(value, (str, bytes))
        data = (
            value
            if isinstance(value, bytes)
            else value.encode()
            if isinstance(value, str)
            else json.dumps(
                value.model_dump(mode="json")
                if isinstance(value, BaseModel)
                else value,
                ensure_ascii=False,
                indent=2,
            ).encode()
            if readable_json
            else canonical_bytes(value)
        )
        local = destination / (name + (".txt" if is_text else ".json"))
        check_cancelled(stop_event)
        atomic_write(local, data)
        check_cancelled(stop_event)
        entry = ArtifactEntry(
            artifact_id=name,
            environment_path=path,
            sha256=digest(data),
            byte_count=len(data),
            media_type="text/plain" if is_text else "application/json",
            schema_version=schema_version,
            produced_by_session=None,
            rollout_id=solve.rollout_id,
            attempt_id="extract-1",
            readable_by_roles=("extract", "edit"),
        )
        artifacts.append(LocalArtifact(local, entry))
        return entry

    def ref(
        name: str,
        entry: ArtifactEntry,
        kind: str,
        locator: dict[str, Any],
        supports: str,
    ) -> None:
        check_cancelled(stop_event)
        references.append(
            EvidenceRef.model_validate(
                dict(  # noqa: C408
                    evidence_id=name,
                    artifact_id=entry.artifact_id,
                    content_digest=entry.sha256,
                    kind=kind,
                    locator=locator,
                    supports=[supports],
                    availability="complete",
                )
            )
        )

    issue = add("public-problem", contract.public_problem, root / "input/issue.json")
    for clause in ("issue", "requirements", "interface", "allowed_actions"):
        ref(
            f"task-{clause}", issue, "task", {"clause_id": clause}, "Public task clause"
        )
    report_data = json.loads(report.read_bytes())
    outcome_entry = add(
        "solver-outcome", solver_outcome, root / "evidence/solver-outcome.json"
    )
    ref(
        "solver-termination",
        outcome_entry,
        "execution",
        {"session_id": solve.session_id, "phase": "solve"},
        "Host-observed Solver termination and budget; independent of test results",
    )
    trajectory = compact_trajectory(stream, inline_chars=trajectory_inline_chars)
    trajectory_path = root / "evidence/trajectory/trajectory.md"
    entry = add("solver-trajectory", trajectory.text, trajectory_path)
    for step in trajectory.steps:
        ref(
            step["step_id"],
            entry,
            "trajectory",
            {
                "solve_session_id": solve.session_id,
                "step_id": step["step_id"],
                "tool_call_id": step.get("tool_call_id"),
                "content_range": {
                    "unit": "lines",
                    "start": step["start"],
                    "end": step["end"],
                },
            },
            "Solver interaction; paired tool result, not current repository state",
        )
    attachments = []
    for name, content in trajectory.attachments.items():
        artifact_id = "output-" + name.removesuffix(".txt")
        path = trajectory_path.parent / "outputs" / name
        attached = add(artifact_id, content, path)
        ref(
            artifact_id,
            attached,
            "trajectory",
            {
                "solve_session_id": solve.session_id,
                "step_id": artifact_id,
                "content_range": {
                    "unit": "lines",
                    "start": 1,
                    "end": max(1, len(content.splitlines())),
                },
            },
            "Complete long content referenced by compact trajectory",
        )
        attachments.append({"evidence_id": artifact_id, "path": str(path)})
    add(
        "trajectory-index",
        {
            "solve_session_id": solve.session_id,
            "path": str(trajectory_path),
            "steps": trajectory.steps,
            "attachments": attachments,
            "stream_integrity": trajectory.stream_integrity.model_dump(mode="json"),
            "solver_outcome": str(outcome_entry.environment_path),
        },
        root / "evidence/trajectory/index.json",
    )
    report_entry = add("test-report", report_data, contract.paths.test_report)
    for i, finding in enumerate(report_data["findings"]):
        ref(
            f"report-{i + 1}",
            report_entry,
            "test_report",
            {"finding_id": finding["finding_id"], "section_pointer": f"/findings/{i}"},
            "Filtered native verification observation",
        )
    reports = []
    declared = {a.artifact_id: a for a in contract.native_verifier.artifacts}
    for captured in capture.entries if capture is not None else ():
        check_cancelled(stop_event)
        artifact = captured.artifact
        if declared.get(artifact.artifact_id) != artifact:
            raise ValueError(
                "diagnostic report is not declared by the benchmark profile"
            )
        name = "report-" + artifact.artifact_id
        record: dict[str, Any] = {
            "evidence_id": name,
            "format": artifact.format,
            "available": captured.available,
        }
        if captured.available:
            if captured.host_path is None:
                raise ValueError("available diagnostic report has no captured file")
            data = captured.host_path.read_bytes()
            if len(data) != captured.byte_count or digest(data) != captured.sha256:
                raise ValueError("captured diagnostic report changed before handoff")
            path = root / "evidence/reports" / (artifact.artifact_id + ".txt")
            full = add(name, data, path)
            ref(
                name,
                full,
                "test_report",
                {
                    "finding_id": name,
                    "section_pointer": "/",
                },
                "Native evaluator output, including diagnostics and reported test details; not a reference solution",
            )
            record.update(path=str(path), byte_count=len(data))
        reports.append(record)
    add(
        "evaluation-report-index",
        {
            "reports": reports,
            "reading": "Read relevant reports by line range; full captured bytes are preserved. The structured TestReport is only a summary. No additional private grader files are exposed.",
        },
        root / "evidence/reports/index.json",
    )
    if history:
        if (
            contract.history.policy != "bounded_host_provided"
            or contract.history.authorized_range is None
        ):
            raise ValueError("unauthorized history")
        pair = contract.history.authorized_range
        for i, item in enumerate(history):
            check_cancelled(stop_event)
            name = f"history-{i + 1:06d}"
            entry = add(
                name,
                item,
                root / f"evidence/history/{name}.json",
                schema_version=history_version,
            )
            content = item["content"]
            locator = {
                "history_artifact_id": name,
                "authorized_revision_pair": {
                    "before": pair.from_revision,
                    "after": pair.to_revision,
                },
                "revision": item["revision"],
                "repo_relative_path": item["path"],
                "blob_digest": digest(content.encode())
                if content is not None
                else None,
                "line_range": {"start": 1, "end": max(1, len(content.splitlines()))}
                if content or history_version == "1"
                else None,
            }
            if history_version == "2":
                locator["presence"] = item["presence"]
            ref(
                name,
                entry,
                "retrospective",
                locator,
                "Host-authorized SWESmith historical file, frozen before solver"
                if history_version == "1"
                else "Host-observed historical file presence and content; correct-to-defective injection, logical inverse repair; not Solver execution",
            )
        add(
            "retrospective",
            {
                "artifacts": [
                    x.entry.artifact_id
                    for x in artifacts
                    if x.entry.artifact_id.startswith("history-")
                ]
            },
            root / "evidence/retrospective.json",
        )
    if source_snapshot is not None:
        source_root = root / "evidence/source-view"
        for record in source_snapshot.entries:
            check_cancelled(stop_event)
            if record["kind"] != "file":
                continue
            path = record["path"]
            source = source_snapshot.file(path)
            check_cancelled(stop_event)
            entry = ArtifactEntry(
                artifact_id="source-" + digest(path.encode()),
                environment_path=source_root / path,
                sha256=record["sha256"],
                byte_count=record["size"],
                media_type="application/octet-stream",
                schema_version=None,
                produced_by_session=solve.session_id,
                rollout_id=solve.rollout_id,
                attempt_id=solve.attempt_id,
                readable_by_roles=("extract", "edit"),
            )
            artifacts.append(LocalArtifact(source, entry))
        add(
            "source-index",
            {
                "observation_id": source_snapshot.observation_id,
                "origin": "solver_before_verifier",
                "root": str(source_root),
                "entries": source_snapshot.entries,
                "symlinks": "Metadata only; targets are not exposed as source files",
            },
            root / "evidence/source-index.json",
            readable_json=True,
        )
    check_cancelled(stop_event)
    content_manifest = ArtifactManifest(
        manifest_id="evidence-content",
        rollout_id=solve.rollout_id,
        entries=tuple(x.entry for x in artifacts),
    )
    inventory = EvidenceInventory(
        schema_version=history_version,
        inventory_id="evidence-inventory",
        artifact_manifest_digest=digest(content_manifest),
        references=tuple(references),
    )
    add(
        "evidence-inventory",
        inventory,
        root / "evidence/inventory.json",
        schema_version=history_version,
    )
    manifest = ArtifactManifest(
        manifest_id="evidence",
        rollout_id=solve.rollout_id,
        entries=tuple(x.entry for x in artifacts),
    )
    manifest_bytes = canonical_bytes(manifest)
    check_cancelled(stop_event)
    atomic_write(destination / "manifest.json", manifest_bytes)
    check_cancelled(stop_event)
    return EvidenceBundle(manifest, inventory, tuple(artifacts))


def validate_references(bundle: EvidenceBundle, ids: tuple[str, ...]) -> None:
    by_id = {ref.evidence_id: ref for ref in bundle.inventory.references}
    entries = {item.entry.artifact_id: item for item in bundle.artifacts}
    for name in ids:
        if name not in by_id:
            raise ValueError(f"unknown evidence reference: {name}")
        reference = by_id[name]
        artifact = entries[reference.artifact_id]
        if digest(artifact.source.read_bytes()) != reference.content_digest:
            raise ValueError("evidence artifact digest mismatch")
