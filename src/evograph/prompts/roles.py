from copy import deepcopy
from importlib.resources import files
from typing import Any

from evograph.methods.policy import MethodVariant
from evograph.domain.task import BenchmarkProfileId

ROOT = files("evograph.prompts")


def editor_prompt(variant: MethodVariant) -> str:
    if variant == "vanilla":
        raise ValueError("Vanilla has no Editor session")
    return (ROOT / variant / "editor.md").read_text(encoding="utf-8")


def router_template(variant: MethodVariant) -> str:
    return (ROOT / variant / "router.md").read_text(encoding="utf-8")


def router_prompt(variant: MethodVariant, max_selected: int) -> str:
    return router_template(variant).replace("{max_selected}", str(max_selected))


def merge_prompt(variant: MethodVariant) -> str:
    return (ROOT / variant / "merge.md").read_text(encoding="utf-8")


def extraction_prompt(variant: MethodVariant) -> str:
    if variant == "vanilla":
        raise ValueError("Vanilla has no extraction session")
    return (ROOT / variant / "extractor.md").read_text(encoding="utf-8")


def experience_schema(schema: dict[str, Any], variant: MethodVariant) -> dict[str, Any]:
    result = deepcopy(schema)
    item = result["$defs"]["AtomicExperience"]
    fields = {
        "experience_id",
        "knowledge_kind",
        "claim",
        "evidence_refs",
        "source_locations",
    }
    item["properties"] = {k: v for k, v in item["properties"].items() if k in fields}
    item["required"] = [k for k in item["required"] if k in fields]
    return result


def maintenance_prompts(
    variant: MethodVariant, benchmark: BenchmarkProfileId
) -> tuple[str, str]:
    directory = files("evograph.benchmarks") / "resources" / benchmark
    return (
        extraction_prompt(variant)
        + "\n"
        + (directory / "run_diagnosis_instruction.md").read_text(encoding="utf-8"),
        editor_prompt(variant)
        + "\n"
        + (directory / "skill_authoring_instruction.md").read_text(encoding="utf-8"),
    )


def conflict_prompt(variant: MethodVariant) -> str:
    if variant == "vanilla":
        raise ValueError("Vanilla has no conflict session")
    if variant == "no_evolution_relation":
        return (ROOT / variant / "conflict.md").read_text(encoding="utf-8")
    return (ROOT / "conflict.md").read_text(encoding="utf-8")
