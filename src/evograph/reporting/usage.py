from pathlib import Path
from typing import TypeGuard
import math

from evograph.runtime.usage import read_invocations

_COUNTERS = ("input_tokens", "cache_read_tokens", "output_tokens", "cost_usd")


def _known(value: object) -> TypeGuard[int | float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def usage_report(directory: Path):
    records = read_invocations(directory)
    by_id = {r["invocation_id"]: r for r in records}
    totals = dict.fromkeys(_COUNTERS, 0)
    unknown = []
    rows = []
    for record in records:
        usage = record.get("usage") or {}
        values = {**usage, "cost_usd": record.get("cost_usd")}
        parent = by_id.get(record.get("parent_id"))
        parent_values = (
            {**(parent.get("usage") or {}), "cost_usd": parent.get("cost_usd")}
            if parent
            else {}
        )
        included = []
        missing = []
        for key in _COUNTERS:
            if parent and _known(parent_values.get(key)):
                continue
            value = values.get(key)
            if _known(value):
                totals[key] += value
                included.append(key)
            else:
                missing.append(key)
        if missing:
            unknown.append(
                {
                    "invocation_id": record["invocation_id"],
                    "role": record["role"],
                    "status": record["status"],
                    "fields": missing,
                }
            )
        rows.append(
            {
                "invocation_id": record["invocation_id"],
                "parent_id": record.get("parent_id"),
                "role": record["role"],
                "session_id": record.get("session_id"),
                "input_tokens_including_cache": usage.get("input_tokens"),
                "cache_read_tokens": usage.get("cache_read_tokens"),
                "output_tokens": usage.get("output_tokens"),
                "reported_cost_usd": record.get("cost_usd"),
                "source": "invocation registry",
                "has_final_result": record["status"],
                "archive": record.get("archive"),
                "counted_fields": ";".join(included),
                "unknown_fields": ";".join(missing),
            }
        )
    return rows, {
        "invocations": len(records),
        "known_subtotals": totals,
        "unknown": unknown,
        "coverage": "registered_invocations",
        "registry": str(directory),
    }
