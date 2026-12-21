from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any, Literal, Self, override

from pydantic import Field, model_validator

from evograph.domain.base import ContractModel, Identifier
from evograph.knowledge.io import atomic_write, canonical_bytes
from evograph.runtime import subnets
from harbor.environments.base import ExecResult, OutputCallback
from harbor.environments.docker.docker import (
    DockerEnvironment,
    _sanitize_docker_compose_project_name,
)


class PortPublication(ContractModel):
    service: Identifier = "main"
    target: int = Field(strict=True, ge=1, le=65535)
    published: int = Field(strict=True, ge=1, le=65535)
    host_ip: str = "127.0.0.1"
    protocol: Literal["tcp", "udp"] = "tcp"

    @model_validator(mode="after")
    def valid_ip(self) -> Self:
        import ipaddress

        ipaddress.ip_address(self.host_ip)
        return self


class BridgeNetworkConfig(ContractModel):
    mode: Literal["bridge"] = "bridge"
    host_gateway_name: Identifier = "host.docker.internal"
    host_gateway_address: str = "host-gateway"
    external_network: Identifier | None = None
    subnet_pool: str | None = None
    subnet_prefix: int = Field(default=28, strict=True, ge=24, le=28)
    published_ports: tuple[PortPublication, ...] = ()

    @model_validator(mode="after")
    def valid_gateway_and_ports(self) -> Self:
        import ipaddress

        if self.subnet_pool is not None:
            pool = ipaddress.IPv4Network(self.subnet_pool)
            private = [
                ipaddress.IPv4Network(p)
                for p in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            ]
            if not any(pool.subnet_of(p) for p in private):
                raise ValueError("subnet pool must use RFC1918 private IPv4 space")
            if not 16 <= pool.prefixlen <= self.subnet_prefix:
                raise ValueError(
                    "subnet pool must be /16 or smaller and contain the requested subnets"
                )
            if self.external_network:
                raise ValueError(
                    "subnet pool and an external shared network are mutually exclusive"
                )
        if self.host_gateway_address != "host-gateway":
            ipaddress.ip_address(self.host_gateway_address)
        keys = [(p.service, p.target, p.protocol) for p in self.published_ports]
        if len(keys) != len(set(keys)):
            raise ValueError("each container port must have one explicit publication")
        return self


class NetworkContractError(RuntimeError):
    pass


def compose_override(config: BridgeNetworkConfig) -> dict[str, Any]:
    services: dict[str, Any] = {
        "main": {"extra_hosts": {config.host_gateway_name: config.host_gateway_address}}
    }
    for port in config.published_ports:
        service = services.setdefault(port.service, {})
        service.setdefault("ports", []).append(
            {
                "target": port.target,
                "published": str(port.published),
                "host_ip": port.host_ip,
                "protocol": port.protocol,
            }
        )
    network = (
        {"external": True, "name": config.external_network}
        if config.external_network
        else {"driver": "bridge"}
    )
    return {"services": services, "networks": {"default": network}}


