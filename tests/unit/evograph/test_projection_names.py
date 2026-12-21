import asyncio
import json
import re

import pytest
import yaml

from evograph.claude.invocation import audit_skill_invocations
from evograph.claude.projection import native_alias, project_selected
from evograph.domain.task import PublicProblem
from evograph.knowledge.import_bank import InitialSkill, initialize_isolated
from evograph.knowledge.snapshots import SnapshotStore
from evograph.reuse.retrieval import retrieve
from evograph.reuse.router import route
from tests.unit.evograph.test_router import Reply


def make_snapshot(tmp_path, names):
    seeds = []
    original = {}
    for index, name in enumerate(names):
        skill_id = f"skill-{index}"
        source = tmp_path / skill_id
        source.mkdir()
        header = yaml.safe_dump(
            {
                "name": name,
                "description": "Useful guidance",
                "when_to_use": "When checking a repository",
                "scope": "general",
            },
            sort_keys=False,
            allow_unicode=True,
        )
        content = f"---\n{header}---\nDistinct procedure {index}.\n".encode()
        (source / "SKILL.md").write_bytes(content)
        (source / "resource.bin").write_bytes(bytes([index, 0, 255]))
        original[f"{skill_id}@1"] = content
        seeds.append(InitialSkill(skill_id=skill_id, objective="Check", source=source))
    return initialize_isolated(SnapshotStore(tmp_path / "bank"), seeds), original


@pytest.mark.parametrize(
    "names",
    [
        ("same-name", "same-name"),
        ("Readable Skill Name", "normal-name"),
        ("中文技能", "normal-name"),
        ("x" * 65, "normal-name"),
        ("Readable Skill Name", native_alias("Readable Skill Name", "skill-0@1")),
    ],
)
def test_native_projection_accepts_legal_names_and_maps_exact_nodes(tmp_path, names):
    snapshot, original = make_snapshot(tmp_path, names)
    selected = tuple(reversed(original))
    retrieval = retrieve(
        snapshot.graph,
        "owner/repo",
        (1, 0),
        {node_id: (1, 0) for node_id in selected},
        anchor_top_n=2,
    )
    routed = asyncio.run(
        route(
            snapshot,
            retrieval,
            PublicProblem(issue="Check the repository"),
            Reply(json.dumps({"selected_node_ids": list(selected)})),
        )
    )
    assert routed.selected_node_ids == selected
    projection = project_selected(
        snapshot,
        repo_id="owner/repo",
        selected_node_ids=routed.selected_node_ids,
        destination=tmp_path / "projection",
        plugin_namespace=None,
    )
    projection.verify()
    assert projection.manifest.selected_node_ids == selected
    aliases = [package.alias for package in projection.manifest.packages]
    assert len(set(aliases)) == len(selected)
    for package in projection.manifest.packages:
        assert re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", package.alias)
        path = projection.root / package.package_directory
        data = (path / "SKILL.md").read_bytes()
        assert yaml.safe_load(data.split(b"---", 2)[1])["name"] == package.alias
        assert data.split(b"---", 2)[2] == original[package.node_id].split(b"---", 2)[2]
        assert snapshot.skill_text(package.node_id) == original[package.node_id]
        index = int(package.skill_id.rsplit("-", 1)[1])
        assert (path / "resource.bin").read_bytes() == bytes([index, 0, 255])
    events = [
        {
            "type": "system",
            "subtype": "init",
            "session_id": "session",
            "skills": aliases,
        }
    ]
    for index, package in enumerate(projection.manifest.packages):
        events.extend(
            [
                {
                    "type": "assistant",
                    "session_id": "session",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": f"call-{index}",
                                "name": "Skill",
                                "input": {"skill": package.invocation_name},
                            }
                        ]
                    },
                },
                {
                    "type": "user",
                    "session_id": "session",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": f"call-{index}",
                                "content": "done",
                            }
                        ]
                    },
                    "tool_use_result": {
                        "success": True,
                        "commandName": package.invocation_name,
                    },
                },
            ]
        )
    audit = audit_skill_invocations(events, projection.manifest, session_id="session")
    assert audit.invoked_node_ids == selected
    reordered = project_selected(
        snapshot,
        repo_id="owner/repo",
        selected_node_ids=tuple(reversed(selected)),
        destination=tmp_path / "reordered",
        plugin_namespace=None,
    )
    assert {p.node_id: p.alias for p in reordered.manifest.packages} == {
        p.node_id: p.alias for p in projection.manifest.packages
    }


def test_valid_unique_native_names_preserve_package_bytes(tmp_path):
    snapshot, original = make_snapshot(tmp_path, ("valid-name", "other-name"))
    projection = project_selected(
        snapshot,
        repo_id="owner/repo",
        selected_node_ids=tuple(original),
        destination=tmp_path / "projection",
        plugin_namespace=None,
    )
    assert tuple(p.alias for p in projection.manifest.packages) == (
        "valid-name",
        "other-name",
    )
    for package in projection.manifest.packages:
        assert (
            projection.root / package.package_directory / "SKILL.md"
        ).read_bytes() == original[package.node_id]
