import json
import os
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from evograph.integrations.harbor.claude_launcher import _EXECUTE
from evograph.integrations.harbor import _verifier_process


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("EVOGRAPH_DOCKER_IMAGE"),
        reason="requires an explicitly selected local Docker image",
    ),
]


@pytest.mark.parametrize(
    "command,transport_code,observed_code,status",
    [
        (
            'printf \'%s\\n\' \'{"type":"result","is_error":false}\'; exit 0',
            0,
            0,
            "exec_confirmed",
        ),
        ("exit 7", 7, 7, "exec_confirmed"),
        ("kill -TERM $$", 143, -15, "exec_unknown"),
    ],
)
def test_system_python_reports_native_exit(
    command, transport_code, observed_code, status
):
    driver = """
import hashlib,json,os,pathlib,subprocess,sys
path=pathlib.Path('/bin/sh').resolve()
payload={'executable':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
         'arguments':['-c',sys.argv[2]],'observation_id':'controlled-exit'}
environment=dict(os.environ,EVOGRAPH_ROLE_PATH=os.environ['PATH'])
result=subprocess.run([sys.executable,'-I','-S','-c',sys.argv[1],json.dumps(payload)],
                      env=environment,capture_output=True,text=True)
print(json.dumps({'returncode':result.returncode,'stdout':result.stdout,'stderr':result.stderr}))
"""
    name = "evograph-program-exit-" + uuid4().hex
    try:
        result = subprocess.run(
            [
                "docker",
                "run",
                "--pull",
                "never",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--name",
                name,
                "--entrypoint",
                "/usr/bin/python3",
                os.environ["EVOGRAPH_DOCKER_IMAGE"],
                "-I",
                "-S",
                "-c",
                driver,
                _EXECUTE,
                command,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        execution = json.loads(result.stdout)
        assert execution["returncode"] == transport_code
        assert execution["stderr"] == ""
        events = [json.loads(line) for line in execution["stdout"].splitlines()]
        if transport_code == 0:
            assert events[:-1] == [{"type": "result", "is_error": False}]
        else:
            assert len(events) == 1
        receipt = events[-1]
        assert receipt["status"] == status
        assert receipt["exit_code"] == observed_code
        assert receipt["observation_id"] == "controlled-exit"
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15)


def test_system_python_pidfd_signals_only_matching_process():
    driver = """
import json,os,signal,subprocess,sys
scope={'__name__':'verifier_probe'};exec(compile(sys.argv[1],'verifier_probe','exec'),scope)
owned=subprocess.Popen(['/bin/sleep','30']);unrelated=subprocess.Popen(['/bin/sleep','30'])
try:
    identity=scope['process_info'](owned.pid)['started']
    scope['send'](owned.pid,identity+'-stale',signal.SIGKILL)
    scope['send'](unrelated.pid,'not-the-observed-process',signal.SIGKILL)
    rejected_stale=owned.poll() is None and unrelated.poll() is None
    scope['send'](owned.pid,identity,signal.SIGTERM)
    result=owned.wait(timeout=5)
    print(json.dumps({'stale_identity_preserved':rejected_stale,'owned_exit':result,
                      'unrelated_alive':unrelated.poll() is None,
                      'native_pidfd_available':hasattr(os,'pidfd_open'),
                      'python':sys.version}))
finally:
    for child in (owned,unrelated):
        if child.poll() is None:child.kill()
        child.wait(timeout=5)
"""
    name = "evograph-pidfd-identity-" + uuid4().hex
    try:
        result = subprocess.run(
            [
                "docker",
                "run",
                "--pull",
                "never",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--name",
                name,
                "--entrypoint",
                "/usr/bin/python3",
                os.environ["EVOGRAPH_DOCKER_IMAGE"],
                "-I",
                "-S",
                "-c",
                driver,
                Path(_verifier_process.__file__).read_text(),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        observed = json.loads(result.stdout)
        assert observed["stale_identity_preserved"]
        assert observed["owned_exit"] == -15
        assert observed["unrelated_alive"]
        assert result.stderr == ""
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15)


def test_system_python_feeds_large_prompt_file_on_stdin():
    driver = """
import hashlib,json,os,pathlib,subprocess,sys
prompt=pathlib.Path('/tmp/prompt.txt')
text=('quoted \\'$HOME\\' `x` \\u4e2d\\n'*20000).encode()
prompt.write_bytes(text)
path=pathlib.Path('/bin/sh').resolve()
payload={'executable':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
         'arguments':['-c','cat'],'observation_id':'large-prompt',
         'prompt':{'path':str(prompt),'sha256':hashlib.sha256(text).hexdigest()}}
environment=dict(os.environ,EVOGRAPH_ROLE_PATH=os.environ['PATH'])
result=subprocess.run([sys.executable,'-I','-S','-c',sys.argv[1],json.dumps(payload)],
                      env=environment,stdin=subprocess.DEVNULL,capture_output=True)
*body,receipt=result.stdout.decode().splitlines(keepends=True)
print(json.dumps({'returncode':result.returncode,'echoed':''.join(body).encode()==text,
                  'size':len(text),'receipt':json.loads(receipt)}))
"""
    name = "evograph-program-prompt-" + uuid4().hex
    try:
        result = subprocess.run(
            [
                "docker",
                "run",
                "--pull",
                "never",
                "--rm",
                "--network",
                "none",
                "--tmpfs",
                "/tmp",
                "--read-only",
                "--name",
                name,
                "--entrypoint",
                "/usr/bin/python3",
                os.environ["EVOGRAPH_DOCKER_IMAGE"],
                "-I",
                "-S",
                "-c",
                driver,
                _EXECUTE,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        execution = json.loads(result.stdout)
        assert execution["size"] > 128 * 1024
        assert execution["returncode"] == 0
        assert execution["echoed"]
        assert execution["receipt"]["status"] == "exec_confirmed"
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15)
