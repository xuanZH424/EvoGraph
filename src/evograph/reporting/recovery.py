import json
import tempfile
from pathlib import Path

from harbor.agents.installed.claude_code import ClaudeCode
from harbor.models.agent.context import AgentContext
from evograph.integrations.harbor.compat import (
    native_session_directory,
    convert_preserved_events,
)
from evograph.knowledge.io import atomic_write, canonical_bytes, digest


def recover_session(archive: Path) -> dict[str, object]:
    archive = archive.resolve()
    if (archive / "trajectory.json").exists() and not (
        archive / "record-recovery.json"
    ).exists():
        return {"archive": str(archive), "status": "preserved_existing_trajectory"}
    stream = archive / "stream.jsonl"
    if not stream.exists():
        stream = archive / "claude-code.txt"
    if not stream.exists():
        return {"archive": str(archive), "status": "missing_stream"}
    raw = stream.read_bytes()
    final = None
    session_id = None
    malformed = 0
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            malformed += 1
            continue
        if not isinstance(event, dict):
            malformed += 1
            continue
        session_id = session_id or event.get("session_id") or event.get("sessionId")
        if event.get("type") == "result":
            final = event
    if stream.name != "claude-code.txt":
        atomic_write(archive / "claude-code.txt", raw)
    agent = ClaudeCode(logs_dir=archive)
    native = native_session_directory(agent)
    context = AgentContext()
    if native is not None:
        agent.populate_context_post_run(context)
        if context.is_empty():
            return {"archive": str(archive), "status": "native_conversion_failed"}
        origin = "native_session"
    else:
        with tempfile.TemporaryDirectory(prefix="evograph-stream-recovery-") as tmp:
            source = Path(tmp) / "preserved-stream.jsonl"
            source.write_bytes(raw)
            trajectory = convert_preserved_events(agent, Path(tmp))
        if trajectory is None:
            return {"archive": str(archive), "status": "no_convertible_events"}
        if session_id:
            trajectory.session_id = session_id
        else:
            return {"archive": str(archive), "status": "missing_session_identity"}
        atomic_write(archive / "trajectory.json", canonical_bytes(trajectory))
        if trajectory.final_metrics:
            metrics = trajectory.final_metrics
            context = AgentContext(
                n_input_tokens=metrics.total_prompt_tokens,
                n_cache_tokens=metrics.total_cached_tokens,
                n_output_tokens=metrics.total_completion_tokens,
                cost_usd=metrics.total_cost_usd,
            )
        origin = "stream_only"
    atomic_write(archive / "agent-context.json", canonical_bytes(context))
    record = {
        "archive": str(archive),
        "status": "exported",
        "origin": origin,
        "source_sha256": digest(raw),
        "has_final_result": final is not None,
        "malformed_lines": malformed,
        "session_id": session_id,
        "reported_usage": final.get("usage") if final else None,
        "reported_cost_usd": final.get("total_cost_usd") if final else None,
        "limitations": (
            []
            if native
            else [
                "Native session files and initial user prompt were not preserved; timestamps may be absent."
            ]
        )
        + ([] if final else ["No final CLI result; observed usage may be partial."]),
        "native_result_updated": False,
    }
    atomic_write(archive / "record-recovery.json", canonical_bytes(record))
    return record


def recover_job_records(root: Path) -> dict[str, object]:
    root = root.resolve()
    archives = {p.parent for p in root.glob("*/agent/stream.jsonl")}
    archives.update(p.parent for p in root.glob("*/agent/claude-code.txt"))
    archives.update(p.parent for p in root.glob("*/evograph/attempt-*/**/stream.jsonl"))
    archives.update(
        p.parent for p in root.glob("*/evograph/attempt-*/**/claude-code.txt")
    )
    results = []
    for archive in sorted(archives):
        if (archive / "native-records.json").exists():
            continue
        try:
            results.append(recover_session(archive))
        except Exception as error:  # noqa: BLE001
            results.append(
                {
                    "archive": str(archive),
                    "status": "export_failed",
                    "error_type": type(error).__name__,
                    "error": str(error),
                }
            )
    report: dict[str, object] = {
        "job": str(root),
        "sessions": results,
        "native_results_updated": False,
    }
    atomic_write(root / "evograph/record-recovery.json", canonical_bytes(report))
    return report
