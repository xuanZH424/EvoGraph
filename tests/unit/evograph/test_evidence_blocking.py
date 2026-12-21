import asyncio
import json
import sys
from threading import Event

import pytest

from evograph.domain.execution import SolverOutcome
from evograph.evidence import bundle as bundle_module
from evograph.evidence.source import SourceSnapshot
from evograph.knowledge.io import digest
from tests.unit.evograph.test_solver_evidence_handoff import inputs
from tests.unit.evograph.test_source_handoff import LocalTransport

pytestmark = pytest.mark.unit


def bundle_inputs(tmp_path, *, files=1):
    _, _, contract, solve, stream, report = inputs(tmp_path)
    root = tmp_path / "source"
    root.mkdir()
    entries = []
    names = [f"package/file-{i:05d}.py" for i in range(files)]
    names += ["node_modules/package/index.js", ".ignored/build.bin"]
    for name in names:
        content = (name + "\n").encode()
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        entries.append(
            {
                "path": name,
                "kind": "file",
                "sha256": digest(content),
                "size": len(content),
            }
        )
    snapshot = SourceSnapshot("source-fixture", root, tuple(entries))
    return {
        "environment": LocalTransport(),
        "contract": contract,
        "solve": solve,
        "stream": stream,
        "report": report,
        "destination": tmp_path / "evidence",
        "history": [],
        "source_snapshot": snapshot,
        "solver_outcome": SolverOutcome(
            trial_id="trial",
            session_id=solve.session_id,
            termination="completed",
            budget_sec=10,
            elapsed_sec=1,
        ),
    }


def delay_first_write(monkeypatch):
    entered, release = Event(), Event()
    written = []
    native_write = bundle_module.atomic_write

    def delayed(path, data):
        if not entered.is_set():
            entered.set()
            if not release.wait(timeout=3):
                raise AssertionError("evidence write prevented event-loop progress")
        native_write(path, data)
        written.append(path)

    monkeypatch.setattr(bundle_module, "atomic_write", delayed)
    return entered, release, written


async def test_bundle_services_subprocess_during_filesystem_work(tmp_path, monkeypatch):
    arguments = bundle_inputs(tmp_path, files=2048)
    entered, release, _ = delay_first_write(monkeypatch)
    running = asyncio.create_task(bundle_module.build_bundle(**arguments))
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), 2)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "print('control-plane-responsive')",
            stdout=asyncio.subprocess.PIPE,
        )
        output, _ = await asyncio.wait_for(process.communicate(), 1)
        assert process.returncode == 0
        assert output.strip() == b"control-plane-responsive"
        assert not running.done()
    finally:
        release.set()
        bundle = await running
    published = json.loads((arguments["destination"] / "manifest.json").read_text())
    assert published == bundle.manifest.model_dump(mode="json")
    sources = {
        item.entry.environment_path.relative_to(
            arguments["contract"].paths.artifact_root / "evidence/source-view"
        ).as_posix(): item
        for item in bundle.artifacts
        if item.entry.artifact_id.startswith("source-")
        and item.entry.artifact_id != "source-index"
    }
    assert set(sources) == {
        entry["path"] for entry in arguments["source_snapshot"].entries
    }
    for item in sources.values():
        assert digest(item.source.read_bytes()) == item.entry.sha256


async def test_bundle_cancellation_waits_for_writer_and_does_not_publish_manifest(
    tmp_path, monkeypatch
):
    arguments = bundle_inputs(tmp_path)
    entered, release, written = delay_first_write(monkeypatch)
    running = asyncio.create_task(bundle_module.build_bundle(**arguments))
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), 2)
        running.cancel("first cancellation")
        await asyncio.sleep(0)
        running.cancel("repeated cancellation")
        await asyncio.sleep(0)
        assert not running.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError) as caught:
            await running
    assert caught.value.args == ("first cancellation",)
    assert written
    assert not (arguments["destination"] / "manifest.json").exists()
    before = list(written)
    await asyncio.sleep(0.05)
    assert written == before
