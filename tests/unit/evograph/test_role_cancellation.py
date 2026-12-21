import asyncio
import json
from contextlib import nullcontext
import pytest
from pathlib import Path, PurePosixPath
from types import SimpleNamespace, MethodType
from evograph.claude.projection import project_selected
from evograph.domain.execution import SolverOutcome
from evograph.evidence.source import SourceSnapshot
from evograph.runtime import extraction, editing, conflicts
from evograph.runtime.solver import SolverHooks
from evograph.runtime.journal import JournalWriter
from evograph.application.publication import ConflictInput
from harbor.environments.base import ExecResult
from tests.unit.evograph.test_solver_evidence_handoff import inputs
from tests.unit.evograph.test_solver import routed
from tests.unit.evograph.editing_support import setup_case
from tests.unit.evograph.knowledge_support import package

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("role", ["extract", "edit", "conflict"])
@pytest.mark.parametrize("outer_fails", [False, True])
@pytest.mark.parametrize("repeat_cancel", [False, True])
@pytest.mark.parametrize("storage_fails", [False, True])
async def test_actual_role_entry_preserves_cancellation(
    tmp_path, monkeypatch, role, outer_fails, repeat_cancel, storage_fails
):
    root = tmp_path
    entered = asyncio.Event()
    release = asyncio.Event()
    trace = []
    original = asyncio.CancelledError("original role cancellation")
    remote = {}

    class Environment:
        async def exec(self, command, **kwargs):
            if "--output-format=stream-json" in command:
                trace.append("real_role_cli_boundary_cancelled")
                raise original
            return ExecResult(return_code=0)

        async def download_file(self, source, target):
            Path(target).write_bytes(remote.get(PurePosixPath(source), b""))
            trace.append("download:" + Path(target).name)

        async def download_dir(self, source, target):
            Path(target).mkdir(parents=True, exist_ok=True)
            trace.append("archive_dir")

    env = Environment()

    class Transport:
        environment = env
        timeout_sec = 10

        async def upload_file(self, source, entry):
            remote[entry.environment_path] = Path(source).read_bytes()

        async def upload_tree(self, source, destination):
            for p in Path(source).rglob("*"):
                if p.is_file():
                    remote[
                        PurePosixPath(destination) / p.relative_to(source).as_posix()
                    ] = p.read_bytes()

        async def probe_session(self, spec, manifest, **kwargs):
            return SimpleNamespace(
                session_id=spec.session_id,
                effective_uid=1006,
                checked_artifact_ids=tuple(e.artifact_id for e in manifest.entries),
                readonly_paths=tuple(map(str, kwargs.get("readonly_paths", ()))),
                writable_paths=tuple(map(str, kwargs.get("writable_paths", ()))),
            )

    class Isolation:
        restricted = True
        git = SimpleNamespace(verifier_open=False)
        count = 0

        def learning_phase(self, spec):
            return nullcontext()

        async def quiesce(self):
            self.count += 1
            trace.append("quiesce:" + str(self.count))
            if self.count % 3 == 0:
                entered.set()
                await release.wait()
                trace.append("outer_cleanup_completed")
                if outer_fails:
                    raise OSError("outer quiesce unavailable")

    if role == "extract":
        config, snapshot, contract, solve, stream, report = inputs(root)
        config = config.model_copy(update={"extraction": extraction.ExtractionConfig()})
        hooks = SolverHooks(
            config=config,
            contract=contract,
            session=solve,
            projection=project_selected(
                snapshot,
                repo_id="owner/repo",
                selected_node_ids=(),
                destination=root / "projection",
            ),
            reuse=routed(snapshot, ()),
            journal=JournalWriter(
                config.output_dir / "stages.json",
                rollout_id=solve.rollout_id,
                attempt_id=solve.attempt_id,
            ),
        )
        frozen_source = root / "frozen-source"
        frozen_source.mkdir()
        hooks.source_snapshot = SourceSnapshot("source-observation", frozen_source, ())
        agent_dir = root / "native-agent"
        agent_dir.mkdir()
        (agent_dir / "stream.jsonl").write_bytes(stream.read_bytes())
        trial = SimpleNamespace(
            agent_environment=env,
            paths=SimpleNamespace(agent_dir=agent_dir),
            solver_outcome=SolverOutcome(
                trial_id="trial",
                session_id=solve.session_id,
                termination="timeout",
                budget_sec=75,
                elapsed_sec=75,
                error_type="AgentTimeoutError",
            ),
        )
    else:
        with monkeypatch.context() as fixture_patches:
            hooks, trial, state, snapshot = setup_case(root, fixture_patches)
        hooks._publish = MethodType(SolverHooks._publish, hooks)
        hooks.retry_policy = None
        trial.agent_environment = env
    hooks.config = hooks.config.model_copy(
        update={
            "model": hooks.config.model.model_copy(
                update={
                    "api_key_env": "EVOGRAPH_REVIEW_UNUSED_KEY",
                    "base_url": "http://example.invalid",
                    "model": "offline",
                }
            )
        }
    )
    hooks.transport = Transport()
    hooks.isolation = Isolation()
    if role == "extract":
        await hooks._publish(
            "test-report.json", report.read_bytes(), hooks.contract.paths.test_report
        )
        operation = extraction.extract_experiences(hooks, trial)
        receipt_path = hooks.root / "extraction/session/execution.json"
    elif role == "edit":
        operation = editing.edit_skills(hooks, trial)
        receipt_path = hooks.root / "editing/session/execution.json"
    else:
        pkg = package(root / "conflict-package")
        item = ConflictInput(
            skill_id="A",
            base_node_id="A@1",
            current_node_id="A@1",
            current=pkg,
            proposed=pkg,
            history=(("A@1", pkg),),
        )
        operation = conflicts.merge_conflicts(
            hooks, trial, (item,), hooks.root / "conflict-review"
        )
        receipt_path = hooks.root / "conflict-review/attempt-1/session/execution.json"
    if storage_fails:
        from evograph.claude import learning
        from evograph.runtime import journal
        from evograph.knowledge.io import atomic_write

        def fail_diagnostics(path, data):
            if path.name == "execution.json" or (
                path.name == "stages.json"
                and json.loads(data)["events"][-1]["status"] == "cancelled"
            ):
                raise OSError("diagnostic storage unavailable")
            atomic_write(path, data)

        monkeypatch.setattr(learning, "atomic_write", fail_diagnostics)
        monkeypatch.setattr(journal, "atomic_write", fail_diagnostics)
    task = asyncio.create_task(operation)
    await asyncio.wait_for(entered.wait(), 3)
    if repeat_cancel:
        task.cancel("first outer cancellation")
        await asyncio.sleep(0)
        task.cancel("second outer cancellation")
        await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(task, 5)
    assert caught.value is original
    assert trace.count("real_role_cli_boundary_cancelled") == 1
    assert "outer_cleanup_completed" in trace
    assert task.cancelling() == (2 if repeat_cancel else 0)
    if storage_fails:
        assert not receipt_path.exists()
        assert any(
            "receipt persistence failed" in note for note in caught.value.__notes__
        )
        if role != "conflict":
            assert any(
                "journal persistence failed" in note for note in caught.value.__notes__
            )
    else:
        receipt = json.loads(receipt_path.read_text())
        assert receipt["cancelled"] is True
    if outer_fails:
        assert any("OSError" in note for note in caught.value.__notes__)
    if role != "conflict":
        events = [e.model_dump(mode="json") for e in hooks.journal.value.events]
        assert events[-1]["status"] == "cancelled"


