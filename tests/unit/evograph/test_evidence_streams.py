import json
from uuid import uuid4

import pytest

from evograph.claude.invocation import InvocationAuditError, audit_skill_stream
from evograph.claude.projection import ProjectionManifest, project_selected
from evograph.claude.session import SessionSpec
from evograph.domain.evidence import ArtifactEntry, ArtifactManifest
from evograph.evidence.jsonl import JsonlCorruptionError
from evograph.evidence.reads import audit_read_stream
from evograph.evidence.trajectory import compact_trajectory
from evograph.integrations.harbor.solver_agent import EvoGraphClaudeCode
from evograph.knowledge.io import digest
from harbor.models.agent.context import AgentContext
from tests.unit.evograph.knowledge_support import setup

pytestmark = pytest.mark.unit


def session():
    return SessionSpec(
        role="extract",
        session_id=str(uuid4()),
        rollout_id="rollout",
        attempt_id="extract-1",
        executable_path="/tools/claude",
        cli_version="2.1.229",
        model_config_ref="model",
        cwd="/testbed",
        user="author",
        group="author",
        home="/home/author",
        claude_config_dir="/home/author/config",
        tool_profile="extract",
        access_manifest={"read_paths": ["/testbed"], "write_paths": ["/output"]},
        user_prompt_path="/input/prompt.txt",
        stdout_path="/logs/stdout",
        stderr_path="/logs/stderr",
        stream_path="/logs/events",
        timeout_sec=10.0,
        expected_outputs=("/output/experience.json",),
    )


def message(spec, kind, block, **extra):
    return {
        "type": kind,
        "session_id": spec.session_id,
        "message": {"content": [block]},
        **extra,
    }


def write_stream(path, events, tail=b""):
    path.write_bytes(b"".join(json.dumps(e).encode() + b"\n" for e in events) + tail)


@pytest.mark.parametrize("tail", [b'{"message":', b'{"message":"\xe4\xb8'])
def test_skill_audit_and_trajectory_preserve_proven_success_and_pending_call(
    tmp_path, tail
):
    _, snapshot, _, _ = setup(tmp_path)
    projection = project_selected(
        snapshot,
        repo_id="owner/repo",
        selected_node_ids=("A@1",),
        destination=tmp_path / "projection",
    )
    spec = session()
    name = projection.manifest.packages[0].invocation_name
    events = [
        {
            "type": "system",
            "subtype": "init",
            "session_id": spec.session_id,
            "skills": [name],
        }
    ]
    events.extend(
        [
            message(
                spec,
                "assistant",
                {
                    "type": "tool_use",
                    "id": "done",
                    "name": "Skill",
                    "input": {"skill": name},
                },
            ),
            message(
                spec,
                "user",
                {"type": "tool_result", "tool_use_id": "done", "content": "done"},
                tool_use_result={"success": True, "commandName": name},
            ),
            message(
                spec,
                "assistant",
                {
                    "type": "tool_use",
                    "id": "pending",
                    "name": "Skill",
                    "input": {"skill": name},
                },
            ),
        ]
    )
    source = tmp_path / "stream"
    write_stream(source, events, tail)

    audit = audit_skill_stream(source, projection.manifest, session_id=spec.session_id)
    trajectory = compact_trajectory(source)

    assert audit.invoked_node_ids == ("A@1",)
    assert [(call.tool_call_id, call.status) for call in audit.calls] == [
        ("done", "succeeded"),
        ("pending", "unfinished"),
    ]
    assert audit.stream_integrity == trajectory.stream_integrity
    assert trajectory.stream_integrity.status == "truncated_tail"
    assert [step["tool_call_id"] for step in trajectory.steps] == ["done", "pending"]
    for step in trajectory.steps:
        section = trajectory.text.splitlines()[step["start"] - 1 : step["end"]]
        assert step["tool_call_id"] in section[0]
    assert "unfinished" in trajectory.text


