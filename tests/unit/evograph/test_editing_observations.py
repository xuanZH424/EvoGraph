import json

import pytest

from evograph.knowledge.snapshots import SnapshotStore
from evograph.runtime import editing
from tests.unit.evograph.editing_support import setup_case


@pytest.mark.parametrize("mode", ["before-read", "missing-read"])
async def test_read_order_is_audited_without_blocking_valid_publication(
    tmp_path, monkeypatch, mode
):
    hooks, trial, _, initial = setup_case(tmp_path, monkeypatch, mode=mode)
    receipt = await editing.edit_skills(hooks, trial)
    assert receipt.status == "published"
    observations = json.loads((hooks.root / "editing/read-receipts.json").read_text())
    if mode == "missing-read":
        assert observations == {"receipts": []}
    else:
        assert len(observations["receipts"]) == 1
        observed = observations["receipts"][0]
        assert observed["artifact_id"] == "experiences"
        assert observed["resolved_path"] == str(hooks.contract.paths.experiences)
        assert observed["result_status"] == "success"
        assert observed["truncated"] is False
    current = SnapshotStore(hooks.config.bank).audit()
    assert current.graph.snapshot_id != initial.graph.snapshot_id
    assert current.active_by_skill_id["A"] == "A@2"


async def test_empty_selection_can_publish_experience_driven_root(
    tmp_path, monkeypatch
):
    hooks, trial, state, initial = setup_case(
        tmp_path, monkeypatch, mode="create-only", selected=()
    )
    receipt = await editing.edit_skills(hooks, trial)
    assert receipt.status == "published"
    assert state.started == 1
    current = SnapshotStore(hooks.config.bank).audit()
    assert current.active_by_skill_id["A"] == initial.active_by_skill_id["A"]
    assert current.active_by_skill_id["B"] == initial.active_by_skill_id["B"]
    assert len(set(current.graph.nodes) - set(initial.graph.nodes)) == 1
    assert current.graph.edges == initial.graph.edges
