from collections.abc import Iterator
import json
from pathlib import Path
from typing import Any, Literal

from evograph.domain.base import ContractModel


class JsonlIntegrity(ContractModel):
    status: Literal["complete", "truncated_tail"]
    events_read: int
    discarded_line: int | None = None
    discarded_bytes: int = 0


class JsonlCorruptionError(ValueError):
    def __init__(self, line_number: int, byte_offset: int, reason: str):
        self.line_number = line_number
        self.byte_offset = byte_offset
        super().__init__(
            f"invalid native JSONL at line {line_number}, byte {byte_offset}: {reason}"
        )


class _IncompleteJSON(Exception):
    pass


def _incomplete_object(text: str) -> bool:
    position = 0
    size = len(text)

    def peek() -> str:
        nonlocal position
        while position < size and text[position] in " \t\r\n":
            position += 1
        if position == size:
            raise _IncompleteJSON
        return text[position]

    def string() -> None:
        nonlocal position
        position += 1
        while position < size:
            char = text[position]
            position += 1
            if char == '"':
                return
            if ord(char) < 32:
                raise ValueError
            if char == "\\":
                if position == size:
                    raise _IncompleteJSON
                escape = text[position]
                position += 1
                if escape == "u":
                    for _ in range(4):
                        if position == size:
                            raise _IncompleteJSON
                        if text[position] not in "0123456789abcdefABCDEF":
                            raise ValueError
                        position += 1
                elif escape not in '"\\/bfnrt':
                    raise ValueError
        raise _IncompleteJSON

    def number() -> None:
        nonlocal position
        if text[position] == "-":
            position += 1
            if position == size:
                raise _IncompleteJSON
        if text[position] == "0":
            position += 1
        elif text[position] in "123456789":
            while position < size and text[position] in "0123456789":
                position += 1
        else:
            raise ValueError
        for marker in (".", "eE"):
            if position < size and text[position] in marker:
                position += 1
                if marker == "eE" and position < size and text[position] in "+-":
                    position += 1
                if position == size:
                    raise _IncompleteJSON
                start = position
                while position < size and text[position] in "0123456789":
                    position += 1
                if position == start:
                    raise ValueError

    def value() -> None:
        nonlocal position
        char = peek()
        if char == '"':
            string()
        elif char in "{[":
            object_value = char == "{"
            closing = "}" if object_value else "]"
            position += 1
            if peek() == closing:
                position += 1
                return
            while True:
                if object_value:
                    if peek() != '"':
                        raise ValueError
                    string()
                    if peek() != ":":
                        raise ValueError
                    position += 1
                value()
                separator = peek()
                position += 1
                if separator == closing:
                    return
                if separator != ",":
                    raise ValueError
        elif char in "-0123456789":
            number()
        else:
            literal = {"t": "true", "f": "false", "n": "null"}.get(char)
            if literal is None:
                raise ValueError
            for expected in literal:
                if position == size:
                    raise _IncompleteJSON
                if text[position] != expected:
                    raise ValueError
                position += 1

    if not text.lstrip(" \t\r\n").startswith("{"):
        return False
    try:
        value()
    except _IncompleteJSON:
        return True
    except (ValueError, RecursionError):
        return False
    return False


class JsonlEventReader:
    def __init__(self, path: Path, *, allow_truncated_tail: bool = True):
        self.path = path
        self.allow_truncated_tail = allow_truncated_tail
        self._integrity: JsonlIntegrity | None = None

    @property
    def integrity(self) -> JsonlIntegrity:
        if self._integrity is None:
            raise RuntimeError("stream integrity requires complete consumption")
        return self._integrity

    def __iter__(self) -> Iterator[dict[str, Any]]:
        self._integrity = None
        events_read = 0
        offset = 0
        with self.path.open("rb") as stream:
            for line_number, raw in enumerate(stream, 1):
                start = offset
                offset += len(raw)
                if not raw.strip():
                    continue
                terminated = raw.endswith(b"\n")
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError as error:
                    incomplete = (
                        not terminated
                        and error.reason == "unexpected end of data"
                        and error.end == len(raw)
                        and _incomplete_object(
                            raw[: error.start].decode("utf-8") + "\ufffd"
                        )
                    )
                    if not (self.allow_truncated_tail and incomplete):
                        raise JsonlCorruptionError(
                            line_number, start + error.start, "invalid UTF-8"
                        ) from error
                else:
                    try:
                        event = json.loads(text)
                    except json.JSONDecodeError as error:
                        incomplete = not terminated and _incomplete_object(text)
                        if not (self.allow_truncated_tail and incomplete):
                            raise JsonlCorruptionError(
                                line_number,
                                start + len(text[: error.pos].encode("utf-8")),
                                "invalid JSON",
                            ) from error
                    else:
                        if not isinstance(event, dict):
                            raise JsonlCorruptionError(
                                line_number, start, "event must be an object"
                            )
                        events_read += 1
                        yield event
                        continue
                self._integrity = JsonlIntegrity(
                    status="truncated_tail",
                    events_read=events_read,
                    discarded_line=line_number,
                    discarded_bytes=len(raw),
                )
                return
        self._integrity = JsonlIntegrity(status="complete", events_read=events_read)
