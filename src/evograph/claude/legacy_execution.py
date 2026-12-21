from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, override


from evograph.claude.installation import (
    ClaudeInstallationError,
    ClaudeInstallationSpec,
    InstallationReceipt,
    install_claude,
    python_command,
)
from evograph.claude.projection import ProjectionManifest
from evograph.claude.records import archive_native_session
from evograph.claude.session import SessionSpec
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.prompts.solver import compose_solver_prompt
from evograph.runtime.transport import TransferEnvironment
from harbor.agents.installed.claude_code import ClaudeCode
from harbor.agents.installed.base import NonZeroAgentExitCodeError
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.trial.errors import AgentTimeoutError

from evograph.claude.execution import (
    SESSION_TOOLS,
    SOLVER_TOOLS,
    ClaudeModelSpec,
    ExecutionReceipt,
)


class ClaudeConfigurationError(RuntimeError):
    pass


_CONFIGURE = r"""
import hashlib, json, os, pathlib, pwd, grp, stat, subprocess, sys
p=json.loads(sys.argv[1]); s=p['session']; root=pathlib.Path(s['claude_config_dir']); plugin=pathlib.Path(p['projection_root'])
def within(path,boundary):
    try:path.relative_to(boundary);return True
    except ValueError:return False
def plain(path):
    for parent in (path,*path.parents):
        if parent.is_symlink(): raise ValueError('symlink in managed path')
    return path
plain(root); plain(plugin); plain(plugin/'skills'); plain(plugin/'projection-manifest.json'); plain(plugin/'.claude-plugin'/'plugin.json')
if json.loads((plugin/'projection-manifest.json').read_text()) != p['projection_manifest']: raise ValueError('projection manifest differs from Host metadata')
if root.exists() and not p.get('verify_only'): raise ValueError('fresh session config already exists')
if not plugin.is_dir(): raise ValueError('selected Skill projection was not uploaded')
metadata=plugin/'.claude-plugin'/'plugin.json'
if json.loads(metadata.read_text()) != p['plugin_metadata']: raise ValueError('native plugin metadata mismatch')
if {x.name for x in plugin.iterdir()} != {'.claude-plugin','skills','projection-manifest.json'}: raise ValueError('unexpected native plugin component')
if {x.name for x in (plugin/'.claude-plugin').iterdir()} != {'plugin.json'}: raise ValueError('unexpected plugin metadata file')
if {x.name for x in (plugin/'skills').iterdir()} != {x['alias'] for x in p['packages']}: raise ValueError('unexpected registered Skill')
for package in p['packages']:
    base=plugin/package['package_directory']; plain(base); expected={x['relative_path'] for x in package['entries']}; actual=set()
    for directory, dirs, files in os.walk(base,followlinks=False):
        actual.update(str((pathlib.Path(directory)/name).relative_to(base)) for name in dirs+files)
    if expected != actual: raise ValueError('native package tree differs from manifest')
    for entry in package['entries']:
        path=base/entry['relative_path']; kind=entry['kind']
        if kind=='file':
            if path.is_symlink() or not path.is_file(): raise ValueError('native file missing')
            hasher=hashlib.sha256()
            with path.open('rb') as stream:
                for chunk in iter(lambda:stream.read(1024*1024),b''):hasher.update(chunk)
            h=hasher.hexdigest()
            if h!=entry['content_digest'] or path.stat().st_size!=entry['byte_count']: raise ValueError('native file digest mismatch')
            if bool(path.stat().st_mode & 0o111) != bool(entry['mode'] & 0o111): raise ValueError('native file execution mode mismatch')
        elif kind=='directory':
            if path.is_symlink() or not path.is_dir(): raise ValueError('native directory missing')
        elif kind=='symlink':
            if not path.is_symlink() or os.readlink(path)!=entry['link_target'] or not within(path.resolve(strict=True),base.resolve()): raise ValueError('native link mismatch')
        else: raise ValueError('unknown native package entry')
binary=plain(pathlib.Path(s['executable_path']))
h=hashlib.sha256()
with binary.open('rb') as stream:
    for chunk in iter(lambda:stream.read(1024*1024),b''): h.update(chunk)
if h.hexdigest()!=p['binary_sha256']: raise ValueError('installed executable changed')
if p.get('verify_only'):
    print(json.dumps({'projection_verified':True}));sys.exit(0)
root.mkdir(parents=True,mode=0o700)
uid=int(s['user']) if s['user'].isdigit() else pwd.getpwnam(s['user']).pw_uid
gid=int(s['group']) if s['group'].isdigit() else grp.getgrnam(s['group']).gr_gid
settings={'disableAllHooks':True,'autoMemoryEnabled':False,'enabledPlugins':{},'permissions':{'allow':p['tools']}}
(root/'settings.json').write_text(json.dumps(settings)); (root/'settings.json').chmod(0o600)
for value in (s['stdout_path'],s['stderr_path'],s['stream_path']):
    path=plain(pathlib.Path(value));path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists(): raise ValueError('fresh session log already exists')
for path in (root,root/'settings.json',root.parent):
    if path.stat().st_uid!=uid or path.stat().st_gid!=gid:os.chown(path,uid,gid)
print(json.dumps({'configured':True,'session_id':s['session_id'],'selected_skills':[x['invocation_name'] for x in p['packages']]}))
"""

