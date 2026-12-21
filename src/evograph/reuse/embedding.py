from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping, Callable
from contextvars import ContextVar
from contextlib import contextmanager
from numbers import Real
from pathlib import Path
from typing import Annotated, Any, Protocol, Self
from urllib.parse import urlsplit

import httpx
from pydantic import Field, JsonValue, SecretStr, field_validator, model_validator

from evograph.runtime.usage import Invocation
from evograph.domain.base import ContractModel, NonEmptyStr, Sha256
from evograph.domain.skill import RoutingDescription
from evograph.knowledge.io import atomic_write, canonical_bytes, digest, writer_lock

ROUTING_TEXT_VERSION = "routing-json-v1"
ISSUE_TEXT_VERSION = "public-problem-v1"


def validate_endpoint(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "endpoint must be an explicit HTTP(S) URL without credentials or query"
        )
    return value.rstrip("/")


class EmbeddingConfig(ContractModel):
    endpoint: NonEmptyStr
    model: NonEmptyStr
    api_key: SecretStr = SecretStr("dummy-key")
    api_key_env: NonEmptyStr | None = None
    dimensions: Annotated[int, Field(strict=True, gt=0)] | None = None
    request_parameters: dict[str, JsonValue] = Field(default_factory=dict)
    timeout_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 120
    batch_size: Annotated[int, Field(strict=True, gt=0)] = 32

    _endpoint = field_validator("endpoint")(validate_endpoint)

    @model_validator(mode="after")
    def reserved_fields(self) -> Self:
        if {
            "model",
            "input",
            "encoding_format",
            "dimensions",
        } & self.request_parameters.keys():
            raise ValueError(
                "embedding request parameters cannot replace reserved fields"
            )
        json.dumps(self.request_parameters, allow_nan=False)
        return self

    def cache_identity(self) -> dict[str, JsonValue]:
        return {
            "protocol": "openai-embeddings-float-v1",
            "endpoint": self.endpoint,
            "model": self.model,
            "dimensions": self.dimensions,
            "request_parameters": self.request_parameters,
        }


def routing_text(routing: RoutingDescription) -> str:
    return canonical_bytes(routing).decode("utf-8").rstrip("\n")


def checked_vector(value: object) -> tuple[float, ...]:
    if not isinstance(value, (tuple, list)) or not value:
        raise ValueError("embedding must be a nonempty numeric vector")
    result: list[float] = []
    for component in value:
        if isinstance(component, bool) or not isinstance(component, Real):
            raise TypeError("embedding contains a nonnumeric component")
        number = float(component)
        if not math.isfinite(number):
            raise ValueError("embedding contains a nonfinite component")
        result.append(number)
    if not any(result):
        raise ValueError("embedding must not be a zero vector")
    return tuple(result)


