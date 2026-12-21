#!/usr/bin/env bash
set -euo pipefail

requested_version="${CLAUDE_CODE_VERSION:-latest}"
if [[ ! "$requested_version" =~ ^([0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?|latest|stable|next)$ ]]; then
  echo "Invalid Claude Code version: $requested_version" >&2
  exit 1
fi

if [[ "$(uname -s)" != Linux ]]; then
  curl -fsSL https://downloads.claude.ai/claude-code-releases/bootstrap.sh | bash -s -- "$requested_version"
  export PATH="$HOME/.local/bin:$PATH"
  claude --version
  exit
fi

case "$(uname -m)" in
  x86_64|amd64) platform=linux-x64 ;;
  aarch64|arm64) platform=linux-arm64 ;;
  *) echo "Unsupported Claude Code architecture: $(uname -m)" >&2; exit 1 ;;
esac
libc_info="$(ldd --version 2>&1 || true)"
if [[ "$libc_info" == *musl* ]]; then
  platform="${platform}-musl"
fi

package="@anthropic-ai/claude-code-${platform}"
registry=https://registry.npmjs.org
install_dir="${CLAUDE_CODE_INSTALL_DIR:-$HOME/.local/bin}"
mkdir -p "$install_dir"
scratch="$(mktemp -d "$install_dir/.claude-install.XXXXXX")"
trap 'rm -rf -- "$scratch"' EXIT
fetch=(curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https'
       --connect-timeout 20 --speed-limit 1024 --speed-time 20)
if [[ "$requested_version" == 2.1.229 ]]; then
  resolved_version="$requested_version"
  case "$platform" in
    linux-x64) integrity="sha512-YaENNcgyLJ8xjH1cdNTCAC7jLUzDTRISMQikArsvpBcEM32no6jmGgpVj61YQAOZedyUTLYxbKyq4TYGj7o2Vw==" ;;
    linux-x64-musl) integrity="sha512-vjFzyLObQg8rhHmqqKt0AdbAySUzzsRbPE2FbhozMqHzhaA/ClotX1kUFU5mAAN5wdfoJ+D505HqMrs3fIJZgw==" ;;
    linux-arm64) integrity="sha512-YYQcKKmc13q2looQ3iho0ZUroFYhnUXTXx4hGljeVghXAU/4f4pPkLbRR8ICafc98iA/W0/SvKXxpcP1V48Jgg==" ;;
    linux-arm64-musl) integrity="sha512-/oCy14VyZiRSTqRDR37aps5f6qPcV40aiWZVRErnj6bcQ6cuNkM0Gh4Jl/m0EAV+rshAw9suvlMtxa9WBZTMjA==" ;;
    *) echo "Missing pinned npm integrity for $platform" >&2; exit 1 ;;
  esac
  tarball="$registry/$package/-/claude-code-${platform}-${resolved_version}.tgz"
else
  metadata_downloaded=false
  for attempt in 1 2; do
    if "${fetch[@]}" --max-time 30 "$registry/$package/$requested_version" -o "$scratch/metadata.json"; then
      metadata_downloaded=true
      break
    fi
  done
  if [[ "$metadata_downloaded" != true ]]; then
    echo 'Official npm metadata download failed after two attempts' >&2; exit 1
  fi
  metadata_field() {
    python3 -c 'import json,sys
value=json.load(open(sys.argv[1]))
for key in sys.argv[2].split("."): value=value[key]
if not isinstance(value,str) or not value: raise ValueError("Invalid npm metadata field")
print(value)' "$scratch/metadata.json" "$1"
  }
  resolved_version="$(metadata_field version)"
  resolved_name="$(metadata_field name)"
  if [[ "$resolved_name" != "$package" ]] || [[ ! "$resolved_version" =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?$ ]]; then
    echo 'Invalid npm package identity' >&2; exit 1
  fi
  if [[ "$requested_version" != latest && "$requested_version" != stable && "$requested_version" != next && "$resolved_version" != "$requested_version" ]]; then
    echo 'npm returned a different Claude Code version' >&2; exit 1
  fi
  tarball="$(metadata_field dist.tarball)"
  expected_url="$registry/$package/-/claude-code-${platform}-${resolved_version}.tgz"
  if [[ "$tarball" != "$expected_url" ]]; then
    echo 'Unexpected npm tarball URL' >&2; exit 1
  fi
  integrity="$(metadata_field dist.integrity)"
fi
downloaded=false
artifact_path="${tarball#"$registry"}"
for tarball_registry in https://registry.npmmirror.com "$registry"; do
  tarball="$tarball_registry$artifact_path"
  rm -f -- "$scratch/package.tgz"
  for attempt in 1 2; do
    printf 'Downloading Claude Code package: %s (attempt %s/2)\n' "$tarball" "$attempt" >&2
    if "${fetch[@]}" --max-time 90 --continue-at - "$tarball" -o "$scratch/package.tgz"; then
      downloaded=true
      break
    fi
  done
  if [[ "$downloaded" == true ]]; then break; fi
  printf 'Claude Code package transport failed: %s\n' "$tarball_registry" >&2
done
if [[ "$downloaded" != true ]]; then
  echo 'Claude Code npm download failed from both sources' >&2; exit 1
fi
actual_integrity="$(python3 -c 'import base64,hashlib,sys
h=hashlib.sha512()
with open(sys.argv[1],"rb") as stream:
    for block in iter(lambda:stream.read(1048576),b""): h.update(block)
print("sha512-"+base64.b64encode(h.digest()).decode())' "$scratch/package.tgz")"
if [[ "$actual_integrity" != "$integrity" ]]; then
  echo 'Claude Code npm SHA-512 integrity mismatch' >&2; exit 1
fi

tar -xzOf "$scratch/package.tgz" package/claude > "$scratch/claude"
chmod 755 "$scratch/claude"
observed_version="$(DISABLE_AUTOUPDATER=1 "$scratch/claude" --version)"
if [[ "$observed_version" != "$resolved_version (Claude Code)" ]]; then
  echo "Claude Code executable version mismatch: $observed_version" >&2; exit 1
fi
mv -f -- "$scratch/claude" "$install_dir/claude"
printf 'Claude Code npm package: %s@%s\nTarball: %s\nIntegrity: %s\n%s\n' \
  "$package" "$resolved_version" "$tarball" "$integrity" "$observed_version"
