from __future__ import annotations

import json
import re
from collections.abc import Mapping

from evograph.domain.evidence import TestCounts, TestFinding, TestPhase, TestReport
from evograph.domain.task import TaskContract
from evograph.runtime.feedback import NativeOutputCapture, build_minimal_test_report


_REPOSITORY_TEXT = {
    "swesmith": {"repository-test-log"},
    "swebenchpro": {"repository-test-stdout", "repository-test-stderr"},
}


def normalize_feedback(
    capture: NativeOutputCapture,
    contract: TaskContract,
    *,
    rewards: Mapping[str, object] | None,
    verification_error: Exception | None,
    max_bytes: int = 4_000_000,
) -> TestReport:
    report = build_minimal_test_report(
        capture,
        report_id="native-report",
        rewards=rewards,
        verification_error=verification_error,
    )
    counts: dict[str, int | None] | None = None
    basis = None
    phases: set[TestPhase] = set()
    phase_sources: dict[TestPhase, set[str]] = {}
    count_sources: tuple[str, ...] = ()
    source_findings: list[TestFinding] = []
    truncated = False
    parsed = False
    declared = {
        artifact.artifact_id: artifact
        for artifact in contract.native_verifier.artifacts
    }
    for entry in capture.entries:
        artifact_id = entry.artifact.artifact_id
        if declared.get(artifact_id) != entry.artifact:
            raise ValueError("feedback source is not declared by the benchmark profile")
        if not entry.available or entry.host_path is None:
            continue
        evidence_ref = "report-" + artifact_id
        with entry.host_path.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            truncated = True
            continue
        kind = entry.artifact.format
        try:
            if (
                kind == "swebench_report"
                and contract.runtime.benchmark_profile_id == "swebench"
            ):
                document = json.loads(raw)
                if not isinstance(document, dict):
                    continue
                instance = document.get(contract.task_identity)
                if not isinstance(instance, dict) or not isinstance(
                    instance.get("tests_status"), dict
                ):
                    continue
                groups = instance["tests_status"]
                outcomes: dict[str, str] = {}
                for group in groups.values():
                    if not isinstance(group, dict):
                        raise TypeError("invalid tests_status")
                    for status, label in (("success", "passed"), ("failure", "failed")):
                        names = group.get(status, [])
                        if not isinstance(names, list) or not all(
                            isinstance(x, str) for x in names
                        ):
                            raise ValueError("invalid status list")
                        for name in names:
                            if name in outcomes and outcomes[name] != label:
                                raise ValueError("conflicting test status")
                            outcomes[name] = label
                if outcomes:
                    counts = {
                        k: sum(v == k for v in outcomes.values())
                        for k in ("passed", "failed", "skipped", "errors")
                    }
                    counts["skipped"] = counts["errors"] = None
                    basis = "evaluation_membership"
                    parsed = True
                    count_sources = (evidence_ref,)
            elif (
                kind == "swebenchpro_test_results"
                and contract.runtime.benchmark_profile_id == "swebenchpro"
            ):
                tests = json.loads(raw)["tests"]
                if not isinstance(tests, list):
                    raise ValueError("invalid tests array")
                labels = {
                    "PASSED": "passed",
                    "FAILED": "failed",
                    "SKIPPED": "skipped",
                    "ERROR": "errors",
                }
                if tests and all(
                    isinstance(t, dict) and t.get("status") in labels for t in tests
                ):
                    counts = {
                        k: sum(labels[t["status"]] == k for t in tests)
                        for k in labels.values()
                    }
                    basis = "native_test_status"
                    parsed = True
                    phases.add("execute")
                    count_sources = (evidence_ref,)
            elif kind == "text":
                text = raw.decode("utf-8", errors="replace")
                signals: set[TestPhase] = set()
                for pattern, phase in (
                    (
                        r"(?m)^.*(?:SyntaxError:|compilation terminated\.|error: command .* failed|BUILD FAILED)",
                        "compile",
                    ),
                    (
                        r"(?m)^.*(?:ERROR collecting|errors? during collection)",
                        "collect",
                    ),
                    (r"(?m)^.*(?:AssertionError|FAIL: |FAILED )", "assertion"),
                ):
                    if re.search(pattern, text):
                        signals.add(phase)
                if artifact_id not in _REPOSITORY_TEXT.get(
                    contract.runtime.benchmark_profile_id, set()
                ):
                    if signals:
                        source_findings.append(
                            TestFinding(
                                finding_id="verifier-signal-" + artifact_id,
                                stage="unknown",
                                category="verifier_output_failure_signal",
                                observation="Verifier output contains a failure signal. Its source does not establish a repository test failure or execution phase.",
                                allowed_source_locations=(),
                                evidence_refs=(evidence_ref,),
                                certainty="observed",
                            )
                        )
                    continue
                phases.update(signals)
                for phase in signals:
                    phase_sources.setdefault(phase, set()).add(evidence_ref)
                if (
                    entry.artifact.artifact_id == "repository-test-log"
                    and contract.runtime.benchmark_profile_id == "swesmith"
                ):
                    summaries = re.findall(
                        r"(?m)^=+\s+(.+?)\s+in\s+[0-9.]+s.*=+\s*$", text
                    )
                    if summaries:
                        matches = re.findall(
                            r"(\d+) (passed|failed|skipped|error|errors)\b",
                            summaries[-1],
                        )
                        if matches:
                            counts = {
                                k: 0 for k in ("passed", "failed", "skipped", "errors")
                            }
                            for number, label in matches:
                                counts["errors" if label == "error" else label] = int(
                                    number
                                )
                            basis = "runner_summary"
                            parsed = True
                            count_sources = (evidence_ref,)
                            phases.add(
                                "collect"
                                if "collection" in summaries[-1]
                                or (
                                    "collect" in phases
                                    and not counts["passed"]
                                    and not counts["failed"]
                                )
                                else "execute"
                            )
                    if not summaries:
                        matches = re.findall(
                            r"(?m)^Ran (\d+) tests? in [0-9.]+s\s*$\n+((?:OK|FAILED)(?: \([^\n]+\))?)",
                            text,
                        )
                        if matches:
                            total, outcome = matches[-1]
                            details = dict(
                                re.findall(
                                    r"(failures|errors|skipped|expected failures|unexpected successes)=(\d+)",
                                    outcome,
                                )
                            )
                            failed = int(details.get("failures", 0)) + int(
                                details.get("unexpected successes", 0)
                            )
                            errors = int(details.get("errors", 0))
                            skipped = int(details.get("skipped", 0)) + int(
                                details.get("expected failures", 0)
                            )
                            passed = int(total) - failed - errors - skipped
                            if passed >= 0 and (
                                outcome.startswith("OK") or failed + errors > 0
                            ):
                                counts = {
                                    "passed": passed,
                                    "failed": failed,
                                    "skipped": skipped,
                                    "errors": errors,
                                }
                                parsed, basis = True, "runner_summary"
                                phases.add("execute")
                                count_sources = (evidence_ref,)
        except (ValueError, KeyError, TypeError):
            source_findings.append(
                TestFinding(
                    finding_id="unparsed-" + artifact_id,
                    stage="unknown",
                    category="unparsed_native_report",
                    observation="The captured report could not be interpreted using its declared format. Repository results from this source remain unknown.",
                    allowed_source_locations=(),
                    evidence_refs=(evidence_ref,),
                    certainty="unknown",
                )
            )
    findings = list(report.findings)
    if counts is not None:
        findings[0] = findings[0].model_copy(
            update={
                "observation": findings[0].observation.replace(
                    "Repository test details have not been parsed.",
                    "Repository statistics are reported separately below.",
                )
            }
        )
        findings.append(
            TestFinding(
                finding_id="repository-outcomes",
                stage="execute"
                if "execute" in phases
                else "collect"
                if "collect" in phases
                else "unknown",
                category="repository_test_counts",
                observation=(
                    "Counts are evaluator success/failure classifications of repository tests; missing or skipped tests may be classified. This does not establish test command execution."
                    if basis == "evaluation_membership"
                    else "Native repository test results were parsed. Read the attached native reports for diagnostic details."
                ),
                allowed_source_locations=(),
                evidence_refs=count_sources,
                certainty="observed",
            )
        )
    for phase in sorted(phases):
        if phase != "execute":
            findings.append(
                TestFinding(
                    finding_id=f"phase-{phase}",
                    stage=phase,
                    category="phase_failure_signal",
                    observation=f"Repository runner output contains a recognized {phase} failure signal. Read the attached source reports for details.",
                    allowed_source_locations=(),
                    evidence_refs=tuple(sorted(phase_sources.get(phase, ()))),
                    certainty="observed",
                )
            )
    return report.model_copy(
        update={
            "execution": report.execution.model_copy(
                update={
                    "command_started": True if phases else None,
                    "phases_observed": tuple(sorted(phases)) or ("unknown",),
                }
            ),
            "outcome": report.outcome.model_copy(
                update={
                    "counts": TestCounts(
                        level="repository_tests", basis=basis, **counts
                    )
                }
            )
            if counts is not None
            else report.outcome,
            "findings": tuple(findings + source_findings),
            "availability": report.availability.model_copy(
                update={
                    "truncation": truncated,
                    "parser_status": "parsed"
                    if parsed and not truncated and not source_findings
                    else "partial"
                    if phases or report.availability.raw_logs_available
                    else report.availability.parser_status,
                }
            ),
        }
    )