async def request_json(
    endpoint: str,
    payload: dict[str, Any],
    *,
    api_key: SecretStr,
    api_key_env: str | None,
    timeout_sec: float,
    client: httpx.AsyncClient | None = None,
    usage_directory: Path | None = None,
) -> object:
    headers = {"Content-Type": "application/json"}
    key = api_key.get_secret_value()
    if api_key_env is not None:
        override_key = os.environ.get(api_key_env)
        if not override_key:
            raise ValueError(
                f"configured API key environment variable is absent: {api_key_env}"
            )
        key = override_key
    if key:
        headers["Authorization"] = f"Bearer {key}"

    invocation = Invocation(
        role="embedding",
        model=payload.get("model"),
        archive=usage_directory,
        directory=usage_directory,
    )

    def record(
        status: str, body: object = None, http_status: int | None = None
    ) -> None:
        data = body if isinstance(body, dict) else {}
        invocation.value.update(
            http_status=http_status,
            response_model=data.get("model"),
            response_id=data.get("id"),
        )
        usage = data.get("usage")
        normalized = None
        if isinstance(usage, dict):
            details = usage.get("prompt_tokens_details")
            details = details if isinstance(details, dict) else {}
            normalized = {
                "input_tokens": usage.get("prompt_tokens", usage.get("input_tokens")),
                "cache_read_tokens": details.get("cached_tokens"),
                "output_tokens": usage.get(
                    "completion_tokens", usage.get("output_tokens")
                ),
            }
        invocation.finish(status, usage=normalized)

    async def send(active: httpx.AsyncClient) -> object:
        try:
            response = await active.post(
                endpoint,
                json=payload,
                headers=headers,
                timeout=timeout_sec,
                follow_redirects=False,
            )
        except BaseException as error:
            import asyncio

            invocation.finish(
                "cancelled"
                if isinstance(error, asyncio.CancelledError)
                else "transport_error",
                primary=error,
            )
            if isinstance(error, httpx.HTTPError):
                raise RuntimeError("model HTTP request failed") from None
            raise
        if not 200 <= response.status_code < 300:
            record("http_error", http_status=response.status_code)
            raise RuntimeError(
                f"model HTTP request returned status {response.status_code}"
            )
        try:
            body = response.json()
        except ValueError:
            record("invalid_json", http_status=response.status_code)
            raise ValueError("model HTTP response is not JSON") from None
        record("received", body, response.status_code)
        return body

    if client is not None:
        return await send(client)
    async with httpx.AsyncClient(trust_env=False) as owned:
        return await send(owned)


class EmbeddingBackend(Protocol):
    def cache_identity(self) -> Mapping[str, JsonValue]: ...

    async def embed(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]: ...


_embedding_factory: ContextVar[
    Callable[[EmbeddingConfig, Path | None], EmbeddingBackend] | None
] = ContextVar("evograph_embedding_factory", default=None)


@contextmanager
def use_embedding_backend(
    factory: Callable[[EmbeddingConfig, Path | None], EmbeddingBackend],
):
    token = _embedding_factory.set(factory)
    try:
        yield
    finally:
        _embedding_factory.reset(token)


def make_embedding_backend(
    config: EmbeddingConfig, *, usage_directory: Path | None = None
) -> EmbeddingBackend:
    factory = _embedding_factory.get()
    return (
        factory(config, usage_directory)
        if factory
        else OpenAIEmbeddingBackend(config, usage_directory=usage_directory)
    )


