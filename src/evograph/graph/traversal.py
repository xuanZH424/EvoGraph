from collections import defaultdict
from collections.abc import Iterable

from evograph.domain.graph import GraphNode
from evograph.graph.view import GraphView, induced


class _Adjacency:
    def __init__(self, view: GraphView) -> None:
        self.nodes: dict[str, GraphNode] = {
            node.version.node_id: node for node in view.nodes
        }
        self.parents: dict[str, set[str]] = defaultdict(set)
        self.children: dict[str, set[str]] = defaultdict(set)
        self.replacements: dict[str, set[str]] = defaultdict(set)
        for edge in view.edges:
            self.parents[edge.target_node_id].add(edge.source_node_id)
            self.children[edge.source_node_id].add(edge.target_node_id)
            if edge.relation in {"revision", "consolidation"}:
                self.replacements[edge.source_node_id].add(edge.target_node_id)

    def seeds(self, node_ids: Iterable[str]) -> set[str]:
        if isinstance(node_ids, (str, bytes)):
            raise TypeError("node IDs must be supplied as a collection")
        seeds = set(node_ids)
        unknown = seeds - self.nodes.keys()
        if unknown:
            raise ValueError(
                f"node IDs are outside the graph view: {', '.join(sorted(unknown))}"
            )
        return seeds

    def resolve(self, seeds: set[str]) -> set[str]:
        visited = set(seeds)
        pending = list(seeds)
        while pending:
            node_id = pending.pop()
            if self.nodes[node_id].activity == "active":
                continue
            for child in self.replacements[node_id]:
                if child not in visited:
                    visited.add(child)
                    pending.append(child)
        return visited


def resolve(view: GraphView, node_ids: Iterable[str]) -> frozenset[str]:
    adjacency = _Adjacency(view)
    return frozenset(adjacency.resolve(adjacency.seeds(node_ids)))


def expand(view: GraphView, anchors: Iterable[str]) -> GraphView:
    adjacency = _Adjacency(view)
    starting = adjacency.seeds(anchors)
    visited = adjacency.resolve(starting)
    neighbors: set[str] = set()
    for anchor in starting:
        parents = adjacency.parents[anchor]
        neighbors.update(parents)
        neighbors.update(adjacency.children[anchor])
        for parent in parents:
            neighbors.update(adjacency.children[parent] - {anchor})
    visited.update(adjacency.resolve(neighbors))
    return induced(view, visited)
