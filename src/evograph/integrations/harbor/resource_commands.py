import asyncio
import json
import os
import sys
from uuid import uuid4

from harbor.environments.base import ExecResult


_SUPERVISE = r"""
import json,os,pathlib,subprocess,sys,tempfile
p=json.loads(sys.argv[1]);gate=int(sys.argv[2])
authorized=os.read(gate,1)==b'1';os.close(gate)
root=pathlib.Path(p['root'])
with (root/'output.log').open('wb') as output, (root/'stderr.log').open('wb') as errors:
    try:
        if not authorized:raise InterruptedError('creation gate was not released')
        child=subprocess.Popen(p['args'],stdin=subprocess.DEVNULL,stdout=output,stderr=errors)
        code=child.wait()
        result={'token':p['token'],'return_code':code,'status':'finished'}
    except Exception as error:
        result={'token':p['token'],'status':'failed_to_start','error_type':type(error).__name__}
fd,name=tempfile.mkstemp(prefix='.result-',dir=root)
with os.fdopen(fd,'w') as stream:
    json.dump(result,stream);stream.flush();os.fsync(stream.fileno())
os.replace(name,root/'result.json')
fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY);os.fsync(fd);os.close(fd)
"""


async def execute_creation(
    registry, record, args, *, env=None, timeout_sec=300, on_output=None
):
    token = uuid4().hex
    root = registry.root / "commands" / record["resource_id"] / token
    root.mkdir(parents=True, exist_ok=False)
    read_gate, write_gate = os.pipe()
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-S",
            "-c",
            _SUPERVISE,
            json.dumps({"root": str(root), "token": token, "args": list(args)}),
            str(read_gate),
            pass_fds=(read_gate,),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        record.setdefault("creation_commands", []).append(
            {"token": token, "supervisor_pid": process.pid}
        )
        registry.save(record)
        os.write(write_gate, b"1")
    finally:
        os.close(read_gate)
        os.close(write_gate)
    waiter = asyncio.create_task(process.wait())
    waiter.add_done_callback(
        lambda task: task.exception() if not task.cancelled() else None
    )
    async with asyncio.timeout(timeout_sec or 300):
        await asyncio.shield(waiter)
    result = read_completion(registry, record, token)
    if result is None:
        raise RuntimeError("resource creation controller has no completion receipt")
    output = (root / "output.log").read_text(errors="replace")
    errors = (root / "stderr.log").read_text(errors="replace")
    if on_output is not None and output:
        await on_output(output, "stdout")
    if on_output is not None and errors:
        await on_output(errors, "stderr")
    return ExecResult(
        return_code=result.get("return_code", 1), stdout=output, stderr=errors
    )


def read_completion(registry, record, token):
    if (
        not isinstance(token, str)
        or len(token) != 32
        or any(c not in "0123456789abcdef" for c in token)
    ):
        raise ValueError("invalid creation command identity")
    path = registry.root / "commands" / record["resource_id"] / token / "result.json"
    if not path.exists():
        return None
    result = json.loads(path.read_bytes())
    if result.get("token") != token or result.get("status") not in {
        "finished",
        "failed_to_start",
    }:
        raise ValueError("invalid creation completion identity")
    return result


async def confirm_creation(registry, record, *, timeout_sec=30):
    commands = record.get("creation_commands", [])
    async with asyncio.timeout(timeout_sec):
        while any(
            read_completion(registry, record, item["token"]) is None
            for item in commands
        ):
            await asyncio.sleep(0.05)
