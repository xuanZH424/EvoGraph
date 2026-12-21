import hashlib
import json
import os
from pathlib import PurePosixPath

import pytest

from evograph.integrations.harbor.claude_launcher import bound_claude_command
from evograph.integrations.harbor.verifier_execution import VerifierExecution
from tests.integration.evograph.test_resource_recovery import environment

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("EVOGRAPH_DOCKER_IMAGE"),
        reason="requires explicit local task image",
    ),
]


async def test_native_binding_and_verifier_preserve_task_runtime(tmp_path):
    sandbox = environment(tmp_path, "runtime", tmp_path / "resources")
    await sandbox.start(force_build=False)
    try:
        program = b"#!/bin/sh\nprintf 'bound-program-ran\\n'\n"
        source = tmp_path / "program"
        source.write_bytes(program)
        await sandbox.upload_file(source, "/opt/evograph-runtime-test")
        setup = await sandbox.exec(
            "mkdir -p /logs/agent && chown root:root /opt/evograph-runtime-test && chmod 755 /opt/evograph-runtime-test",
            user="root",
        )
        assert setup.return_code == 0
        command, bound = bound_claude_command(
            'export PATH="$HOME/.local/bin:$PATH"; claude --verbose --output-format=stream-json -p probe 2>&1 </dev/null | tee /logs/agent/claude-code.txt',
            executable=PurePosixPath("/opt/evograph-runtime-test"),
            sha256=hashlib.sha256(program).hexdigest(),
            stream=PurePosixPath("/logs/agent/claude-code.txt"),
            observation_id="runtime-probe",
        )
        assert bound
        launched = await sandbox.exec(command, user="root")
        assert launched.return_code == 0, launched.stderr
        assert "bound-program-ran" in launched.stdout
        events = [
            json.loads(line)
            for line in launched.stdout.splitlines()
            if line.startswith("{")
        ]
        assert events[-1]["status"] == "exec_confirmed"
        before = await sandbox.exec("command -v python3", user="root")
        scope = VerifierExecution(sandbox, tmp_path / "proof")
        checked = await scope.execute(
            "command -v python3; exit 7", user="root", timeout_sec=20
        )
        assert checked.return_code == 7
        assert checked.stdout.strip() == before.stdout.strip()
        assert scope.confirmed
    finally:
        await sandbox.stop(delete=True)
