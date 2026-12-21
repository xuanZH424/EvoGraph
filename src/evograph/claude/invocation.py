from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Literal

from evograph.claude.projection import ProjectionManifest
from evograph.domain.base import ContractModel, Identifier, SchemaVersion
from evograph.domain.skill import VersionNodeId
from evograph.evidence.jsonl import JsonlEventReader, JsonlIntegrity
from evograph.knowledge.io import digest


class InvocationIssue(ContractModel):
    kind: str
    event_index: int | None = None
    detail: str
    fatal: bool = False


class SkillInvocation(ContractModel):
    tool_call_id: str
    invocation_name: str | None
    node_id: VersionNodeId | None
    status: Literal["succeeded", "failed", "unfinished", "unregistered", "invalid"]
    tool_use_event_index: int
    tool_result_event_index: int | None = None


class InvocationAudit(ContractModel):
    schema_version: SchemaVersion = "1"
    session_id: Identifier
    snapshot_id: Identifier
    selected_node_ids: tuple[VersionNodeId, ...]
    exposed_node_ids: tuple[VersionNodeId, ...]
    exposed_invocation_names: tuple[str, ...]
    invoked_node_ids: tuple[VersionNodeId, ...]
    calls: tuple[SkillInvocation, ...]
    issues: tuple[InvocationIssue, ...]
    exposure_verified: bool
    stream_integrity: JsonlIntegrity | None = None

    def require_valid(self) -> None:
        if not self.exposure_verified or any(issue.fatal for issue in self.issues):
            raise InvocationAuditError(self)


class InvocationAuditError(ValueError):
    def __init__(self, report: InvocationAudit):
        self.report = report
        reasons = "; ".join(issue.detail for issue in report.issues)
        super().__init__(f"Skill invocation audit is not trustworthy: {reasons}")


def read_stream_events(path: Path) -> JsonlEventReader:
    return JsonlEventReader(path)


