import hashlib
import json
from typing import Any, Literal, Self

from pydantic import model_validator

from evograph.domain.base import ContractModel, Sha256
from evograph.domain.task import BenchmarkProfileId
from evograph.methods.policy import MethodVariant


class PromptBundle(ContractModel):
    version: Literal["1"] = "1"
    variant: MethodVariant
    benchmark: BenchmarkProfileId
    solver: tuple[str, ...]
    extraction: str | None = None
    editor: str | None = None
    router: str | None = None
    conflict: str | None = None
    consolidation: str | None = None
    content_digest: Sha256

    @model_validator(mode="after")
    def verify_digest(self) -> Self:
        if self.content_digest != self.compute_digest(
            self.model_dump(exclude={"content_digest"})
        ):
            raise ValueError("frozen prompt bundle content digest does not match")
        return self

    @staticmethod
    def compute_digest(payload: dict[str, Any]) -> str:
        raw = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def freeze_prompts(
    variant: MethodVariant,
    benchmark: BenchmarkProfileId,
    *,
    maintenance: bool,
    consolidation: bool,
) -> PromptBundle:
    from evograph.prompts.roles import (
        conflict_prompt,
        maintenance_prompts,
        merge_prompt,
        router_template,
    )
    from evograph.prompts.solver import load_solver_components

    extraction, editor = (
        maintenance_prompts(variant, benchmark)
        if maintenance and variant != "vanilla"
        else (None, None)
    )
    payload = dict(
        version="1",
        variant=variant,
        benchmark=benchmark,
        solver=load_solver_components(variant),
        extraction=extraction,
        editor=editor,
        router=router_template(variant) if variant != "vanilla" else None,
        conflict=conflict_prompt(variant)
        if maintenance and variant != "vanilla"
        else None,
        consolidation=merge_prompt(variant) if consolidation else None,
    )
    return PromptBundle.model_validate(
        {**payload, "content_digest": PromptBundle.compute_digest(payload)}
    )


def consolidation_template(config) -> str:
    from evograph.prompts.roles import merge_prompt

    bundle = config.method_config.execution.prompt_bundle
    if bundle is None:
        return merge_prompt(config.method_config.method.variant)
    if bundle.consolidation is None:
        raise ValueError("frozen configuration does not permit consolidation")
    return bundle.consolidation
