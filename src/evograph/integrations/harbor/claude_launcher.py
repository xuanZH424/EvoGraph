import json
import asyncio
import hashlib
import shlex
from pathlib import PurePosixPath
from evograph.knowledge.io import atomic_write, canonical_bytes

from evograph.integrations.harbor.compat import HarborCompatibilityError
from evograph.runtime.usage import Invocation, claude_usage


class ObservedExecution:
    def __init__(self, environment, agent):
        self.environment, self.agent = environment, agent

    def __getattr__(self, name):
        return getattr(self.environment, name)

    async def exec(self, *args, **kwargs):
        self.agent.cli_execution_requested = True
        binding = getattr(self.agent, "program_binding", None)
        primary = None
        invocation = None
        final = None
        try:
            if binding is not None:
                atomic_write(
                    self.agent.logs_dir / "program-binding.json",
                    canonical_bytes(binding),
                )
            session = getattr(self.agent, "session", None)
            role = getattr(session, "role", "solve")
            if "conflict" in getattr(session, "tool_profile", ""):
                role = "conflict"
            invocation = Invocation(
                role=role,
                model=getattr(self.agent, "model_name", None),
                archive=self.agent.logs_dir,
                session_id=getattr(session, "session_id", None),
                level="session",
                directory=self.agent.logs_dir / "invocations",
            )
            result = await self.environment.exec(*args, **kwargs)
            self.agent.cli_return_code = result.return_code
            for line in (result.stdout or "").splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if (
                    binding is not None
                    and isinstance(event, dict)
                    and event.get("type") == "evograph_program"
                    and event.get("observation_id") == binding["observation_id"]
                ):
                    binding.update(event)
                if isinstance(event, dict) and event.get("type") == "result":
                    final = event
            return result
        except BaseException as error:
            primary = error
            raise
        finally:
            if invocation is not None:
                invocation.finish(
                    "cancelled"
                    if isinstance(primary, asyncio.CancelledError)
                    else "failed"
                    if primary is not None
                    else "received"
                    if final is not None
                    else "unknown",
                    usage=claude_usage(final),
                    cost_usd=final.get("total_cost_usd") if final else None,
                    primary=primary,
                )
            if binding is not None:
                try:
                    atomic_write(
                        self.agent.logs_dir / "program-binding.json",
                        canonical_bytes(binding),
                    )
                except Exception as secondary:
                    if primary is None:
                        raise
                    primary.add_note(
                        f"Program observation persistence failed: {type(secondary).__name__}"
                    )


_PREFIX = 'export PATH="$HOME/.local/bin:$PATH"; claude --verbose --output-format=stream-json '
_SUFFIX = " 2>&1 </dev/null | tee /logs/agent/claude-code.txt"

