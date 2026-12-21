import json
import os
from pathlib import Path

import httpx
import pytest
import yaml

from evograph.claude.installation import python_command
from evograph.experiments.prepare import prepare_experiment
from evograph.integrations.harbor.job import run_native_job
from evograph.knowledge.commit import EvolutionWriter
from evograph.knowledge.io import digest
from evograph.reuse.embedding import OpenAIEmbeddingBackend, use_embedding_backend
from evograph.runtime.harbor_job import ExperimentJobConfig
from evograph.runtime.routing import ROUTING_ROOT
from evograph.runtime.session_backend import SessionObservation, use_session_backend
from tests.unit.evograph.knowledge_support import setup, operation, change_resource
from tests.unit.evograph.test_experiment_presets import task

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("EVOGRAPH_DOCKER_IMAGE"),
        reason="requires explicit local Docker image",
    ),
]


class ControlledSessions:
    name, version = "controlled", "1"
    roles = frozenset({"solve", "router", "extract", "edit", "consolidate"})
    tools = frozenset(
        {
            "Read",
            "Write",
            "Edit",
            "MultiEdit",
            "Glob",
            "Grep",
            "Bash",
            "Skill",
            "TodoWrite",
            "Task",
            "NotebookEdit",
            "WebFetch",
            "WebSearch",
        }
    )
    fresh_sessions = file_permissions = True

    def __init__(self):
        self.observations = []
        self.solves = 0

    async def execute(self, request, environment):
        events = []

        async def execute(script, payload=None):
            result = await environment.exec(
                python_command(script, payload or {}), user=request.user, timeout_sec=30
            )
            assert result.return_code == 0, (request.role, result.stderr)
            return (
                json.loads(result.stdout)
                if result.stdout and result.stdout.strip()
                else None
            )

        async def read(path):
            text = await execute(
                "import pathlib,json,sys;print(json.dumps(pathlib.Path(json.loads(sys.argv[1])['path']).read_text()))",
                {"path": str(path)},
            )
            call = "read-" + str(len(events))
            events.extend(
                [
                    {
                        "type": "assistant",
                        "session_id": request.session_id,
                        "message": {
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": call,
                                    "name": "Read",
                                    "input": {"file_path": str(path)},
                                }
                            ]
                        },
                    },
                    {
                        "type": "user",
                        "session_id": request.session_id,
                        "message": {
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": call,
                                    "content": text,
                                    "is_error": False,
                                }
                            ]
                        },
                        "tool_use_result": {
                            "file": {
                                "filePath": str(path),
                                "startLine": 1,
                                "numLines": len(text.split("\n")),
                                "totalLines": len(text.split("\n")),
                                "content": text,
                            }
                        },
                    },
                ]
            )
            return text

        async def write(path, value):
            await execute(
                "import pathlib,json,sys;p=json.loads(sys.argv[1]);pathlib.Path(p['path']).write_text(p['text'])",
                {
                    "path": str(path),
                    "text": value if isinstance(value, str) else json.dumps(value),
                },
            )

        observed = {"role": request.role, "session_id": request.session_id}
        if request.role == "router":
            payload = json.loads(await read(ROUTING_ROOT / "input.json"))
            for folder in payload["candidate_directories"].values():
                await read(folder + "/SKILL.md")
            active = {
                n["version"]["node_id"]
                for n in payload["candidate_graph"]["nodes"]
                if n["activity"] == "active"
            }
            selected = [n for n in payload["candidate_order"] if n in active][-3:]
            await write(request.outputs[0], {"selected_node_ids": selected})
        elif request.role == "solve":
            self.solves += 1
            paths = await execute(
                "import pathlib,json;print(json.dumps([str(p) for p in pathlib.Path('/logs/agent/sessions/skills').glob('*/SKILL.md')]))"
            )
            contents = [await read(p) for p in paths]
            observed["skill_contents"] = contents
            for index, skill in enumerate(request.skills):
                call = f"skill-{index}"
                events.extend(
                    [
                        {
                            "type": "assistant",
                            "session_id": request.session_id,
                            "message": {
                                "content": [
                                    {
                                        "type": "tool_use",
                                        "id": call,
                                        "name": "Skill",
                                        "input": {"skill": skill},
                                    }
                                ]
                            },
                        },
                        {
                            "type": "user",
                            "session_id": request.session_id,
                            "message": {
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": call,
                                        "content": "Read the actual projected package above.",
                                        "is_error": False,
                                    }
                                ]
                            },
                            "tool_use_result": {"success": True, "commandName": skill},
                        },
                    ]
                )
            await read(Path(request.cwd) / "module.py")
            await write(Path(request.cwd) / "module.py", "VALUE = 2\n")
        elif request.role == "extract":
            root = Path(request.cwd).parent
            index = json.loads(await read(root / "source-index.json"))
            content = await read(Path(request.cwd) / "module.py")
            assert content == "VALUE = 2\n"
            await write(
                request.outputs[0],
                {
                    "experiences": [
                        {
                            "experience_id": "observed-value",
                            "knowledge_kind": "contract",
                            "claim": "The controlled Solver source assigns VALUE to 2; this is a byte observation, not a general correctness claim.",
                            "source_locations": [
                                {
                                    "observation_id": index["observation_id"],
                                    "repo_relative_path": "module.py",
                                    "blob_digest": digest(content.encode()),
                                    "line_range": {"start": 1, "end": 1},
                                }
                            ],
                        }
                    ]
                },
            )
        elif request.role == "edit":
            output = request.access.write_paths[0]
            marker = f"learned-task-{self.solves}"
            await execute(
                "import pathlib,json,sys;p=json.loads(sys.argv[1]);d=pathlib.Path(p['path']);d.mkdir();(d/'SKILL.md').write_text(p['text'])",
                {
                    "path": str(output / marker),
                    "text": f"---\nname: {marker}\ndescription: Controlled observed value procedure.\nwhen_to_use: Inspecting the controlled VALUE assignment.\nscope: general\n---\n{marker}: inspect module.py and verify VALUE before editing.\n",
                },
            )
            observed["published_marker"] = marker
        elif request.role == "consolidate":
            inputs = await execute(
                "import pathlib,json;print(json.dumps([p.name for p in pathlib.Path('/evograph/aggregation/input').iterdir() if p.is_dir()]))"
            )
            assert len(inputs) >= 2
            texts = [
                await read("/evograph/aggregation/input/" + node + "/SKILL.md")
                for node in inputs
            ]
            output = request.access.write_paths[0]
            await execute(
                "import pathlib,json,sys;p=json.loads(sys.argv[1]);d=pathlib.Path(p['path']);d.mkdir();(d/'SKILL.md').write_text(p['text'])",
                {
                    "path": str(output / "combined"),
                    "text": "---\nname: combined-checks\ndescription: Combined controlled inspection procedures.\nwhen_to_use: Inspecting controlled subclass and value changes.\nscope: general\n---\nCombined actual input bodies:\n"
                    + "\n".join(text.split("---", 2)[-1] for text in texts),
                },
            )
            await write(
                output / "decision.json",
                {"merges": [{"sources": inputs, "package": "combined"}]},
            )
            observed["merged_sources"] = inputs
        else:
            raise AssertionError(request.role)
        self.observations.append(observed)
        return SessionObservation(
            request.session_id,
            0,
            request.tools,
            request.skills,
            tuple(events),
            {"input_tokens": 10, "output_tokens": 5},
            0.001,
        )


