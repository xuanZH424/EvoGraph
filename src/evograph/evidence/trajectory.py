from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from evograph.evidence.jsonl import JsonlEventReader, JsonlIntegrity
from evograph.knowledge.io import digest


@dataclass(frozen=True)
class CompactTrajectory:
    text: str
    steps: tuple[dict[str, Any], ...]
    attachments: dict[str, str]
    stream_integrity: JsonlIntegrity


def compact_trajectory(stream: Path, *, inline_chars: int = 4000) -> CompactTrajectory:
    if inline_chars < 1:
        raise ValueError("inline_chars must be positive")
    records: list[dict[str, Any]] = []
    calls: dict[str, dict[str, Any]] = {}
    results: dict[str, list[dict[str, Any]]] = {}
    seen_events: set[str] = set()
    seen_blocks: set[tuple[str, str]] = set()
    text_blocks: dict[tuple[str, str], dict[str, Any]] = {}

    def append(kind: str, **values: Any) -> dict[str, Any]:
        row = {"kind": kind, **values}
        records.append(row)
        return row

    events = JsonlEventReader(stream)
    for event in events:
        if event.get("type") not in ("assistant", "user"):
            continue
        identity = event.get("uuid")
        if isinstance(identity, str):
            fingerprint = identity + digest(event)
            if fingerprint in seen_events:
                continue
            seen_events.add(fingerprint)
        message = event.get("message", {})
        if not isinstance(message, dict):
            continue
        blocks = message.get("content", [])
        if isinstance(blocks, str):
            blocks = [{"type": "text", "text": blocks}]
        if not isinstance(blocks, list):
            raise ValueError("native message content must be text or blocks")
        message_id = message.get("id") or identity
        for block in blocks:
            if not isinstance(block, dict):
                raise ValueError("native content block must be an object")
            kind = block.get("type")
            if kind == "tool_use":
                call_id = block["id"]
                value = {"name": block["name"], "input": block.get("input", {})}
                if call_id in calls:
                    if any(calls[call_id][k] != v for k, v in value.items()):
                        raise ValueError("conflicting native tool call ID")
                    continue
                calls[call_id] = append("tool", call_id=call_id, **value)
            elif kind == "tool_result":
                call_id = block["tool_use_id"]
                value = {
                    "content": block.get("content", ""),
                    "is_error": block.get("is_error", False),
                }
                detail = event.get("tool_use_result")
                if isinstance(detail, dict):
                    meta = {
                        k: detail[k]
                        for k in (
                            "exit_code",
                            "exitCode",
                            "return_code",
                            "interrupted",
                            "timed_out",
                            "truncated",
                            "is_truncated",
                        )
                        if k in detail
                    }
                    if meta:
                        value["execution"] = meta
                    if not value["content"]:
                        value["content"] = {
                            k: detail[k] for k in ("stdout", "stderr") if k in detail
                        }
                values = results.setdefault(call_id, [])
                if value not in values:
                    values.append(value)
            else:
                if kind in ("text", "thinking"):
                    content = block.get("text" if kind == "text" else "thinking", "")
                    if not content:
                        continue
                elif kind == "redacted_thinking":
                    content = "[Native thinking redacted; content unavailable]"
                else:
                    content = block
                if message_id:
                    key = (
                        str(message_id),
                        digest(json.dumps(block, sort_keys=True).encode()),
                    )
                    if key in seen_blocks:
                        continue
                    seen_blocks.add(key)
                    text_key = (str(message_id), str(kind))
                    previous = text_blocks.get(text_key)
                    if (
                        isinstance(content, str)
                        and previous
                        and isinstance(previous["content"], str)
                    ):
                        if content.startswith(previous["content"]):
                            previous["content"] = content
                            continue
                        if previous["content"].startswith(content):
                            continue
                row = append(event["type"], content=content)
                if message_id and kind in ("text", "thinking"):
                    text_blocks[(str(message_id), str(kind))] = row

    for call_id, values in results.items():
        if call_id not in calls:
            append("orphan_result", call_id=call_id, results=values)
    attachments: dict[str, str] = {}

    def render(value: Any) -> str:
        text = (
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, indent=2)
        )
        if len(text) <= inline_chars:
            return text
        name = digest(text.encode()) + ".txt"
        attachments[name] = text
        return (
            f"[Long content: {len(text)} characters; full content: outputs/{name}]\n"
            + text[: min(300, inline_chars)]
            + "\n[Preview only; read attachment for remaining content]"
        )

    lines = [
        "# Solver trajectory",
        "",
        "Tool calls are paired with their results by ID. Order is call order; parallel completion order may differ.",
        "",
    ]
    if events.integrity.status == "truncated_tail":
        lines.extend(
            [
                "Stream completeness: truncated tail; only complete events are shown. "
                f"Discarded {events.integrity.discarded_bytes} bytes on line "
                f"{events.integrity.discarded_line}. Missing results remain unconfirmed.",
                "",
            ]
        )
    steps = []
    next_line = sum(part.count("\n") + 1 for part in lines) + 1
    for i, row in enumerate(records, 1):
        step_id = f"step-{i:06d}"
        start = next_line
        section_start = len(lines)
        if row["kind"] == "tool":
            call_id = row["call_id"]
            lines.extend(
                [
                    f"## {step_id} Tool {row['name']} ({call_id})",
                    "Input:",
                    render(row["input"]),
                ]
            )
            values = results.get(call_id, [])
            if not values:
                lines.append("Result: unfinished / no result recorded")
            for value in values:
                lines.extend(
                    [
                        "Result: " + ("error" if value["is_error"] else "returned"),
                        render(value["content"]),
                    ]
                )
                if "execution" in value:
                    lines.append(
                        "Execution: "
                        + json.dumps(value["execution"], ensure_ascii=False)
                    )
        elif row["kind"] == "orphan_result":
            lines.extend(
                [
                    f"## {step_id} Unmatched result ({row['call_id']})",
                    render(row["results"]),
                ]
            )
        else:
            lines.extend([f"## {step_id} {row['kind']}", render(row["content"])])
        lines.append("")
        next_line += sum(part.count("\n") + 1 for part in lines[section_start:])
        end = next_line - 2
        steps.append(
            {
                "step_id": step_id,
                "start": start,
                "end": end,
                **({"tool_call_id": row["call_id"]} if "call_id" in row else {}),
            }
        )
    text = "\n".join(lines) + "\n"
    return CompactTrajectory(text, tuple(steps), attachments, events.integrity)
