from evograph.domain.operations import OperationIdentity


from evograph.knowledge.workspace import prepare_workspace


from tests.unit.evograph.knowledge_support import experiences


def proposal(snapshot, root, selected, variant="full"):
    return prepare_workspace(
        snapshot,
        repo_id="owner/repo",
        selected_node_ids=selected,
        destination=root,
        workspace_id="workspace",
        maintenance_round_id="round",
        experiences=experiences(),
        variant=variant,
    )


def operation(name):
    return OperationIdentity(
        job_id="job",
        rollout_id="rollout",
        maintenance_round_id="round",
        operation_id=name,
    )
