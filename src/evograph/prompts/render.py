import json
import re
from collections.abc import Mapping

_SLOT = re.compile(r"\{\{\s*([a-z][a-z0-9_]*)(?:\s*\|\s*(json))?\s*\}\}")


def render_prompt(template: str, inputs: Mapping[str, object]) -> str:
    required = {match[1] for match in _SLOT.finditer(template)}
    missing = required - inputs.keys()
    if missing:
        raise ValueError(f"missing prompt inputs: {', '.join(sorted(missing))}")

    def replace(match: re.Match[str]) -> str:
        value = inputs[match[1]]
        if match[2] == "json":
            return json.dumps(value, ensure_ascii=False, indent=2)
        if not isinstance(value, str):
            raise TypeError(f"prompt input {match[1]} requires text or the json filter")
        return value

    return _SLOT.sub(replace, template)
