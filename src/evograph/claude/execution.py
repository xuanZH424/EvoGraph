from __future__ import annotations

import os
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import model_validator

from evograph.domain.base import ContractModel, NonEmptyStr
from evograph.evidence.jsonl import JsonlIntegrity

SESSION_TOOLS = ("Bash", "Edit", "Glob", "Grep", "Read", "Write")
SOLVER_TOOLS = (*SESSION_TOOLS, "Skill")


class ClaudeModelSpec(ContractModel):
    model: NonEmptyStr
    reasoning_effort: Literal["high", "xhigh"] = "high"
    base_url: NonEmptyStr
    api_key_env: NonEmptyStr = "ANTHROPIC_API_KEY"
    dummy_key: Literal["dummy-key"] | None = "dummy-key"

    @model_validator(mode="after")
    def endpoint_and_environment(self) -> Self:
        url = urlsplit(self.base_url)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "model endpoint must be an explicit HTTP(S) URL without credentials"
            )
        if (
            not self.api_key_env.replace("_", "a").isalnum()
            or self.api_key_env[0].isdigit()
        ):
            raise ValueError("api_key_env must be an environment variable name")
        return self

    def process_environment(self) -> dict[str, str]:
        key = os.environ.get(self.api_key_env) or self.dummy_key
        if not key:
            raise ValueError("model credential environment variable is not set")
        return {
            "ANTHROPIC_API_KEY": key,
            "ANTHROPIC_BASE_URL": self.base_url,
            "ANTHROPIC_MODEL": self.model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": self.model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": self.model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": self.model,
            "ANTHROPIC_SMALL_FAST_MODEL": self.model,
        }


class ExecutionReceipt(ContractModel):
    session_id: str
    return_code: int | None
    timed_out: bool
    cancelled: bool
    init_verified: bool
    error: str | None = None
    actual_tools: tuple[str, ...] = ()
    actual_skills: tuple[str, ...] = ()
    observed_cli_version: str | None = None
    projection_verified: bool = False
    cleanup_errors: tuple[str, ...] = ()
    stream_integrity: JsonlIntegrity | None = None


def __getattr__(name: str):
    if name in {
        "EvoGraphClaudeAgent",
        "ClaudeConfigurationError",
        "_CONFIGURE",
        "_SUPERVISOR",
        "_CANCEL_PROCESS",
    }:
        from evograph.claude import legacy_execution

        return getattr(legacy_execution, name)
    raise AttributeError(name)
