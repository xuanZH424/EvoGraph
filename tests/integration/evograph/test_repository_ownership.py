import json
import os
import subprocess
from uuid import uuid4

import pytest

from evograph.integrations.harbor.isolation import _ACCOUNT, _OWNERSHIP

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("EVOGRAPH_DOCKER_IMAGE"),
        reason="requires an explicitly selected local Docker image",
    ),
]

DRIVER = r"""
import json,os,pathlib,subprocess,sys
ownership,account=sys.argv[1],sys.argv[2]
root=pathlib.Path('/tmp/repo');(root/'pkg').mkdir(parents=True)
(root/'pkg/file').write_text('x');(root/'odd').write_text('y');os.chown(root/'odd',123,456)
store='/tmp/store/ownership.json'
def run(script,params):
    out=subprocess.run([sys.executable,'-I','-c',script,json.dumps(params)],capture_output=True,text=True)
    if out.returncode:raise SystemExit(out.stderr)
    return json.loads(out.stdout.splitlines()[-1])
def owners():
    return {str(p.relative_to(root)) or '.':[p.lstat().st_uid,p.lstat().st_gid] for p in [root,*root.rglob('*')]}
recorded=run(ownership,{'root':str(root),'store':store,'action':'record'})
run(account,{'root':str(root),'home':'/tmp/agent-home','user':'evograph','uid':10001})
agent=owners()
(root/'pkg/created-by-agent').write_text('z');os.chown(root/'pkg/created-by-agent',10001,10001)
run(ownership,{'root':str(root),'store':store,'action':'restore'})
print(json.dumps({'recorded':recorded,'agent':agent,'verifier':owners(),
                  'store_mode':oct(os.stat(store).st_mode&0o777)}))
"""


def test_verifier_gets_original_ownership_back_after_agent_owned_it():
    name = "evograph-ownership-" + uuid4().hex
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
                "-u",
                "root",
                "--name",
                name,
                "--entrypoint",
                "python3",
                os.environ["EVOGRAPH_DOCKER_IMAGE"],
                "-I",
                "-c",
                DRIVER,
                _OWNERSHIP,
                _ACCOUNT,
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        observed = json.loads(result.stdout.splitlines()[-1])
        assert observed["recorded"] == {"owner": [0, 0], "exceptions": 1}
        assert set(map(tuple, observed["agent"].values())) == {(10001, 10001)}
        assert observed["verifier"] == {
            ".": [0, 0],
            "pkg": [0, 0],
            "pkg/file": [0, 0],
            "pkg/created-by-agent": [0, 0],
            "odd": [123, 456],
        }
        assert observed["store_mode"] == "0o600"
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15)
