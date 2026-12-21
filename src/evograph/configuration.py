import hashlib
import json
from pathlib import Path
from typing import Annotated, Any, Literal, Self, override

import yaml
from pydantic import (
    BeforeValidator,
    Field,
    SerializerFunctionWrapHandler,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode

from evograph.domain.base import ContractModel, SchemaVersion, Identifier
from evograph.evidence.paths import PathRegistry
from evograph.graph.consolidation import CANDIDATE_POLICY, SCOPE_POLICY
from evograph.methods.policy import MethodVariant
from evograph.prompts.bundle import PromptBundle

PositiveCount = Annotated[int, Field(strict=True, gt=0)]


def _integer_one(value: object) -> int:
    if type(value) is not int or value != 1:
        raise ValueError("this method requires the integer 1")
    return value


def _boolean_true(value: object) -> bool:
    if value is not True:
        raise ValueError("this method requires the boolean true")
    return True


ExactlyOne = Annotated[Literal[1], BeforeValidator(_integer_one)]
EnabledInvariant = Annotated[Literal[True], BeforeValidator(_boolean_true)]


class RetrievalConfig(ContractModel):
    anchor_top_n: PositiveCount = 3
    active_top_k: PositiveCount = 3
    strategy: Identifier = "graph-cosine"
    strategy_version: Identifier = "1"
    parameters: dict[str, Any] = Field(default_factory=dict)
    max_candidates: PositiveCount = 10000


class RoutingConfig(ContractModel):
    max_selected_nodes: Annotated[int, Field(strict=True, ge=0)] = 5


class ConsolidationConfig(ContractModel):
    enabled: bool = Field(default=True, strict=True)
    interval: PositiveCount = 100
    count: Literal["completed_maintenance_rounds", "task_instances"] = (
        "completed_maintenance_rounds"
    )
    include_valid_noop: EnabledInvariant = True
    candidate_policy: Literal[
        "local_families_routing_components", "same_scope_routing_components"
    ] = CANDIDATE_POLICY
    max_successful_merges_per_source_per_cycle: ExactlyOne = 1
    new_nodes_eligible: Literal["next_cycle"] = "next_cycle"


class MethodConfig(ContractModel):
    name: Literal["evograph"] = "evograph"
    variant: MethodVariant = "full"
    maintenance_enabled: bool = Field(default=True, strict=True)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    consolidation: ConsolidationConfig = Field(default_factory=ConsolidationConfig)

    @model_validator(mode="before")
    @classmethod
    def ablation_defaults(cls, value: Any) -> Any:
        if (
            isinstance(value, dict)
            and value.get("variant") == "vanilla"
            and "consolidation" not in value
        ):
            value = {**value, "consolidation": {"enabled": False}}
        return value

    @field_validator("consolidation")
    @classmethod
    def candidate_policy_for_variant(
        cls, consolidation: ConsolidationConfig, info: ValidationInfo
    ) -> ConsolidationConfig:
        if info.data.get("variant") == "no_evolution_relation":
            return consolidation.model_copy(update={"candidate_policy": SCOPE_POLICY})
        if consolidation.candidate_policy != CANDIDATE_POLICY:
            raise ValueError("same-scope nominations require no_evolution_relation")
        return consolidation

    @model_validator(mode="after")
    def consistent_variant(self) -> Self:
        if not self.maintenance_enabled and self.consolidation.enabled:
            raise ValueError("frozen-bank inference cannot enable consolidation")
        if self.variant == "vanilla" and self.consolidation.enabled:
            raise ValueError("vanilla cannot enable consolidation")
        return self


class ExecutionConfig(ContractModel):
    prompt_bundle: PromptBundle | None = None
    solver_prompt_components: tuple[str, ...] = ()
    extraction_prompt_template: str | None = None
    editor_prompt_template: str | None = None
    maintenance_environment: Literal["same_live_environment"] = "same_live_environment"
    solver_attempts_per_issue: ExactlyOne = 1
    skill_edit_timeout_sec: Annotated[
        float, Field(strict=True, gt=0, allow_inf_nan=False)
    ] = 2400
    paths: PathRegistry = Field(default_factory=PathRegistry)

    @model_serializer(mode="wrap")
    def preserve_legacy_snapshot(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        result = handler(self)
        if not self.solver_prompt_components:
            result.pop("solver_prompt_components", None)
        for field in (
            "extraction_prompt_template",
            "editor_prompt_template",
            "prompt_bundle",
        ):
            if getattr(self, field) is None:
                result.pop(field, None)
        return result


class SWESmithConfig(ContractModel):
    repository_root: Literal["/testbed"] = "/testbed"
    history_policy: Literal["bounded_host_provided"] = "bounded_host_provided"


class SWEBenchConfig(ContractModel):
    repository_root: Literal["/testbed"] = "/testbed"
    history_policy: Literal["disabled"] = "disabled"


class SWEBenchProConfig(ContractModel):
    repository_root: Literal["/app"] = "/app"
    history_policy: Literal["disabled"] = "disabled"


class BenchmarksConfig(ContractModel):
    swesmith: SWESmithConfig = Field(default_factory=SWESmithConfig)
    swebench: SWEBenchConfig = Field(default_factory=SWEBenchConfig)
    swebenchpro: SWEBenchProConfig = Field(default_factory=SWEBenchProConfig)


class FeedbackConfig(ContractModel):
    policy: Literal["native_reports_and_compact_trajectory"] = (
        "native_reports_and_compact_trajectory"
    )
    private_test_identity: Literal["reported_only"] = "reported_only"
    hidden_assertion_expectation: Literal["reported_only"] = "reported_only"
    reference_patch: Literal["hidden"] = "hidden"

    @model_validator(mode="before")
    @classmethod
    def migrate_summary_only_policy(cls, value: Any) -> Any:
        if isinstance(value, dict):
            value = dict(value)
            if value.get("policy") == "stages_outcomes_and_allowed_source_hints":
                value["policy"] = "native_reports_and_compact_trajectory"
            for key in ("private_test_identity", "hidden_assertion_expectation"):
                if value.get(key) == "hidden":
                    value[key] = "reported_only"
        return value


class EvoGraphConfig(ContractModel):
    schema_version: SchemaVersion = "1"
    method: MethodConfig = Field(default_factory=MethodConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    benchmarks: BenchmarksConfig = Field(default_factory=BenchmarksConfig)
    feedback: FeedbackConfig = Field(default_factory=FeedbackConfig)

    @model_validator(mode="after")
    def coherent_prompts(self) -> Self:
        bundle = self.execution.prompt_bundle
        if bundle is None:
            return self
        if bundle.variant != self.method.variant:
            raise ValueError("prompt bundle belongs to another method variant")
        if (
            bundle.solver != self.execution.solver_prompt_components
            or bundle.extraction != self.execution.extraction_prompt_template
            or bundle.editor != self.execution.editor_prompt_template
        ):
            raise ValueError("role templates disagree with the frozen prompt bundle")
        learning = self.method.maintenance_enabled and self.method.variant != "vanilla"
        if any(
            (text is not None) != learning
            for text in (bundle.extraction, bundle.editor, bundle.conflict)
        ):
            raise ValueError("maintenance prompts disagree with enabled learning roles")
        if (bundle.router is not None) != (self.method.variant != "vanilla"):
            raise ValueError("router prompt disagrees with method variant")
        if (bundle.consolidation is not None) != self.method.consolidation.enabled:
            raise ValueError("consolidation prompt disagrees with enabled role")
        return self

    def canonical_json(self) -> str:
        return json.dumps(
            self.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def digest(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


class _UniqueKeyLoader(yaml.SafeLoader):
    @override
    def construct_mapping(
        self, node: MappingNode, deep: bool = False
    ) -> dict[str, Any]:
        self.flatten_mapping(node)
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ConstructorError(
                    None,
                    None,
                    "configuration keys must be strings",
                    key_node.start_mark,
                )
            if key in result:
                raise ConstructorError(
                    None,
                    None,
                    f"duplicate configuration key: {key}",
                    key_node.start_mark,
                )
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def load_config(path: Path) -> EvoGraphConfig:
    if path.suffix.lower() not in (".json", ".yaml", ".yml"):
        raise ValueError("configuration must be a .json, .yaml or .yml file")
    payload = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
    if not isinstance(payload, dict):
        raise ValueError(  # noqa: TRY004
            "configuration must be a mapping; empty files are not defaults"
        )
    return EvoGraphConfig.model_validate(payload)
