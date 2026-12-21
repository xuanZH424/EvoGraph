import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from evograph.benchmarks import resolve_task_contract
from evograph.claude.invocation import InvocationAuditError
from evograph.claude.projection import project_selected
from evograph.cli import main
from evograph.domain.task import TaskInput
from evograph.runtime import solver
from evograph.runtime.journal import JournalWriter
from tests.unit.evograph.test_solver import config_payload, configured_run, routed

pytestmark = pytest.mark.unit


def test_smith_grader_startup_failure_does_not_score_zero(tmp_path):
    template = (
        Path(__file__).resolve().parents[3]
        / "adapters/swesmith/src/swesmith_adapter/task-template/tests/test.sh"
    )
    (tmp_path / "logs/verifier").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    script = (
        template.read_text()
        .replace("{run_command}", "false")
        .replace("/logs/", f"{tmp_path}/logs/")
        .replace("cd /tests", f"cd {tmp_path}/tests")
        .replace("/root/.local/bin/uv", "grader")
    )
    result = subprocess.run(
        ["bash", "-c", 'grader() { echo "offline" >&2; return 1; }\n' + script],
        capture_output=True,
        text=True,
    )
    assert "offline" in result.stderr
    assert result.returncode != 0
    assert not (tmp_path / "logs/verifier/reward.txt").exists()


@pytest.mark.parametrize(
    "errors,cancelled,maintenance_failures,code",
    [(0, 0, 0, 0), (1, 0, 0, 1), (0, 1, 0, 1), (0, 0, 1, 1)],
)
def test_job_exit_status_reports_execution_failures(
    tmp_path, monkeypatch, errors, cancelled, maintenance_failures, code
):
    from datetime import datetime, timezone
    from uuid import uuid4

    from evograph.runtime import harbor_job
    from harbor.models.job.result import JobStats
    from harbor.models.trial.config import TaskConfig

    path = tmp_path / "config.json"
    config = harbor_job.ExperimentJobConfig(
        jobs_dir=tmp_path,
        job_name="audit",
        tasks=[TaskConfig(path=tmp_path)],
        evograph={"variant": "full"},
    )
    path.write_text(config.model_dump_json())

    async def run_job(config, **kwargs):
        return harbor_job.ExperimentJobResult(
            id=uuid4(),
            started_at=datetime.now(timezone.utc),
            n_total_trials=1,
            stats=JobStats(
                n_completed_trials=1 - cancelled,
                n_errored_trials=errors,
                n_cancelled_trials=cancelled,
            ),
            evograph={"maintenance_failed_trials": maintenance_failures},
        )

    monkeypatch.setattr(harbor_job, "run_native_job", run_job)
    assert main(["job", str(path)]) == code


@pytest.mark.parametrize("failure,code", [(None, 0), ("AgentTimeoutError", 1)])
def test_solve_cli_loads_configuration_and_reports_execution_outcome(
    tmp_path, monkeypatch, capsys, failure, code
):
    source = tmp_path / "run.json"
    source.write_text(json.dumps(config_payload(tmp_path)))
    received = []

    async def execute(config):
        received.append(config)
        return {"error_type": failure, "rewards": {"reward": 0.25}}

    monkeypatch.setattr(solver, "run_solver", execute)
    assert main(["solve", str(source)]) == code
    output = capsys.readouterr()
    assert not output.err
    assert json.loads(output.out) == {
        "error_type": failure,
        "rewards": {"reward": 0.25},
    }
    assert len(received) == 1
    assert received[0].task_input == tmp_path / "task-input.json"


