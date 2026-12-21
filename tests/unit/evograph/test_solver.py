from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from evograph.benchmarks import resolve_task_contract
from evograph.domain.task import TaskInput
from evograph.reuse.pipeline import ReuseResult
from evograph.reuse.retrieval import retrieve
from evograph.reuse.router import RouterDecision, RouterResult, RouterSelection
from evograph.runtime import solver
from evograph.runtime.solver import (
    M4RunConfig,
    make_solver_session,
    run_solver,
)
from tests.unit.evograph.test_router import bank
from tests.unit.evograph.test_task_profiles import task_payload

pytestmark = pytest.mark.unit


def config_payload(tmp_path: Path):
    return {
        "task_input": str(tmp_path / "task-input.json"),
        "harbor_task": str(tmp_path / "task"),
        "bank": str(tmp_path / "bank"),
        "output_dir": str(tmp_path / "run"),
        "embedding_cache": str(tmp_path / "vectors"),
        "embedding": {
            "endpoint": "https://api.siliconflow.cn/v1/embeddings",
            "model": "Qwen/Qwen3-Embedding-8B",
        },
        "router": {"timeout_sec": 120},
        "installation": {"sha256": "a" * 64, "source_path": str(tmp_path / "claude")},
        "model": {
            "model": "deepseek-v4-flash",
            "base_url": "http://host.docker.internal:8888",
        },
        "isolation": {"agent_user": "worker"},
        "solver_group": "worker",
        "solver_home": "/home/worker",
    }


def configured_run(
    tmp_path: Path,
    profile="swebench",
    *,
    native_mode="shared",
    normalized_mode="shared",
    native_user="worker",
    environment_network="public",
    agent_network=None,
):
    payload = task_payload(profile)
    payload["repo_id"] = "owner/repo"
    payload["requirements"] = ["Preserve public behavior"]
    payload["runtime"]["verifier_mode"] = normalized_mode
    (tmp_path / "task-input.json").write_text(json.dumps(payload))
    native = tmp_path / "task"
    native.mkdir()
    agent = (
        f'[agent]\nuser="{native_user}"\n' if native_user is not None else "[agent]\n"
    )
    if agent_network is not None:
        agent += f'network_mode="{agent_network}"\n'
    (native / "task.toml").write_text(
        agent
        + f'[verifier]\nenvironment_mode="{native_mode}"\n[environment]\nnetwork_mode="{environment_network}"\n'
    )
    (native / "instruction.md").write_text(
        "PRIVATE_WRAPPER_MARKER: inspect private grading identities"
    )
    (native / "environment").mkdir()
    (native / "environment/Dockerfile").write_text("FROM scratch\n")
    (native / "tests").mkdir()
    (native / "tests/test.sh").write_text("echo 1\n")
    snapshot = bank(tmp_path)
    return M4RunConfig.model_validate(config_payload(tmp_path)), snapshot


def routed(snapshot, selected=("A@1",)):
    retrieval = retrieve(
        snapshot.graph, "owner/repo", (1, 0), {"A@1": (1, 0), "B@1": (0, 1)}
    )
    decision = RouterDecision(
        snapshot_id=snapshot.graph.snapshot_id,
        selections=tuple(
            RouterSelection(node_id=item, reason="Applicable", preconditions=())
            for item in selected
        ),
    )
    routing = RouterResult(
        snapshot_id=snapshot.graph.snapshot_id,
        repo_id="owner/repo",
        prompt_digest="a" * 64,
        response_digest="b" * 64,
        decision=decision,
    )
    return ReuseResult(retrieval=retrieval, routing=routing)


