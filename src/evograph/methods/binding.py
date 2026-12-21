import json

from evograph.domain.skill import scope_key
from evograph.knowledge.flat import FlatBankStore
from evograph.knowledge.io import atomic_write, canonical_bytes, writer_lock
from evograph.knowledge.snapshots import SnapshotStore
from evograph.methods.policy import MethodPolicy, MethodVariant


def bind_bank(
    store: SnapshotStore, variant: MethodVariant, *, allow_history: bool = False
) -> None:
    if isinstance(store, FlatBankStore) and variant != "no_evolution_relation":
        raise ValueError("current-only storage is exclusive to the no-history ablation")
    with writer_lock(store.root):
        snapshot = store.load()
        scoped = MethodPolicy(variant).repository_scope
        if store.packages.repository_scope != scoped or any(
            (scope_key(n.version) is not None) != scoped for n in snapshot.graph.nodes
        ):
            raise ValueError(
                "method requires an independent bank with the matching scope contract"
            )
        path = store.root / "method.json"
        expected = {"variant": variant}
        if path.exists():
            if path.is_symlink() or json.loads(path.read_bytes()) != expected:
                raise ValueError("bank is already bound to a different method")
        else:
            if (
                not allow_history
                and variant != "full"
                and any(n.version.origin != "seed" for n in snapshot.graph.nodes)
            ):
                raise ValueError("initialize an independent seed bank for an ablation")
            atomic_write(path, canonical_bytes(expected))