def test_missing_initialization_is_not_repaired_by_partial_stream_tolerance(tmp_path):
    source = tmp_path / "stream"
    source.write_bytes(b'{"message":')
    projection = ProjectionManifest(
        snapshot_id="view", repo_id="owner/repo", selected_node_ids=(), packages=()
    )
    with pytest.raises(InvocationAuditError) as error:
        audit_skill_stream(source, projection, session_id="session")
    assert error.value.report.exposure_verified is False
    assert error.value.report.stream_integrity.status == "truncated_tail"


@pytest.mark.parametrize("failed", [False, True])
def test_read_audit_preserves_actual_results_but_not_partial_result(tmp_path, failed):
    spec = session()
    content = "one line\n"
    artifact = ArtifactEntry(
        artifact_id="input",
        environment_path="/testbed/input.md",
        sha256=digest(content.encode()),
        byte_count=len(content.encode()),
        media_type="text/plain",
        schema_version=None,
        produced_by_session=None,
        rollout_id=spec.rollout_id,
        attempt_id=spec.attempt_id,
        readable_by_roles=("extract",),
    )
    manifest = ArtifactManifest(
        manifest_id="inputs", rollout_id=spec.rollout_id, entries=(artifact,)
    )
    events = [
        message(
            spec,
            "assistant",
            {
                "type": "tool_use",
                "id": "read-one",
                "name": "Read",
                "input": {"file_path": "input.md"},
            },
        ),
        message(
            spec,
            "user",
            {
                "type": "tool_result",
                "tool_use_id": "read-one",
                "content": content,
                "is_error": failed,
            },
            tool_use_result={
                "file": {
                    "filePath": str(artifact.environment_path),
                    "startLine": 1,
                    "numLines": 1,
                    "totalLines": 1,
                    "content": content,
                }
            },
        ),
        message(
            spec,
            "assistant",
            {
                "type": "tool_use",
                "id": "read-two",
                "name": "Read",
                "input": {"file_path": "input.md"},
            },
        ),
    ]
    source = tmp_path / "stream"
    write_stream(
        source,
        events,
        b'{"message":{"content":[{"type":"tool_result","tool_use_id":"read-two","content":"',
    )
    audit = audit_read_stream(source, spec, manifest, allow_truncated_tail=True)
    assert audit.stream_integrity.status == "truncated_tail"
    assert len(audit.receipts) == 1
    assert audit.receipts[0].tool_call_id == "read-one"
    assert audit.receipts[0].result_status == ("tool_error" if failed else "success")
    assert not audit.receipts[0].truncated
    with pytest.raises(JsonlCorruptionError):
        audit_read_stream(source, spec, manifest)


@pytest.mark.parametrize(
    "raw,returned,start,count,total",
    [
        (b"alpha\nbeta\n", "alpha\nbeta\n", 1, 3, 3),
        (b"alpha\r\nbeta\r\n", "alpha\nbeta\n", 1, 3, 3),
        (b"alpha\r\nbeta\n", "beta\n", 2, 2, 3),
        (b"alpha\nbeta\n", "beta", 2, 1, 3),
        (b"alpha\r\nbeta", "alpha\nbeta", 1, 2, 2),
        (b"alpha\nbeta\n", "", 3, 1, 3),
    ],
)
def test_native_read_matches_immutable_text_lines(
    tmp_path, raw, returned, start, count, total
):
    receipt = native_read_receipt(tmp_path, raw, returned, start, count, total)
    assert receipt.result_status == "success"
    assert receipt.returned_range.start == start
    assert receipt.returned_range.end == start + count - 1


@pytest.mark.parametrize(
    "fault",
    ["total", "count", "range", "content", "whitespace", "source", "failed"],
)
def test_native_read_rejects_false_delivery_or_changed_source(tmp_path, fault):
    receipt = native_read_receipt(
        tmp_path, b"alpha\r\nbeta\r\n", "beta", 2, 1, 3, fault=fault
    )
    assert receipt.result_status != "success"


