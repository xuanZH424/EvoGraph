import asyncio
import csv
import json
from types import SimpleNamespace

import httpx
from pydantic import SecretStr
import pytest

from evograph.integrations.harbor.claude_launcher import ObservedExecution
from evograph.reporting.job import write_job_report
from evograph.reporting.usage import usage_report
from evograph.reuse.embedding import request_json
from evograph.runtime.usage import Invocation, read_invocations, usage_scope
from tests.unit.evograph.streaming_support import make_runner
from harbor.environments.base import ExecResult


def test_late_native_archive_supplements_same_cancelled_invocation(tmp_path):
    from evograph.runtime.usage import reconcile_archived_usage

    archive = tmp_path / "arbitrary-archive"
    archive.mkdir()
    invocation = Invocation(
        role="extract",
        model="model",
        session_id="session",
        archive=archive,
        directory=tmp_path / "index",
        level="session",
    )
    invocation.finish("cancelled")
    (archive / "stream.jsonl").write_text(
        json.dumps({"type": "system", "subtype": "init", "session_id": "session"})
        + "\n"
        + json.dumps(
            {
                "type": "result",
                "session_id": "session",
                "usage": {
                    "input_tokens": 7,
                    "cache_creation_input_tokens": 2,
                    "cache_read_input_tokens": 3,
                    "output_tokens": 5,
                },
                "total_cost_usd": 0.01,
            }
        )
        + "\n"
    )
    reconcile_archived_usage(tmp_path / "index")
    reconcile_archived_usage(tmp_path / "index")
    (record,) = read_invocations(tmp_path / "index")
    assert record["invocation_id"] == invocation.value["invocation_id"]
    assert record["status"] == "cancelled"
    assert record["usage"]["input_tokens"] == 12
    assert record["usage"]["output_tokens"] == 5


def test_unidentified_partial_archive_remains_unknown(tmp_path):
    from evograph.runtime.usage import reconcile_archived_usage

    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "stream.jsonl").write_bytes(b'{"type":')
    invocation = Invocation(
        role="solve",
        model="model",
        session_id="session",
        archive=archive,
        directory=tmp_path / "index",
        level="session",
    )
    reconcile_archived_usage(tmp_path / "index")
    (record,) = read_invocations(tmp_path / "index")
    assert record["status"] == "started" and record["usage"] is None
    assert record["invocation_id"] == invocation.value["invocation_id"]


async def test_request_started_before_transport_and_cancel_is_unknown(tmp_path):
    entered = asyncio.Event()
    directory = tmp_path / "index"

    async def transport(request):
        records = read_invocations(directory)
        assert len(records) == 1 and records[0]["status"] == "started"
        entered.set()
        await asyncio.Event().wait()

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        with usage_scope(directory):
            task = asyncio.create_task(
                request_json(
                    "http://fixture/embedding",
                    {"model": "fixture"},
                    api_key=SecretStr(""),
                    api_key_env=None,
                    timeout_sec=5,
                    client=client,
                )
            )
            await entered.wait()
            task.cancel("external cancellation")
            with pytest.raises(asyncio.CancelledError):
                await task
    records = read_invocations(directory)
    assert len(records) == 1
    assert records[0]["status"] == "cancelled" and records[0]["usage"] is None
    _, summary = usage_report(directory)
    assert summary["unknown"][0]["invocation_id"] == records[0]["invocation_id"]


