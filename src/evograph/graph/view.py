from collections.abc import Iterable
from typing import Self

from pydantic import model_validator

from evograph.domain.base import ContractModel, Identifier
from evograph.domain.graph import EvolutionEdge, GraphNode, GraphSnapshot


def edge_key(edge: EvolutionEdge) -> tuple[str, str, str, str]:
    return (
        edge.source_node_id,
        edge.target_node_id,
        edge.relation,
        edge.evolution_commit_id,
    )


class GraphView(ContractModel):
    """A subgraph need not contain every parent of a consolidation target."""

    snapshot_id: Identifier
    nodes: tuple[GraphNode, ...]
    edges: tuple[EvolutionEdge, ...]

    @model_validator(mode="after")
    def consistent_subgraph(self) -> Self:
        node_ids = self.node_ids
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("view node IDs must be unique")
        node_set = set(node_ids)
        if any(
            edge.source_node_id not in node_set or edge.target_node_id not in node_set
            for edge in self.edges
        ):
            raise ValueError("view edges must have both endpoints in the view")
        keys = [edge_key(edge) for edge in self.edges]
        if len(keys) != len(set(keys)):
            raise ValueError("view edges must be unique")
        return self

    @property
    def node_ids(self) -> tuple[str, ...]:
        return tuple(node.version.node_id for node in self.nodes)

    @property
    def active_node_ids(self) -> tuple[str, ...]:
        return tuple(
            node.version.node_id for node in self.nodes if node.activity == "active"
        )

    @property
    def inactive_node_ids(self) -> tuple[str, ...]:
        return tuple(
            node.version.node_id for node in self.nodes if node.activity == "inactive"
        )


def induced(graph: GraphSnapshot | GraphView, node_ids: Iterable[str]) -> GraphView:
    if isinstance(node_ids, (str, bytes)):
        raise TypeError("node_ids must be a collection, not one string")
    selected = set(node_ids)
    nodes = {node.version.node_id: node for node in graph.nodes}
    unknown = selected - nodes.keys()
    if unknown:
        raise ValueError(f"unknown node IDs: {', '.join(sorted(unknown))}")
    return GraphView(
        snapshot_id=graph.snapshot_id,
        nodes=tuple(nodes[node_id] for node_id in sorted(selected)),
        edges=tuple(
            sorted(
                (
                    edge
                    for edge in graph.edges
                    if edge.source_node_id in selected
                    and edge.target_node_id in selected
                ),
                key=edge_key,
            )
        ),
    )
