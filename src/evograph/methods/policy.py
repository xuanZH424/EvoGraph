from dataclasses import dataclass
from typing import Literal

from evograph.domain.graph import GraphSnapshot
from evograph.graph import (
    expand,
    induced,
    resolve,
    scoped,
    validate_selection,
    with_histories,
)
from evograph.graph.view import GraphView

MethodVariant = Literal[
    "full", "no_repository_scope", "no_evolution_relation", "vanilla"
]


@dataclass(frozen=True)
class MethodPolicy:
    variant: MethodVariant = "full"

    @property
    def repository_scope(self) -> bool:
        return self.variant != "no_repository_scope"

    @property
    def evolution(self) -> bool:
        return self.variant in {"full", "no_repository_scope"}

    def visible(self, graph: GraphSnapshot, repo_id: str | None) -> GraphView:
        view = (
            scoped(graph, repo_id)
            if self.repository_scope
            else induced(graph, (n.version.node_id for n in graph.nodes))
        )
        if not self.evolution:
            view = induced(view, view.active_node_ids).model_copy(update={"edges": ()})
        return view

    def candidates(self, view: GraphView, anchors: tuple[str, ...]) -> GraphView:
        return expand(view, anchors) if self.evolution else induced(view, anchors)

    def maintenance(
        self, graph: GraphSnapshot, repo_id: str, selected: tuple[str, ...]
    ) -> GraphView:
        if isinstance(selected, (str, bytes)):
            raise TypeError("selection must be a collection of node IDs")
        if len(selected) != len(set(selected)):
            raise ValueError("selection contains duplicate node IDs")
        if self.variant == "no_evolution_relation":
            scope = scoped(graph, repo_id)
            current = resolve(scope, selected).intersection(scope.active_node_ids)
            return induced(scope, current).model_copy(update={"edges": ()})
        view = self.visible(graph, repo_id)
        if self.evolution:
            return with_histories(view, expand(view, selected))
        validate_selection(view, selected, max_selected=len(selected))
        return induced(view, selected)
