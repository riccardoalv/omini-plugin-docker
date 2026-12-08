"""Docker networks (GET /networks) and the containers attached to them
(NetworkSettings.Networks of GET /containers/json): no other request, so a
read-only socket proxy with CONTAINERS=1 and NETWORKS=1 is enough.

With an Omini whose SDK has Device.virtual_network and Neighbor.remote_key,
each network a running container is on is a device of its own (a virtual
network) hung under its host, and each container links to every network it
is on: one node, one link per network. The default networks (bridge, host,
none) are drawn only when a container uses them; a network without running
containers is not drawn."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import Any

from omini_sdk import Device, Neighbor

try:  # Device.virtual_network and Neighbor.remote_key came in a later SDK
    from omini_sdk.models import VirtualNetwork
except ImportError:  # pragma: no cover
    VirtualNetwork = None  # type: ignore[assignment,misc]
SUPPORTED = (
    VirtualNetwork is not None
    and "virtual_network" in Device.model_fields
    and "remote_key" in Neighbor.model_fields
)

# Docker names a user-defined bridge's interface on the host br-<first 12 of its ID>.
BRIDGE_ID_LEN = 12


@dataclass
class Network:
    driver: str | None
    parent: str | None = None  # macvlan / ipvlan: the host's interface
    bridge: str | None = None  # bridge: the host's bridge (docker0, br-…)
    internal: bool | None = None
    subnets: list[str] = field(default_factory=list)
    scope: str | None = None


def subnet(value: Any) -> str | None:
    """A subnet in its short form ("2001:0db8::/64" → "2001:db8::/64"), else None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return ipaddress.ip_network(value.strip(), strict=False).compressed
    except ValueError:
        return None


def bridge_name(row: dict[str, Any], opts: dict[str, Any], driver: str | None) -> str | None:
    """The host's interface of a bridge network: as its options name it, else
    the one Docker gives a user-defined bridge (br-<ID>)."""
    named = opts.get("com.docker.network.bridge.name")
    if named:
        return str(named)
    net_id = str(row.get("Id") or "")
    if driver == "bridge" and len(net_id) >= BRIDGE_ID_LEN:
        return "br-" + net_id[:BRIDGE_ID_LEN]
    return None


def networks(rows: Any) -> dict[str, Network]:
    out = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not row.get("Name"):
            continue
        opts = row.get("Options") or {}
        driver = str(row.get("Driver") or "") or None
        subnets = [
            s
            for s in (subnet(c.get("Subnet")) for c in (row.get("IPAM") or {}).get("Config") or [])
            if s
        ]
        internal = row.get("Internal")
        out[str(row["Name"])] = Network(
            driver=driver,
            parent=opts.get("parent") or None,
            bridge=bridge_name(row, opts, driver),
            internal=internal if isinstance(internal, bool) else None,
            subnets=sorted(set(subnets), key=lambda s: (":" in s, s)),  # IPv4 first
            scope=str(row.get("Scope") or "") or None,
        )
    return out


def attached(row: dict[str, Any], nets: dict[str, Network]) -> list[str]:
    """The networks a container is on that /networks lists, by name. A
    container that shares another's network stack (network_mode
    container:<id>) is on none of its own."""
    on = (row.get("NetworkSettings") or {}).get("Networks") or {}
    return sorted(name for name in on if name in nets)


def network_key(host: str, name: str) -> str:
    return f"docker:{host}:net:{name}"


def link(local: str, name: str, key: str, ip: str | None = None, port: str | None = None) -> Any:
    """A link to another device this plugin reports, found by its key."""
    return Neighbor(
        local_port=local,
        protocol="other",
        remote_name=name,
        remote_key=key,
        remote_ip=ip,
        remote_port=port,
        remote_platform="Docker",
    )


def network_links(host: str, names: list[str]) -> list[Any]:
    """A container's links to the networks it is on."""
    return [link(name, name, network_key(host, name)) for name in names]


def network_device(name: str, net: Network, env_host: str, host: Any) -> Device:
    """A network, hung under its host: on a bridge, the host's bridge
    interface; on macvlan / ipvlan, the host's interface it is on."""
    port = net.bridge or net.parent
    return Device(
        key=network_key(env_host, name),
        name=name,
        vendor="Docker",
        model="Docker network",
        neighbors=[link(port or name, host.name, host.key, ip=host.address, port=port)],
        virtual_network=VirtualNetwork(
            driver=net.driver,
            internal=net.internal,
            subnets=net.subnets or None,
            scope=net.scope,
        ),
    )
