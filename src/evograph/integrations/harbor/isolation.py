from __future__ import annotations

import json
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, override
from urllib.parse import urlsplit

from pydantic import Field, StringConstraints

from evograph.claude.installation import python_command
from evograph.claude.session import SessionSpec
from evograph.domain.base import ContractModel
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.runtime.dependencies import DependencyPolicy, prefetch_dependencies
from evograph.runtime.git_isolation import GitHistoryIsolation
from evograph.runtime.cleanup import preserve_primary_cleanup
from evograph.integrations.harbor.resources import ManagedDockerEnvironment
from harbor.environments.base import ExecResult, OutputCallback
from harbor.environments.docker.docker import (
    DockerEnvironment,
)


class LeakagePolicy(ContractModel):
    agent_uid: int = Field(default=10001, strict=True, ge=1000)
    agent_user: Annotated[
        str, StringConstraints(pattern=r"^[a-z_][a-z0-9_-]{0,30}$")
    ] = "evograph"
    dependencies: DependencyPolicy = Field(default_factory=DependencyPolicy)
    transition_timeout_sec: int = Field(default=300, strict=True, gt=0)


class IsolationError(RuntimeError):
    pass


def validate_hardening(document: dict[str, Any]) -> None:
    for service in document.get("services", {}).values():
        if (
            service.get("privileged")
            or service.get("cap_add")
            or service.get("devices")
        ):
            raise IsolationError(
                "Agent environment cannot gain elevated capabilities or devices"
            )
        if service.get("pid") or service.get("ipc") in {"host", "shareable"}:
            raise IsolationError("Agent environment cannot share privileged namespaces")
        if "no-new-privileges:true" not in service.get(
            "security_opt", []
        ) and "no-new-privileges" not in service.get("security_opt", []):
            raise IsolationError("Agent environment requires no-new-privileges")
        if not {"NET_RAW", "NET_ADMIN", "SYS_ADMIN", "SYS_PTRACE"} <= set(
            service.get("cap_drop", [])
        ):
            raise IsolationError(
                "Agent environment must drop raw-network and administration capabilities"
            )
        for volume in service.get("volumes", []):
            if (
                not isinstance(volume, dict)
                or volume.get("type") != "bind"
                or not str(volume.get("target", "")).startswith("/logs/")
            ):
                raise IsolationError(
                    "Agent environment only supports Harbor log bind mounts"
                )


class GuardedDockerEnvironment(ManagedDockerEnvironment):
    def __init__(self, *, session_id: str, **kwargs):
        self._guard_directory = tempfile.TemporaryDirectory(prefix="evograph-guard-")
        self._guard_path = Path(self._guard_directory.name) / "guard.json"
        self._guard_path.write_bytes(
            canonical_bytes(
                {
                    "services": {
                        "main": {
                            "security_opt": ["no-new-privileges:true"],
                            "cap_drop": [
                                "NET_RAW",
                                "NET_ADMIN",
                                "SYS_ADMIN",
                                "SYS_PTRACE",
                            ],
                        }
                    }
                }
            )
        )
        super().__init__(session_id=session_id, **kwargs)

    @property
    @override
    def _docker_compose_paths(self) -> list[Path]:
        return [*super()._docker_compose_paths, self._guard_path]

    @override
    async def _run_docker_compose_command(
        self,
        command: list[str],
        check: bool = True,
        timeout_sec: int | None = None,
        on_output: OutputCallback | None = None,
    ) -> ExecResult:
        if command and command[0] == "up":
            effective = await DockerEnvironment._run_docker_compose_command(
                self, ["config", "--format", "json"], timeout_sec=30
            )
            validate_hardening(json.loads(effective.stdout or "{}"))
        result = await super()._run_docker_compose_command(
            command, check=check, timeout_sec=timeout_sec, on_output=on_output
        )
        return result

    async def trusted_control(
        self, command: str, *, timeout_sec: int = 60
    ) -> ExecResult:
        return await DockerEnvironment._run_docker_compose_command(
            self,
            ["exec", "--privileged", "-u", "root", "main", "python3", "-c", command],
            check=False,
            timeout_sec=timeout_sec,
        )

    @override
    async def stop(self, delete: bool):
        try:
            await super().stop(delete=delete)
        finally:
            self._guard_directory.cleanup()