def audit_skill_invocations(
    events: Iterable[Mapping[str, Any]],
    manifest: ProjectionManifest,
    *,
    session_id: str,
    strict: bool = True,
) -> InvocationAudit:
    registered = {item.invocation_name: item for item in manifest.packages}
    issues: list[InvocationIssue] = []
    exposed: tuple[str, ...] = ()
    exposure_verified = False
    init_seen = False
    uses: dict[str, str] = {}
    results: dict[str, str] = {}
    calls: dict[str, SkillInvocation] = {}

    def issue(
        kind: str, index: int | None, detail: str, *, fatal: bool = False
    ) -> None:
        issues.append(
            InvocationIssue(kind=kind, event_index=index, detail=detail, fatal=fatal)
        )

    for index, event in enumerate(events):
        event_type = event.get("type")
        if event_type == "system" and event.get("subtype") == "init":
            if init_seen:
                issue(
                    "duplicate_init",
                    index,
                    "multiple initialization events in a fresh session",
                    fatal=True,
                )
                continue
            init_seen = True
            if event.get("session_id") != session_id:
                issue(
                    "session_mismatch",
                    index,
                    "initialization belongs to a different session",
                    fatal=True,
                )
                continue
            names = event.get("skills")
            if (
                not isinstance(names, list)
                or any(not isinstance(name, str) for name in names)
                or len(names) != len(set(names))
            ):
                issue(
                    "invalid_exposure",
                    index,
                    "native initialization must declare unique Skill names",
                    fatal=True,
                )
                continue
            exposed = tuple(name for name in names if isinstance(name, str))
            exposure_verified = set(exposed) == set(registered)
            if not exposure_verified:
                issue(
                    "exposure_mismatch",
                    index,
                    "native exposed Skills differ from the selected projection",
                    fatal=True,
                )
            continue
        if event_type not in ("assistant", "user"):
            continue
        if event.get("session_id") != session_id:
            issue(
                "session_mismatch",
                index,
                "conversation event belongs to a different session",
                fatal=True,
            )
            continue
        if event.get("parent_tool_use_id") is not None:
            issue(
                "unexpected_subagent",
                index,
                "nested agent events are outside the single solver session",
                fatal=True,
            )
            continue
        message = event.get("message")
        if not isinstance(message, Mapping):
            issue(
                "invalid_message",
                index,
                "conversation message is not an object",
                fatal=True,
            )
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, Mapping):
                continue
            if event_type == "assistant" and block.get("type") == "tool_use":
                call_id = block.get("id")
                if not isinstance(call_id, str) or not call_id:
                    issue(
                        "invalid_call_id",
                        index,
                        "tool use has no stable call ID",
                        fatal=True,
                    )
                    continue
                if call_id in uses:
                    if uses[call_id] != digest(dict(block)):
                        issue(
                            "conflicting_call_id",
                            index,
                            "a tool call ID identifies conflicting tool uses",
                            fatal=True,
                        )
                    continue
                uses[call_id] = digest(dict(block))
                if block.get("name") != "Skill":
                    continue
                if not init_seen:
                    issue(
                        "call_before_init",
                        index,
                        "Skill invocation precedes native initialization",
                        fatal=True,
                    )
                arguments = block.get("input")
                name = (
                    arguments.get("skill") if isinstance(arguments, Mapping) else None
                )
                if not isinstance(name, str) or not name:
                    name = None
                package = registered.get(name) if name is not None else None
                eligible = package is not None and name in exposed
                calls[call_id] = SkillInvocation(
                    tool_call_id=call_id,
                    invocation_name=name,
                    node_id=package.node_id if eligible else None,
                    status="unfinished" if eligible else "unregistered",
                    tool_use_event_index=index,
                )
                if not eligible:
                    issue(
                        "unregistered_call",
                        index,
                        "Skill request is not an exact exposed invocation name",
                    )
            elif event_type == "user" and block.get("type") == "tool_result":
                call_id = block.get("tool_use_id")
                if not isinstance(call_id, str) or not call_id:
                    issue(
                        "invalid_result_id",
                        index,
                        "tool result has no stable call ID",
                        fatal=True,
                    )
                    continue
                signature = digest(
                    {
                        "block": dict(block),
                        "native_result": event.get("tool_use_result"),
                    }
                )
                if call_id in results:
                    if results[call_id] != signature:
                        issue(
                            "conflicting_result",
                            index,
                            "a tool call ID has conflicting results",
                            fatal=True,
                        )
                    continue
                results[call_id] = signature
                if call_id not in uses:
                    issue(
                        "orphan_result",
                        index,
                        "tool result has no preceding tool use; invocation cannot be confirmed",
                    )
                    continue
                if call_id not in calls:
                    continue
                call = calls[call_id]
                native_result = event.get("tool_use_result")
                claimed_success = (
                    isinstance(native_result, Mapping)
                    and native_result.get("success") is True
                )
                failed = block.get("is_error") is True or (
                    isinstance(native_result, Mapping)
                    and native_result.get("success") is False
                )
                if "is_error" in block and not isinstance(block["is_error"], bool):
                    issue(
                        "invalid_result",
                        index,
                        "is_error must be a boolean",
                        fatal=True,
                    )
                    status = "invalid"
                elif failed:
                    if claimed_success:
                        issue(
                            "contradictory_result",
                            index,
                            "native success marker contradicts the error result",
                            fatal=True,
                        )
                    status = "failed"
                elif claimed_success:
                    if native_result.get("commandName") != call.invocation_name:
                        issue(
                            "result_alias_mismatch",
                            index,
                            "successful Skill result identifies a different alias",
                            fatal=True,
                        )
                        status = "invalid"
                    elif call.node_id is None:
                        issue(
                            "unregistered_success",
                            index,
                            "successful Skill invocation is outside the exposed projection",
                            fatal=True,
                        )
                        status = "unregistered"
                    else:
                        status = "succeeded"
                else:
                    issue(
                        "unconfirmed_result",
                        index,
                        "Skill result lacks native structured success; no invocation is counted",
                    )
                    status = "invalid"
                calls[call_id] = call.model_copy(
                    update={"status": status, "tool_result_event_index": index}
                )
    if not init_seen:
        issue(
            "missing_init",
            None,
            "native initialization is missing; exposure cannot be verified",
            fatal=True,
        )
    invoked = tuple(
        dict.fromkeys(
            call.node_id
            for call in calls.values()
            if call.status == "succeeded" and call.node_id is not None
        )
    )
    report = InvocationAudit(
        session_id=session_id,
        snapshot_id=manifest.snapshot_id,
        selected_node_ids=manifest.selected_node_ids,
        exposed_node_ids=tuple(
            package.node_id
            for package in manifest.packages
            if package.invocation_name in exposed
        ),
        exposed_invocation_names=exposed,
        invoked_node_ids=invoked,
        calls=tuple(calls.values()),
        issues=tuple(issues),
        exposure_verified=exposure_verified,
    )
    if strict:
        report.require_valid()
    return report


def audit_skill_stream(
    path: Path,
    manifest: ProjectionManifest,
    *,
    session_id: str,
    strict: bool = True,
) -> InvocationAudit:
    events = read_stream_events(path)
    report = audit_skill_invocations(
        events, manifest, session_id=session_id, strict=False
    ).model_copy(update={"stream_integrity": events.integrity})
    if strict:
        report.require_valid()
    return report
