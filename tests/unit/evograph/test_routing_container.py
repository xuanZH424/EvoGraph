import asyncio
import json
import subprocess
import sys
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest

from evograph.claude.installation import ClaudeInstallationSpec
from evograph.graph import induced
from evograph.runtime import routing
from evograph.runtime.bank_transfer import _EXPORT
from tests.unit.evograph.knowledge_support import setup

pytestmark = pytest.mark.unit


def backend(tmp_path):
    config = SimpleNamespace(
        installation=ClaudeInstallationSpec(source="npm"),
        model=object(),
        router=routing.RouterConfig(),
        transfer_timeout_sec=60,
    )
    return routing.ClaudeCodeRouterBackend(
        config, tmp_path / "routing", "rollout", "attempt-1"
    )


def prepare(instance, snapshot, ids):
    return asyncio.run(
        instance.prepare(
            snapshot,
            SimpleNamespace(
                snapshot_id=snapshot.graph.snapshot_id,
                candidate_graph=induced(snapshot.graph, ids),
            ),
        )
    )


def test_prepare_materializes_complete_frozen_candidates_only(tmp_path):
    _, snapshot, _, _ = setup(tmp_path)
    instance = backend(tmp_path)
    paths = prepare(instance, snapshot, ("A@1",))
    assert paths == {"A@1": "/evograph/routing/candidates/A@1"}
    assert (
        instance.tree / "candidates/A@1/resources/check.bin"
    ).read_bytes() == b"original\x00resource"
    assert not (instance.tree / "candidates/B@1").exists()
    assert paths["A@1"] != str(instance.tree / "candidates/A@1")
    with pytest.raises(RuntimeError, match="already prepared"):
        prepare(instance, snapshot, ("A@1",))


def test_decision_file_is_required_bounded_and_exclusive(tmp_path):
    out = tmp_path / "output"
    out.mkdir()
    with pytest.raises(ValueError, match="regular selection"):
        routing.read_selection(tmp_path, max_bytes=100)
    decision = '{"selected_node_ids": []}'
    (out / "selection.json").write_text(decision)
    assert routing.read_selection(tmp_path, max_bytes=100) == decision
    with pytest.raises(ValueError, match="size limit"):
        routing.read_selection(tmp_path, max_bytes=2)
    (out / "extra.txt").write_text("not a decision")
    with pytest.raises(ValueError, match="only selection"):
        routing.read_selection(tmp_path, max_bytes=100)


def test_transfer_bound_counts_output_directory_and_decision(tmp_path):
    root = tmp_path / "workspace"
    (root / "output").mkdir(parents=True)
    (root / "output/selection.json").write_text('{"selected_node_ids": []}')
    payload = {
        "root": str(root),
        "archive": str(tmp_path / "output.tar"),
        "max_bytes": 100,
        "max_entries": 2,
    }
    result = subprocess.run(
        [sys.executable, "-c", _EXPORT, json.dumps(payload)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert [entry["path"] for entry in json.loads(result.stdout)["entries"]] == [
        "output",
        "output/selection.json",
    ]
    payload["max_entries"] = 1
    result = subprocess.run(
        [sys.executable, "-c", _EXPORT, json.dumps(payload)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "exceeds configured transfer bounds" in result.stderr


@pytest.mark.parametrize(
    "failure",
    [None, "start", "install", "publish", "probe", "run", "collect", "cancel"],
)
def test_session_handoff_and_cleanup_on_every_failure(tmp_path, monkeypatch, failure):
    _, snapshot, _, _ = setup(tmp_path)
    instance = backend(tmp_path)
    prepare(instance, snapshot, ("A@1",))
    calls = []

    def stage(name):
        calls.append(name)
        if name == failure:
            raise RuntimeError(name)

    class Environment:
        session_id = "router-test"

        async def start(self, **kwargs):
            stage("start")

        async def stop(self, **kwargs):
            assert kwargs == {"delete": True}
            calls.append("stop")

        async def exec(self, *args, **kwargs):
            return SimpleNamespace(return_code=0)

    async def install(*args):
        stage("install")
        return SimpleNamespace(sha256="a" * 64)

    class Transport:
        def __init__(self, environment, *args, **kwargs):
            self.environment = environment

        async def upload_file(self, path, entry):
            assert path.is_file()
            assert entry.readable_by_roles == ("router",)

        async def probe_session(self, spec, manifest, **kwargs):
            stage("probe")
            assert spec.expected_outputs == (routing.ROUTING_OUTPUT,)
            assert set(kwargs["readonly_paths"]) == {
                routing.ROUTING_ROOT / "candidates",
                routing.ROUTING_ROOT / "input.json",
            }
            assert kwargs["writable_paths"] == (routing.ROUTING_ROOT / "output",)
            assert {str(item.environment_path) for item in manifest.entries} == {
                "/evograph/routing/input.json",
                "/evograph/routing/candidates/A@1/SKILL.md",
            }

    class Transfer:
        def __init__(self, transport, tree, remote):
            assert remote == routing.ROUTING_ROOT
            self.tree = tree

        async def publish(self, spec):
            stage("publish")

        async def collect(self, archive, **kwargs):
            stage("collect")
            assert kwargs == {"max_bytes": 1_000_000, "max_entries": 2}
            (self.tree / "output/selection.json").write_text(
                '{"selected_node_ids": ["A@1"]}'
            )

    class Runner:
        def __init__(self, installation, model, archive):
            assert model is instance.config.model
            self.archive = archive

        async def run(self, environment, spec):
            stage("run")
            if failure == "cancel":
                raise asyncio.CancelledError()
            (self.archive / "stream.jsonl").write_text("")
            await self.quiesce()

    monkeypatch.setattr(routing, "create_environment", lambda *args: Environment())
    monkeypatch.setattr(routing, "install_claude", install)
    monkeypatch.setattr(routing, "ArtifactTransport", Transport)
    monkeypatch.setattr(routing, "OutputTreeTransfer", Transfer)
    real_runner = routing.RouterRunner

    async def runner_prepare(self, environment, spec):
        self.archive.mkdir(parents=True)
        assert spec.role == "router"
        params = real_runner(
            instance.config.installation,
            SimpleNamespace(model="same-model", reasoning_effort=None),
            self.archive,
        ).parameters(spec)
        assert {"Bash", "Edit"} <= set(params["tools"])
        assert "Skill" not in params["tools"]
        assert "Write" in params["tools"]
        assert spec.expected_outputs == (
            PurePosixPath("/evograph/routing/output/selection.json"),
        )

    Runner.prepare = runner_prepare
    monkeypatch.setattr(routing, "RouterRunner", Runner)
    original_bytes = routing.canonical_bytes
    monkeypatch.setattr(
        routing,
        "canonical_bytes",
        lambda value: original_bytes(
            vars(value) if isinstance(value, SimpleNamespace) else value
        ),
    )
    if failure:
        error = asyncio.CancelledError if failure == "cancel" else RuntimeError
        with pytest.raises(error):
            asyncio.run(instance.complete("select candidate files", "graph input"))
    else:
        result = asyncio.run(instance.complete("select candidate files", "graph input"))
        assert json.loads(result) == {"selected_node_ids": ["A@1"]}
    assert calls[-1] == "stop"
    assert calls.count("stop") == 1
    assert json.loads((instance.archive / "environment-stopped.json").read_text()) == {
        "stopped": True
    }
    with pytest.raises(RuntimeError, match="fresh session"):
        asyncio.run(instance.complete("again", "again"))