@pytest.mark.parametrize("response", ["known", "missing", "http_error"])
async def test_actual_requests_have_distinct_identities_and_no_invented_usage(
    tmp_path, response
):
    def transport(request):
        body = {"usage": {"prompt_tokens": 11}} if response == "known" else {}
        return httpx.Response(503 if response == "http_error" else 200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        for _ in range(2):
            call = request_json(
                "http://fixture/embedding",
                {"model": "fixture"},
                api_key=SecretStr(""),
                api_key_env=None,
                timeout_sec=5,
                client=client,
                usage_directory=tmp_path,
            )
            if response == "http_error":
                with pytest.raises(RuntimeError, match="503"):
                    await call
            else:
                await call
    records = read_invocations(tmp_path)
    assert len(records) == 2
    _, summary = usage_report(tmp_path)
    assert summary["known_subtotals"]["input_tokens"] == (
        22 if response == "known" else 0
    )
    assert len(summary["unknown"]) == 2


async def test_all_cli_roles_share_index_and_report_survives_archive_move(tmp_path):
    runner = make_runner(tmp_path / "fixture", count=1)
    job = tmp_path / "job"
    import shutil

    shutil.copytree(runner.bank, job / "evograph/bank", symlinks=True)
    registry = job / "evograph/invocations"
    for role in ("solve", "extract", "edit", "router", "consolidate", "conflict"):
        archive = job / "arbitrary-layout" / role
        archive.mkdir(parents=True)
        agent = SimpleNamespace(
            logs_dir=archive,
            model_name="fixture",
            session=SimpleNamespace(
                role="consolidate" if role == "conflict" else role,
                session_id=role,
                tool_profile=role,
            ),
        )

        class Transport:
            async def exec(self, *args, **kwargs):
                assert any(
                    record["session_id"] == role
                    for record in read_invocations(registry)
                )
                return ExecResult(
                    return_code=0,
                    stdout=json.dumps(
                        {
                            "type": "result",
                            "usage": {
                                "input_tokens": 10,
                                "cache_creation_input_tokens": 2,
                                "cache_read_input_tokens": 3,
                                "output_tokens": 7,
                            },
                        }
                    ),
                )

        with usage_scope(registry):
            await ObservedExecution(Transport(), agent).exec("synthetic external CLI")
    before = write_job_report(job)
    rows = list(csv.DictReader((job / "evograph/phase-tokens.csv").open()))
    assert {r["role"] for r in rows} == {
        "solve",
        "extract",
        "edit",
        "router",
        "consolidate",
        "conflict",
    }
    assert sum(int(r["input_tokens_including_cache"]) for r in rows) == 90
    (job / "arbitrary-layout").rename(job / "moved-archives")
    first = (job / "evograph/phase-tokens.csv").read_bytes()
    write_job_report(job)
    assert (job / "evograph/phase-tokens.csv").read_bytes() == first
    assert before["active_skills"] == 1


def test_parent_totals_and_child_observations_are_not_added_twice(tmp_path):
    parent = Invocation(
        role="solve", model="fixture", level="session", directory=tmp_path
    )
    parent.finish("received", usage={"input_tokens": 30, "output_tokens": None})
    child = Invocation(
        role="solve",
        model="fixture",
        parent_id=parent.value["invocation_id"],
        directory=tmp_path,
    )
    child.finish("received", usage={"input_tokens": 12, "output_tokens": 4})
    _, first = usage_report(tmp_path)
    _, second = usage_report(tmp_path)
    assert first == second
    assert first["known_subtotals"]["input_tokens"] == 30
    assert first["known_subtotals"]["output_tokens"] == 4
    assert first["unknown"]


@pytest.mark.parametrize(
    "window", ["before_transport", "after_transport", "cancelled_transport"]
)
async def test_usage_persistence_failure_never_masks_cancellation_or_invents_execution(
    tmp_path, monkeypatch, window
):
    from evograph.runtime import usage

    write = usage.atomic_write
    original = asyncio.CancelledError("original cancellation")
    launches = []

    def fail(path, data):
        value = json.loads(data)
        if (value["status"] == "started") is (window == "before_transport"):
            raise OSError("usage storage unavailable")
        return write(path, data)

    monkeypatch.setattr(usage, "atomic_write", fail)

    class Transport:
        async def exec(self, *args, **kwargs):
            launches.append(True)
            if window == "cancelled_transport":
                raise original
            return ExecResult(return_code=0, stdout='{"type":"result"}')

    agent = SimpleNamespace(logs_dir=tmp_path, model_name="fixture")
    if window == "cancelled_transport":
        with pytest.raises(asyncio.CancelledError) as caught:
            await ObservedExecution(Transport(), agent).exec("controlled")
        assert caught.value is original
        assert any("Usage receipt" in note for note in original.__notes__)
    else:
        with pytest.raises(OSError, match="usage storage"):
            await ObservedExecution(Transport(), agent).exec("controlled")
    assert len(launches) == (0 if window == "before_transport" else 1)
    if launches:
        assert read_invocations(tmp_path / "invocations")[0]["status"] == "started"


@pytest.mark.parametrize("old_usage_known", [False, True])
def test_retry_reusing_archive_path_cannot_replace_prior_invocation_usage(
    tmp_path, old_usage_known
):
    from evograph.runtime.usage import reconcile_archived_usage

    registry = tmp_path / "index"
    archive = tmp_path / "session"
    archive.mkdir()
    prior = Invocation(
        role="extract",
        model="model",
        level="session",
        session_id="prior",
        archive=archive,
        directory=registry,
    )
    prior.finish(
        "received" if old_usage_known else "unknown",
        usage={"input_tokens": 10, "cache_read_tokens": 0, "output_tokens": 2}
        if old_usage_known
        else None,
    )
    archive.rename(tmp_path / "preserved-first-attempt")
    archive.mkdir()
    retry = Invocation(
        role="extract",
        model="model",
        level="session",
        session_id="retry",
        archive=archive,
        directory=registry,
    )
    retry.finish(
        "received",
        usage={"input_tokens": 20, "cache_read_tokens": 0, "output_tokens": 3},
    )
    (archive / "stream.jsonl").write_text(
        json.dumps({"type": "system", "subtype": "init", "session_id": "retry"})
        + "\n"
        + json.dumps(
            {
                "type": "result",
                "session_id": "retry",
                "usage": {
                    "input_tokens": 20,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 3,
                },
            }
        )
        + "\n"
    )
    for _ in range(2):
        reconcile_archived_usage(registry)
        records = {r["session_id"]: r for r in read_invocations(registry)}
        assert records["prior"]["usage"] == prior.value["usage"]
        assert records["prior"]["status"] == prior.value["status"]
        assert records["prior"]["reconciliation"] == "archive_session_mismatch"
        _, summary = usage_report(registry)
        assert summary["invocations"] == 2
        assert summary["known_subtotals"]["input_tokens"] == (
            30 if old_usage_known else 20
        )
        if not old_usage_known:
            assert any(
                r["invocation_id"] == prior.value["invocation_id"]
                and "input_tokens" in r["fields"]
                for r in summary["unknown"]
            )
    stream = archive / "stream.jsonl"
    events = [json.loads(line) for line in stream.read_text().splitlines()]
    events[-1]["usage"]["input_tokens"] = 21
    stream.write_text("\n".join(json.dumps(event) for event in events) + "\n")
    with pytest.raises(ValueError, match="conflicting usage observations"):
        reconcile_archived_usage(registry)