_ACCOUNT = r"""
import grp,json,os,pathlib,pwd,shutil,subprocess,sys
p=json.loads(sys.argv[1]); user=p['user']; uid=p['uid']; home=pathlib.Path(p['home']); root=pathlib.Path(p['root'])
if user=='root' or uid==0:raise ValueError('Agent cannot run as root')
try:account=pwd.getpwnam(user)
except KeyError:
    try:pwd.getpwuid(uid)
    except KeyError:pass
    else:raise ValueError('configured Agent UID is already owned')
    if shutil.which('groupadd') and shutil.which('useradd'):
        subprocess.run(['groupadd','--gid',str(uid),user],check=True)
        subprocess.run(['useradd','--uid',str(uid),'--gid',str(uid),'--home-dir',str(home),'--create-home','--shell','/bin/bash',user],check=True)
    elif shutil.which('addgroup') and shutil.which('adduser'):
        subprocess.run(['addgroup','-g',str(uid),user],check=True)
        subprocess.run(['adduser','-D','-u',str(uid),'-G',user,'-h',str(home),'-s','/bin/bash',user],check=True)
    else:raise ValueError('image has no supported account creation tools')
    account=pwd.getpwnam(user)
if account.pw_uid!=uid or account.pw_gid!=uid:raise ValueError('existing Agent account does not match dedicated UID/GID')
if home.is_symlink() or root.is_symlink():raise ValueError('Agent home/repository cannot be symlinks')
subprocess.run(['git','config','--system','--add','safe.directory',str(root)],check=True)
home.mkdir(parents=True,exist_ok=True)
for base in (home,root):
    os.chown(base,uid,uid)
    for directory,dirs,files in os.walk(base,followlinks=False):
        for name in dirs+files:os.chown(pathlib.Path(directory)/name,uid,uid,follow_symlinks=False)
print(json.dumps({'user':user,'uid':uid,'gid':uid,'home':str(home)}))
"""

_OWNERSHIP = r"""
import json,os,pathlib,sys
p=json.loads(sys.argv[1]); root=pathlib.Path(p['root']); store=pathlib.Path(p['store'])
def walk():
    yield root
    for directory,dirs,files in os.walk(root,followlinks=False):
        for name in dirs+files:yield pathlib.Path(directory)/name
if root.is_symlink():raise ValueError('repository cannot be a symlink')
if p['action']=='record':
    if store.exists():raise ValueError('repository ownership was already recorded')
    info=root.lstat();base=[info.st_uid,info.st_gid];exceptions={}
    for path in walk():
        item=path.lstat()
        if [item.st_uid,item.st_gid]!=base:exceptions[str(path)]=[item.st_uid,item.st_gid]
    store.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    descriptor=os.open(store,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(descriptor,'w') as handle:json.dump({'owner':base,'exceptions':exceptions},handle)
    print(json.dumps({'owner':base,'exceptions':len(exceptions)}))
elif p['action']=='restore':
    snapshot=json.loads(store.read_text());uid,gid=snapshot['owner'];restored=0
    for path in walk():
        os.chown(path,uid,gid,follow_symlinks=False);restored+=1
    for name,(item_uid,item_gid) in snapshot['exceptions'].items():
        if os.path.lexists(name):os.chown(name,item_uid,item_gid,follow_symlinks=False)
    print(json.dumps({'owner':[uid,gid],'restored':restored,'exceptions':len(snapshot['exceptions'])}))
else:raise ValueError('unknown ownership action')
"""

_OWNERSHIP_STORE = PurePosixPath(
    "/var/lib/evograph-isolation/repository-ownership.json"
)

