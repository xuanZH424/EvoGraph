from collections import defaultdict, deque
from collections.abc import Iterable

from evograph.domain.graph import EvolutionEdge, GraphNode, GraphSnapshot
from evograph.graph.view import GraphView, edge_key


def validate_snapshot(graph: GraphSnapshot) -> None:
    GraphSnapshot.model_validate(graph.model_dump())
    nodes = {node.version.node_id: node for node in graph.nodes}
    lineages: dict[str, list[GraphNode]] = defaultdict(list)
    revisions: dict[str, list[EvolutionEdge]] = defaultdict(list)
    replacements: dict[str, list[EvolutionEdge]] = defaultdict(list)
    consolidations: dict[str, list[EvolutionEdge]] = defaultdict(list)
    children: dict[str, set[str]] = defaultdict(set)
    parents: dict[str, set[str]] = defaultdict(set)
    for node in graph.nodes:
        lineages[node.version.skill_id].append(node)
    for edge in graph.edges:
        children[edge.source_node_id].add(edge.target_node_id)
        parents[edge.target_node_id].add(edge.source_node_id)
        if edge.relation == "revision":
            revisions[edge.target_node_id].append(edge)
        if edge.relation == "consolidation":
            consolidations[edge.target_node_id].append(edge)
        if edge.relation in {"revision", "consolidation"}:
            replacements[edge.source_node_id].append(edge)

    for skill_id, lineage in lineages.items():
        ordered = sorted(lineage, key=lambda node: node.version.version_no)
        for number, node in enumerate(ordered, start=1):
            if node.version.version_no != number:
                raise ValueError(f"skill {skill_id} is missing a historical version")
            incoming = revisions[node.version.node_id]
            if number == 1:
                if incoming:
                    raise ValueError("the first version cannot have a revision parent")
            elif (
                len(incoming) != 1
                or incoming[0].source_node_id != f"{skill_id}@{number - 1}"
            ):
                raise ValueError(
                    "every later version needs its immediate revision predecessor"
                )

    for node in graph.nodes:
        node_id = node.version.node_id
        if len(replacements[node_id]) > 1:
            raise ValueError("a historical version cannot be replaced more than once")
        if node.version.origin == "consolidation" and len(consolidations[node_id]) < 2:
            raise ValueError(
                "a consolidation version requires its complete source history"
            )

    remaining_parents = {node_id: len(parents[node_id]) for node_id in nodes}
    ready = deque(
        node_id for node_id in sorted(nodes) if not remaining_parents[node_id]
    )
    visited_count = 0
    while ready:
        source = ready.popleft()
        visited_count += 1
        for target in children[source]:
            remaining_parents[target] -= 1
            if not remaining_parents[target]:
                ready.append(target)
    if visited_count != len(nodes):
        raise ValueError("evolution graph contains a cycle")


def validate_transition(old: GraphSnapshot, new: GraphSnapshot) -> None:
    validate_snapshot(old)
    validate_snapshot(new)
    if new.parent_snapshot_id != old.snapshot_id or new.snapshot_id == old.snapshot_id:
        raise ValueError(
            "a transition must create a snapshot with the exact previous parent"
        )
    previous_commits = {old.commit_id}
    previous_commits.update(node.version.created_commit_id for node in old.nodes)
    previous_commits.update(edge.evolution_commit_id for edge in old.edges)
    if new.commit_id in previous_commits:
        raise ValueError("a new publication must have a new commit identity")

    old_nodes = {node.version.node_id: node for node in old.nodes}
    new_nodes = {node.version.node_id: node for node in new.nodes}
    if not old_nodes.keys() <= new_nodes.keys():
        raise ValueError("a transition cannot delete historical nodes")
    for node_id, old_node in old_nodes.items():
        new_node = new_nodes[node_id]
        if new_node.version != old_node.version:
            raise ValueError("a transition cannot rewrite a historical version")
        if old_node.activity == "inactive" and new_node.activity != "inactive":
            raise ValueError("a transition cannot reactivate an inactive version")

    old_edges = {edge_key(edge) for edge in old.edges}
    new_edges = {edge_key(edge) for edge in new.edges}
    if not old_edges <= new_edges:
        raise ValueError("a transition cannot delete or rewrite historical edges")
    added_ids = new_nodes.keys() - old_nodes.keys()
    if not added_ids:
        raise ValueError(
            "an unchanged bank must retain its snapshot and use a noop receipt"
        )
    for node_id in added_ids:
        node = new_nodes[node_id]
        if node.activity != "active" or node.version.created_commit_id != new.commit_id:
            raise ValueError(
                "new versions must be active and identify the current commit"
            )

    replaced_ids: set[str] = set()
    for edge in new.edges:
        if edge_key(edge) in old_edges:
            continue
        if edge.source_node_id not in old_nodes or edge.target_node_id not in added_ids:
            raise ValueError(
                "new edges must link an old source to a newly published node"
            )
        if edge.evolution_commit_id != new.commit_id:
            raise ValueError("new edges must identify the current commit")
        if edge.relation in {"revision", "consolidation"}:
            if old_nodes[edge.source_node_id].activity != "active":
                raise ValueError(
                    "revision/consolidation must replace an old active version"
                )
            replaced_ids.add(edge.source_node_id)

    deactivated_ids = {
        node_id
        for node_id, node in old_nodes.items()
        if node.activity == "active" and new_nodes[node_id].activity == "inactive"
    }
    if deactivated_ids != replaced_ids:
        raise ValueError(
            "activity changes must match revision/consolidation replacements"
        )


def validate_selection(
    view: GraphView, node_ids: Iterable[str], max_selected: int = 5
) -> tuple[str, ...]:
    if (
        isinstance(max_selected, bool)
        or not isinstance(max_selected, int)
        or max_selected < 0
    ):
        raise ValueError("max_selected must be a nonnegative integer")
    if isinstance(node_ids, (str, bytes)):
        raise TypeError("selection must be a collection of node IDs")
    selected = tuple(node_ids)
    if len(selected) > max_selected:
        raise ValueError("selection exceeds max_selected")
    if len(selected) != len(set(selected)):
        raise ValueError("selection contains duplicate node IDs")
    nodes = {node.version.node_id: node for node in view.nodes}
    for node_id in selected:
        node = nodes.get(node_id)
        if node is None:
            raise ValueError(f"selected node is outside the candidate view: {node_id}")
        if node.activity != "active":
            raise ValueError(f"selected node is inactive: {node_id}")
    return selected