@pytest.mark.parametrize("selection", [(), ("A@1",)])
@pytest.mark.parametrize("native_owned", [False, True])
@pytest.mark.parametrize("custom_limits", [False, True])
async def test_retrieval_projection_and_native_identity_flow(
    tmp_path, monkeypatch, selection, native_owned, custom_limits
):
    config, snapshot = configured_run(tmp_path)
    expected_limits = (20, 8192)
    if custom_limits:
        config = config.model_copy(update={"cpus": 4, "memory_mb": 2048})
        expected_limits = (4, 2048)
    native = None
    if native_owned:
        from harbor.models.trial.config import TaskConfig, TrialConfig

        native = TrialConfig(
            task=TaskConfig(path=config.harbor_task),
            job_id=uuid4(),
            trials_dir=tmp_path / "native",
        )
        if custom_limits:
            native.environment.override_cpus = 6
            native.environment.override_memory_mb = 3072
            expected_limits = (6, 3072)
        config = config.model_copy(
            update={
                "output_dir": native.trials_dir
                / native.trial_name
                / "evograph/attempt-1"
            }
        )
    events, captured = [], {}

    async def select(view, repo, problem, *clients, **options):
        events.append("selected")
        assert view.graph.snapshot_id == snapshot.graph.snapshot_id
        assert {n.version.node_id for n in view.graph.nodes} == {"A@1", "B@1"}
        assert view.skill_text("A@1") == snapshot.skill_text("A@1")
        with pytest.raises(ValueError, match="outside the authorized"):
            view.skill_text("F@1")
        assert repo == "owner/repo"
        assert "PRIVATE_WRAPPER_MARKER" not in problem.model_dump_json()
        return routed(snapshot, selection)

    class NativeExecution:
        method_exception = None

        def __init__(self, actual, *, hooks, **kwargs):
            events.append("configured")
            captured.update(config=actual, hooks=hooks)

        async def run(self):
            events.append("executed")
            return SimpleNamespace(
                verifier_result=SimpleNamespace(rewards={"reward": 0.5}),
                exception_info=None,
            )

    monkeypatch.setattr(solver, "retrieve_and_route", select)
    monkeypatch.setattr(solver, "IsolatedSolverTrial", NativeExecution)
    summary = await run_solver(config, harbor_trial=native)
    environment = captured["config"].environment
    assert (
        environment.override_cpus,
        environment.override_memory_mb,
    ) == expected_limits
    assert events == ["selected", "configured", "executed"]
    projection = captured["hooks"].projection
    assert projection.manifest.selected_node_ids == selection
    assert captured["config"].agent.skills == [
        projection.root / item.package_directory
        for item in projection.manifest.packages
    ]
    assert summary["selected_node_ids"] == list(selection)
    assert summary["rewards"] == {"reward": 0.5}
    if native:
        assert (captured["config"].job_id, captured["config"].trial_name) == (
            native.job_id,
            native.trial_name,
        )
    saved = json.loads((config.output_dir / "summary.json").read_bytes())
    assert ("rewards" not in saved) == native_owned
    assert saved["selected_node_ids"] == list(selection)


@pytest.mark.parametrize("failure", ["retrieval", "existing-output", "identity"])
async def test_invalid_or_incomplete_inputs_cannot_start_a_solver(
    tmp_path, monkeypatch, failure
):
    config, _ = configured_run(tmp_path)
    calls = []

    async def broken(*args, **kwargs):
        calls.append("retrieval")
        raise RuntimeError("provider unavailable")

    def forbidden(*args, **kwargs):
        pytest.fail("unvalidated input reached environment construction")

    monkeypatch.setattr(solver, "retrieve_and_route", broken)
    monkeypatch.setattr(solver, "IsolatedSolverTrial", forbidden)
    options = {}
    if failure == "existing-output":
        config.output_dir.mkdir()
    if failure == "identity":
        from harbor.models.trial.config import TaskConfig, TrialConfig

        options["harbor_trial"] = TrialConfig(
            task=TaskConfig(path=tmp_path / "other"), job_id=uuid4()
        )
    with pytest.raises((RuntimeError, ValueError, FileExistsError)):
        await run_solver(config, **options)
    assert bool(calls) == (failure == "retrieval")


@pytest.mark.parametrize("profile", ["swebench", "swebenchpro", "swesmith"])
def test_sessions_use_distinct_identity_and_task_public_contract(tmp_path, profile):
    config, _ = configured_run(tmp_path, profile=profile)
    task = TaskInput.model_validate_json(config.task_input.read_bytes())
    contract = resolve_task_contract(task, paths=config.method_config.execution.paths)
    first = make_solver_session(config, contract, "rollout-one")
    second = make_solver_session(config, contract, "rollout-two")
    assert first.session_id != second.session_id
    assert first.rollout_id != second.rollout_id
    assert first.user == contract.runtime.solver_user
    assert (
        "PRIVATE_WRAPPER_MARKER" not in contract.public_projection().model_dump_json()
    )


async def test_frozen_role_bundle_cannot_be_reused_for_another_benchmark(
    tmp_path, monkeypatch
):
    from evograph.prompts.bundle import freeze_prompts

    config, _ = configured_run(tmp_path, profile="swebench")
    bundle = freeze_prompts("full", "swebenchpro", maintenance=True, consolidation=True)
    execution = config.method_config.execution.model_copy(
        update={"prompt_bundle": bundle}
    )
    config = config.model_copy(
        update={
            "method_config": config.method_config.model_copy(
                update={"execution": execution}
            )
        }
    )

    async def forbidden(*args, **kwargs):
        pytest.fail("a mismatched bundle reached retrieval")

    monkeypatch.setattr(solver, "retrieve_and_route", forbidden)
    with pytest.raises(ValueError, match="another benchmark"):
        await run_solver(config)
