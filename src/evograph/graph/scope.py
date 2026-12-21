from pydantic import TypeAdapter

from evograph.domain.base import RepositoryId
from evograph.domain.graph import GraphSnapshot
from evograph.domain.skill import scope_key
from evograph.graph.validation import validate_snapshot
from evograph.graph.view import GraphView, induced

_REPOSITORY_ID: TypeAdapter[str] = TypeAdapter(RepositoryId)


def scoped(graph: GraphSnapshot, repo_id: str | None) -> GraphView:
    validate_snapshot(graph)
    if any(scope_key(node.version) is None for node in graph.nodes):
        raise ValueError("scope filtering requires scoped Skills")
    if repo_id is not None:
        repo_id = _REPOSITORY_ID.validate_python(repo_id)
    return induced(
        graph,
        (
            node.version.node_id
            for node in graph.nodes
            if scope_key(node.version) == "general"
            or scope_key(node.version) == repo_id
        ),
    )