def prepare_controlled(root):
    seed, _, _, work = setup(root / "seed", selected=("A@1", "B@1"))
    change_resource(work, "B")
    EvolutionWriter(seed).maintenance(operation(), work, invoked_node_ids=("A@1",))
    dataset = root / "dataset"
    for i in range(3):
        path = task(dataset, f"issue-{i}", "swebench")
        (path / "instruction.md").write_text("Set VALUE to 2 in module.py.")
        (path / "tests/test.sh").write_text(
            "#!/bin/bash\nmkdir -p /logs/verifier\npython3 -c \"exec(open('/testbed/module.py').read()); assert VALUE == 2\" && echo 1 > /logs/verifier/reward.txt\nprintf 'VALUE = 999\\n' > /testbed/module.py\n"
        )
        (path / "environment").mkdir()
        (path / "environment/Dockerfile").write_text(
            "FROM "
            + os.environ["EVOGRAPH_DOCKER_IMAGE"]
            + '\nWORKDIR /testbed\nRUN printf "VALUE = 1\\n" > module.py && git init && git add . && git -c user.email=test@example.invalid -c user.name=test commit -m baseline\n'
        )
    runtime = {
        "session_backend": "controlled",
        "session_backend_version": "1",
        "embedding": {
            "endpoint": "http://192.0.2.1:1/embeddings",
            "model": "controlled",
        },
        "model": {
            "base_url": "http://192.0.2.1:1",
            "model": "controlled",
            "api_key_env": "EVOGRAPH_CONTROLLED_UNUSED",
        },
        "installation": {
            "source": "npm",
        },
        "solver_timeout_sec": 60,
        "extraction": {"timeout_sec": 60},
        "editing": {},
    }
    (root / "runtime.yaml").write_text(yaml.safe_dump(runtime))
    (root / "preset.yaml").write_text(
        yaml.safe_dump(
            {
                "benchmark": "swebench",
                "runtime": "runtime.yaml",
                "bank_initialization": "preloaded",
                "concurrency": 1,
                "retries": {"max_retries": 0, "delay_sec": 0},
                "method_config": {
                    "method": {"consolidation": {"enabled": True, "interval": 2}}
                },
            }
        )
    )
    (root / "order.txt").write_text("\n".join("issue-" + str(i) for i in range(3)))
    output = root / "job"
    prepare_experiment(
        root / "preset.yaml",
        dataset,
        output,
        skill_bank=seed.root,
        task_list=root / "order.txt",
    )
    return ExperimentJobConfig.model_validate_json(
        (output / "config.json").read_bytes()
    )


