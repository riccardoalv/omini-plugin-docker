"""The SSH source: a Docker host on another site (a VPS) that exposes no
Docker API, read from a snapshot pulled over SSH every refresh interval
(15 minutes by default). Between pulls, the last good snapshot is reused
from the integration's state folder, so a round every minute does not
open a connection every minute.

A host that stops answering keeps its last snapshot for a while; it is
reported unreachable (the integration fails, Omini shows the host
offline with that error) after 3 failed pulls in a row, or once the
snapshot itself was taken more than 3 refresh intervals ago (the timer on
the host stopped)."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from omini_sdk import Config, PluginError, log

from omini_docker import snapshot as snap
from omini_docker import ssh

DEFAULT_PORT = 22
DEFAULT_USER = "omini-snap"
DEFAULT_COMMAND = "omini-docker-snapshot"
DEFAULT_REFRESH_MIN = 15
MIN_REFRESH_MIN, MAX_REFRESH_MIN = 1, 1440
STALE_INTERVALS = 3  # a snapshot older than this many intervals is too old
MAX_FAILURES = 3  # failed pulls in a row before the host is unreachable
MIN_RETRY_S = 60.0  # a failed pull is tried again after a third of the interval, at least this
STATE_FILE = "ssh-snapshot.json"

Pull = Callable[[ssh.Target], bytes]


def refresh_s(cfg: Config) -> float:
    minutes = cfg.int("refresh_min", DEFAULT_REFRESH_MIN) or DEFAULT_REFRESH_MIN
    return float(min(max(minutes, MIN_REFRESH_MIN), MAX_REFRESH_MIN) * 60)


def port_of(cfg: Config) -> int:
    port = cfg.int("ssh_port", DEFAULT_PORT) or DEFAULT_PORT
    if not 1 <= port <= 65535:
        raise PluginError(f"the SSH port must be between 1 and 65535, not {port}")
    return port


def target_from(cfg: Config, timeout_s: float) -> ssh.Target:
    host = cfg.str("ssh_host").strip()
    if host.startswith("[") and host.endswith("]"):  # [2001:db8::1]
        host = host[1:-1]
    if not host or any(c.isspace() for c in host) or host.startswith("-"):
        raise PluginError("the SSH host is required (an address or a name, e.g. 192.0.2.10)")
    if not cfg.str("ssh_key").strip():
        raise PluginError("the SSH private key is required")
    if not cfg.str("ssh_host_key").strip():
        ssh.load_host_key("")  # raises with how to get it
    command = cfg.str("ssh_command", DEFAULT_COMMAND).strip() or DEFAULT_COMMAND
    return ssh.Target(
        host=host,
        port=port_of(cfg),
        user=cfg.str("ssh_user", DEFAULT_USER).strip() or DEFAULT_USER,
        key=cfg.str("ssh_key"),
        host_key=cfg.str("ssh_host_key").strip(),
        command=command,
        timeout_s=ssh.CONNECT_TIMEOUT_S + timeout_s,
    )


def base_of(t: ssh.Target) -> str:
    host = f"[{t.host}]" if ":" in t.host else t.host
    return f"ssh://{t.user}@{host}:{t.port}"


def fingerprint(t: ssh.Target) -> str:
    """What a kept snapshot belongs to: another host, user, key or command
    starts over. The parts are never stored."""
    parts = (t.host, t.port, t.user, t.key, t.host_key, t.command)
    return hashlib.sha256("\0".join(map(str, parts)).encode()).hexdigest()


def stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


@dataclass
class State:
    """What is kept between runs, in the state folder (owner-readable only)."""

    path: Path | None
    key: str
    data: dict[str, Any]

    @classmethod
    def load(cls, state_dir: Path | None, key: str) -> State:
        path = Path(state_dir) / STATE_FILE if state_dir else None
        data: dict[str, Any] = {}
        try:
            if path and path.exists() and path.stat().st_size <= 2 * ssh.MAX_SNAPSHOT_BYTES:
                data = json.loads(path.read_text())
        except (OSError, ValueError, RecursionError) as e:
            log.info("the kept snapshot could not be read (%s): pulling again", e)
        if not isinstance(data, dict) or data.get("for") != key:
            data = {}
        return cls(path, key, data)

    @property
    def snapshot(self) -> dict[str, Any] | None:
        value = self.data.get("snapshot")
        return value if isinstance(value, dict) else None

    def number(self, name: str) -> float:
        value = self.data.get(name)
        return float(value) if isinstance(value, (int, float)) else 0.0

    def save(self) -> None:
        if self.path is None:
            return
        self.data["for"] = self.key
        tmp = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as out:
                json.dump(self.data, out, separators=(",", ":"))
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("could not keep the snapshot in the state folder: %s", e)


def unreachable(t: ssh.Target, state: State) -> PluginError:
    failures = int(state.number("failures"))
    since = state.number("last_ok")
    when = f"since {stamp(since)}" if since else "since it was added"
    return PluginError(
        f"{t.host} is unreachable over SSH {when} ({failures} failed pulls in a row; "
        f"last: {state.data.get('last_error') or 'unknown error'})"
    )


def stale(data: dict[str, Any], interval: float, now: float) -> bool:
    return now - snap.taken_at(data.get("taken_at")).timestamp() > STALE_INTERVALS * interval


def check_age(t: ssh.Target, data: dict[str, Any], interval: float, now: float) -> None:
    taken = snap.taken_at(data.get("taken_at")).timestamp()
    if stale(data, interval, now):
        raise PluginError(
            f"the snapshot of {t.host} was taken at {stamp(taken)}, more than "
            f"{STALE_INTERVALS} refresh intervals ago: is the snapshot timer on the host "
            "running (and its clock right)?"
        )


def fetch(t: ssh.Target, pull: Pull | None = None) -> dict[str, Any]:
    return snap.parse((pull or ssh.pull)(t))


def load(
    cfg: Config,
    t: ssh.Target,
    pull: Pull | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """The snapshot to report: the kept one within the refresh interval,
    else a fresh pull. A failed pull keeps the last good snapshot until
    MAX_FAILURES pulls in a row failed; a snapshot taken more than
    STALE_INTERVALS intervals ago is refused."""
    now = time.time() if now is None else now
    interval = refresh_s(cfg)
    state = State.load(cfg.state_dir, fingerprint(t))
    kept = state.snapshot
    failures = int(state.number("failures"))
    due = kept is None or now - state.number("fetched_at") >= interval
    if kept is not None and stale(kept, interval, now):
        # Too old to show (the host's timer stopped): asked again sooner.
        due = now - state.number("fetched_at") >= retry_s(interval)
    if failures and now - state.number("last_try") < retry_s(interval):
        due = False  # a failed pull waits before the next try (and fail2ban)
    if due:
        try:
            data = fetch(t, pull)
        except PluginError as e:
            failures += 1
            state.data.update(failures=failures, last_try=now, last_error=str(e)[:300])
            state.save()
            if failures >= MAX_FAILURES:
                raise unreachable(t, state) from e
            if kept is None:
                raise
            log.warning("pull from %s failed, the last snapshot is kept: %s", t.host, e)
        else:
            state.data = {"snapshot": data, "fetched_at": now, "last_ok": now, "failures": 0}
            state.save()
            kept, failures = data, 0
    if failures >= MAX_FAILURES:
        raise unreachable(t, state)
    if kept is None:
        raise PluginError(str(state.data.get("last_error") or f"no snapshot of {t.host} yet"))
    check_age(t, kept, interval, now)
    return kept


def retry_s(interval: float) -> float:
    return max(MIN_RETRY_S, interval / 3)


def reader(cfg: Config, timeout_s: float, pull: Pull | None = None, fresh: bool = False) -> Any:
    """The SSH source's reader: a Snapshot that answers like the API.
    ``fresh`` (the connection test) always pulls, and keeps nothing."""
    t = target_from(cfg, timeout_s)
    if fresh:
        data = fetch(t, pull)
        check_age(t, data, refresh_s(cfg), time.time())
    else:
        data = load(cfg, t, pull)
    return snap.Snapshot(data=data, host=t.host, base=base_of(t))


def via(cfg: Config) -> str | None:
    """The "Reached via" address: the router's end of the tunnel the host is
    reached through. None when empty."""
    value = cfg.str("reached_via").strip()
    if not value:
        return None
    try:
        return ipaddress.ip_address(value).compressed
    except ValueError as e:
        raise PluginError(
            f"Reached via must be an address (the router's end of the tunnel), not {value!r}"
        ) from e
