from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BeforeValidator, Field, model_validator

from evograph.domain.base import (
    ContractModel,
    EnvironmentPath,
    Identifier,
    NonEmptyStr,
    SchemaVersion,
    environment_path,
)
from evograph.evidence.paths import SessionRole


def _native_session_id(value: str) -> str:
    if str(UUID(value)) != value:
        raise ValueError("Claude session_id must be a canonical UUID")
    return value


ClaudeSessionId = Annotated[Identifier, AfterValidator(_native_session_id)]


class AccessManifest(ContractModel):
    read_paths: tuple[EnvironmentPath, ...]
    write_paths: tuple[EnvironmentPath, ...]
    denied_paths: tuple[EnvironmentPath, ...] = ()


class SessionSpec(ContractModel):
    schema_version: SchemaVersion = "1"
    role: SessionRole
    session_id: ClaudeSessionId
    rollout_id: Identifier
    attempt_id: Identifier
    executable_path: EnvironmentPath
    cli_version: NonEmptyStr
    model_config_ref: Identifier
    cwd: Annotated[str, BeforeValidator(lambda value: str(environment_path(value)))]
    user: NonEmptyStr
    group: NonEmptyStr
    home: EnvironmentPath
    claude_config_dir: EnvironmentPath
    tool_profile: Identifier
    access_manifest: AccessManifest
    system_prompt_path: EnvironmentPath | None = None
    user_prompt_path: EnvironmentPath
    stdout_path: EnvironmentPath
    stderr_path: EnvironmentPath
    stream_path: EnvironmentPath
    timeout_sec: Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
    expected_outputs: tuple[EnvironmentPath, ...]
    conversation_mode: Literal["fresh"] = "fresh"

    @model_validator(mode="after")
    def separate_logs_from_inputs(self) -> Self:
        outputs = (
            self.stdout_path,
            self.stderr_path,
            self.stream_path,
            *self.expected_outputs,
        )
        if len(set(outputs)) != len(outputs):
            raise ValueError("session outputs must have distinct paths")
        if any(
            path
            in (self.system_prompt_path, self.user_prompt_path, self.executable_path)
            for path in outputs
        ):
            raise ValueError(
                "session output must not overwrite executable or prompt input"
            )
        for path in self.expected_outputs:
            allowed = any(
                path.is_relative_to(root) for root in self.access_manifest.write_paths
            )
            denied = any(
                path.is_relative_to(root) for root in self.access_manifest.denied_paths
            )
            if not allowed or denied:
                raise ValueError(
                    "expected output must be permitted by the session write policy"
                )
        return self
