from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
from collections.abc import Awaitable, Callable

Command = Callable[..., Awaitable[tuple[int, str, str]]]


class SubnetAllocationError(RuntimeError):
    pass


async def command(*args: str) -> tuple[int, str, str]:
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), 60)
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    return process.returncode or 0, out.decode(), err.decode()


async def allocate(
    pool: str,
    prefix: int,
    project: str,
    *,
    execute: Command = command,
    labels: dict[str, str] | None = None,
) -> dict[str, str]:
    base = ipaddress.IPv4Network(pool)
    name = f"{project}-evograph"
    code, output, error = await execute(
        "ip", "-j", "-4", "route", "show", "table", "all"
    )
    if code:
        raise SubnetAllocationError(f"cannot check Host routes: {error}")
    for route in json.loads(output):
        dst = route.get("dst", "default")
        dev = route.get("dev", "")
        if dst == "default" or dev == "docker0" or dev.startswith(("br-", "veth")):
            continue
        if base.overlaps(ipaddress.IPv4Network(dst, strict=False)):
            raise SubnetAllocationError(
                f"subnet pool {pool} overlaps Host route {dst} on {dev}"
            )
    code, output, error = await execute("docker", "network", "ls", "-q")
    if code:
        raise SubnetAllocationError(error)
    occupied = []
    if output.split():
        code, data, error = await execute(
            "docker", "network", "inspect", *output.split()
        )
        try:
            networks = json.loads(data)
        except ValueError as exc:
            raise SubnetAllocationError(
                f"cannot inspect Docker subnets: {error}"
            ) from exc
        for network in networks:
            for item in network.get("IPAM", {}).get("Config") or []:
                subnet = item.get("Subnet")
                if subnet and ":" not in subnet:
                    occupied.append(ipaddress.IPv4Network(subnet))
    count = 1 << (prefix - base.prefixlen)
    start = int(hashlib.sha256(project.encode()).hexdigest(), 16) % count
    size = 1 << (32 - prefix)
    for offset in range(count):
        index = (start + offset) % count
        subnet = ipaddress.IPv4Network(
            (int(base.network_address) + index * size, prefix)
        )
        if any(subnet.overlaps(other) for other in occupied):
            continue
        code, output, error = await execute(
            "docker",
            "network",
            "create",
            "--driver",
            "bridge",
            "--subnet",
            str(subnet),
            "--label",
            f"com.docker.compose.project={project}",
            "--label",
            "evograph.managed-subnet=true",
            *(
                part
                for key, value in (labels or {}).items()
                if key != "com.docker.compose.project"
                for part in ("--label", f"{key}={value}")
            ),
            name,
        )
        if code == 0:
            return {
                "name": name,
                "id": output.strip(),
                "subnet": str(subnet),
                "pool": pool,
            }
        if "overlap" not in error.lower():
            raise SubnetAllocationError(
                f"cannot create isolated bridge {name}: {error}"
            )
    raise SubnetAllocationError(
        f"no free /{prefix} subnets remain in configured pool {pool}"
    )


async def release(name: str, project: str, *, execute: Command = command) -> None:
    code, output, error = await execute("docker", "network", "inspect", name)
    if code:
        if "no such network" in error.lower() or "not found" in error.lower():
            return
        raise SubnetAllocationError(error)
    info = json.loads(output)[0]
    labels = info.get("Labels") or {}
    if (
        labels.get("com.docker.compose.project") != project
        or labels.get("evograph.managed-subnet") != "true"
    ):
        raise SubnetAllocationError("refusing to release an unowned network")
    if info.get("Containers"):
        raise SubnetAllocationError("owned network still has attached containers")
    code, _, error = await execute("docker", "network", "rm", info["Id"])
    if code:
        raise SubnetAllocationError(error)