class OpenAIEmbeddingBackend:
    def __init__(
        self,
        config: EmbeddingConfig,
        *,
        client: httpx.AsyncClient | None = None,
        usage_directory: Path | None = None,
    ):
        self.config = config.model_copy(deep=True)
        self.client = client
        self.usage_directory = usage_directory

    def cache_identity(self) -> Mapping[str, JsonValue]:
        return self.config.cache_identity()

    async def embed(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        if not texts:
            return ()
        if any(not text.strip() for text in texts):
            raise ValueError("embedding inputs must be nonempty text")
        payload: dict[str, Any] = {
            **self.config.request_parameters,
            "model": self.config.model,
            "input": list(texts),
            "encoding_format": "float",
        }
        if self.config.dimensions is not None:
            payload["dimensions"] = self.config.dimensions
        response = await request_json(
            self.config.endpoint,
            payload,
            api_key=self.config.api_key,
            api_key_env=self.config.api_key_env,
            timeout_sec=self.config.timeout_sec,
            client=self.client,
            usage_directory=self.usage_directory,
        )
        rows = response.get("data") if isinstance(response, dict) else None
        if not isinstance(rows, list):
            raise TypeError("embedding response requires a data array")
        vectors: dict[int, tuple[float, ...]] = {}
        for row in rows:
            if not isinstance(row, dict):
                raise TypeError("invalid embedding result row")
            index = row.get("index")
            if (
                type(index) is not int
                or index < 0
                or index >= len(texts)
                or index in vectors
            ):
                raise ValueError("embedding indices must cover each input exactly once")
            vectors[index] = checked_vector(row.get("embedding"))
        if len(vectors) != len(texts):
            raise ValueError("embedding response omitted an input")
        dimensions = {len(vector) for vector in vectors.values()}
        if len(dimensions) != 1 or (
            self.config.dimensions is not None
            and dimensions != {self.config.dimensions}
        ):
            raise ValueError("embedding response dimension mismatch")
        return tuple(vectors[index] for index in range(len(texts)))


class CachedVector(ContractModel):
    profile_digest: Sha256
    text_digest: Sha256
    text_format: NonEmptyStr
    vector: tuple[float, ...]
    vector_digest: Sha256

    @field_validator("vector", mode="before")
    @classmethod
    def numeric_vector(cls, value: object) -> tuple[float, ...]:
        return checked_vector(value)


class CachedEmbedder:
    def __init__(self, root: Path, backend: EmbeddingBackend, *, batch_size: int = 32):
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError("embedding batch_size must be a positive integer")
        self.root = root
        self.backend = backend
        self.batch_size = batch_size
        self.identity = json.loads(
            json.dumps(dict(backend.cache_identity()), allow_nan=False)
        )
        self.profile_digest = digest(self.identity)

    def _key(self, text: str, text_format: str) -> str:
        return digest(
            {"text_digest": digest(text.encode("utf-8")), "text_format": text_format}
        )

    def _load(self, text: str, text_format: str) -> tuple[float, ...] | None:
        path = (
            self.root / self.profile_digest / (self._key(text, text_format) + ".json")
        )
        if path.is_symlink():
            raise ValueError("embedding cache entry must not be a symlink")
        if not path.exists():
            return None
        record = CachedVector.model_validate_json(path.read_bytes())
        if (record.profile_digest, record.text_digest, record.text_format) != (
            self.profile_digest,
            digest(text.encode("utf-8")),
            text_format,
        ):
            raise ValueError("embedding cache identity mismatch")
        vector = checked_vector(record.vector)
        if record.vector_digest != digest({"vector": vector}):
            raise ValueError("embedding cache vector digest mismatch")
        return vector

    async def embed(
        self, texts: tuple[str, ...], *, text_format: str
    ) -> tuple[tuple[float, ...], ...]:
        if not text_format.strip() or any(not text.strip() for text in texts):
            raise ValueError("embedding text and format must be nonempty")
        if dict(self.backend.cache_identity()) != self.identity:
            raise ValueError("embedding backend identity changed during a run")
        if not texts:
            return ()
        unique = tuple(dict.fromkeys(texts))
        vectors: dict[str, tuple[float, ...]] = {}
        missing = []
        for text in unique:
            vector = self._load(text, text_format)
            if vector is None:
                missing.append(text)
            else:
                vectors[text] = vector
        for offset in range(0, len(missing), self.batch_size):
            batch = tuple(missing[offset : offset + self.batch_size])
            returned = await self.backend.embed(batch)
            if len(returned) != len(batch):
                raise ValueError("embedding backend returned an incorrect vector count")
            for text, value in zip(batch, returned, strict=True):
                vectors[text] = checked_vector(value)
        dimensions = {len(vector) for vector in vectors.values()}
        if len(dimensions) != 1:
            raise ValueError("embedding dimension changed within one profile")
        dimension = next(iter(dimensions))
        directory = self.root / self.profile_digest
        with writer_lock(directory):
            profile_path = directory / "profile.json"
            expected = {"identity": self.identity, "dimension": dimension}
            if profile_path.is_symlink():
                raise ValueError("embedding cache profile must not be a symlink")
            if profile_path.exists():
                if json.loads(profile_path.read_bytes()) != expected:
                    raise ValueError("embedding cache profile or dimension mismatch")
            else:
                atomic_write(profile_path, canonical_bytes(expected))
            for text in missing:
                vector = vectors[text]
                record = CachedVector(
                    profile_digest=self.profile_digest,
                    text_digest=digest(text.encode("utf-8")),
                    text_format=text_format,
                    vector=vector,
                    vector_digest=digest({"vector": vector}),
                )
                atomic_write(
                    directory / (self._key(text, text_format) + ".json"),
                    canonical_bytes(record),
                )
        return tuple(vectors[text] for text in texts)
