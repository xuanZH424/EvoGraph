from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
from pathlib import Path
from uuid import uuid4
from typing import Any

from evograph.knowledge.io import atomic_write, canonical_bytes

_registry: ContextVar[Path | None] = ContextVar("evograph_usage_registry", default=None)


@contextmanager
def usage_scope(directory: Path):
    token = _registry.set(_registry.get() or directory.resolve())
    try:
        yield
    finally:
        _registry.reset(token)


class Invocation:
    def __init__(
        self,
        *,
        role: str,
        model: str | None,
        archive: Path | None = None,
        session_id: str | None = None,
        parent_id: str | None = None,
        level: str = "request",
        directory: Path | None = None,
    ):
        self.root = _registry.get() or directory
        self.value: dict[str, Any] = {
            "schema_version": 1,
            "invocation_id": uuid4().hex,
            "role": role,
            "model": model,
            "session_id": session_id,
            "parent_id": parent_id,
            "level": level,
            "archive": str(archive) if archive else None,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "status": "started",
            "usage": None,
            "cost_usd": None,
        }
        self.save()

    def save(self):
        if self.root is not None:
            atomic_write(
                self.root / (self.value["invocation_id"] + ".json"),
                canonical_bytes(self.value),
            )

    def finish(self, status, *, usage=None, cost_usd=None, primary=None):
        self.value.update(
            status=status,
            usage=usage,
            cost_usd=cost_usd,
            finished_at=datetime.now(timezone.utc).isoformat(),
        )
        try:
            self.save()
        except Exception as secondary:
            if primary is None:
                raise
            primary.add_note(
                f"Usage receipt persistence failed: {type(secondary).__name__}"
            )


def read_invocations(directory: Path):
    values = {}
    for path in sorted(directory.glob("*.json")):
        value = json.loads(path.read_bytes())
        identity = value.get("invocation_id")
        if value.get("schema_version") != 1 or identity != path.stem:
            raise ValueError("invalid invocation record identity")
        if identity in values and values[identity] != value:
            raise ValueError("conflicting invocation observations")
        values[identity] = value
    return tuple(values.values())


def claude_usage(final):
    usage = final.get("usage") if isinstance(final, dict) else None
    if not isinstance(usage, dict):
        return None
    parts = [
        usage.get(key)
        for key in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        )
    ]
    return {
        "input_tokens": sum(parts)
        if all(type(n) is int and n >= 0 for n in parts)
        else None,
        "cache_read_tokens": usage.get("cache_read_input_tokens"),
        "output_tokens": usage.get("output_tokens"),
    }


def reconcile_archived_usage(directory: Path) -> None:
    from evograph.evidence.jsonl import JsonlEventReader

    for record in read_invocations(directory):
        if (
            record.get("level") != "session"
            or not record.get("archive")
            or not record.get("session_id")
        ):
            continue
        archive = Path(record["archive"])
        stream = next(
            (
                archive / name
                for name in ("stream.jsonl", "claude-code.txt")
                if (archive / name).is_file()
            ),
            None,
        )
        if stream is None:
            continue
        events = list(JsonlEventReader(stream, allow_truncated_tail=True))
        inits = [
            e
            for e in events
            if e.get("type") == "system" and e.get("subtype") == "init"
        ]
        if not inits:
            record["reconciliation"] = "archive_session_unobserved"
            atomic_write(
                directory / (record["invocation_id"] + ".json"), canonical_bytes(record)
            )
            continue
        if len(inits) != 1 or inits[0].get("session_id") != record["session_id"]:
            record["reconciliation"] = "archive_session_mismatch"
            atomic_write(
                directory / (record["invocation_id"] + ".json"), canonical_bytes(record)
            )
            continue
        results = [e for e in events if e.get("type") == "result"]
        if not results:
            continue
        final = results[-1]
        if final.get("session_id", record["session_id"]) != record["session_id"]:
            raise ValueError("usage result belongs to another session")
        observed = claude_usage(final)
        existing = record.get("usage") or {}
        if observed is not None:
            for key, value in observed.items():
                if value is None:
                    continue
                if existing.get(key) is not None and existing[key] != value:
                    raise ValueError(
                        "conflicting usage observations for one invocation"
                    )
                existing[key] = value
            record["usage"] = existing
        cost = final.get("total_cost_usd")
        if cost is not None:
            if record.get("cost_usd") is not None and record["cost_usd"] != cost:
                raise ValueError("conflicting cost observations for one invocation")
            record["cost_usd"] = cost
        record["supplemental_source"] = str(stream)
        atomic_write(
            directory / (record["invocation_id"] + ".json"), canonical_bytes(record)
        )
