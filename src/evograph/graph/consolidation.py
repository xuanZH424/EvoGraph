from collections import defaultdict
from collections.abc import Mapping, Sequence
import math

from pydantic import Field, model_validator

from evograph.domain.base import ContractModel
from evograph.domain.graph import GraphSnapshot
from evograph.domain.skill import VersionNodeId, scope_key
from evograph.graph.traversal import resolve
from evograph.graph.view import induced
from evograph.graph.vectors import unit_vector

CANDIDATE_POLICY = "local_families_routing_components"
SCOPE_POLICY = "same_scope_routing_components"


class Nomination(ContractModel):
    source: VersionNodeId
    target: VersionNodeId
    similarity: float = Field(ge=-1, le=1, allow_inf_nan=False)


def connected_components(nominations):
    neighbors = defaultdict(set)
    for nomination in nominations:
        neighbors[nomination.source].add(nomination.target)
        neighbors[nomination.target].add(nomination.source)
    unseen = set(neighbors)
    components = []
    while unseen:
        pending = [min(unseen)]
        reached = set()
        while pending:
            node = pending.pop()
            if node in reached:
                continue
            reached.add(node)
            pending.extend(neighbors[node] - reached)
        unseen.difference_update(reached)
        components.append(tuple(sorted(reached)))
    return tuple(sorted(components))


class ConsolidationCandidate(ContractModel):
    sources: tuple[VersionNodeId, ...]
    nominations: tuple[Nomination, ...]
    score: float = Field(ge=-1, le=1, allow_inf_nan=False)

    @model_validator(mode="after")
    def connected_group(self):
        if len(self.sources) < 2 or tuple(sorted(set(self.sources))) != self.sources:
            raise ValueError("candidate requires distinct sorted source versions")
        if not self.nominations:
            raise ValueError("candidate requires nomination links")
        nominators = [n.source for n in self.nominations]
        if len(set(nominators)) != len(nominators):
            raise ValueError("each skill may nominate only one candidate")
        if any(n.source == n.target for n in self.nominations):
            raise ValueError("self-nomination is not allowed")
        if connected_components(self.nominations) != (self.sources,):
            raise ValueError("candidate must be one complete connected component")
        if not math.isclose(
            self.score,
            math.fsum(n.similarity for n in self.nominations) / len(self.nominations),
        ):
            raise ValueError("candidate score must be mean nomination similarity")
        return self


def local_families(graph: GraphSnapshot) -> tuple[tuple[str, ...], ...]:
    nodes = {n.version.node_id: n for n in graph.nodes}
    view = induced(graph, nodes)
    children = defaultdict(set)
    for edge in graph.edges:
        if edge.relation == "derivation":
            children[edge.source_node_id].add(edge.target_node_id)
    families = set()
    for node in sorted(nodes):
        groups = defaultdict(set)
        for reached in resolve(view, {node, *children[node]}):
            if nodes[reached].activity == "active":
                groups[scope_key(nodes[reached].version)].add(reached)
        families.update(tuple(sorted(g)) for g in groups.values() if len(g) >= 2)
    return tuple(sorted(families))


def _cosine(a, b):
    if len(a) != len(b):
        raise ValueError("embedding dimensions differ")
    return max(-1.0, min(1.0, math.fsum(x * y for x, y in zip(a, b, strict=True))))


def candidate_groups(
    graph: GraphSnapshot,
    routing_vectors: Mapping[str, Sequence[float]],
    *,
    use_evolution: bool = True,
) -> tuple[ConsolidationCandidate, ...]:
    active = {n.version.node_id: n for n in graph.nodes if n.activity == "active"}
    routing = {n: unit_vector(routing_vectors[n], n) for n in active}
    dimensions = {len(v) for v in routing.values()}
    if len(dimensions) > 1:
        raise ValueError("embedding dimensions differ")
    if use_evolution:
        neighbors = defaultdict(set)
        for group in local_families(graph):
            for node in group:
                neighbors[node].update(group)
    else:
        by_scope = defaultdict(set)
        for node, record in active.items():
            by_scope[scope_key(record.version)].add(node)
        neighbors = {node: group for group in by_scope.values() for node in group}
    nominations = []
    for node in sorted(active):
        scores = {
            other: _cosine(routing[node], routing[other])
            for other in neighbors[node]
            if other != node
        }
        if scores:
            target = min(scores, key=lambda n: (-scores[n], n))
            nominations.append(
                Nomination(source=node, target=target, similarity=scores[target])
            )
    groups = []
    for sources in connected_components(nominations):
        members = set(sources)
        links = tuple(n for n in nominations if n.source in members)
        groups.append(
            ConsolidationCandidate(
                sources=sources,
                nominations=links,
                score=math.fsum(n.similarity for n in links) / len(links),
            )
        )
    return tuple(sorted(groups, key=lambda c: (-c.score, c.sources)))
