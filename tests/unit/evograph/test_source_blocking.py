import asyncio
import getpass
import json
from pathlib import PurePosixPath
import sys
from threading import Event
from typing import cast

import pytest

from evograph.evidence import source
from evograph.evidence.blocking import run_blocking
from evograph.runtime.transport import TransferEnvironment
from tests.unit.evograph.test_source_handoff import LocalTransport

pytestmark = pytest.mark.unit


def repository(tmp_path):
    root = tmp_path / "repository"
    (root / "node_modules/dependency").mkdir(parents=True)
    (root / "module.py").write_text("source = 1\n")
    (root / "node_modules/dependency/package.json").write_text(
        '{"name":"dependency"}\n'
    )
    (root / ".gitignore").write_text("ignored.bin\nnode_modules/\n")
    (root / "ignored.bin").write_bytes(b"\x00\xff")
    return root


def slow_storage(monkeypatch):
    entered, release = Event(), Event()
    original = source.atomic_write
    writes = []

    def write(path, data):
        if "files" in path.parts:
            writes.append(path)
            if len(writes) == 1:
                entered.set()
                if not release.wait(timeout=5):
                    raise TimeoutError("event loop did not release the storage barrier")
        return original(path, data)

    monkeypatch.setattr(source, "atomic_write", write)
    return entered, release, writes


async def test_slow_source_storage_keeps_subprocess_control_responsive(
    tmp_path, monkeypatch
):
    root = repository(tmp_path)
    entered, release, _ = slow_storage(monkeypatch)
    capturing = asyncio.create_task(
        source.capture_sources(
            cast(TransferEnvironment, LocalTransport()),
            PurePosixPath(root),
            tmp_path / "snapshot",
            reader_user=getpass.getuser(),
        )
    )
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait), timeout=2)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "print('control responsive')",
            stdout=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=1)
        assert stdout == b"control responsive\n"
        assert not capturing.done()
    finally:
        release.set()
    snapshot = await capturing
    for name in [
        "module.py",
        "node_modules/dependency/package.json",
        ".gitignore",
        "ignored.bin",
    ]:
        assert snapshot.file(name).read_bytes() == (root / name).read_bytes()
    manifest = json.loads((tmp_path / "snapshot/manifest.json").read_text())
    assert manifest["entries"] == list(snapshot.entries)


async def test_cancelled_capture_waits_for_writer_and_stops_before_next_file(
    tmp_path, monkeypatch
):
    root = repository(tmp_path)
    entered, release, writes = slow_storage(monkeypatch)
    observed = []

    async def capture():
        try:
            return await source.capture_sources(
                cast(TransferEnvironment, LocalTransport()),
                PurePosixPath(root),
                tmp_path / "snapshot",
                reader_user=getpass.getuser(),
            )
        except asyncio.CancelledError as error:
            observed.append(error)
            raise

    capturing = asyncio.create_task(capture())
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait), timeout=2)
        capturing.cancel("first cancellation")
        await asyncio.sleep(0)
        capturing.cancel("second cancellation")
        await asyncio.sleep(0)
        assert not capturing.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await capturing
    assert caught.value is observed[0]
    assert caught.value.args == ("first cancellation",)
    assert caught.value.__cause__ is None
    assert len(writes) == 1
    assert writes[0].is_file()
    assert not (tmp_path / "snapshot/manifest.json").exists()


async def test_worker_failure_during_cancellation_remains_the_original_cause():
    entered, release = Event(), Event()
    failure = OSError("storage failed while stopping")

    def operation(stop):
        entered.set()
        if not release.wait(timeout=5):
            raise TimeoutError("test did not release worker")
        raise failure

    task = asyncio.create_task(run_blocking(operation))
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait), timeout=2)
        task.cancel("original cancellation")
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert caught.value.args == ("original cancellation",)
    assert caught.value.__cause__ is failure
