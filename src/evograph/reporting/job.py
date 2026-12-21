import csv
import io
import json
from datetime import datetime, timezone
from pathlib import Path

from evograph.knowledge.bank import open_bank
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.reporting.usage import usage_report


def _json(path):
    return json.loads(path.read_bytes()) if path.is_file() else {}


def _csv(path, fields, rows):
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    atomic_write(path, stream.getvalue().encode())


def write_job_report(
    root: Path, *, invocation_directory: Path | None = None
) -> dict[str, object]:
    root = root.resolve()
    bank = root / "evograph/bank"
    snapshot = open_bank(bank).load()
    graph = snapshot.graph
    nodes = {n.version.node_id: n for n in graph.nodes}
    active = sorted(
        (n for n in graph.nodes if n.activity == "active"),
        key=lambda n: (n.version.routing.name, n.version.node_id),
    )
    at = datetime.now(timezone.utc).isoformat()

    def name(node_id):
        node = nodes.get(node_id)
        return (
            f"{node.version.routing.name} @{node.version.version_no}"
            if node
            else node_id
        )

    calls, trials = [], []
    for trial in sorted(root.iterdir()):
        if (
            not trial.is_dir()
            or trial.name == "evograph"
            or not (trial / "config.json").is_file()
        ):
            continue
        result = _json(trial / "result.json")
        context = result.get("agent_result") or {}
        attempts = sorted(
            (trial / "evograph").glob("attempt-*"),
            key=lambda p: int(p.name.split("-")[-1]),
        )
        for attempt in attempts:
            audit_path = attempt / "invocation-audit.json"
            audit = _json(audit_path)
            valid = audit.get("exposure_verified") is True and not any(
                i.get("fatal") for i in audit.get("issues", [])
            )
            projection = _json(attempt / "projection/projection-manifest.json")
            selected = audit.get(
                "selected_node_ids", projection.get("selected_node_ids", [])
            )
            actual = audit.get("calls", [])
            for call in actual:
                calls.append(
                    {
                        "trial": trial.name,
                        "attempt": attempt.name,
                        "skill": name(call["node_id"])
                        if call.get("node_id")
                        else call.get("invocation_name"),
                        "node_id": call.get("node_id"),
                        "invocation_name": call.get("invocation_name"),
                        "status": call["status"],
                        "audit_valid": valid,
                        "tool_call_id": call["tool_call_id"],
                        "audit_path": str(audit_path),
                    }
                )
            trials.append(
                {
                    "trial": trial.name,
                    "attempt": attempt.name,
                    "selected": "; ".join(name(n) for n in selected),
                    "calls": "; ".join(
                        f"{name(c['node_id']) if c.get('node_id') else c.get('invocation_name')} ({c['status']})"
                        for c in actual
                    ),
                    "audit_status": ("valid" if valid else "invalid")
                    if audit
                    else "not_recorded",
                    "audit_path": str(audit_path) if audit else "",
                    "native_result": str(trial / "result.json"),
                    "native_input_tokens": context.get("n_input_tokens")
                    if attempt == attempts[-1]
                    else None,
                    "native_output_tokens": context.get("n_output_tokens")
                    if attempt == attempts[-1]
                    else None,
                }
            )
    method = root / "evograph"
    _csv(
        method / "skill-calls.csv",
        [
            "trial",
            "attempt",
            "skill",
            "node_id",
            "invocation_name",
            "status",
            "audit_valid",
            "tool_call_id",
            "audit_path",
        ],
        calls,
    )
    _csv(
        method / "trials.csv",
        [
            "trial",
            "attempt",
            "selected",
            "calls",
            "audit_status",
            "audit_path",
            "native_result",
            "native_input_tokens",
            "native_output_tokens",
        ],
        trials,
    )
    registry = invocation_directory or method / "invocations"
    if registry.exists():
        from evograph.runtime.usage import reconcile_archived_usage

        reconcile_archived_usage(registry)
        usage_rows, usage_summary = usage_report(registry)
    else:
        usage_rows = []
        contexts = set(root.rglob("agent-context.json"))
        contexts.update(root.glob("*/evograph/attempt-*/**/agent-context.json"))
        native_results = list(root.glob("*/result.json"))
        native_results += list(root.glob("*/evograph/attempt-*/native/result.json"))
        native_contexts = {
            p.parent / "agent/agent-context.json": p
            for p in native_results
            if not (p.parent / "agent/agent-context.json").is_file()
        }
        contexts.update(native_contexts)
        for path in sorted(contexts):
            archive = path.parent
            rel = archive.relative_to(root)
            recovery = _json(archive / "record-recovery.json")
            context = (
                (_json(native_contexts[path]).get("agent_result") or {})
                if path in native_contexts
                else _json(path)
            )
            session = _json(archive / "session.json")
            reported = recovery.get("reported_usage") or {}
            parts = [
                reported.get(k)
                for k in (
                    "input_tokens",
                    "cache_creation_input_tokens",
                    "cache_read_input_tokens",
                )
            ]
            total_input = (
                sum(parts)
                if all(type(v) is int and v >= 0 for v in parts)
                else context.get("n_input_tokens")
            )
            usage_rows.append(
                {
                    "trial": rel.parts[0],
                    "attempt": next(
                        (p for p in rel.parts if p.startswith("attempt-")),
                        "current native attempt",
                    ),
                    "role": session.get("role", "solve"),
                    "input_tokens_including_cache": total_input,
                    "cache_read_tokens": reported.get(
                        "cache_read_input_tokens", context.get("n_cache_tokens")
                    ),
                    "output_tokens": reported.get(
                        "output_tokens", context.get("n_output_tokens")
                    ),
                    "reported_cost_usd": recovery.get(
                        "reported_cost_usd", context.get("cost_usd")
                    ),
                    "source": "native TrialResult.agent_result"
                    if path in native_contexts
                    else "CLI final result"
                    if reported
                    else "native ATIF observed events",
                    "has_final_result": recovery.get(
                        "has_final_result", "see native logs"
                    ),
                    "archive": str(archive),
                }
            )
        for path in sorted(root.glob("**/api-usage/*/*.json")):
            record = _json(path)
            usage = record.get("usage") or {}
            rel = path.relative_to(root)
            details = usage.get("prompt_tokens_details") or {}
            usage_rows.append(
                {
                    "trial": rel.parts[0],
                    "attempt": next(
                        (p for p in rel.parts if p.startswith("attempt-")), ""
                    ),
                    "role": path.parent.name,
                    "input_tokens_including_cache": usage.get(
                        "prompt_tokens", usage.get("input_tokens")
                    ),
                    "cache_read_tokens": details.get("cached_tokens"),
                    "output_tokens": usage.get(
                        "completion_tokens", usage.get("output_tokens")
                    ),
                    "reported_cost_usd": None,
                    "source": "provider response usage",
                    "has_final_result": record.get("status"),
                    "archive": str(path),
                }
            )
        usage_summary = {"coverage": "legacy_unindexed", "unknown_scope": True}
    atomic_write(method / "usage-summary.json", canonical_bytes(usage_summary))
    _csv(
        method / "phase-tokens.csv",
        [
            "trial",
            "attempt",
            "invocation_id",
            "parent_id",
            "session_id",
            "role",
            "input_tokens_including_cache",
            "cache_read_tokens",
            "output_tokens",
            "reported_cost_usd",
            "source",
            "has_final_result",
            "archive",
            "counted_fields",
            "unknown_fields",
        ],
        usage_rows,
    )
    return {
        "job": str(root),
        "active_skills": len(active),
        "historical_versions": len(nodes) - len(active),
        "edges": len(graph.edges),
        "trial_attempts": len(trials),
        "skill_calls": len(calls),
        "generated_at": at,
    }
