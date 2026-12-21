import pytest

from evograph.experiments.initialization import publish_initial_bank
from evograph.knowledge.bank import open_bank
from evograph.knowledge.commit import EvolutionWriter
from evograph.knowledge.import_bank import import_bank
from tests.unit.evograph.knowledge_support import (
    change_resource,
    operation,
    package,
    setup,
)


def test_initial_bank_preserves_general_history_and_excludes_local_packages(tmp_path):
    store, _, _, work = setup(tmp_path, selected=("A@1", "B@1"))
    writer = EvolutionWriter(store)
    change_resource(work, "B")
    package(work.root / "output/local", scope="owner/repo")
    writer.maintenance(operation(), work, invoked_node_ids=("A@1",))
    writer.consolidate(
        operation("merge"),
        base_snapshot_id=store.load().graph.snapshot_id,
        source_node_ids=("A@1", "B@2"),
        merged_package=package(tmp_path / "merged"),
        objective="Combine related checks",
        consolidation_cycle_id="cycle",
    )
    source = store.audit()
    (local,) = [n.version for n in source.graph.nodes if n.version.scope != "general"]
    assert any(e.target_node_id == local.node_id for e in source.graph.edges)
    output = tmp_path / "skill-bank"
    publish_initial_bank(source, output)
    publish_initial_bank(source, output)
    result = open_bank(output).audit()
    assert result.graph.parent_snapshot_id is None
    assert len(result.active_by_skill_id) == 1
    assert len(result.graph.nodes) == 4
    assert {e.relation for e in result.graph.edges} == {
        "revision",
        "derivation",
        "consolidation",
    }
    assert all(n.version.scope == "general" for n in result.graph.nodes)
    assert not (output / "packages" / local.package_digest).exists()
    assert all(i.skill_id != local.skill_id for i in result.manifest.identities)
    assert store.audit().graph == source.graph

    for variant in ("full", "no_evolution_relation", "no_repository_scope"):
        imported = import_bank(tmp_path / variant, output, variant=variant)
        assert imported.graph.edges == result.graph.edges
        assert imported.active_by_skill_id == result.active_by_skill_id
        assert imported.package("B@1") != imported.package("B@2")


def test_initial_bank_does_not_publish_an_empty_result(tmp_path):
    empty = import_bank(tmp_path / "empty", None)
    output = tmp_path / "skill-bank"
    with pytest.raises(ValueError, match="no active General Skills"):
        publish_initial_bank(empty, output)
    assert not output.exists()