_QUIESCE = r"""
import json,os,pathlib,signal,sys,time
p=json.loads(sys.argv[1]);uid=p['uid'];killed=[]
def matches():
    result=[]
    for path in pathlib.Path('/proc').iterdir():
        if not path.name.isdigit():continue
        try:
            status=(path/'status').read_text();row=next(v for v in status.splitlines() if v.startswith('Uid:'))
            state=next(v for v in status.splitlines() if v.startswith('State:'))
            if uid in [int(v) for v in row.split()[1:]] and 'Z' not in state.split()[1]:result.append(int(path.name))
        except (FileNotFoundError,ProcessLookupError,PermissionError,StopIteration):pass
    return result
for attempt in range(50):
    pids=matches()
    if not pids:break
    for pid in pids:
        try:os.kill(pid,signal.SIGKILL);killed.append(pid)
        except ProcessLookupError:pass
    time.sleep(.05)
if matches():raise ValueError('Agent processes remain; cannot open trusted phase')
print(json.dumps({'quiescent':True,'terminated_count':len(set(killed))}))
"""

_REPOSITORY_ACCESS = r"""
import json,os,pathlib,stat,sys
p=json.loads(sys.argv[1]);root=pathlib.Path(p['root']);info=os.lstat(root)
if root.is_symlink() or not stat.S_ISDIR(info.st_mode):raise ValueError('repository must be a real directory')
metadata={'device':info.st_dev,'inode':info.st_ino,'uid':info.st_uid,'gid':info.st_gid,'mode':stat.S_IMODE(info.st_mode)}
if p['action']=='inspect':
    print(json.dumps(metadata))
else:
    expected=p['metadata']
    if (info.st_dev,info.st_ino)!=(expected['device'],expected['inode']):raise ValueError('repository identity changed during learning')
    if p['action']=='hide':
        os.chown(root,0,0);os.chmod(root,0)
    elif p['action']=='restore':
        os.chown(root,expected['uid'],expected['gid']);os.chmod(root,expected['mode'])
    else:raise ValueError('unknown repository access transition')
    print(json.dumps({'action':p['action'],'completed':True}))
"""

_PIN = r"""
import ipaddress,json,pathlib,socket,sys
p=json.loads(sys.argv[1]);entries=[];hosts=[]
for target in p['targets']:
    addresses=sorted({v[4][0] for v in socket.getaddrinfo(target['host'],target['port'],type=socket.SOCK_STREAM)})
    if not addresses:raise ValueError('model endpoint could not be resolved')
    for address in addresses:
        ip=ipaddress.ip_address(address)
        if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local:raise ValueError('model endpoint must be an explicit reachable unicast address')
        entries.append({'address':address,'port':target['port'],'family':ip.version})
        hosts.append(address+' '+target['host'])
with pathlib.Path('/etc/hosts').open('a') as stream:stream.write('\n'+'\n'.join(hosts)+'\n')
print(json.dumps({'endpoints':entries}))
"""


def firewall_script(endpoints: list[dict[str, Any]], *, restricted: bool) -> str:
    params = {"endpoints": endpoints, "restricted": restricted}
    return (
        "p="
        + repr(params)
        + "\n"
        + r"""
import shutil,subprocess
def run(*args,check=True):
    result=subprocess.run(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if check and result.returncode:raise RuntimeError(str(args)+': '+result.stderr.decode(errors='replace'))
    return result
for binary,family,loopback in [('iptables',4,'127.0.0.1/32'),('ip6tables',6,'::1/128')]:
    binary=shutil.which(binary+'-nft') or binary
    chain='EVOGRAPH_AGENT'
    if not p['restricted']:
        run(binary,'-w','-D','OUTPUT','-j',chain,check=False)
        run(binary,'-w','-F',chain,check=False);run(binary,'-w','-X',chain,check=False)
        continue
    run(binary,'-w','-N',chain)
    run(binary,'-w','-A',chain,'-d',loopback,'-j','ACCEPT')
    for item in p['endpoints']:
        if item['family']==family:run(binary,'-w','-A',chain,'-d',item['address'],'-p','tcp','--dport',str(item['port']),'-j','ACCEPT')
    run(binary,'-w','-A',chain,'-j','REJECT')
    run(binary,'-w','-I','OUTPUT','1','-j',chain)
print('restricted' if p['restricted'] else 'trusted')
"""
    )