async def test_real_method_chain_publishes_merges_and_consumes(tmp_path, monkeypatch):
    monkeypatch.setenv("BUILDX_CONFIG", str(tmp_path / "buildx"))
    backend = ControlledSessions()
    config = prepare_controlled(tmp_path)

    def respond(request):
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": i, "embedding": [1.0, 0.0]}
                    for i in range(len(body["input"]))
                ],
                "usage": {
                    "prompt_tokens": len(body["input"]),
                    "total_tokens": len(body["input"]),
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with (
            use_session_backend(backend),
            use_embedding_backend(
                lambda config, directory: OpenAIEmbeddingBackend(
                    config, client=client, usage_directory=directory
                )
            ),
        ):
            await run_native_job(config)
    (tmp_path / "observations.json").write_text(
        json.dumps(backend.observations, indent=2)
    )
    solves = [o for o in backend.observations if o["role"] == "solve"]
    assert len(solves) == 3
    assert any("learned-task-1" in text for text in solves[1]["skill_contents"])
    assert any("learned-task-2" in text for text in solves[2]["skill_contents"])
    assert any(
        o["role"] == "consolidate" and len(o["merged_sources"]) >= 2
        for o in backend.observations
    )

    from evograph.reporting.job import write_job_report
    from evograph.runtime.usage import read_invocations
    from collections import Counter

    root = tmp_path / "job"
    write_job_report(root)
    records = read_invocations(root / "evograph/invocations")
    sessions = [r for r in records if r["level"] == "session"]
    assert Counter(r["role"] for r in sessions) == Counter(
        o["role"] for o in backend.observations
    )
    assert len({r["session_id"] for r in sessions}) == len(sessions)
    assert all(r["status"] == "received" for r in records)
    usage = json.loads((root / "evograph/usage-summary.json").read_bytes())
    assert usage["invocations"] == len(records)
    assert usage["known_subtotals"]["output_tokens"] == 5 * len(sessions)
    assert any(
        u["role"] == "embedding" and "cost_usd" in u["fields"] for u in usage["unknown"]
    )
    assert not list(root.glob("**/installation.json"))
