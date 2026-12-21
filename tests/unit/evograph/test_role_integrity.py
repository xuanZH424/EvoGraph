import pytest
from pydantic import ValidationError

from evograph.prompts.bundle import PromptBundle, freeze_prompts


def test_frozen_resources_cannot_be_reassigned_to_another_benchmark():
    bundle = freeze_prompts("full", "swebench", maintenance=True, consolidation=True)
    payload = bundle.model_dump()
    payload["benchmark"] = "swebenchpro"
    with pytest.raises(ValidationError, match="digest"):
        PromptBundle.model_validate(payload)
