import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from evograph.benchmarks import resolve_task_contract
from evograph.claude.projection import project_selected
from evograph.domain.execution import SolverOutcome
from evograph.domain.task import TaskInput
from evograph.evidence.bundle import build_bundle, validate_references
from evograph.evidence.source import SourceSnapshot
from evograph.knowledge.io import canonical_bytes, digest
from evograph.runtime import extraction
from evograph.runtime.feedback import NativeOutputCapture, build_minimal_test_report
from evograph.runtime.journal import JournalWriter
from evograph.runtime.solver import SolverHooks, make_solver_session
from tests.unit.evograph.test_solver import configured_run, routed


def inputs(tmp_path):
    config, snapshot = configured_run(tmp_path)
    contract = resolve_task_contract(
        TaskInput.model_validate_json(config.task_input.read_bytes())
    )
    solve = make_solver_session(config, contract, "handoff-run")
    stream = tmp_path / "solver.jsonl"
    stream.write_text(
        json.dumps({"type": "assistant", "message": {"content": "Observed work"}})
        + "\n"
    )
    report = build_minimal_test_report(
        NativeOutputCapture(entries=()),
        report_id="grading",
        rewards={"reward": 0},
        verification_error=None,
    )
    report_path = tmp_path / "grade.json"
    report_path.write_bytes(canonical_bytes(report))
    return config, snapshot, contract, solve, stream, report_path


@pytest.mark.parametrize(
    "termination,exit_code,error_type",
    [
        ("completed", 0, None),
        ("timeout", None, "AgentTimeoutError"),
        ("nonzero_exit", 3, None),
        ("failed_to_start", None, "FileNotFoundError"),
    ],
)
async def test_same_grade_preserves_distinct_solver_execution_facts(
    tmp_path, termination, exit_code, error_type
):
    _, _, contract, solve, stream, report = inputs(tmp_path)
    outcome = SolverOutcome(
        trial_id="native-trial",
        session_id=solve.session_id,
        termination=termination,
        budget_sec=75,
        elapsed_sec=12,
        exit_code=exit_code,
        error_type=error_type,
    )
    bundle = await build_bundle(
        SimpleNamespace(),
        contract,
        solve,
        stream=stream,
        report=report,
        destination=tmp_path / "evidence",
        history=[],
        solver_outcome=outcome,
    )
    execution_refs = [
        ref for ref in bundle.inventory.references if ref.kind == "execution"
    ]
    assert len(execution_refs) == 1
    reference = execution_refs[0]
    artifact = next(
        a for a in bundle.artifacts if a.entry.artifact_id == reference.artifact_id
    )
    assert SolverOutcome.model_validate_json(artifact.source.read_bytes()) == outcome
    assert reference.locator.session_id == solve.session_id
    assert artifact.entry.sha256 == digest(artifact.source.read_bytes())
    validate_references(bundle, (reference.evidence_id,))
    grade = next(
        a
        for a in bundle.artifacts
        if a.entry.environment_path == contract.paths.test_report
    )
    assert grade.source.read_bytes() == report.read_bytes()


@pytest.mark.parametrize(
    "variant", ["full", "no_repository_scope", "no_evolution_relation"]
)
async def test_extractor_receives_verified_solver_outcome(
    tmp_path, monkeypatch, variant
):
    config, snapshot, contract, solve, stream, report = inputs(tmp_path)
    method = config.method_config.method.model_copy(update={"variant": variant})
    config = config.model_copy(
        update={
            "extraction": extraction.ExtractionConfig(),
            "method_config": config.method_config.model_copy(update={"method": method}),
        }
    )
    projection = project_selected(
        snapshot,
        repo_id="owner/repo",
        selected_node_ids=(),
        destination=tmp_path / "projection",
    )
    hooks = SolverHooks(
        config=config,
        contract=contract,
        session=solve,
        projection=projection,
        reuse=routed(snapshot, ()),
        journal=JournalWriter(
            config.output_dir / "stages.json",
            rollout_id=solve.rollout_id,
            attempt_id=solve.attempt_id,
        ),
    )
    agent_dir = tmp_path / "native-agent"
    agent_dir.mkdir()
    (agent_dir / "stream.jsonl").write_bytes(stream.read_bytes())
    outcome = SolverOutcome(
        trial_id="native-trial",
        session_id=solve.session_id,
        termination="timeout",
        budget_sec=75,
        elapsed_sec=75,
        error_type="AgentTimeoutError",
    )
    remote_files = {}
    observed = {}

    class Environment:
        async def exec(self, *args, **kwargs):
            return SimpleNamespace(return_code=0)

    class Isolation:
        def learning_phase(self, spec):
            return nullcontext()

        async def quiesce(self):
            pass

    source_root = tmp_path / "solver-source"
    source_root.mkdir()
    hooks.source_snapshot = SourceSnapshot("source-observation", source_root, ())

    class Transport:
        async def upload_tree(self, source, destination):
            assert source == hooks.source_snapshot.root

        async def upload_file(self, source, entry):
            remote_files[entry.environment_path] = Path(source).read_bytes()

        async def probe_session(self, spec, manifest, **kwargs):
            assert all(remote_files[e.environment_path] for e in manifest.entries)
            observed["path"] = next(
                e.environment_path
                for e in manifest.entries
                if e.artifact_id == "solver-outcome"
            )
            return SimpleNamespace(
                session_id=spec.session_id,
                effective_uid=1000,
                checked_artifact_ids=tuple(e.artifact_id for e in manifest.entries),
            )

        async def download_output(self, source, destination, *, spec, missing_ok=False):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(remote_files[source])
            return SimpleNamespace()

    class ModelRunner:
        def __init__(self, installation, model, archive):
            self.archive = archive

        async def prepare(self, environment, spec):
            pass

        async def run(self, environment, spec):
            observed["outcome"] = SolverOutcome.model_validate_json(
                remote_files[observed["path"]]
            )
            remote_files[spec.expected_outputs[0]] = canonical_bytes(
                {
                    "experiences": [],
                    "no_experience_reason": "No supported reusable finding",
                }
            )
            self.archive.mkdir(parents=True)
            (self.archive / "stream.jsonl").write_text('{"type":"result"}\n')

    hooks.transport = Transport()
    hooks.isolation = Isolation()
    await hooks._publish(
        "test-report.json", report.read_bytes(), contract.paths.test_report
    )
    trial = SimpleNamespace(
        agent_environment=Environment(),
        solver_outcome=outcome,
        paths=SimpleNamespace(agent_dir=agent_dir),
    )
    monkeypatch.setattr(extraction, "ExtractionRunner", ModelRunner)
    batch = await extraction.extract_experiences(hooks, trial)
    assert batch is not None and batch.experiences == ()
    assert observed["outcome"] == outcome


async def test_evidence_rejects_execution_facts_from_another_session(tmp_path):
    _, _, contract, solve, stream, report = inputs(tmp_path)
    destination = tmp_path / "evidence"
    outcome = SolverOutcome(
        trial_id="other-trial",
        session_id="other-session",
        termination="completed",
        budget_sec=75,
        elapsed_sec=12,
        exit_code=0,
    )
    with pytest.raises(ValueError):
        await build_bundle(
            SimpleNamespace(),
            contract,
            solve,
            stream=stream,
            report=report,
            destination=destination,
            history=[],
            solver_outcome=outcome,
        )
    assert not destination.exists()
