from pathlib import Path

from evograph.knowledge.commit import EvolutionWriter
from evograph.knowledge.flat import FlatBankStore, FlatWriter
from evograph.knowledge.generation import current_generation
from evograph.knowledge.snapshots import SnapshotStore


def open_bank(root: Path) -> SnapshotStore:
    current = current_generation(root)
    if current is not None and current.payload["format"] == "evograph-current-v2":
        return FlatBankStore(root)
    return SnapshotStore(root)


def bank_writer(store: SnapshotStore) -> EvolutionWriter | FlatWriter:
    return (
        FlatWriter(store)
        if isinstance(store, FlatBankStore)
        else EvolutionWriter(store)
    )
