import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from evograph.claude.execution import ClaudeModelSpec
from evograph.claude.extraction import ExtractionRunner
from evograph.claude.installation import ClaudeInstallationSpec
from evograph.runtime.session_backend import SessionObservation, use_session_backend
from evograph.runtime.usage import read_invocations, usage_scope
from tests.unit.evograph.test_evidence_streams import session


class DirectBackend:
    name = "direct"
    version = "1"
    roles = frozenset({"extract"})
    tools = frozenset({"Bash", "Edit", "Glob", "Grep", "Read", "Write"})
    fresh_sessions = True
    file_permissions = True

    def __init__(self):
        self.requests = []

    async def execute(self, request, environment):
        self.requests.append(request)
        return SessionObservation(
            request.session_id,
            0,
            request.tools,
            usage={"input_tokens": 4, "output_tokens": 2},
        )


class QueuedBackend(DirectBackend):
    name = "queued"

    async def execute(self, request, environment):
        queue = asyncio.Queue()
        await queue.put(request)
        return await super().execute(await queue.get(), environment)


class Environment:
    def __init__(self):
        self.preparations = 0

    async def exec(self, command, **kwargs):
        self.preparations += 1
        return SimpleNamespace(return_code=0)

    async def download_file(self, source, target):
        Path(target).write_text(
            "Produce a supported observation in the declared output."
        )


def runner(tmp_path):
    spec = session()
    installation = ClaudeInstallationSpec(
        executable_path=spec.executable_path,
        sha256="a" * 64,
        source_path=tmp_path / "test-binary",
    )
    model = ClaudeModelSpec(
        model="test-model",
        base_url="http://example.invalid",
        api_key_env="UNUSED_TEST_CREDENTIAL",
    )
    return ExtractionRunner(installation, model, tmp_path / "session"), spec


@pytest.mark.parametrize("backend_type", [DirectBackend, QueuedBackend])
async def test_shared_role_preserves_request_permissions_budget_and_usage(
    tmp_path, backend_type
):
    role, spec = runner(tmp_path)
    backend = backend_type()
    with use_session_backend(backend), usage_scope(tmp_path / "invocations"):
        await role.prepare(Environment(), spec)
        await role.run(Environment(), spec)
    (request,) = backend.requests
    assert request.session_id == spec.session_id
    assert request.role == "extract" and request.conversation_mode == "fresh"
    assert request.access == spec.access_manifest
    assert request.timeout_sec == spec.timeout_sec and request.cwd == spec.cwd
    assert request.outputs == tuple(map(str, spec.expected_outputs))
    assert set(request.tools) == {"Bash", "Edit", "Glob", "Grep", "Read", "Write"}
    assert request.credential_env == "UNUSED_TEST_CREDENTIAL"
    assert role.receipt.init_verified
    (invocation,) = read_invocations(tmp_path / "invocations")
    assert invocation["usage"]["input_tokens"] == 4


@pytest.mark.parametrize("missing", ["fresh_sessions", "Bash", "Edit"])
async def test_capability_failure_precedes_environment_preparation(tmp_path, missing):
    role, spec = runner(tmp_path)
    backend = DirectBackend()
    if missing == "fresh_sessions":
        backend.fresh_sessions = False
    else:
        backend.tools = backend.tools - {missing}
    environment = Environment()
    with (
        use_session_backend(backend),
        pytest.raises(ValueError, match="lacks required"),
    ):
        await role.prepare(environment, spec)
    assert environment.preparations == 0 and not backend.requests


@pytest.mark.parametrize(
    "failure", [asyncio.CancelledError("cancel"), ConnectionError("offline")]
)
async def test_original_failure_survives_cleanup_failure(tmp_path, failure):
    role, spec = runner(tmp_path)

    class Failing(DirectBackend):
        async def execute(self, request, environment):
            raise failure

    async def quiesce():
        raise OSError("cleanup failed")

    role.quiesce = quiesce
    with use_session_backend(Failing()), usage_scope(tmp_path / "invocations"):
        await role.prepare(Environment(), spec)
        with pytest.raises(type(failure)) as caught:
            await role.run(Environment(), spec)
    assert caught.value is failure
    assert any("cleanup failed" in n.lower() for n in failure.__notes__)
    (invocation,) = read_invocations(tmp_path / "invocations")
    assert invocation["usage"] is None
    assert invocation["status"] == (
        "cancelled" if isinstance(failure, asyncio.CancelledError) else "failed"
    )


@pytest.mark.parametrize("backend_type", [DirectBackend, QueuedBackend])
async def test_cleanup_timeout_preserves_completed_session_fact(tmp_path, backend_type):
    import json

    role, spec = runner(tmp_path)
    failure = TimeoutError("cleanup deadline")

    async def quiesce():
        raise failure

    role.quiesce = quiesce
    with use_session_backend(backend_type()):
        await role.prepare(Environment(), spec)
        with pytest.raises(TimeoutError) as caught:
            await role.run(Environment(), spec)
    assert caught.value is failure
    receipt = json.loads((role.archive / "execution.json").read_bytes())
    assert receipt["return_code"] == 0
    assert receipt["timed_out"] is False
    assert receipt["cleanup_errors"] == ["TimeoutError"]