def validate_compose(
    document: dict[str, Any], config: BridgeNetworkConfig
) -> dict[str, Any]:
    services = document.get("services", {})
    if not isinstance(services, dict) or "main" not in services:
        raise NetworkContractError("resolved Compose configuration has no main service")
    networks = document.get("networks", {})
    if not isinstance(networks, dict):
        raise NetworkContractError("resolved Compose networks must be a mapping")
    expected = {
        (p.service, p.target, str(p.published), p.host_ip, p.protocol)
        for p in config.published_ports
    }
    actual = set()
    summary = {}
    for name, service in services.items():
        if not isinstance(service, dict):
            raise NetworkContractError("resolved Compose service must be a mapping")
        mode = service.get("network_mode")
        if mode not in (None, "bridge", "none"):
            raise NetworkContractError(
                f"service {name} must not use host or shared network namespaces"
            )
        if mode == "none" and service.get("ports"):
            raise NetworkContractError("offline services cannot publish ports")
        for port in service.get("ports", []):
            if not isinstance(port, dict) or type(port.get("target")) is not int:
                raise NetworkContractError(
                    "Compose must return normalized port bindings"
                )
            actual.add(
                (
                    name,
                    port["target"],
                    str(port.get("published", "")),
                    port.get("host_ip", "0.0.0.0"),
                    port.get("protocol", "tcp"),
                )
            )
        attached = service.get("networks", {})
        if not isinstance(attached, dict) or set(attached) - networks.keys():
            raise NetworkContractError(
                "resolved Compose service references an undefined network"
            )
        if mode is not None and attached:
            raise NetworkContractError("network_mode cannot also attach named networks")
        summary[name] = {
            "network_mode": mode,
            "networks": list(attached),
        }
    if actual != expected:
        raise NetworkContractError(
            "effective port publications differ from explicit configuration"
        )
    external_networks = []
    for name, network in networks.items():
        if not isinstance(network, dict):
            raise NetworkContractError("resolved Compose network must be a mapping")
        if network.get("external"):
            actual_name = network.get("name", name)
            if not isinstance(actual_name, str) or not actual_name:
                raise NetworkContractError(
                    "external network must have an explicit name"
                )
            external_networks.append(actual_name)
        elif network.get("driver", "bridge") != "bridge":
            raise NetworkContractError(f"network {name} must use the bridge driver")
    return {
        "services": summary,
        "published_ports": [p.model_dump() for p in config.published_ports],
        "external_networks": sorted(set(external_networks)),
    }


def validate_container(
    service: str,
    inspection: dict[str, Any],
    drivers: dict[str, str],
    config: BridgeNetworkConfig,
) -> dict[str, Any]:
    mode = inspection.get("network_mode")
    networks = inspection.get("networks") or {}
    if not isinstance(networks, dict):
        raise NetworkContractError("container networks must be a mapping")
    if (
        not isinstance(mode, str)
        or mode in {"", "host"}
        or mode.startswith(("container:", "service:"))
    ):
        raise NetworkContractError(
            "container is not isolated by the bridge network contract"
        )
    if mode not in {"bridge", "default", "none"} and mode not in networks:
        raise NetworkContractError("container uses an unknown network mode")
    if mode == "none" and set(networks) - {"none"}:
        raise NetworkContractError("offline container must not attach other networks")
    if mode == "none" and "none" in networks and drivers.get("none") != "null":
        raise NetworkContractError("offline network must use Docker's null driver")
    if mode != "none" and (
        not networks or any(drivers.get(name) != "bridge" for name in networks)
    ):
        raise NetworkContractError(
            "running container must be connected only to bridge networks"
        )
    actual = set()
    for target, bindings in (inspection.get("ports") or {}).items():
        port, protocol = target.split("/", 1)
        for binding in bindings or []:
            actual.add(
                (int(port), str(binding["HostPort"]), binding["HostIp"], protocol)
            )
    expected = {
        (p.target, str(p.published), p.host_ip, p.protocol)
        for p in config.published_ports
        if p.service == service
    }
    if mode == "none" and actual:
        raise NetworkContractError("offline containers cannot publish ports")
    if actual != expected:
        raise NetworkContractError(
            "running container port bindings differ from explicit configuration"
        )
    return {
        "service": service,
        "container_id": inspection["id"],
        "network_mode": mode,
        "network_drivers": {
            name: drivers[name] for name in networks if name in drivers
        },
        "port_bindings": inspection.get("ports") or {},
    }