_SUPERVISOR = r"""
import hashlib, json, os, pathlib, selectors, signal, subprocess, sys, time
p=json.loads(sys.argv[1]); s=p['session']; receipt=pathlib.Path(p['receipt'])
state={'session_id':s['session_id'],'return_code':-1,'timed_out':False,'cancelled':False,'init_verified':False,'error':None,'actual_tools':[],'actual_skills':[],'observed_cli_version':None}
child=None;cancelled=False; cancel_file=pathlib.Path(p['cancellation_file'])

def stop(signum=None,frame=None):
    global cancelled
    if signum is not None:cancelled=True
    if child is not None and child.poll() is None:
        try:os.killpg(child.pid,signal.SIGTERM)
        except ProcessLookupError:pass

signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
env={key:value for key,value in os.environ.items() if not key.startswith(('CLAUDE_','ANTHROPIC_')) and key!='CLAUDECODE'}
for key in ('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','http_proxy','https_proxy','all_proxy'):env.pop(key,None)
env.update(NO_PROXY='*',no_proxy='*')
for key in ('ANTHROPIC_API_KEY','ANTHROPIC_BASE_URL','ANTHROPIC_MODEL','ANTHROPIC_DEFAULT_HAIKU_MODEL','ANTHROPIC_DEFAULT_SONNET_MODEL','ANTHROPIC_DEFAULT_OPUS_MODEL','ANTHROPIC_SMALL_FAST_MODEL'):
    if key in os.environ:env[key]=os.environ[key]
env.update(HOME=s['home'],CLAUDE_CONFIG_DIR=s['claude_config_dir'],DISABLE_AUTOUPDATER='1',CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',CLAUDE_CODE_DISABLE_BUNDLED_SKILLS='1',DISABLE_DOCTOR_COMMAND='1',CLAUDE_CODE_DISABLE_CLAUDE_MDS='1',CLAUDE_CODE_DISABLE_AUTO_MEMORY='1')
argv=[s['executable_path'],'--print','--verbose','--output-format','stream-json','--session-id',s['session_id'],'--setting-sources','','--strict-mcp-config','--mcp-config','{"mcpServers":{}}','--tools',','.join(p['tools']),'--allowedTools',','.join(p.get('allowed_tools',p['tools'])),'--settings',str(pathlib.Path(s['claude_config_dir'])/'settings.json'),'--plugin-dir',p['projection_root'],'--model',p['model'],'--permission-mode','dontAsk','--effort',p.get('reasoning_effort','high')]
argv.extend(['--',pathlib.Path(s['user_prompt_path']).read_text()])
if p.get('plugin_namespace') is None:
    index=argv.index('--plugin-dir');del argv[index:index+2]
started=time.monotonic();pending=b'';init_count=0;final_result=None
try:
    with open(s['stream_path'],'xb',buffering=0) as stream,open(s['stderr_path'],'xb',buffering=0) as errors,open(s['stdout_path'],'xb',buffering=0) as answer:
        child=subprocess.Popen(argv,cwd=s['cwd'],env=env,stdout=subprocess.PIPE,stderr=errors,start_new_session=True)
        pathlib.Path(p['pid_file']).write_text(json.dumps({'pid':child.pid,'start_time':pathlib.Path('/proc/'+str(child.pid)+'/stat').read_text().split()[21],'session_id':s['session_id']}))
        selector=selectors.DefaultSelector();selector.register(child.stdout,selectors.EVENT_READ)
        while selector.get_map():
            if cancelled or cancel_file.exists():state['cancelled']=True;stop();break
            if time.monotonic()-started>s['timeout_sec']:state['timed_out']=True;stop();break
            for key,_ in selector.select(timeout=0.1):
                data=os.read(key.fileobj.fileno(),65536)
                if not data:selector.unregister(key.fileobj);continue
                stream.write(data);pending+=data
                while b'\n' in pending:
                    line,pending=pending.split(b'\n',1)
                    if not line.strip():continue
                    try:event=json.loads(line)
                    except (ValueError,UnicodeError):state['error']='invalid_stream_json';stop();break
                    if event.get('type')=='system' and event.get('subtype')=='init':
                        init_count+=1;state.update(actual_tools=event.get('tools',[]),actual_skills=event.get('skills',[]),observed_cli_version=event.get('claude_code_version'))
                        expected_skills=sorted(x['invocation_name'] for x in p['packages'])
                        valid=(init_count==1 and event.get('session_id')==s['session_id'] and event.get('cwd')==s['cwd'] and event.get('claude_code_version')==s['cli_version'] and sorted(event.get('tools',[]))==sorted(p['tools']) and sorted(event.get('skills',[]))==expected_skills and not event.get('mcp_servers') and [x.get('name') for x in event.get('plugins',[])]==([p['plugin_namespace']] if p.get('plugin_namespace') else []))
                        state['init_verified']=valid
                        if not valid:state['error']='native_exposure_mismatch';stop()
                    if event.get('type')=='result':
                        final_result=event
                        if isinstance(event.get('result'),str):answer.write(event['result'].encode())
            if state['error']:break
        try:code=child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid,signal.SIGKILL);code=child.wait()
        remainder=child.stdout.read()
        if remainder:stream.write(remainder)
        state['return_code']=code
        if not state['error'] and not state['timed_out'] and not state['cancelled']:
            if not state['init_verified']:state['error']='missing_verified_init'
            elif final_result is None:state['error']='missing_result'
            elif final_result.get('is_error') is True:state['error']='native_result_error'
except BaseException as error:
    state['error']=type(error).__name__;stop()
    if child is not None:
        try:state['return_code']=child.wait(timeout=5)
        except subprocess.TimeoutExpired:os.killpg(child.pid,signal.SIGKILL);state['return_code']=child.wait()
finally:
    state['cancelled']=state['cancelled'] or cancelled or cancel_file.exists()
    receipt.write_text(json.dumps(state));print(json.dumps(state))
if state['timed_out']:sys.exit(124)
if state['cancelled']:sys.exit(130)
if state['error']:sys.exit(78)
sys.exit(state['return_code'] if state['return_code']>=0 else 128-state['return_code'])
"""


