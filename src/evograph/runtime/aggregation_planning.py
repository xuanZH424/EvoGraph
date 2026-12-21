from collections import defaultdict

from evograph.graph.consolidation import (
    SCOPE_POLICY,
    candidate_groups,
)
from evograph.graph.history import with_histories
from evograph.graph.traversal import resolve
from evograph.graph.view import induced
from evograph.domain.skill import scope_key
from evograph.knowledge.io import digest
from evograph.prompts.bundle import consolidation_template
from evograph.reuse.embedding import (
    CachedEmbedder,
    make_embedding_backend,
    ROUTING_TEXT_VERSION,
    routing_text,
)


def input_context(snapshot, sources, *, include_history=True):
    graph = snapshot.graph
    nodes = {n.version.node_id: n for n in graph.nodes}
    if not include_history:
        return {
            "sources": sorted(sources),
            "scope": scope_key(nodes[sources[0]].version),
            "package_nodes": sorted(sources),
        }
    view = induced(graph, nodes)
    history = with_histories(view, induced(graph, sources))
    derivations = defaultdict(set)
    for edge in graph.edges:
        if edge.relation == "derivation":
            derivations[edge.source_node_id].add(edge.target_node_id)
    relevant = set(history.node_ids)
    families = set()
    for root in sorted(nodes):
        reached = resolve(view, {root, *derivations[root]})
        groups = defaultdict(set)
        for n in reached:
            if nodes[n].activity == "active":
                groups[scope_key(nodes[n].version)].add(n)
        for group in groups.values():
            if len(group) >= 2 and set(sources) & group:
                families.add(tuple(sorted(group)))
                relevant.update(reached)
    local = induced(graph, relevant)
    return {
        "sources": sorted(sources),
        "scope": scope_key(nodes[sources[0]].version),
        "package_nodes": sorted(history.node_ids),
        "families": sorted(families),
        "nodes": [
            n.model_dump(mode="json")
            for n in sorted(local.nodes, key=lambda n: n.version.node_id)
        ],
        "edges": sorted(
            (e.model_dump(mode="json") for e in local.edges),
            key=lambda e: (e["source_node_id"], e["target_node_id"], e["relation"]),
        ),
    }


def assessment_policy(config):
    return digest(
        {
            "format": config.method_config.method.consolidation.candidate_policy,
            "prompt": consolidation_template(config),
            "model": config.model.model_dump(mode="json"),
            "installation": config.installation.model_dump(mode="json"),
            "variant": config.method_config.method.variant,
        }
    )


def assessment_key(context, policy):
    return digest({"context": context, "policy": policy})


async def build_candidates(config, snapshot, ledger, root):
    active = sorted(
        (n.version for n in snapshot.graph.nodes if n.activity == "active"),
        key=lambda v: v.node_id,
    )
    if len(active) < 2:
        return []
    policy = assessment_policy(config)
    embedder = CachedEmbedder(
        config.embedding_cache,
        make_embedding_backend(
            config.embedding, usage_directory=root / "api-usage/embedding"
        ),
        batch_size=config.embedding.batch_size,
    )
    routing = await embedder.embed(
        tuple(routing_text(v.routing) for v in active), text_format=ROUTING_TEXT_VERSION
    )
    use_evolution = (
        config.method_config.method.consolidation.candidate_policy != SCOPE_POLICY
    )
    groups = candidate_groups(
        snapshot.graph,
        dict(zip((v.node_id for v in active), routing, strict=True)),
        use_evolution=use_evolution,
    )
    contexts = {}

    def context(sources):
        if sources not in contexts:
            contexts[sources] = input_context(
                snapshot,
                sources,
                include_history=use_evolution,
            )
        return contexts[sources]

    unique = {}
    for candidate in groups:
        ctx = context(candidate.sources)
        key = assessment_key(ctx, policy)
        if key in ledger["checked"]:
            continue
        record = {
            "candidate": candidate.model_dump(mode="json"),
            "context": ctx,
            "key": key,
        }
        old = unique.get(key)
        if old is None or candidate.score > old["candidate"]["score"]:
            unique[key] = record
    return sorted(
        unique.values(),
        key=lambda r: (-r["candidate"]["score"], r["candidate"]["sources"]),
    )