def test_invalid_cli_configuration_is_diagnostic_without_execution(
    tmp_path, monkeypatch, capsys
):
    source = tmp_path / "run.json"
    source.write_text(json.dumps({"model": {"unexpected": "PRIVATE_INPUT_MARKER"}}))

    async def forbidden(config):
        pytest.fail("invalid configuration reached execution")

    monkeypatch.setattr(solver, "run_solver", forbidden)
    assert main(["solve", str(source)]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert "evograph:" in output.err
    assert "PRIVATE_INPUT_MARKER" not in output.err


async def test_failed_provider_preserves_diagnostic_archive_without_credentials(
    tmp_path, monkeypatch
):
    config, _ = configured_run(tmp_path)
    payload = config.model_dump(mode="json")
    payload["embedding"]["api_key"] = "PRIVATE_EMBEDDING_MARKER"
    config = solver.RunConfig.model_validate(payload)

    async def unavailable(*args, **kwargs):
        raise RuntimeError("offline provider")

    monkeypatch.setattr(solver, "retrieve_and_route", unavailable)
    with pytest.raises(RuntimeError, match="offline provider"):
        await solver.run_solver(config)
    for artifact in config.output_dir.rglob("*"):
        if artifact.is_file():
            assert b"PRIVATE_EMBEDDING_MARKER" not in artifact.read_bytes()
    events = json.loads((config.output_dir / "stages.json").read_text())["events"]
    assert events[-1]["status"] == "failed"


@pytest.mark.parametrize(
    "evidence", ["missing-stream", "unverified-projection", "valid"]
)
async def test_post_score_learning_requires_verifiable_invocation_evidence(
    tmp_path, evidence
):
    config, snapshot = configured_run(tmp_path)
    contract = resolve_task_contract(
        TaskInput.model_validate_json(config.task_input.read_bytes())
    )
    session = solver.make_solver_session(config, contract, "evidence-rollout")
    projection = project_selected(
        snapshot,
        repo_id="owner/repo",
        selected_node_ids=(),
        destination=tmp_path / "projection",
    )
    hooks = solver.SolverHooks(
        config=config,
        contract=contract,
        session=session,
        projection=projection,
        reuse=routed(snapshot, ()),
        journal=JournalWriter(
            config.output_dir / "stages.json",
            rollout_id=session.rollout_id,
            attempt_id="solve-1",
        ),
    )
    logs = tmp_path / "agent"
    logs.mkdir()
    if evidence != "missing-stream":
        (logs / "stream.jsonl").write_text(
            json.dumps(
                {
                    "type": "system",
                    "subtype": "init",
                    "session_id": session.session_id,
                    "skills": [],
                }
            )
            + "\n"
        )
    trial = SimpleNamespace(
        paths=SimpleNamespace(agent_dir=logs),
        agent=SimpleNamespace(
            execution_receipt=SimpleNamespace(
                projection_verified=evidence != "unverified-projection"
            )
        ),
        result=SimpleNamespace(verifier_result=SimpleNamespace(rewards={"reward": 0})),
    )
    published = []

    class Transport:
        async def upload_file(self, source, entry):
            published.append((json.loads(source.read_bytes()), entry.environment_path))

    hooks.transport = Transport()
    if evidence == "valid":
        await hooks.after_verification(trial, verification_error=None)
        assert hooks.invocations.invoked_node_ids == ()
    else:
        with pytest.raises(
            FileNotFoundError if evidence == "missing-stream" else InvocationAuditError
        ):
            await hooks.after_verification(trial, verification_error=None)
        assert hooks.invocations is None
        assert not hooks.learning_phase_entered
    assert published[0][1] == contract.paths.test_report
    assert published[0][0]["outcome"]["overall"] == "failed"


@pytest.mark.parametrize("mismatch", ["task", "trial-name", "directory"])
async def test_resume_rejects_native_result_identity_mismatch(
    tmp_path, monkeypatch, mismatch
):
    from evograph.runtime.learning_job import LearningJob
    from tests.unit.evograph.test_learning_native import config, install_model_double

    settings = config(tmp_path, count=2)
    calls, _ = install_model_double(monkeypatch)
    first = await LearningJob.create(settings)
    await first.run()
    trial_a, trial_b = first._trial_configs
    directory = first.job_dir / trial_a.trial_name
    path = directory / "result.json"
    result = json.loads(path.read_bytes())
    if mismatch == "task":
        result["config"]["task"] = trial_b.task.model_dump(mode="json")
    elif mismatch == "trial-name":
        result["trial_name"] = trial_b.trial_name
    else:
        directory.rename(first.job_dir / "misplaced-trial")
    if mismatch != "directory":
        path.write_text(json.dumps(result))
    with pytest.raises(ValueError, match="identity"):
        resumed = await LearningJob.create(settings)
        await resumed.run()
    assert len(calls) == 2
