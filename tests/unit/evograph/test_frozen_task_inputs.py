import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from evograph.knowledge.bank import bank_writer
from evograph.knowledge.import_bank import import_bank
from evograph.knowledge.workspace import prepare_workspace
from evograph.runtime import solver, streaming
from evograph.runtime.solver import run_solver
from tests.unit.evograph.knowledge_support import experiences, operation
from tests.unit.evograph.test_solver import configured_run, routed
from tests.unit.evograph.job_support import configuration

pytestmark = pytest.mark.unit


def make_runner(tmp_path, variant):
    config = configuration(tmp_path, count=2, concurrency=2)
    if variant != "full":
        raw = json.loads(config.runs[0].read_text())
        bank = tmp_path / "variant-bank"
        import_bank(
            bank,
            Path(raw["bank"]),
            variant=variant,
            consolidation=raw["method_config"]["method"]["consolidation"]["enabled"],
        )
        for path in config.runs:
            data = json.loads(path.read_text())
            data["bank"] = str(bank)
            data["method_config"]["method"]["variant"] = variant
            path.write_text(json.dumps(data))
    return streaming.StreamingJobRunner(config)


def publish_later(runner, root):
    current = runner.store.load()
    node = next(n for n in current.graph.nodes if n.activity == "active")
    variant = runner.runs[0].method_config.method.variant
    workspace = prepare_workspace(
        current,
        repo_id="owner/repo",
        selected_node_ids=(node.version.node_id,),
        destination=root,
        workspace_id="later",
        maintenance_round_id="round",
        experiences=experiences(),
        variant=variant,
    )
    path = workspace.root / "output" / node.version.skill_id / "SKILL.md"
    path.write_text(path.read_text() + "\nKNOWLEDGE_FROM_LATER_TASK\n")
    bank_writer(runner.store).maintenance(
        operation("later"), workspace, invoked_node_ids=()
    )
    return node.version.node_id


@pytest.mark.parametrize(
    "variant", ["full", "no_repository_scope", "no_evolution_relation"]
)
@pytest.mark.parametrize("process_lost", [False, True])
async def test_retry_knowledge_is_bound_to_original_admission(
    tmp_path, variant, process_lost
):
    runner = make_runner(tmp_path, variant)
    await runner.initialize()
    admitted = runner.input_snapshot(0)
    node = publish_later(runner, tmp_path / "concurrent-proposal")
    current = runner.input_snapshot(1)
    assert current.graph.snapshot_id != admitted.graph.snapshot_id
    assert b"KNOWLEDGE_FROM_LATER_TASK" not in admitted.skill_text(node)
    if process_lost:
        runner._input_snapshots.clear()
    if process_lost and variant == "no_evolution_relation":
        calls = []

        async def forbidden(*args, **kwargs):
            calls.append(True)

        runner.solver_callback = forbidden
        await runner.execute(0)
        assert not calls
        assert runner.state["issues"][0]["error_type"] == "FrozenInputUnavailable"
        assert runner.state["issues"][0]["status"] == "failed"
    else:
        recovered = runner.input_snapshot(0)
        assert recovered.graph.snapshot_id == admitted.graph.snapshot_id
        assert b"KNOWLEDGE_FROM_LATER_TASK" not in recovered.skill_text(node)
    assert (
        runner.state["issues"][0]["retrieval_start_head"] == admitted.graph.snapshot_id
    )


async def test_explicit_view_reaches_projection_even_when_current_bank_advances(
    tmp_path, monkeypatch
):
    from evograph.knowledge.bank import open_bank

    settings, admitted = configured_run(tmp_path)
    publish_later(
        SimpleNamespace(store=open_bank(settings.bank), runs=(settings,)),
        tmp_path / "later",
    )
    seen = []

    async def select(view, *args, **kwargs):
        assert view.graph.snapshot_id == admitted.graph.snapshot_id
        seen.append("selected-original")
        return routed(view)

    class Native:
        method_exception = None

        def __init__(self, config, *, hooks, **kwargs):
            assert hooks.projection.manifest.snapshot_id == admitted.graph.snapshot_id
            seen.append("projected-original")

        async def run(self):
            return SimpleNamespace(
                verifier_result=SimpleNamespace(rewards={"reward": 1}),
                exception_info=None,
            )

    monkeypatch.setattr(solver, "retrieve_and_route", select)
    monkeypatch.setattr(solver, "IsolatedSolverTrial", Native)
    outcome = await run_solver(settings, bank_snapshot=admitted)
    assert outcome["snapshot_id"] == admitted.graph.snapshot_id
    assert seen == ["selected-original", "projected-original"]
