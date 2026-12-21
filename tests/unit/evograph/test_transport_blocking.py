import asyncio
import json
from pathlib import Path, PurePosixPath
import shlex
import shutil
import sys
from threading import Event

import pytest

from evograph.domain.evidence import ArtifactEntry, ArtifactManifest
from evograph.evidence.paths import PathRegistry
from evograph.knowledge.io import digest
from evograph.runtime import transport as transport_module
from evograph.runtime.transport import ArtifactTransport, TransportError
from harbor.environments.base import ExecResult
from tests.unit.evograph.test_evidence_streams import session

pytestmark = pytest.mark.unit


class PreparationBoundary(RuntimeError):
    pass


class Environment:
    def __init__(self):
        self.preparations = []

    async def exec(self, command, **kwargs):
        payload = json.loads(shlex.split(command)[-1])
        if "target" in payload:
            self.preparations.append(payload)
            raise PreparationBoundary("stop before remote preparation")
        return ExecResult(return_code=0, stdout="{}")

    async def upload_file(self, *args):
        pytest.fail("remote upload followed the controlled preparation failure")

    async def upload_dir(self, *args):
        pytest.fail("remote upload followed the controlled preparation failure")


class Gate:
    def __init__(self):
        self.entered, self.release, self.finished = Event(), Event(), Event()
        self.reads = 0

    def pause(self):
        self.entered.set()
        if not self.release.wait(timeout=3):
            raise AssertionError("local planning prevented event-loop progress")


def gate_file_reads(monkeypatch, targets):
    gate = Gate()
    native_open = Path.open

    class DelayedFile:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()
            gate.finished.set()

        def read(self, size):
            gate.pause()
            gate.reads += 1
            return self.stream.read(size)

    def opened(path, mode="r", *args, **kwargs):
        stream = native_open(path, mode, *args, **kwargs)
        return DelayedFile(stream) if path in targets and mode == "rb" else stream

    monkeypatch.setattr(Path, "open", opened)
    return gate


async def control_process_completes(gate, running):
    assert await asyncio.wait_for(asyncio.to_thread(gate.entered.wait, 2), 2)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "print('control-ready')",
        stdout=asyncio.subprocess.PIPE,
    )
    output, _ = await asyncio.wait_for(process.communicate(), 1)
    assert process.returncode == 0
    assert output.strip() == b"control-ready"
    assert not running.done()


def artifact(spec, content, *, name="input"):
    return ArtifactEntry(
        artifact_id=name,
        environment_path=f"/evograph/evidence/{name}.bin",
        sha256=digest(content),
        byte_count=len(content),
        media_type="application/octet-stream",
        schema_version=None,
        produced_by_session=None,
        rollout_id=spec.rollout_id,
        attempt_id=spec.attempt_id,
        readable_by_roles=(spec.role,),
    )


