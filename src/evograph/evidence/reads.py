from __future__ import annotations

from pathlib import Path, PurePosixPath

from evograph.claude.session import SessionSpec
from evograph.domain.base import ContractModel
from evograph.evidence.jsonl import JsonlEventReader, JsonlIntegrity
from evograph.domain.evidence import ArtifactManifest, ContentRange, ReadReceipt
from evograph.knowledge.io import digest


class ReadAudit(ContractModel):
    receipts: tuple[ReadReceipt, ...]
    stream_integrity: JsonlIntegrity


def audit_read_stream(
    stream: Path,
    session: SessionSpec,
    manifest: ArtifactManifest,
    *,
    allow_truncated_tail: bool = False,
    artifact_contents: dict[str, Path] | None = None,
) -> ReadAudit:
    artifacts = {str(e.environment_path): e for e in manifest.entries}
    calls = {}
    receipts = []
    events = JsonlEventReader(stream, allow_truncated_tail=allow_truncated_tail)
    for event in events:
        if event.get("session_id", session.session_id) != session.session_id:
            raise ValueError("read observation belongs to another session")
        message = event.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content", [])
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Read":
                args = block.get("input", {})
                path = args.get("file_path")
                if isinstance(path, str):
                    native = PurePosixPath(path)
                    if not native.is_absolute():
                        native = PurePosixPath(session.cwd) / native
                    entry = artifacts.get(str(native))
                    if entry:
                        calls[block["id"]] = (entry, args)
            elif (
                block.get("type") == "tool_result" and block.get("tool_use_id") in calls
            ):
                entry, args = calls.pop(block["tool_use_id"])
                failed = block.get("is_error") is True
                native_result = event.get("tool_use_result")
                file = (
                    native_result.get("file", {})
                    if isinstance(native_result, dict)
                    else {}
                )
                observed_range = None
                complete = False
                if (
                    file.get("filePath") == str(entry.environment_path)
                    and all(
                        type(file.get(k)) is int and file[k] > 0
                        for k in ("startLine", "numLines", "totalLines")
                    )
                    and file["startLine"] + file["numLines"] - 1 <= file["totalLines"]
                ):
                    observed_range = ContentRange(
                        unit="lines",
                        start=file["startLine"],
                        end=file["startLine"] + file["numLines"] - 1,
                    )
                    complete = (
                        observed_range.start == 1
                        and observed_range.end >= file["totalLines"]
                    )
                status = "tool_error" if failed else "success"
                verified_content = False
                if (
                    artifact_contents is not None
                    and entry.artifact_id in artifact_contents
                ):
                    raw = artifact_contents[entry.artifact_id].read_bytes()
                    if digest(raw) != entry.sha256:
                        status = "digest_mismatch"
                    elif observed_range is None or not isinstance(
                        file.get("content"), str
                    ):
                        status = "tool_error"
                    else:
                        try:
                            text = raw.decode("utf-8").replace("\r\n", "\n")
                            returned = file["content"]
                            lines = text.split("\n")
                            verified_content = (
                                len(lines) == file["totalLines"]
                                and lines[observed_range.start - 1 : observed_range.end]
                                == returned.split("\n")
                            ) and (not complete or returned == text)
                            if not verified_content:
                                status = "digest_mismatch"
                        except UnicodeDecodeError:
                            status = "tool_error"
                if (
                    complete
                    and not verified_content
                    and isinstance(file.get("content"), str)
                    and digest(file["content"].encode()) != entry.sha256
                ):
                    status = "digest_mismatch"
                truncated = (
                    not complete or "truncated" in str(block.get("content", "")).lower()
                )
                receipts.append(
                    ReadReceipt(
                        session_id=session.session_id,
                        role=session.role,
                        delivery="tool_result",
                        tool_call_id=block["tool_use_id"],
                        artifact_id=entry.artifact_id,
                        resolved_path=entry.environment_path,
                        expected_digest=entry.sha256,
                        returned_range=observed_range,
                        result_status=status,
                        truncated=truncated,
                    )
                )
    return ReadAudit(receipts=tuple(receipts), stream_integrity=events.integrity)


def audit_reads(
    stream: Path,
    session: SessionSpec,
    manifest: ArtifactManifest,
    *,
    allow_truncated_tail: bool = False,
    artifact_contents: dict[str, Path] | None = None,
) -> tuple[ReadReceipt, ...]:
    return audit_read_stream(
        stream,
        session,
        manifest,
        allow_truncated_tail=allow_truncated_tail,
        artifact_contents=artifact_contents,
    ).receipts
