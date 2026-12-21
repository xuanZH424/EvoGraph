from importlib.resources import files
from collections.abc import Mapping

from evograph.methods.policy import MethodVariant
from evograph.prompts.render import render_prompt

ROOT = files("evograph.prompts")


def load_solver_components(variant: MethodVariant) -> tuple[str, ...]:
    if variant == "vanilla":
        return ()
    return ((ROOT / variant / "solver.md").read_text(encoding="utf-8"),)


def compose_solver_prompt(
    instruction: str,
    components: tuple[str, ...],
    inputs: Mapping[str, object] | None = None,
) -> str:
    if len(components) == 1 and "{{ task_instruction }}" in components[0]:
        return render_prompt(
            components[0], {**(inputs or {}), "task_instruction": instruction}
        )
    suffix = "\n\n".join(text for text in components if text.strip())
    return instruction + "\n\n" + suffix if suffix else instruction
