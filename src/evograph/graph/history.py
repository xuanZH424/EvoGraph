from collections import defaultdict
from collections.abc import Iterable

from evograph.domain.graph import GraphSnapshot
from evograph.graph.scope import scoped
from evograph.graph.traversal import expand
from evograph.graph.validation import validate_selection
from evograph.graph.view import GraphView, edge_key, induced


def with_histories(view: GraphView, expanded: GraphView) -> GraphView:
    if view.snapshot_id != expanded.snapshot_id:
        raise ValueError("maintenance histories must use the same snapshot")
    nodes = {node.version.node_id: node for node in view.nodes}
    if any(nodes.get(node.version.node_id) != node for node in expanded.nodes):
        raise ValueError("expanded nodes must belong to the supplied scoped view")
    edge_keys = {edge_key(edge) for edge in view.edges}
    if any(edge_key(edge) not in edge_keys for edge in expanded.edges):
        raise ValueError("expanded edges must belong to the supplied scoped view")
    predecessors: dict[str, set[str]] = defaultdict(set)
    for edge in view.edges:
        if edge.relation in {"revision", "consolidation"}:
            predecessors[edge.target_node_id].add(edge.source_node_id)

    visited = set(expanded.node_ids)
    pending = list(expanded.active_node_ids)
    traced: set[str] = set()
    while pending:
        node_id = pending.pop()
        if node_id in traced:
            continue
        traced.add(node_id)
        for parent in predecessors[node_id]:
            visited.add(parent)
            if parent not in traced:
                pending.append(parent)
    return induced(view, visited)


def maintenance_view(
    graph: GraphSnapshot, repo_id: str | None, selected_ids: Iterable[str]
) -> GraphView:
    view = scoped(graph, repo_id)
    if isinstance(selected_ids, (str, bytes)):
        raise TypeError("selected IDs must be supplied as a collection")
    selected = tuple(selected_ids)
    validated = validate_selection(view, selected, max_selected=len(selected))
    return with_histories(view, expand(view, validated))