_CANCEL_PROCESS = r"""import json, os, pathlib, signal, sys, time
p=json.loads(sys.argv[1]); path=pathlib.Path(p['pid_file'])
pathlib.Path(p['cancellation_file']).write_text('cancelled')
if path.exists():
    record=json.loads(path.read_text()); pid=record['pid']; stat=pathlib.Path('/proc/'+str(pid)+'/stat')
    def matches():
        try:return record['session_id']==p['session_id'] and stat.read_text().split()[21]==record['start_time']
        except (FileNotFoundError,ProcessLookupError):return False
    if matches():
        os.killpg(pid,signal.SIGTERM); deadline=time.monotonic()+3
        while matches() and time.monotonic()<deadline:time.sleep(0.05)
        if matches():os.killpg(pid,signal.SIGKILL)
"""


class EvoGraphClaudeAgent(ClaudeCode):
    def __init__(
        self,
        logs_dir: Path,
        *,
        installation: dict[str, object],
        session: dict[str, object],
        model: dict[str, object],
        projection_manifest: dict[str, object],
        projection_root: str,
        enable_skills: bool = True,
        prompt_components: tuple[str, ...] = (),
        prompt_inputs: dict[str, object] | None = None,
        admin_user: str = "root",
        **kwargs: Any,
    ) -> None:
        super().__init__(logs_dir=logs_dir, **kwargs)
        self.installation = ClaudeInstallationSpec.model_validate(installation)
        self.session = SessionSpec.model_validate(session)
        self.model = ClaudeModelSpec.model_validate(model)
        self.projection = ProjectionManifest.model_validate(projection_manifest)
        self.projection_root = PurePosixPath(projection_root)
        self.admin_user = admin_user
        self.prompt_components = tuple(prompt_components)
        self.prompt_inputs = dict(prompt_inputs or {})
        if not enable_skills and any(text.strip() for text in self.prompt_components):
            raise ValueError("Vanilla cannot append EvoGraph Solver prompts")
        self.tools = SOLVER_TOOLS if enable_skills else SESSION_TOOLS
        if not enable_skills and self.projection.packages:
            raise ValueError("Vanilla cannot register any Skill")
        if self.session.role != "solve":
            raise ValueError("M4 adapter implements the solve role only")
        if (
            self.session.executable_path != self.installation.executable_path
            or self.session.cli_version != self.installation.version
        ):
            raise ValueError("session executable must match the pinned installation")
        if not self.projection_root.is_absolute() or ".." in self.projection_root.parts:
            raise ValueError(
                "native projection root must be an absolute environment path"
            )
        if not self.projection.plugin_namespace:
            raise ValueError(
                "isolated native registration requires an explicit plugin namespace"
            )
        if self.mcp_servers:
            raise ValueError("ambient MCP servers are not supported")
        if (
            self.skills_dir
            and PurePosixPath(self.skills_dir) != self.projection_root / "skills"
        ):
            raise ValueError(
                "Harbor skills directory must match the selected projection"
            )
        self.installation_receipt: InstallationReceipt | None = None
        self.execution_receipt: ExecutionReceipt | None = None
        self._configured = False
        self._started = False

    @staticmethod
    @override
    def name() -> str:
        return "evograph-claude"

    @override
    def version(self) -> str:
        return self.installation.version

    @override
    async def setup(self, environment: BaseEnvironment) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.installation_receipt = await install_claude(
                environment, self.installation, admin_user=self.admin_user
            )
        except ClaudeInstallationError as error:
            atomic_write(
                self.logs_dir / "installation-failure.json",
                canonical_bytes(error.diagnostic),
            )
            raise
        atomic_write(
            self.logs_dir / "installation.json",
            canonical_bytes(self.installation_receipt),
        )

    async def configure(self, environment: TransferEnvironment) -> None:
        if self.installation_receipt is None:
            raise ClaudeConfigurationError(
                "install Claude before uploading and registering Skills"
            )
        if self._configured:
            raise ClaudeConfigurationError("a fresh solver cannot be reconfigured")
        params = self._parameters()
        result = await environment.exec(
            python_command(_CONFIGURE, params),
            user=self.admin_user,
            timeout_sec=self.installation.timeout_sec,
        )
        if result.return_code:
            raise ClaudeConfigurationError(
                "native session configuration or selected projection verification failed"
            )
        self._configured = True
        atomic_write(
            self.logs_dir / "configuration.json",
            canonical_bytes(
                {
                    "session": self.session.model_dump(mode="json"),
                    "model": self.model.model_dump(mode="json"),
                    "projection": self.projection.model_dump(mode="json"),
                    "tools": self.tools,
                    "setting_sources": [],
                    "prompt_components": self.prompt_components,
                }
            ),
        )

    def _parameters(self) -> dict[str, object]:
        return {
            "session": self.session.model_dump(mode="json"),
            "projection_root": str(self.projection_root),
            "plugin_namespace": self.projection.plugin_namespace,
            "plugin_metadata": self.projection.plugin_metadata,
            "projection_manifest": self.projection.model_dump(mode="json"),
            "packages": [
                item.model_dump(mode="json") for item in self.projection.packages
            ],
            "binary_sha256": self.installation_receipt.sha256
            if self.installation_receipt
            else self.installation.sha256,
            "tools": list(self.tools),
            "model": self.model.model,
            "reasoning_effort": self.model.reasoning_effort,
            "receipt": str(self.session.claude_config_dir.parent / "execution.json"),
            "pid_file": str(self.session.claude_config_dir.parent / "process.json"),
            "cancellation_file": str(
                self.session.claude_config_dir.parent / "cancelled"
            ),
        }

    @override
    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        if not self._configured or self._started:
            raise ClaudeConfigurationError(
                "solver requires one configured fresh session; retries are disabled"
            )
        self._started = True
        with tempfile.TemporaryDirectory(prefix="evograph-prompt-") as temporary:
            prompt = Path(temporary) / "prompt.txt"
            prompt.write_text(
                compose_solver_prompt(
                    instruction,
                    self.prompt_components,
                    {
                        "repo_id": self.projection.repo_id,
                        "repository": self.session.cwd,
                        **self.prompt_inputs,
                    },
                )
            )
            await environment.upload_file(prompt, str(self.session.user_prompt_path))
        try:
            result = await environment.exec(
                python_command(_SUPERVISOR, self._parameters()),
                cwd=self.session.cwd,
                user=self.session.user,
                env=self.model.process_environment(),
                timeout_sec=int(self.session.timeout_sec) + 15,
            )
        except BaseException:
            params = self._parameters()
            params["session_id"] = self.session.session_id
            try:
                await asyncio.wait_for(
                    asyncio.shield(
                        environment.exec(
                            python_command(_CANCEL_PROCESS, params),
                            user=self.session.user,
                            timeout_sec=8,
                        )
                    ),
                    timeout=10,
                )
            except BaseException:
                self.logger.debug("native solver failure cleanup failed", exc_info=True)
            try:
                await self._download_logs(environment)
                self.populate_context_post_run(context)
            except BaseException:
                self.logger.debug(
                    "native solver failure log collection failed", exc_info=True
                )
            raise
        else:
            await self._download_logs(environment)
            self.populate_context_post_run(context)
        verified_projection = False
        params = self._parameters()
        params["verify_only"] = True
        try:
            integrity = await environment.exec(
                python_command(_CONFIGURE, params),
                user=self.admin_user,
                timeout_sec=self.installation.timeout_sec,
            )
            verified_projection = integrity.return_code == 0
        except Exception:
            self.logger.debug(
                "post-solver projection verification failed", exc_info=True
            )
        receipt_path = self.logs_dir / "execution.json"
        if receipt_path.is_file():
            self.execution_receipt = ExecutionReceipt.model_validate_json(
                receipt_path.read_bytes()
            )
            updates: dict[str, object] = {"projection_verified": verified_projection}
            if not verified_projection:
                updates["error"] = (
                    self.execution_receipt.error or "projection_integrity_failed"
                )
            self.execution_receipt = self.execution_receipt.model_copy(update=updates)
            atomic_write(receipt_path, canonical_bytes(self.execution_receipt))
            context.metadata = {
                "evograph_execution": self.execution_receipt.model_dump(mode="json")
            }
        if self.execution_receipt and self.execution_receipt.timed_out:
            raise AgentTimeoutError("native Claude solver exceeded its session timeout")
        if (
            result.return_code
            or self.execution_receipt is None
            or self.execution_receipt.error
        ):
            raise NonZeroAgentExitCodeError(
                "native Claude solver failed; see preserved execution receipt and stream"
            )

    async def _download_logs(self, environment: TransferEnvironment) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        files = {
            "stream.jsonl": self.session.stream_path,
            "stdout.txt": self.session.stdout_path,
            "stderr.txt": self.session.stderr_path,
            "execution.json": self.session.claude_config_dir.parent / "execution.json",
        }
        errors: list[str] = []
        for name, source in files.items():
            try:
                await asyncio.wait_for(
                    environment.download_file(str(source), self.logs_dir / name),
                    timeout=30,
                )
            except Exception:  # noqa: BLE001
                errors.append(name)
        if errors:
            atomic_write(
                self.logs_dir / "missing-logs.json",
                canonical_bytes({"missing": errors}),
            )
        await archive_native_session(environment, self.session, self.logs_dir)
