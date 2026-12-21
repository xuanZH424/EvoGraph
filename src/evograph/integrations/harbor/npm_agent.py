import shlex
from importlib.resources import files
from typing import override

from harbor.agents.installed.base import EnvVar
from harbor.agents.installed.claude_code import ClaudeCode
from harbor.environments.base import BaseEnvironment


class NpmClaudeCode(ClaudeCode):
    ENV_VARS = [
        *ClaudeCode.ENV_VARS,
        EnvVar("disable_autoupdater", env="DISABLE_AUTOUPDATER", default="1"),
    ]

    @override
    async def install(self, environment: BaseEnvironment) -> None:
        await self.exec_as_root(
            environment,
            command=PREREQUISITES,
            env={"DEBIAN_FRONTEND": "noninteractive"},
        )
        installer = (
            files("evograph.claude").joinpath("install_claude_code.sh").read_text()
        )
        await self.exec_as_agent(
            environment,
            command="bash -c " + shlex.quote(installer),
            env={
                "CLAUDE_CODE_VERSION": self._version or "latest",
                "DISABLE_AUTOUPDATER": "1",
            },
        )


PREREQUISITES = r"""
set -eu
if command -v apt-get >/dev/null; then
  packages=''
  for tool in bash curl python3 tar gzip; do
    command -v "$tool" >/dev/null || packages="$packages $tool"
  done
  if ! command -v ps >/dev/null || ! command -v pgrep >/dev/null; then
    packages="$packages procps"
  fi
  if [ ! -s /etc/ssl/certs/ca-certificates.crt ]; then
    packages="$packages ca-certificates"
  fi
  if [ -n "$packages" ]; then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends --no-upgrade $packages
  else
    echo 'Claude Code system prerequisites already available; skipping apt'
  fi
elif command -v apk >/dev/null; then
  apk add --no-cache curl bash procps python3 tar gzip ca-certificates libgcc libstdc++
elif command -v yum >/dev/null; then
  yum install -y curl procps-ng python3 tar gzip ca-certificates
else
  echo 'Unsupported package manager for Claude prerequisites' >&2
  exit 1
fi
"""
