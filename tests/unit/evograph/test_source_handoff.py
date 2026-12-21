import asyncio
import getpass
import json
import shutil
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest

from evograph.domain.execution import SolverOutcome
from evograph.evidence.bundle import build_bundle
from evograph.evidence.reads import audit_read_stream
from evograph.evidence.source import capture_sources, observe_sources, source_changes
from evograph.knowledge.io import canonical_bytes
from evograph.runtime.extraction import seal_output
from tests.unit.evograph.test_solver_evidence_handoff import inputs
from tests.unit.evograph.test_evidence_streams import message, write_stream


class LocalTransport:
    async def exec(self, command, **kwargs):
        process = await asyncio.create_subprocess_shell(
            command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await process.communicate()
        return SimpleNamespace(
            return_code=process.returncode,
            stdout=stdout.decode(),
            stderr=stderr.decode(),
        )

    async def download_file(self, source, destination):
        shutil.copyfile(source, destination)


async def test_source_boundary_survives_verifier_replacement_deletion_and_private_addition(
    tmp_path,
):
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "changed.py").write_bytes(b"solver bytes\n")
    (repository / "added.bin").write_bytes(b"\x00\xff\x01")
    (repository / "removed.py").write_text("removed before boundary")
    (repository / "removed.py").unlink()
    (repository / ".git").mkdir()
    (repository / ".git/private").write_text("private history")
    (repository / "escape").symlink_to(tmp_path / "private")
    (tmp_path / "private").write_text("not public source")
    transport = LocalTransport()
    snapshot = await capture_sources(
        transport,
        PurePosixPath(repository),
        tmp_path / "snapshot",
        reader_user=getpass.getuser(),
    )
    (repository / "changed.py").write_text("private verifier patch")
    (repository / "added.bin").unlink()
    (repository / "removed.py").write_text("private test")
    after = await observe_sources(transport, PurePosixPath(repository))
    assert snapshot.file("changed.py").read_bytes() == b"solver bytes\n"
    assert snapshot.file("added.bin").read_bytes() == b"\x00\xff\x01"
    for path in ("removed.py", ".git/private", "escape", "../private"):
        with pytest.raises(ValueError):
            snapshot.file(path)
    changes = source_changes(snapshot, after)
    assert {e["path"] for e in changes["changes"]} == {
        "changed.py",
        "added.bin",
        "removed.py",
    }
    assert changes["origin"] == "verifier_after_solver"


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "missing",
        "escape",
        "range",
        "digest",
        "snapshot",
        "unread",
        "bash_only",
        "failed",
        "pending",
        "truncated",
        "wrong_content",
        "partial_outside",
    ],
)
async def test_seal_source_reference_requires_valid_snapshot_and_observed_range(
    tmp_path, fault
):
    _, _, contract, solve, stream, report = inputs(tmp_path)
    repository = tmp_path / "source"
    repository.mkdir()
    (repository / "module.py").write_text("first\nsecond\nthird\n")
    snapshot = await capture_sources(
        LocalTransport(),
        PurePosixPath(repository),
        tmp_path / "snapshot",
        reader_user=getpass.getuser(),
    )
    spec = solve.model_copy(update={"role": "extract"})
    bundle = await build_bundle(
        LocalTransport(),
        contract,
        solve,
        stream=stream,
        report=report,
        destination=tmp_path / "bundle",
        history=[],
        source_snapshot=snapshot,
        solver_outcome=SolverOutcome(
            trial_id="trial",
            session_id=solve.session_id,
            termination="completed",
            budget_sec=10,
            elapsed_sec=1,
        ),
    )
    entry = next(
        a.entry
        for a in bundle.artifacts
        if a.entry.environment_path.name == "module.py"
    )
    location = {
        "observation_id": snapshot.observation_id,
        "repo_relative_path": "module.py",
        "blob_digest": entry.sha256,
        "line_range": {"start": 2, "end": 2},
    }
    if fault == "missing":
        location["repo_relative_path"] = "missing.py"
    if fault == "escape":
        location["repo_relative_path"] = "../module.py"
    if fault == "range":
        location["line_range"] = {"start": 1, "end": 999}
    if fault == "digest":
        location["blob_digest"] = "0" * 64
    if fault == "snapshot":
        location["observation_id"] = "other"
    if fault == "partial_outside":
        location["line_range"] = {"start": 1, "end": 3}
    events = [
        message(
            spec,
            "assistant",
            {
                "type": "tool_use",
                "id": "read",
                "name": "Read",
                "input": {
                    "file_path": str(entry.environment_path),
                    "offset": 2,
                    "limit": 1,
                },
            },
        )
    ]
    if fault == "bash_only":
        call = events[0]["message"]["content"][0]
        call["name"] = "Bash"
        call["input"] = {"command": "cat module.py"}
    result = message(
        spec,
        "user",
        {
            "type": "tool_result",
            "tool_use_id": "read",
            "is_error": fault == "failed",
            "content": "second",
        },
        tool_use_result={
            "file": {
                "filePath": str(entry.environment_path),
                "startLine": 2,
                "numLines": 1,
                "totalLines": 4,
                "content": "wrong" if fault == "wrong_content" else "second",
            }
        },
    )
    tail = b""
    if fault == "truncated":
        tail = json.dumps(result).encode()[:30]
    elif fault != "pending":
        events.append(result)
    if fault == "unread":
        events = []
    read_stream = tmp_path / "reads.jsonl"
    write_stream(read_stream, events, tail)
    audit = audit_read_stream(
        read_stream,
        spec,
        bundle.manifest,
        allow_truncated_tail=True,
        artifact_contents={a.entry.artifact_id: a.source for a in bundle.artifacts},
    )
    raw = canonical_bytes(
        {
            "experiences": [
                {
                    "experience_id": "finding",
                    "knowledge_kind": "contract",
                    "claim": "Second line establishes the observed value, without claiming causal validation.",
                    "source_locations": [location],
                }
            ]
        }
    )
    if fault:
        with pytest.raises(ValueError):
            seal_output(raw, spec, bundle, source_snapshot=snapshot, read_audit=audit)
    else:
        batch = seal_output(
            raw, spec, bundle, source_snapshot=snapshot, read_audit=audit
        )
        assert batch.experiences[0].source_locations[0].line_range.start == 2
        assert audit.receipts[0].returned_range.start == 2
        assert snapshot.file("module.py").read_bytes() == b"first\nsecond\nthird\n"