@pytest.mark.parametrize("role", ["router", "consolidate"])
@pytest.mark.parametrize("stop_fails", [False, True])
@pytest.mark.parametrize("repeat_cancel", [False, True])
async def test_owned_role_entry_preserves_primary_through_environment_stop(
    tmp_path, monkeypatch, role, stop_fails, repeat_cancel
):
    from evograph.claude.execution import ClaudeModelSpec
    from evograph.claude.installation import InstallationReceipt, ClaudeInstallationSpec
    from evograph.graph import induced
    from evograph.runtime import routing, aggregation_environment
    from evograph.runtime.retries import RetryConfig
    from tests.unit.evograph.test_solver import configured_run

    config, snapshot = configured_run(tmp_path)
    config = config.model_copy(
        update={
            "model": ClaudeModelSpec(
                model="offline", base_url="http://example.invalid"
            ),
            "installation": ClaudeInstallationSpec(source="npm"),
        }
    )
    module = routing if role == "router" else aggregation_environment
    original = asyncio.CancelledError("original role cancellation")
    entered, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
    remote = {}
    launches = []

    class Environment:
        session_id = "owned-external-environment"

        async def start(self, **kwargs):
            pass

        async def stop(self, delete):
            entered.set()
            await release.wait()
            stopped.set()
            if stop_fails:
                raise OSError("platform stop failed")

        async def exec(self, command, **kwargs):
            if "--output-format=stream-json" in command:
                launches.append(command)
                raise original
            return ExecResult(return_code=0)

        async def download_file(self, source, target):
            Path(target).write_bytes(remote.get(str(source), b""))

        async def download_dir(self, source, target):
            Path(target).mkdir(parents=True, exist_ok=True)

    environment = Environment()

    async def installed(*args):
        return InstallationReceipt(
            version=config.installation.version,
            executable_path=config.installation.executable_path,
            sha256="a" * 64,
            node_before=None,
            node_after=None,
            npm_before=None,
            npm_after=None,
            required_flags=(),
        )

    class Transport:
        def __init__(self, environment, *args, **kwargs):
            self.environment = environment
            self.timeout_sec = 10

        async def upload_file(self, source, entry):
            remote[str(entry.environment_path)] = Path(source).read_bytes()

        async def upload_tree(self, source, destination):
            for path in Path(source).rglob("*"):
                if path.is_file():
                    remote[
                        str(
                            PurePosixPath(destination)
                            / path.relative_to(source).as_posix()
                        )
                    ] = path.read_bytes()

        async def probe_session(self, spec, manifest, **kwargs):
            return SimpleNamespace(
                session_id=spec.session_id,
                effective_uid=1006,
                checked_artifact_ids=(),
                readonly_paths=(),
                writable_paths=(),
            )

    monkeypatch.setattr(module, "create_environment", lambda *args: environment)
    monkeypatch.setattr(module, "install_claude", installed)
    monkeypatch.setattr(module, "ArtifactTransport", Transport)
    archive = tmp_path / "role"
    if role == "router":
        backend = routing.ClaudeCodeRouterBackend(config, archive, "rollout", "attempt")
        await backend.prepare(
            snapshot,
            SimpleNamespace(
                snapshot_id=snapshot.graph.snapshot_id,
                candidate_graph=induced(snapshot.graph, ("A@1",)),
            ),
        )
        operation = backend.complete("select", "graph input")
    else:
        operation = aggregation_environment.propose_merge(
            config,
            RetryConfig(delay_sec=0),
            base_snapshot_id=snapshot.graph.snapshot_id,
            sources=("A@1", "B@1"),
            context={"package_nodes": ["A@1", "B@1"]},
            archive=archive,
            rollout_id="rollout",
        )
    task = asyncio.create_task(operation)
    await asyncio.wait_for(entered.wait(), 3)
    if repeat_cancel:
        task.cancel("second")
        await asyncio.sleep(0)
        task.cancel("third")
        await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(task, 3)
    assert caught.value is original
    assert len(launches) == 1
    assert stopped.is_set()
    assert json.loads((archive / "session/execution.json").read_bytes())["cancelled"]
    assert (archive / "environment-stopped.json").exists() is not stop_fails
    if stop_fails:
        assert any("OSError" in note for note in caught.value.__notes__)
