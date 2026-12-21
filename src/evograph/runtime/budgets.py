import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from uuid import uuid4
from typing import Any

from evograph.knowledge.io import atomic_write, canonical_bytes


class StageBudgetExhausted(RuntimeError):
    pass


class StageBudget:
    def __init__(self, path: Path, *, stage: str, limit: int):
        self.path = path
        self.value: dict[str, Any]
        if path.exists():
            self.value = json.loads(path.read_bytes())
            if (
                self.value.get("schema_version") != 1
                or self.value.get("stage") != stage
                or self.value.get("limit") != limit
            ):
                raise ValueError("stage budget identity or allocation changed")
            attempts = self.value["attempts"]
            if [a["attempt"] for a in attempts] != list(
                range(1, len(attempts) + 1)
            ) or len(attempts) > limit:
                raise ValueError("invalid stage budget consumption")
        else:
            self.value = {
                "schema_version": 1,
                "stage": stage,
                "limit": limit,
                "attempts": [],
            }

    def remaining(self):
        first = len(self.value["attempts"]) + 1
        if first > self.value["limit"]:
            raise StageBudgetExhausted(
                f"{self.value['stage']} attempt budget exhausted"
            )
        return range(first, self.value["limit"] + 1)

    def save(self):
        atomic_write(self.path, canonical_bytes(self.value))

    @contextmanager
    def invocation(self, attempt):
        if attempt != len(self.value["attempts"]) + 1 or attempt > self.value["limit"]:
            raise StageBudgetExhausted("attempt is not the next authorized allocation")
        entry = {
            "attempt": attempt,
            "invocation_id": str(uuid4()),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "status": "started",
        }
        self.value["attempts"].append(entry)
        self.save()
        started = time.monotonic()
        primary = None
        try:
            yield entry["invocation_id"]
        except BaseException as error:
            primary = error
            entry.update(
                status="cancelled"
                if isinstance(error, asyncio.CancelledError)
                else "failed",
                error_type=type(error).__name__,
            )
            raise
        else:
            entry["status"] = "complete"
        finally:
            entry["elapsed_sec"] = time.monotonic() - started
            try:
                self.save()
            except Exception as error:
                if primary is None:
                    raise
                primary.add_note(
                    f"Stage budget persistence failed: {type(error).__name__}"
                )
