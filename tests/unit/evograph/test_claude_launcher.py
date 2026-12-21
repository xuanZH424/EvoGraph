import hashlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from evograph.integrations.harbor.claude_launcher import (
    _EXECUTE,
    _PREFIX,
    _SUFFIX,
    bound_claude_command,
)
from evograph.integrations.harbor.compat import HarborCompatibilityError

ARGUMENT_LIMIT = 128 * 1024
PROMPT = PurePosixPath("/evograph/sessions/router/x/user.txt")


def harbor_envelope(instruction: str, flags: str = "--session-id abc") -> str:
    return f"{_PREFIX}{flags} --print -- {shlex.quote(instruction)}{_SUFFIX}"


def bind(command: str, **kwargs):
    return bound_claude_command(
        command,
        executable=PurePosixPath("/opt/claude"),
        sha256="0" * 64,
        stream=PurePosixPath("/logs/stream.jsonl"),
        observation_id="obs",
        **kwargs,
    )


def launch_payload(command: str) -> dict:
    words = shlex.split(command)
    return json.loads(words[words.index(_EXECUTE) + 1])


def large_instruction() -> str:
    unit = "line with 'quotes' \"double\" $HOME `tick` \\ 中文 ✓\n"
    return unit * (300_000 // len(unit))


def test_large_prompt_leaves_command_bounded_and_prompt_free():
    instruction = large_instruction()
    command, running = bind(harbor_envelope(instruction), prompt_path=PROMPT)

    assert running
    assert len(command.encode()) < ARGUMENT_LIMIT


def test_without_prompt_path_the_instruction_stays_an_argument():
    command, running = bind(harbor_envelope("solve it"))

    assert running
    payload = launch_payload(command)
    assert payload["arguments"][-1] == "solve it"


def test_setup_commands_pass_through_untouched():
    assert bind("mkdir -p /x", prompt_path=PROMPT) == ("mkdir -p /x", False)


def test_changed_print_envelope_fails_explicitly():
    command = f"{_PREFIX}--session-id abc --print 'solve it'{_SUFFIX}"
    with pytest.raises(HarborCompatibilityError):
        bind(command, prompt_path=PROMPT)


def test_relative_prompt_path_is_rejected():
    with pytest.raises(ValueError, match="absolute"):
        bind(harbor_envelope("x"), prompt_path=PurePosixPath("user.txt"))


def run_launcher(tmp_path: Path, instruction: str, file_text: str):
    prompt = tmp_path / "user.txt"
    prompt.write_bytes(file_text.encode("utf-8"))
    received = tmp_path / "received.txt"
    command, _ = bind(harbor_envelope(instruction), prompt_path=PurePosixPath(prompt))
    shell = Path("/bin/sh").resolve()
    payload = launch_payload(command)
    payload.update(
        executable=str(shell),
        sha256=hashlib.sha256(shell.read_bytes()).hexdigest(),
        arguments=["-c", 'cat > "$0"', str(received)],
    )
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", _EXECUTE, json.dumps(payload)],
        env=dict(os.environ, EVOGRAPH_ROLE_PATH=os.environ.get("PATH", "")),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
    )
    receipt = json.loads(result.stdout.decode().splitlines()[-1])
    return result.returncode, receipt, received


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX launcher")
def test_launcher_feeds_verified_prompt_file_on_stdin(tmp_path):
    instruction = large_instruction()
    code, receipt, received = run_launcher(tmp_path, instruction, instruction)

    assert (code, receipt["status"]) == (0, "exec_confirmed")
    assert received.read_bytes() == instruction.encode("utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX launcher")
def test_launcher_refuses_a_prompt_file_that_differs(tmp_path):
    code, receipt, received = run_launcher(tmp_path, "expected", "tampered")

    assert code == 126
    assert receipt["status"] == "prompt_rejected"
    assert not received.exists()