@pytest.mark.parametrize("operation", ["file", "tree"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_upload_fingerprints_are_responsive_and_stop_before_preparation(
    tmp_path, monkeypatch, operation, cancel
):
    source = tmp_path / "source"
    source.mkdir()
    content = b"immutable bytes\n" * 150_000
    file = source / "data.bin"
    file.write_bytes(content)
    gate = gate_file_reads(monkeypatch, {file})
    environment = Environment()
    transport = ArtifactTransport(environment, PathRegistry())
    pending = (
        transport.upload_file(file, artifact(session(), content))
        if operation == "file"
        else transport.upload_tree(source, "/evograph/evidence/source-view")
    )
    running = asyncio.create_task(pending)
    try:
        await control_process_completes(gate, running)
        if cancel:
            running.cancel("original cancellation")
            await asyncio.sleep(0)
            running.cancel("repeated cancellation")
            await asyncio.sleep(0)
            assert not running.done()
    finally:
        gate.release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError) as caught:
                await running
            assert caught.value.args == ("original cancellation",)
        else:
            with pytest.raises(TransportError) as caught:
                await running
            assert isinstance(caught.value.__cause__, PreparationBoundary)
    assert gate.finished.is_set()
    assert bool(environment.preparations) is not cancel
    before = gate.reads
    await asyncio.sleep(0.03)
    assert gate.reads == before


@pytest.mark.parametrize("cancel", [False, True])
async def test_probe_planning_is_responsive_and_cancel_prevents_preparation(
    tmp_path, monkeypatch, cancel
):
    spec = session().model_copy(
        update={
            "access_manifest": session().access_manifest.model_copy(
                update={
                    "read_paths": (PurePosixPath("/evograph/evidence"),),
                    "write_paths": (PurePosixPath("/evograph/output"),),
                }
            ),
            "expected_outputs": (),
        }
    )
    entries = tuple(artifact(spec, b"bytes", name=f"item-{i}") for i in range(256))
    manifest = ArtifactManifest(
        manifest_id="inputs", rollout_id=spec.rollout_id, entries=entries
    )
    gate = Gate()
    normalize = transport_module.environment_path

    def slow_input_path(value):
        if value == entries[0].environment_path:
            gate.pause()
        return normalize(value)

    monkeypatch.setattr(transport_module, "environment_path", slow_input_path)
    environment = Environment()
    transport = ArtifactTransport(environment, PathRegistry())
    running = asyncio.create_task(transport.probe_session(spec, manifest))
    try:
        await control_process_completes(gate, running)
        if cancel:
            running.cancel("probe cancellation")
            await asyncio.sleep(0)
            assert not running.done()
    finally:
        gate.release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError, match="probe cancellation"):
                await running
        else:
            with pytest.raises(TransportError) as caught:
                await running
            assert isinstance(caught.value.__cause__, PreparationBoundary)
    assert bool(environment.preparations) is not cancel


async def test_probe_rejects_late_forbidden_artifact_before_preparation():
    spec = session().model_copy(
        update={
            "access_manifest": session().access_manifest.model_copy(
                update={
                    "read_paths": (PurePosixPath("/evograph/evidence"),),
                    "denied_paths": (PurePosixPath("/evograph/evidence/private"),),
                }
            ),
            "expected_outputs": (),
        }
    )
    entries = [artifact(spec, b"bytes", name=f"item-{i}") for i in range(256)]
    entries.append(
        artifact(spec, b"private", name="private-secret").model_copy(
            update={
                "environment_path": PurePosixPath(
                    "/evograph/evidence/private/secret.bin"
                )
            }
        )
    )
    manifest = ArtifactManifest(
        manifest_id="inputs", rollout_id=spec.rollout_id, entries=tuple(entries)
    )
    environment = Environment()
    with pytest.raises(ValueError, match="artifact is not allowed for session"):
        await ArtifactTransport(environment, PathRegistry()).probe_session(
            spec, manifest
        )
    assert not environment.preparations


async def test_cancelled_download_verification_does_not_publish_destination(
    tmp_path, monkeypatch
):
    source = tmp_path / "remote.bin"
    content = b"verified bytes\n" * 150_000
    source.write_bytes(content)
    targets = set()
    gate = gate_file_reads(monkeypatch, targets)

    class DownloadEnvironment(Environment):
        async def download_file(self, remote, local):
            shutil.copyfile(source, local)
            targets.add(local)

    environment = DownloadEnvironment()
    destination = tmp_path / "download.bin"
    transport = ArtifactTransport(environment, PathRegistry())
    running = asyncio.create_task(
        transport.download_file(artifact(session(), content), destination)
    )
    try:
        await control_process_completes(gate, running)
        running.cancel("download cancellation")
        await asyncio.sleep(0)
        assert not running.done()
    finally:
        gate.release.set()
        with pytest.raises(asyncio.CancelledError, match="download cancellation"):
            await running
    assert gate.finished.is_set()
    assert not destination.exists()