class BridgeDockerEnvironment(DockerEnvironment):
    def __init__(self, *args, bridge: dict[str, Any] | None = None, **kwargs):
        self.bridge = BridgeNetworkConfig.model_validate(bridge or {})
        self.network_receipt: dict[str, Any] | None = None
        self.managed_subnet: dict[str, str] | None = None
        self._bridge_directory = tempfile.TemporaryDirectory(prefix="evograph-bridge-")
        self._bridge_path = Path(self._bridge_directory.name) / "bridge.json"
        self._bridge_path.write_bytes(canonical_bytes(compose_override(self.bridge)))
        super().__init__(*args, **kwargs)

    @property
    @override
    def _docker_compose_paths(self) -> list[Path]:
        return [*super()._docker_compose_paths, self._bridge_path]

    async def _subnet_command(self, *args):
        return await subnets.command(*args)

    @property
    def managed_resource_labels(self) -> dict[str, str]:
        return {}

    async def _docker_json(self, *arguments: str) -> Any:
        process = await asyncio.create_subprocess_exec(
            "docker",
            *arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), 30)
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        if process.returncode:
            raise NetworkContractError(
                "Docker could not inspect the running network configuration"
            )
        return json.loads(stdout)

    @override
    async def _run_docker_compose_command(
        self,
        command: list[str],
        check: bool = True,
        timeout_sec: int | None = None,
        on_output: OutputCallback | None = None,
    ) -> ExecResult:
        if command and command[0] == "up":
            if self.bridge.subnet_pool is not None and self.managed_subnet is None:
                project = _sanitize_docker_compose_project_name(self.session_id)
                self.managed_subnet = await subnets.allocate(
                    self.bridge.subnet_pool,
                    self.bridge.subnet_prefix,
                    project,
                    labels=self.managed_resource_labels,
                    execute=self._subnet_command,
                )
                document = compose_override(self.bridge)
                document["networks"]["default"] = {
                    "external": True,
                    "name": self.managed_subnet["name"],
                }
                self._bridge_path.write_bytes(canonical_bytes(document))
            effective = await super()._run_docker_compose_command(
                ["config", "--format", "json"], check=False, timeout_sec=30
            )
            if effective.return_code:
                raise NetworkContractError(
                    "could not resolve effective Compose network settings"
                )
            reduced = validate_compose(
                json.loads(effective.stdout or "{}"), self.bridge
            )
            for network in reduced["external_networks"]:
                driver = await self._docker_json(
                    "network", "inspect", "--format", "{{json .Driver}}", network
                )
                if driver != "bridge":
                    raise NetworkContractError(
                        "external network must use the bridge driver before startup"
                    )
        else:
            reduced = None
        result = await super()._run_docker_compose_command(
            command, check=check, timeout_sec=timeout_sec, on_output=on_output
        )
        if reduced is not None and result.return_code == 0:
            services = []
            for service in reduced["services"]:
                ids = await super()._run_docker_compose_command(
                    ["ps", "--quiet", service], timeout_sec=30
                )
                if not (ids.stdout or "").strip():
                    raise NetworkContractError(
                        "expected service has no running container"
                    )
                for container_id in (ids.stdout or "").split():
                    inspection = await self._docker_json(
                        "inspect",
                        "--format",
                        '{"id":{{json .Id}},"network_mode":{{json .HostConfig.NetworkMode}},'
                        '"ports":{{json .NetworkSettings.Ports}},"networks":{{json .NetworkSettings.Networks}}}',
                        container_id,
                    )
                    drivers = {}
                    for network in inspection.get("networks", {}):
                        drivers[network] = await self._docker_json(
                            "network",
                            "inspect",
                            "--format",
                            "{{json .Driver}}",
                            network,
                        )
                    services.append(
                        validate_container(service, inspection, drivers, self.bridge)
                    )
            self.network_receipt = {
                "effective_compose": reduced,
                "managed_subnet": self.managed_subnet,
                "containers": services,
            }
            destination = (
                self.trial_paths.trial_dir
                / "evograph-network"
                / f"{self.session_id}.json"
            )
            atomic_write(destination, canonical_bytes(self.network_receipt))
        return result

    @override
    async def stop(self, delete: bool):
        try:
            await super().stop(delete=delete)
            if (
                delete
                and not self._keep_containers
                and self.bridge.subnet_pool is not None
            ):
                project = _sanitize_docker_compose_project_name(self.session_id)
                await subnets.release(f"{project}-evograph", project)
        finally:
            self._bridge_directory.cleanup()
