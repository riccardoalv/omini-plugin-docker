"""A Docker snapshot: the Engine API's answers to GET /version, /info,
/containers/json?all=1 and /networks in one JSON object, as
contrib/omini-docker-snapshot prints it on the Docker host:

    {"snapshot": 1, "taken_at": "2026-12-07T10:00:00Z", "version": {...},
     "info": {...}, "containers": [...], "networks": [...]}

``Snapshot`` answers ``get(path)`` like the Engine API client does, so the
collection reads a snapshot exactly as it reads the API.

What the host sends is untrusted: it is size-capped before it is read,
checked for its shape, and only the fields the plugin reads are kept, each
of the type it must have (a value of another type is dropped, as if the API
had not sent it). Nothing in it names a command or a path."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from omini_sdk import PluginError
from omini_sdk.http import NotFound

from omini_docker.ssh import MAX_SNAPSHOT_BYTES

CONTRACT = 1

# Container labels the plugin reads (and the snapshot script keeps).
LABELS = (
    "com.docker.compose.project",
    "com.docker.stack.namespace",
    "com.docker.swarm.service.name",
    "com.docker.swarm.task.name",
)

# What is kept of each answer: key → type, a nested shape (dict), a list of
# one (["list", shape]) or a map of names to one (["map", shape]).
STR, INT, BOOL = "str", "int", "bool"

VERSION = {"Version": STR, "ApiVersion": STR, "Os": STR, "Arch": STR, "KernelVersion": STR}
INFO = {
    "Name": STR,
    "OperatingSystem": STR,
    "OSType": STR,
    "Architecture": STR,
    "ServerVersion": STR,
    "NCPU": INT,
    "MemTotal": INT,
    "Swarm": {"LocalNodeState": STR, "ControlAvailable": BOOL, "NodeID": STR},
}
ENDPOINT = {
    "IPAddress": STR,
    "IPPrefixLen": INT,
    "GlobalIPv6Address": STR,
    "GlobalIPv6PrefixLen": INT,
    "MacAddress": STR,
    "NetworkID": STR,
}
CONTAINER = {
    "Id": STR,
    "Names": ["list", STR],
    "Image": STR,
    "State": STR,
    "Status": STR,
    "Created": INT,
    "Labels": ["map", STR],
    "Ports": ["list", {"IP": STR, "PrivatePort": INT, "PublicPort": INT, "Type": STR}],
    "HostConfig": {"NetworkMode": STR},
    "NetworkSettings": {"Networks": ["map", ENDPOINT]},
}
NETWORK = {
    "Name": STR,
    "Id": STR,
    "Driver": STR,
    "Scope": STR,
    "Internal": BOOL,
    "Options": ["map", STR],
    "IPAM": {"Config": ["list", {"Subnet": STR, "Gateway": STR}]},
}

MAX_TEXT = 4096  # one string value


def typed(value: Any, shape: Any) -> Any:
    """``value`` reduced to ``shape``, or None when it is of another type."""
    if shape == STR:
        return value if isinstance(value, str) and len(value) <= MAX_TEXT else None
    if shape == INT:
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    if shape == BOOL:
        return value if isinstance(value, bool) else None
    if isinstance(shape, list):
        kind, inner = shape
        if kind == "list":
            if not isinstance(value, list):
                return None
            return [v for v in (typed(x, inner) for x in value) if v is not None]
        if not isinstance(value, dict):
            return None
        out = {}
        for k, v in value.items():
            v = typed(v, inner)
            if isinstance(k, str) and len(k) <= MAX_TEXT and v is not None:
                out[k] = v
        return out
    if not isinstance(value, dict):
        return None
    out = {}
    for key, inner in shape.items():
        v = typed(value.get(key), inner)
        if v is not None:
            out[key] = v
    return out


def container(row: dict[str, Any]) -> dict[str, Any]:
    c = typed(row, CONTAINER)
    if "Labels" in c:
        c["Labels"] = {k: v for k, v in c["Labels"].items() if k in LABELS}
    return c


def taken_at(value: Any) -> datetime:
    if not isinstance(value, str):
        raise PluginError("the snapshot has no taken_at time")
    try:
        when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as e:
        raise PluginError(f"the snapshot's taken_at is not an RFC 3339 time: {value[:40]!r}") from e
    if when.tzinfo is None:
        raise PluginError("the snapshot's taken_at has no time zone (end it with Z)")
    return when.astimezone(timezone.utc)


def parse(raw: bytes, cap: int = MAX_SNAPSHOT_BYTES) -> dict[str, Any]:
    """The snapshot the host printed, checked and reduced to what is read.
    Raises PluginError when it is not one."""
    if len(raw) > cap:
        raise PluginError(f"the snapshot is larger than {cap // (1024 * 1024)} MB: refused")
    if not raw.strip():
        raise PluginError(
            "the host printed nothing: is omini-docker-snapshot installed, and (hardened "
            "setup) is the timer writing its file?"
        )
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise PluginError("the host did not print a JSON snapshot") from e
    if not isinstance(body, dict) or body.get("snapshot") != CONTRACT:
        raise PluginError(
            f"the host did not print a Docker snapshot (version {CONTRACT} of "
            "omini-docker-snapshot's format)"
        )
    for key, kind in (("version", dict), ("info", dict), ("containers", list), ("networks", list)):
        if not isinstance(body.get(key), kind):
            raise PluginError(f"the snapshot's {key} is missing or not a {kind.__name__}")
    return {
        "snapshot": CONTRACT,
        "taken_at": taken_at(body.get("taken_at")).isoformat().replace("+00:00", "Z"),
        "version": typed(body["version"], VERSION),
        "info": typed(body["info"], INFO),
        "containers": [container(r) for r in body["containers"] if isinstance(r, dict)],
        "networks": [typed(r, NETWORK) for r in body["networks"] if isinstance(r, dict)],
    }


@dataclass
class Snapshot:
    """A parsed snapshot that answers like the Engine API client: ``get`` of
    /version, /info, /containers/json and /networks; any other path is not
    in it (NotFound, as an API without it)."""

    data: dict[str, Any]
    host: str  # the address it was read from, in device keys
    base: str  # where it came from, in messages (ssh://user@host:port)
    source: str = "SSH"

    @property
    def taken_at(self) -> datetime:
        return taken_at(self.data.get("taken_at"))

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        answers = {
            "/version": "version",
            "/info": "info",
            "/containers/json": "containers",
            "/networks": "networks",
        }
        key = answers.get(path)
        if key is None:
            raise NotFound(f"the snapshot has no {path}", status=404, method="GET", resource=path)
        return json.loads(json.dumps(self.data[key]))  # a copy: the caller may change it

    def close(self) -> None:
        pass
