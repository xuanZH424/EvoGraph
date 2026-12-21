import asyncio
from pathlib import Path

import pytest

from evograph.claude import learning, records
from evograph.claude.execution import ClaudeModelSpec
from evograph.claude.extraction import ExtractionRunner
from evograph.claude.installation import ClaudeInstallationSpec
from evograph.claude.session import SessionSpec
from evograph.knowledge import io
from harbor.environments.base import ExecResult
from tests.unit.evograph.test_execution_supervision import solver_configuration

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "failure_at",
    [
        "quiesce",
        "context",
        "receipt",
        "archive",
        "invalid_utf8",
        "unreadable_stream",
        "invalid_init",
    ],
)
async def test_learning_cancellation_survives_secondary_failure(
    tmp_path, monkeypatch, failure_at
):
    data = solver_configuration(tmp_path)["session"]
    data.update(role="extract", expected_outputs=["/output/experience.json"])
    data["access_manifest"]["write_paths"] = ["/output"]
    spec = SessionSpec.model_validate(data)
    installation = ClaudeInstallationSpec(
        executable_path=spec.executable_path,
        source_path=tmp_path / "unused",
        sha256="a" * 64,
    )
    runner = ExtractionRunner(
        installation,
        ClaudeModelSpec(model="offline", base_url="http://example.invalid"),
        tmp_path / "archive",
    )
    cancelled = asyncio.CancelledError("original cancellation")
    stopped = []

    class Transport:
        async def exec(self, command, **kwargs):
            if "--output-format=stream-json" in command:
                raise cancelled
            return ExecResult(return_code=0)

        async def download_file(self, source, target):
            target = Path(target)
            if source == str(spec.stream_path) and failure_at == "invalid_utf8":
                target.write_bytes(b"\xff\n")
            elif source == str(spec.stream_path) and failure_at == "unreadable_stream":
                target.mkdir()
            elif source == str(spec.stream_path) and failure_at == "invalid_init":
                target.write_text('{"type":"system","subtype":"init","tools":null}\n')
            else:
                target.write_text(
                    "prompt" if source == str(spec.user_prompt_path) else ""
                )

        async def download_dir(self, source, target):
            Path(target).mkdir(parents=True, exist_ok=True)

    async def quiesce():
        stopped.append(True)
        if failure_at == "quiesce":
            raise OSError("process observation unavailable")

    def write(path, data):
        target = {
            "context": "agent-context.json",
            "receipt": "execution.json",
            "archive": "native-records.json",
        }.get(failure_at)
        if path.name == target:
            raise OSError("diagnostic disk unavailable")
        return io.atomic_write(path, data)

    runner.quiesce = quiesce
    monkeypatch.setattr(learning, "atomic_write", write)
    monkeypatch.setattr(records, "atomic_write", write)
    with pytest.raises(asyncio.CancelledError) as caught:
        await runner.run(Transport(), spec)
    assert caught.value is cancelled
    assert stopped == [True]
    assert runner.receipt.cancelled
    assert caught.value.__notes__


async def test_repeated_cancellation_waits_for_bounded_owned_cleanup():
    from evograph.runtime.cleanup import complete_cleanup

    entered, finish, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def cleanup():
        entered.set()
        try:
            await finish.wait()
        finally:
            completed.set()

    task = asyncio.create_task(complete_cleanup(cleanup(), timeout_sec=0.1))
    await entered.wait()
    task.cancel("first")
    asyncio.get_running_loop().call_soon(task.cancel, "second")
    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(task, 1)
    assert caught.value.args == ("first",)
    assert isinstance(caught.value.__cause__, TimeoutError)
    assert completed.is_set()


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize(
    "payload",
    [b"\xff\n", b"\xe4\xb8", b'{"type":"system","subtype":"init","tools":null}\n'],
)
async def test_bad_native_observation_is_not_success_and_cannot_replace_cancellation(
    tmp_path, payload, cancel
):
    data = solver_configuration(tmp_path)["session"]
    data.update(role="extract", expected_outputs=["/output/experience.json"])
    data["access_manifest"]["write_paths"] = ["/output"]
    spec = SessionSpec.model_validate(data)
    runner = ExtractionRunner(
        ClaudeInstallationSpec(
            executable_path=spec.executable_path,
            source_path=tmp_path / "unused",
            sha256="a" * 64,
        ),
        ClaudeModelSpec(model="offline", base_url="http://example.invalid"),
        tmp_path / "archive",
    )
    primary = asyncio.CancelledError("cancel during model execution")

    class Transport:
        async def exec(self, command, **kwargs):
            if cancel and "--output-format=stream-json" in command:
                raise primary
            return ExecResult(return_code=0)

        async def download_file(self, source, target):
            Path(target).write_bytes(
                b"prompt" if source == str(spec.user_prompt_path) else payload
            )

        async def download_dir(self, source, target):
            Path(target).mkdir(parents=True, exist_ok=True)

    with pytest.raises(BaseException) as caught:
        await runner.run(Transport(), spec)
    if cancel:
        assert caught.value is primary
        assert runner.receipt.cancelled
    else:
        assert not isinstance(caught.value, asyncio.CancelledError)
        assert isinstance(caught.value, (ValueError, TypeError))
    assert not runner.receipt.init_verified
    assert runner.receipt.error