def native_read_receipt(tmp_path, raw, returned, start, count, total, *, fault=None):
    spec = session()
    artifact = ArtifactEntry(
        artifact_id="input",
        environment_path="/testbed/input.md",
        sha256=digest(raw),
        byte_count=len(raw),
        media_type="text/plain",
        schema_version=None,
        produced_by_session=None,
        rollout_id=spec.rollout_id,
        attempt_id=spec.attempt_id,
        readable_by_roles=("extract",),
    )
    source = tmp_path / "immutable.md"
    source.write_bytes(raw if fault != "source" else b"changed\n")
    manifest = ArtifactManifest(
        manifest_id="inputs", rollout_id=spec.rollout_id, entries=(artifact,)
    )
    file = {
        "filePath": str(artifact.environment_path),
        "startLine": 4 if fault == "range" else start,
        "numLines": count + 1 if fault == "count" else count,
        "totalLines": total - 1 if fault == "total" else total,
        "content": "wrong"
        if fault == "content"
        else returned + " "
        if fault == "whitespace"
        else returned,
    }
    stream = tmp_path / "read.jsonl"
    write_stream(
        stream,
        [
            message(
                spec,
                "assistant",
                {
                    "type": "tool_use",
                    "id": "read",
                    "name": "Read",
                    "input": {"file_path": str(artifact.environment_path)},
                },
            ),
            message(
                spec,
                "user",
                {
                    "type": "tool_result",
                    "tool_use_id": "read",
                    "content": returned,
                    "is_error": fault == "failed",
                },
                tool_use_result={"file": file},
            ),
        ],
    )
    audit = audit_read_stream(
        stream, spec, manifest, artifact_contents={"input": source}
    )
    assert len(audit.receipts) == 1
    return audit.receipts[0]


@pytest.mark.parametrize("consumer", ["skill", "trajectory", "read"])
def test_consumers_reject_middle_corruption(tmp_path, consumer):
    source = tmp_path / "stream"
    source.write_bytes(b'{}\n{"broken":\n{}\n')
    spec = session()
    with pytest.raises(JsonlCorruptionError):
        if consumer == "skill":
            projection = ProjectionManifest(
                snapshot_id="view",
                repo_id="owner/repo",
                selected_node_ids=(),
                packages=(),
            )
            audit_skill_stream(source, projection, session_id=spec.session_id)
        elif consumer == "trajectory":
            compact_trajectory(source)
        else:
            manifest = ArtifactManifest(
                manifest_id="inputs", rollout_id=spec.rollout_id, entries=()
            )
            audit_read_stream(source, spec, manifest, allow_truncated_tail=True)


@pytest.mark.parametrize("tail", [b'{"message":"\xe4\xb8', b'{"broken":}\n'])
def test_native_post_run_export_uses_same_stream_policy(tmp_path, tail):
    spec = session().model_copy(update={"role": "solve"})
    projection = ProjectionManifest(
        snapshot_id="view", repo_id="owner/repo", selected_node_ids=(), packages=()
    )
    agent = EvoGraphClaudeCode(
        logs_dir=tmp_path,
        benchmark="swebench",
        runtime={
            "model": {"model": "offline", "base_url": "http://example.invalid"},
            "installation": {
                "sha256": "a" * 64,
                "source_path": str(tmp_path / "unused-installer"),
            },
        },
        session=spec.model_dump(mode="json"),
        projection_manifest=projection.model_dump(mode="json"),
    )
    initial = {
        "type": "system",
        "subtype": "init",
        "session_id": spec.session_id,
        "claude_code_version": spec.cli_version,
        "cwd": spec.cwd,
        "skills": [],
        "tools": list(agent.solver_tools()),
    }
    write_stream(tmp_path / "claude-code.txt", [initial], tail)
    if tail.endswith(b"\n"):
        with pytest.raises(JsonlCorruptionError):
            agent.populate_context_post_run(AgentContext())
        assert agent.execution_receipt is None
    else:
        agent.populate_context_post_run(AgentContext())
        assert agent.execution_receipt.projection_verified
        audit = audit_skill_stream(
            tmp_path / "stream.jsonl", projection, session_id=spec.session_id
        )
        assert audit.stream_integrity.status == "truncated_tail"
