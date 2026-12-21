import asyncio
import json
from pathlib import Path

import pytest

from evograph.domain.task import PublicProblem
from evograph.knowledge.import_bank import InitialSkill, initialize_isolated
from evograph.knowledge.snapshots import SnapshotStore
from evograph.reuse.retrieval import retrieve
from evograph.reuse.router import route


def bank(tmp_path: Path):
    store = SnapshotStore(tmp_path / "bank")
    seeds = []
    for skill, scope in (("A", "general"), ("B", "owner/repo"), ("F", "foreign/repo")):
        source = tmp_path / skill
        source.mkdir()
        (source / "SKILL.md").write_text(
            f"---\nname: {skill.lower()}\ndescription: Guidance {skill}\nwhen_to_use: When {skill} applies\nscope: {scope}\n---\nBody {skill}\n"
        )
        (source / "resource.txt").write_text(f"Resource body {skill} not for prompt")
        seeds.append(
            InitialSkill(skill_id=skill, objective=f"Objective {skill}", source=source)
        )
    return initialize_isolated(store, tuple(seeds))


class Reply:
    def __init__(self, value, directories=None):
        self.value = value
        self.directories = directories
        self.calls = 0
        self.prepared = []

    async def prepare(self, snapshot, retrieval):
        self.prepared.append((snapshot, retrieval))
        return (
            self.directories
            if self.directories is not None
            else {
                node_id: f"/evograph/routing/candidates/{node_id}"
                for node_id in retrieval.candidate_graph.node_ids
            }
        )

    async def complete(self, system, user):
        self.calls += 1
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def decision(snapshot, nodes=()):
    return json.dumps({"selected_node_ids": list(nodes)})


def invoke(snapshot, backend, **kwargs):
    retrieved = retrieve(
        snapshot.graph,
        "owner/repo",
        (1.0, 0.0),
        {"A@1": (1.0, 0.0), "B@1": (0.0, 1.0)},
        anchor_top_n=2,
    )
    return asyncio.run(
        route(snapshot, retrieved, PublicProblem(issue="Fix source"), backend, **kwargs)
    )


def test_router_preserves_selection_order_and_excludes_foreign_skills(tmp_path):
    snapshot = bank(tmp_path)
    backend = Reply(decision(snapshot, ("B@1", "A@1")))
    result = invoke(snapshot, backend)
    assert result.selected_node_ids == ("B@1", "A@1")
    assert set(backend.prepared[0][1].candidate_graph.node_ids) == {"A@1", "B@1"}
    assert not result.audit.issues and not result.audit.fallback_used


def test_deliberate_empty_selection_is_used_as_returned(tmp_path):
    snapshot = bank(tmp_path)
    backend = Reply(decision(snapshot))
    result = invoke(snapshot, backend)
    assert result.selected_node_ids == ()
    assert backend.calls == 1
    assert not result.audit.retry_required


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        '["A@1"]',
        '{"selected_node_ids":"A@1"}',
        '{"selected_node_ids":[1]}',
        '{"selected_node_ids":[],"extra":null}',
        '{"selected_node_ids":[],"selected_node_ids":["A@1"]}',
        '```json\n{"selected_node_ids":["A@1"]}\n```',
        '{"selected_node_ids":["F@1"]}',
        '{"selected_node_ids":["missing@1","A@1"]}',
        '{"selected_node_ids":["A@1","A@1"]}',
    ],
)
def test_invalid_output_fails_atomically_and_is_audited(tmp_path, raw):
    audits = []
    with pytest.raises(ValueError):
        invoke(bank(tmp_path), Reply(raw), record_audit=audits.append)
    assert len(audits) == 1
    assert audits[0].raw_response == raw
    assert audits[0].selected_node_ids == ()
    assert audits[0].retry_required and not audits[0].fallback_used


def test_excess_selection_is_rejected_without_truncation(tmp_path):
    snapshot = bank(tmp_path)
    with pytest.raises(ValueError, match="exceeds"):
        invoke(snapshot, Reply(decision(snapshot, ("B@1", "A@1"))), max_selected=1)


@pytest.mark.parametrize(
    "directories",
    [
        {"A@1": "/skills/A"},
        {"A@1": "/skills/A", "B@1": "/skills/B", "F@1": "/skills/F"},
        {"A@1": "relative/A", "B@1": "/skills/B"},
        {"A@1": "/skills/../A", "B@1": "/skills/B"},
        {"A@1": "/skills/shared", "B@1": "/skills/shared"},
    ],
)
def test_incomplete_or_ambiguous_directory_mapping_never_reaches_agent(
    tmp_path, directories
):
    backend = Reply('{"selected_node_ids":[]}', directories)
    with pytest.raises(ValueError):
        invoke(bank(tmp_path), backend)
    assert backend.calls == 0


def test_transport_failure_is_not_a_selection(tmp_path):
    with pytest.raises(RuntimeError, match="unavailable"):
        invoke(bank(tmp_path), Reply(RuntimeError("unavailable")))


def test_zero_limit_does_not_launch_an_agent(tmp_path):
    backend = Reply(RuntimeError("must not run"))
    result = invoke(bank(tmp_path), backend, max_selected=0)
    assert result.selected_node_ids == ()
    assert not backend.prepared and not backend.calls
