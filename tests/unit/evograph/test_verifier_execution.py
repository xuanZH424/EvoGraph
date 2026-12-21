import asyncio
import json
import shlex

import pytest

from evograph.integrations.harbor.verifier_execution import VerifierExecution
from harbor.environments.base import ExecResult

pytestmark = pytest.mark.unit


async def test_observation_does_not_flood_transport_or_replace_command_budget(tmp_path):
    release = asyncio.Event()
    observations = []
    timeouts = {}
    loop = asyncio.get_running_loop()

    class Transport:
        async def exec(self, command, **kwargs):
            parameters = json.loads(shlex.split(command)[-1])
            action = parameters["action"]
            timeouts[action] = kwargs.get("timeout_sec")
            if action == "run":
                await release.wait()
                return ExecResult(return_code=7)
            observations.append(loop.time())
            confirmed = len(observations) == 2
            if confirmed:
                release.set()
            return ExecResult(
                return_code=0,
                stdout=json.dumps(
                    {
                        "status": "confirmed" if confirmed else "running",
                        "scope_id": parameters["scope_id"],
                    }
                ),
            )

    execution = VerifierExecution(Transport(), tmp_path / "proof")
    result = await execution.execute("run the benchmark", timeout_sec=1200)
    assert result.return_code == 7
    assert execution.confirmed
    assert timeouts["run"] == 1200
    assert 5 < timeouts["observe"] < timeouts["run"]
    assert observations[1] - observations[0] >= 0.9
    proof = json.loads((tmp_path / "proof" / f"{execution.scope_id}.json").read_text())
    assert proof["status"] == "confirmed"
