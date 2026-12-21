from evograph.knowledge.flat import FlatBankStore


from evograph.knowledge.import_bank import InitialSkill, initialize_isolated


from evograph.knowledge.workspace import prepare_workspace


from tests.unit.evograph.knowledge_support import package, experiences


def bank(tmp_path):
    store = FlatBankStore(tmp_path / "bank")
    initialize_isolated(
        store,
        [
            InitialSkill(
                skill_id=n, objective=n, source=package(tmp_path / n, scope=scope)
            )
            for n, scope in [("A", "owner/repo"), ("B", "other/repo"), ("C", "general")]
        ],
    )
    return store


def workspace(store, path):
    return prepare_workspace(
        store.load(),
        repo_id="owner/repo",
        selected_node_ids=("A@1", "C@1"),
        destination=path,
        workspace_id="w",
        maintenance_round_id="round",
        experiences=experiences(),
        variant="no_evolution_relation",
    )
