from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import Field

from evograph.domain.base import ContractModel, Identifier, Sha256
from evograph.knowledge.io import atomic_write, canonical_bytes


class StageEvent(ContractModel):
    sequence: int = Field(ge=1)
    stage: Identifier
    status: Literal["started", "completed", "failed", "cancelled"]
    timestamp: str
    input_digests: tuple[Sha256, ...] = ()
    error_type: str | None = None


class StageJournal(ContractModel):
    rollout_id: Identifier
    attempt_id: Identifier
    events: tuple[StageEvent, ...] = ()


class JournalWriter:
    def __init__(self, path: Path, *, rollout_id: str, attempt_id: str) -> None:
        if path.exists() or path.is_symlink():
            raise ValueError("journal already exists; use a new explicit attempt")
        self.path = path
        self.value = StageJournal(rollout_id=rollout_id, attempt_id=attempt_id)
        self._active: str | None = None
        self.prefix = ""
        self._write()

    def _write(self) -> None:
        atomic_write(self.path, canonical_bytes(self.value))

    def _append(self, stage: str, status: str, **details: object) -> None:
        event = StageEvent.model_validate(
            {
                "sequence": len(self.value.events) + 1,
                "stage": stage,
                "status": status,
                "timestamp": datetime.now(UTC).isoformat(),
                **details,
            }
        )
        self.value = self.value.model_copy(
            update={"events": (*self.value.events, event)}
        )
        self._write()

    @contextmanager
    def stage(self, name: str, *, inputs: tuple[str, ...] = ()) -> Iterator[None]:
        name = self.prefix + name
        if self._active is not None:
            raise RuntimeError("stage journal does not permit overlapping stages")
        if any(event.stage == name for event in self.value.events):
            raise ValueError("a stage may run only once per explicit attempt")
        self._append(name, "started", input_digests=inputs)
        self._active = name
        try:
            yield
        except BaseException as error:
            status = (
                "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"
            )
            try:
                self._append(name, status, error_type=type(error).__name__)
            except Exception as secondary:
                error.add_note(
                    f"Stage journal persistence failed: {type(secondary).__name__}"
                )
                raise error from secondary
            raise
        else:
            self._append(name, "completed")
        finally:
            self._active = None
