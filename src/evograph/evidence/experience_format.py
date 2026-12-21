import json

from evograph.domain.experience import ExperienceBatch
from evograph.knowledge.io import canonical_bytes
from evograph.methods.policy import MethodVariant


def experience_bytes(batch: ExperienceBatch, variant: MethodVariant) -> bytes:
    if variant != "no_repository_scope":
        return canonical_bytes(batch.model_dump(mode="json", exclude_defaults=True))
    if any(e.scope_hint is not None for e in batch.experiences):
        raise ValueError("unscoped experience handoff cannot discard a classification")
    return canonical_bytes(
        batch.model_dump(
            mode="json",
            exclude_defaults=True,
            exclude={"experiences": {"__all__": {"scope_hint"}}},
        )
    )


def read_experience_batch(data: bytes, variant: MethodVariant) -> ExperienceBatch:
    document = json.loads(data)
    if variant == "no_repository_scope" and isinstance(document, dict):
        items = document.get("experiences")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    item.setdefault("scope_hint", None)
    return ExperienceBatch.model_validate(document)