async def test_runner_preserves_first_cancellation_during_failing_archive(tmp_path):
    data = solver_configuration(tmp_path)["session"]
    data.update(role="extract", expected_outputs=["/output/experience.json"])
    data["access_manifest"]["write_paths"] = ["/output"]
    spec = SessionSpec.model_validate(data)
    runner = ExtractionRunner(
        ClaudeInstallationSpec(
            executable_path=spec.executable_path,
            source_path=tmp_path / "unused",
            sha256="a" * 64,
        ),
        ClaudeModelSpec(model="offline", base_url="http://example.invalid"),
        tmp_path / "archive",
    )
    entered, finish = asyncio.Event(), asyncio.Event()

    class Transport:
        async def exec(self, *args, **kwargs):
            return ExecResult(return_code=0)

        async def download_file(self, source, target):
            Path(target).write_text(
                "prompt" if source == str(spec.user_prompt_path) else ""
            )

        async def download_dir(self, source, target):
            entered.set()
            await finish.wait()
            raise OSError("archive failed")

    task = asyncio.create_task(runner.run(Transport(), spec))
    await entered.wait()
    task.cancel("first archive cancellation")
    asyncio.get_running_loop().call_soon(task.cancel, "second archive cancellation")
    asyncio.get_running_loop().call_soon(finish.set)
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert caught.value.args == ("first archive cancellation",)
    assert runner.receipt.cancelled
    assert "OSError" in runner.receipt.cleanup_errors


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize(
    "kind", ["permission", "tail", "tail_without_result", "tools_null"]
)
async def test_runner_observation_contract_and_persisted_integrity(
    tmp_path, cancel, kind
):
    import json
    import os

    from evograph.claude.execution import SESSION_TOOLS

    data = solver_configuration(tmp_path)["session"]
    data.update(role="extract", expected_outputs=["/output/experience.json"])
    data["access_manifest"]["write_paths"] = ["/output"]
    spec = SessionSpec.model_validate(data)
    runner = ExtractionRunner(
        ClaudeInstallationSpec(
            executable_path=spec.executable_path,
            source_path=tmp_path / "unused",
            sha256="a" * 64,
        ),
        ClaudeModelSpec(model="offline", base_url="http://example.invalid"),
        tmp_path / "archive",
    )
    init = {
        "type": "system",
        "subtype": "init",
        "session_id": spec.session_id,
        "cwd": spec.cwd,
        "claude_code_version": spec.cli_version,
        "tools": None if kind == "tools_null" else list(SESSION_TOOLS),
        "skills": [],
    }
    payload = (json.dumps(init) + "\n").encode()
    if kind != "tail_without_result":
        payload += b'{"type":"result","is_error":false}\n'
    tail = b'{"type":"assistant","text":"prefix \xe4\xb8'
    if kind.startswith("tail"):
        payload += tail
    primary = asyncio.CancelledError("original execution cancellation")

    class Transport:
        async def exec(self, command, **kwargs):
            if cancel and "--output-format=stream-json" in command:
                raise primary
            return ExecResult(return_code=0)

        async def download_file(self, source, target):
            target = Path(target)
            if source == str(spec.user_prompt_path):
                target.write_text("prompt")
                return
            target.write_bytes(payload)
            if kind == "permission":
                assert os.geteuid() != 0, "permission scenario requires non-root UID"
                target.chmod(0)

        async def download_dir(self, source, target):
            Path(target).mkdir(parents=True, exist_ok=True)

    try:
        if cancel:
            with pytest.raises(asyncio.CancelledError) as caught:
                await runner.run(Transport(), spec)
            assert caught.value is primary
        elif kind == "tail":
            await runner.run(Transport(), spec)
        else:
            expected = {
                "permission": PermissionError,
                "tools_null": TypeError,
                "tail_without_result": RuntimeError,
            }[kind]
            with pytest.raises(expected):
                await runner.run(Transport(), spec)
        receipt = json.loads((runner.archive / "execution.json").read_text())
        assert receipt["cancelled"] is cancel
        if kind.startswith("tail"):
            assert receipt["init_verified"]
            assert receipt["stream_integrity"] == {
                "status": "truncated_tail",
                "events_read": 1 if kind == "tail_without_result" else 2,
                "discarded_line": 2 if kind == "tail_without_result" else 3,
                "discarded_bytes": len(tail),
            }
        else:
            assert not receipt["init_verified"]
            assert {"permission": "PermissionError", "tools_null": "TypeError"}[
                kind
            ] in receipt["cleanup_errors"]
    finally:
        stream = runner.archive / "stream.jsonl"
        if stream.exists():
            stream.chmod(0o600)


@pytest.mark.parametrize("cancel", [False, True])
async def test_cleanup_deadline_does_not_wait_for_cancellation_acknowledgement(cancel):
    from evograph.runtime.cleanup import complete_cleanup

    entered, release, acknowledged = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def noncooperative():
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            acknowledged.set()
            await release.wait()

    operation = asyncio.create_task(noncooperative())
    task = asyncio.create_task(complete_cleanup(operation, timeout_sec=0.05))
    await entered.wait()
    if cancel:
        task.cancel("first cancellation")
    try:
        with pytest.raises(
            asyncio.CancelledError if cancel else TimeoutError
        ) as caught:
            await asyncio.wait_for(task, 1)
        if cancel:
            assert caught.value.args == ("first cancellation",)
            assert isinstance(caught.value.__cause__, TimeoutError)
        await asyncio.wait_for(acknowledged.wait(), 1)
        assert not operation.done()
    finally:
        release.set()
        await operation
