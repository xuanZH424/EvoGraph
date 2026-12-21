from copy import deepcopy

import pytest
from jsonschema import Draft202012Validator, ValidationError

from evograph.prompts.roles import experience_schema
from evograph.runtime.extraction import RawExperienceOutput

VARIANTS = ("full", "no_evolution_relation", "no_repository_scope")


@pytest.mark.parametrize("variant", VARIANTS)
def test_model_schema_accepts_only_existing_experience_contract(variant):
    host_schema = RawExperienceOutput.model_json_schema()
    original = deepcopy(host_schema)
    schema = experience_schema(host_schema, variant)
    assert host_schema == original
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    example = {
        "experiences": [
            {
                "experience_id": "finding",
                "knowledge_kind": "repository_contract",
                "claim": "A supported relationship, without a proven repair claim.",
                "evidence_refs": ["public-problem"],
                "source_locations": [
                    {
                        "repo_relative_path": "module.py",
                        "observation_id": "snapshot-1",
                        "blob_digest": "a" * 64,
                        "line_range": {"start": 2, "end": 3},
                    }
                ],
            }
        ]
    }
    validator.validate(example)
    validator.validate(
        {"experiences": [], "no_experience_reason": "Insufficient evidence"}
    )
    for invalid in (
        {**example, "status": "complete"},
        {"experiences": [{**example["experiences"][0], "mechanism": "extra field"}]},
        {"experiences": "not a list"},
    ):
        with pytest.raises(ValidationError):
            validator.validate(invalid)