class PhaseIsolation:
    def __init__(
        self,
        environment: GuardedDockerEnvironment,
        *,
        policy: LeakagePolicy,
        repository: PurePosixPath,
        repo_id: str,
        home: PurePosixPath,
        model_urls: tuple[str, ...],
        archive_root: Path,
    ):
        self.environment, self.policy = environment, policy
        self.repository, self.home, self.repo_id = repository, home, repo_id
        self.model_urls, self.archive_root = model_urls, archive_root
        self.git = GitHistoryIsolation(
            environment,
            repository,
            archive_root / "git-private",
            timeout_sec=policy.transition_timeout_sec,
        )
        self.endpoints: list[dict[str, Any]] = []
        self.restricted = False

    async def _exec(
        self,
        script: str,
        params: dict[str, Any],
        *,
        timeout: int = 60,
        stage: str = "transition",
    ) -> dict[str, Any]:
        try:
            result = await self.environment.exec(
                python_command(script, params), user="root", timeout_sec=timeout
            )
        except Exception as error:
            atomic_write(
                self.archive_root / f"{stage}-failure.json",
                canonical_bytes(
                    {
                        "stage": stage,
                        "error_type": type(error).__name__,
                        "message": str(error),
                    }
                ),
            )
            raise IsolationError(
                f"trusted isolation stage {stage} could not execute"
            ) from error
        if result.return_code:
            atomic_write(
                self.archive_root / f"{stage}-failure.json",
                canonical_bytes(
                    {
                        "stage": stage,
                        "return_code": result.return_code,
                        "stdout": result.stdout,
                        "stderr": result.stderr,
                    }
                ),
            )
            raise IsolationError(
                f"trusted isolation stage {stage} failed; see preserved diagnostics"
            )
        return json.loads(result.stdout or "{}")

    async def prepare(self) -> None:
        result = await self.environment.exec(
            "set -eu; packages=''; "
            "if ! command -v iptables >/dev/null || ! command -v ip6tables >/dev/null; then packages=iptables; fi; "
            'if ! command -v git >/dev/null; then packages="$packages git"; fi; '
            'if [ -n "$packages" ]; then '
            "if command -v apt-get >/dev/null; then "
            "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends --no-upgrade $packages; "
            "elif command -v apk >/dev/null; then "
            'if ! command -v ip6tables >/dev/null; then packages="$packages ip6tables"; fi; '
            "apk add --no-cache $packages; "
            "else echo 'Unsupported package manager for isolation prerequisites' >&2; exit 1; fi; fi; "
            "command -v iptables && command -v ip6tables && command -v git",
            user="root",
            timeout_sec=self.policy.transition_timeout_sec,
        )
        if result.return_code:
            atomic_write(
                self.archive_root / "prerequisites-failure.json",
                canonical_bytes(
                    {
                        "return_code": result.return_code,
                        "stdout": result.stdout,
                        "stderr": result.stderr,
                    }
                ),
            )
            raise IsolationError(
                "image needs Git and IPv4/IPv6 firewall tools before Agent startup"
            )
        targets = []
        for endpoint in self.model_urls:
            url = urlsplit(endpoint)
            if (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
            ):
                raise ValueError("invalid model endpoint for the egress boundary")
            targets.append(
                {
                    "host": url.hostname,
                    "port": url.port or (443 if url.scheme == "https" else 80),
                }
            )
        self.endpoints = (
            await self._exec(_PIN, {"targets": targets}, stage="pin-model-endpoints")
        )["endpoints"]
        dependencies = await prefetch_dependencies(
            self.environment, self.policy.dependencies, repo_id=self.repo_id
        )
        ownership = await self._repository_ownership("record")
        account = await self._exec(
            _ACCOUNT,
            {
                "root": str(self.repository),
                "home": str(self.home),
                "user": self.policy.agent_user,
                "uid": self.policy.agent_uid,
            },
            timeout=self.policy.transition_timeout_sec,
            stage="create-account",
        )
        git = await self.git.seal()
        await self._exec(
            _ACCOUNT,
            {
                "root": str(self.repository),
                "home": str(self.home),
                "user": self.policy.agent_user,
                "uid": self.policy.agent_uid,
            },
            timeout=self.policy.transition_timeout_sec,
            stage="own-sealed-git",
        )
        self.archive_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write(
            self.archive_root / "preparation.json",
            canonical_bytes(
                {
                    "account": account,
                    "repository_ownership": ownership,
                    "model_endpoints": self.endpoints,
                    "git": git,
                    "dependencies": dependencies,
                }
            ),
        )

    async def restrict(self) -> None:
        if self.git.verifier_open:
            raise IsolationError(
                "cannot start an Agent while verifier history is exposed"
            )
        if self.restricted:
            return
        result = await self.environment.trusted_control(
            firewall_script(self.endpoints, restricted=True)
        )
        if result.return_code:
            atomic_write(
                self.archive_root / "firewall-failure.json",
                canonical_bytes(
                    {
                        "return_code": result.return_code,
                        "stdout": result.stdout,
                        "stderr": result.stderr,
                    }
                ),
            )
            raise IsolationError(
                "failed to enforce egress boundary; no Agent may start"
            )
        self.restricted = True

    async def trusted_verifier_start(self) -> None:
        receipt = await self._exec(
            _QUIESCE,
            {"uid": self.policy.agent_uid},
            timeout=self.policy.transition_timeout_sec,
            stage="quiesce",
        )
        atomic_write(
            self.archive_root / "solver-quiescence.json", canonical_bytes(receipt)
        )
        atomic_write(
            self.archive_root / "verifier-ownership.json",
            canonical_bytes(await self._repository_ownership("restore")),
        )
        await self.git.open_for_verifier()
        result = await self.environment.trusted_control(
            firewall_script(self.endpoints, restricted=False)
        )
        if result.return_code:
            raise IsolationError("failed to reopen trusted verifier networking")
        self.restricted = False

    async def trusted_verifier_end(self) -> None:
        await self.git.close_after_verifier()
        await self._exec(
            _ACCOUNT,
            {
                "root": str(self.repository),
                "home": str(self.home),
                "user": self.policy.agent_user,
                "uid": self.policy.agent_uid,
            },
            timeout=self.policy.transition_timeout_sec,
            stage="own-after-verifier",
        )
        await self.restrict()

    async def _repository_ownership(self, action: str) -> dict[str, Any]:
        return await self._exec(
            _OWNERSHIP,
            {
                "root": str(self.repository),
                "store": str(_OWNERSHIP_STORE),
                "action": action,
            },
            timeout=self.policy.transition_timeout_sec,
            stage=f"repository-ownership-{action}",
        )

    async def quiesce(self) -> None:
        await self._exec(
            _QUIESCE,
            {"uid": self.policy.agent_uid},
            timeout=self.policy.transition_timeout_sec,
            stage="quiesce",
        )

    @asynccontextmanager
    async def learning_phase(self, spec: SessionSpec) -> AsyncIterator[None]:
        if spec.role not in {"extract", "edit", "consolidate"} or not self.restricted:
            raise IsolationError(
                "repository hiding requires a restricted learning role"
            )
        if self.git.verifier_open:
            raise IsolationError("cannot learn while verifier history is exposed")
        required = (
            PurePosixPath(spec.cwd),
            spec.home,
            spec.executable_path,
            spec.user_prompt_path,
            *spec.access_manifest.read_paths,
            *spec.access_manifest.write_paths,
        )
        if any(path.is_relative_to(self.repository) for path in required):
            raise IsolationError(
                "learning inputs and runtime must be outside the hidden worktree"
            )
        await self.quiesce()
        stage = "learning-repository-" + spec.session_id
        metadata = await self._exec(
            _REPOSITORY_ACCESS,
            {"root": str(self.repository), "action": "inspect"},
            stage=stage + "-inspect",
        )
        atomic_write(
            self.archive_root / (stage + "-before.json"), canonical_bytes(metadata)
        )
        params = {"root": str(self.repository), "metadata": metadata}

        async def restore() -> None:
            await self.quiesce()
            receipt = await self._exec(
                _REPOSITORY_ACCESS,
                {**params, "action": "restore"},
                stage=stage + "-restore",
            )
            atomic_write(
                self.archive_root / (stage + "-restored.json"), canonical_bytes(receipt)
            )

        try:
            receipt = await self._exec(
                _REPOSITORY_ACCESS,
                {**params, "action": "hide"},
                stage=stage + "-hide",
            )
            atomic_write(
                self.archive_root / (stage + "-hidden.json"), canonical_bytes(receipt)
            )
            yield
        finally:
            await preserve_primary_cleanup(
                restore(), timeout_sec=self.policy.transition_timeout_sec + 65
            )