async def test_large_source_index_supports_bounded_reads_and_path_search(tmp_path):
    _, _, contract, solve, stream, report = inputs(tmp_path)
    repository = tmp_path / "source"
    repository.mkdir()
    for number in range(1100):
        (repository / f"module-{number}.py").write_text("source = 1\n")
    snapshot = await capture_sources(
        LocalTransport(),
        PurePosixPath(repository),
        tmp_path / "snapshot",
        reader_user=getpass.getuser(),
    )
    bundle = await build_bundle(
        LocalTransport(),
        contract,
        solve,
        stream=stream,
        report=report,
        destination=tmp_path / "bundle",
        history=[],
        source_snapshot=snapshot,
        solver_outcome=SolverOutcome(
            trial_id="trial",
            session_id=solve.session_id,
            termination="completed",
            budget_sec=10,
            elapsed_sec=1,
        ),
    )
    artifact = next(
        a for a in bundle.artifacts if a.entry.artifact_id == "source-index"
    )
    content = artifact.source.read_text()
    index = json.loads(content)
    assert index["observation_id"] == snapshot.observation_id
    assert {entry["path"] for entry in index["entries"]} == {
        f"module-{number}.py" for number in range(1100)
    }
    assert snapshot.observation_id in content[:4096]
    matching = [line for line in content.splitlines() if '"module-1099.py"' in line]
    assert len(matching) == 1
    assert len(matching[0]) < 4096