_EXECUTE = r"""
import hashlib,json,os,pathlib,stat,sys
p=json.loads(sys.argv[1]); path=pathlib.Path(p['executable'])
def verified_fd():
    for entry in (path,*path.parents):
        info=entry.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('native executable or ancestor is not protected')
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    if not stat.S_ISREG(os.fstat(fd).st_mode):raise RuntimeError('native executable is not a regular file')
    with os.fdopen(os.dup(fd),'rb') as stream:
        digest=hashlib.sha256()
        for block in iter(lambda:stream.read(1024*1024),b''):digest.update(block)
        if digest.hexdigest()!=p['sha256']:
            raise RuntimeError('native executable identity changed')
    return fd
def verified_prompt_fd():
    prompt=p.get('prompt')
    if prompt is None:return None
    fd=os.open(prompt['path'],os.O_RDONLY|os.O_NOFOLLOW)
    if not stat.S_ISREG(os.fstat(fd).st_mode):raise RuntimeError('prompt is not a regular file')
    digest=hashlib.sha256()
    for block in iter(lambda:os.read(fd,1024*1024),b''):digest.update(block)
    if digest.hexdigest()!=prompt['sha256']:raise RuntimeError('prompt file differs from the requested instruction')
    os.lseek(fd,0,os.SEEK_SET)
    return fd
try:fd=verified_fd()
except Exception as error:
    print(json.dumps({"type":"evograph_program","observation_id":p["observation_id"],"status":"identity_rejected","reason":str(error)}),flush=True)
    sys.exit(126)
try:prompt_fd=verified_prompt_fd()
except Exception as error:
    print(json.dumps({"type":"evograph_program","observation_id":p["observation_id"],"status":"prompt_rejected","reason":type(error).__name__+": "+str(error)}),flush=True)
    sys.exit(126)
os.set_inheritable(fd,True)
environment=dict(os.environ)
environment['PATH']=environment.pop('EVOGRAPH_ROLE_PATH')
read_end,write_end=os.pipe2(os.O_CLOEXEC)
child=os.fork()
if child==0:
    os.close(read_end)
    try:
        if prompt_fd is not None:os.dup2(prompt_fd,0);os.close(prompt_fd)
        os.execve(fd,[str(path),*p['arguments']],environment)
    except BaseException as error:
        os.write(write_end,type(error).__name__.encode());os._exit(126)
os.close(write_end)
if prompt_fd is not None:os.close(prompt_fd)
exec_error=os.read(read_end,1024);os.close(read_end)
_,status=os.waitpid(child,0)
exit_code=os.WEXITSTATUS(status) if os.WIFEXITED(status) else -os.WTERMSIG(status)
info=os.fstat(fd)
print(json.dumps({'type':'evograph_program','observation_id':p['observation_id'],
    'status':'exec_failed' if exec_error else ('exec_confirmed' if os.WIFEXITED(status) else 'exec_unknown'),
    'executable':str(path),'sha256':p['sha256'],'device':info.st_dev,'inode':info.st_ino,
    'exit_code':exit_code}),flush=True)
sys.exit(exit_code if exit_code >= 0 else 128-exit_code)
"""


def bound_claude_command(
    command: str,
    *,
    executable: PurePosixPath,
    sha256: str | None,
    stream: PurePosixPath,
    observation_id: str | None = None,
    prompt_path: PurePosixPath | None = None,
) -> tuple[str, bool]:
    if not command.startswith(_PREFIX):
        if command.endswith(_SUFFIX) or command.startswith(
            'export PATH="$HOME/.local/bin:$PATH"; claude '
        ):
            raise HarborCompatibilityError("Harbor Claude invocation envelope changed")
        return command, False
    if not command.endswith(_SUFFIX):
        raise HarborCompatibilityError("Harbor Claude invocation envelope changed")
    if not executable.is_absolute() or not stream.is_absolute() or not sha256:
        raise ValueError("native execution requires absolute paths and verified digest")
    arguments = [
        "--verbose",
        "--output-format=stream-json",
        *shlex.split(command[len(_PREFIX) : -len(_SUFFIX)]),
    ]
    launch: dict[str, object] = {
        "executable": str(executable),
        "sha256": sha256,
        "arguments": arguments,
        "observation_id": observation_id,
    }
    if prompt_path is not None:
        if not prompt_path.is_absolute():
            raise ValueError("prompt file must be an absolute container path")
        if len(arguments) < 3 or arguments[-3:-1] != ["--print", "--"]:
            raise HarborCompatibilityError(
                "Harbor Claude invocation no longer ends with the print instruction"
            )
        instruction = arguments[-1]
        launch["arguments"] = arguments[:-2]
        launch["prompt"] = {
            "path": str(prompt_path),
            "sha256": hashlib.sha256(instruction.encode("utf-8")).hexdigest(),
        }
    payload = json.dumps(launch)
    return (
        'EVOGRAPH_ROLE_PATH="$HOME/.local/bin:$PATH" '
        + "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin "
        + shlex.join(["python3", "-I", "-S", "-c", _EXECUTE, payload])
        + " 2>&1 </dev/null | tee "
        + shlex.quote(str(stream)),
        True,
    )
