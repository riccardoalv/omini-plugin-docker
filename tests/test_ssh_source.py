"""The SSH source: a snapshot pulled over SSH reads like the Engine API,
is kept between pulls, and a host that stops answering is reported
unreachable rather than shown from old data forever."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from omini_sdk import Config, PluginError

import omini_docker.remote as remote
import omini_docker.ssh as ssh
from omini_docker import snapshot as snap
from omini_docker.collect import collect
from omini_docker.collect import test as connection_test

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc).timestamp()
KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----\n"
HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOmini0000000000000000000000000000000000000000"


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def read(name):
    return json.loads((FIXTURES / name).read_text())


def engine_snapshot(taken=NOW):
    """The fixtures' Engine API answers, as the snapshot script prints them."""
    return {
        "snapshot": 1,
        "taken_at": iso(taken),
        "version": read("version.json"),
        "info": read("info.json"),
        "containers": read("containers__json.json"),
        "networks": read("networks.json"),
    }


class FakeSsh:
    """Stands in for ssh.pull: counts pulls, answers a body or raises."""

    def __init__(self, body=None):
        self.body = body if body is not None else engine_snapshot()
        self.error = None
        self.targets = []

    def __call__(self, target):
        self.targets.append(target)
        if self.error is not None:
            raise self.error
        if isinstance(self.body, bytes):
            return self.body
        return json.dumps(self.body).encode()


@pytest.fixture
def fake(monkeypatch):
    f = FakeSsh()
    monkeypatch.setattr(ssh, "pull", f)
    return f


@pytest.fixture
def clock(monkeypatch):
    now = {"t": NOW}
    monkeypatch.setattr(remote.time, "time", lambda: now["t"])
    return now


def ssh_cfg(tmp_path, **extra):
    values = {
        "source": "SSH",
        "ssh_host": "192.168.1.50",
        "ssh_key": KEY,
        "ssh_host_key": HOST_KEY,
        "networks": True,
        **extra,
    }
    return Config(values, state_dir=tmp_path / "state")


def dump(devices):
    return [d.model_dump(mode="json", exclude_none=True) for d in devices]


# --- the same devices as the Engine API --------------------------------------


@pytest.mark.parametrize("draw", [True, False])
def test_a_snapshot_gives_the_devices_the_engine_api_gives(docker, fake, clock, tmp_path, draw):
    engine = Config(
        {"source": "Docker Engine", "url": "http://192.168.1.50:2375", "networks": draw}
    )
    over_ssh = ssh_cfg(tmp_path, networks=draw)
    assert dump(collect(over_ssh)) == dump(collect(engine))


def test_the_swarm_fixture_reads_alike(docker, fake, clock, tmp_path):
    # A manager: /services is not in a snapshot, so its tasks are containers.
    fake.body = engine_snapshot() | {
        "info": read("swarm/info.json"),
        "containers": read("swarm/containers.json"),
    }
    devices = collect(ssh_cfg(tmp_path))
    assert devices[0].key == "docker:192.168.1.50"
    assert not any(d.model == "Docker Swarm service" for d in devices)


def test_defaults_and_target(fake, clock, tmp_path):
    collect(ssh_cfg(tmp_path))
    [t] = fake.targets
    assert (t.host, t.port, t.user, t.command) == (
        "192.168.1.50",
        22,
        "omini-snap",
        "omini-docker-snapshot",
    )
    assert "PRIVATE KEY" not in repr(t)  # the key never shows in a repr (or a log)


def test_reached_via_links_the_host_to_the_router(fake, clock, tmp_path):
    devices = collect(ssh_cfg(tmp_path, ssh_host="10.99.0.1", reached_via="10.99.0.2"))
    host = devices[0]
    assert host.key == "docker:10.99.0.1" and host.ips == ["10.99.0.1"]
    [nb] = host.neighbors
    assert (nb.local_port, nb.protocol, nb.remote_ip) == ("tunnel", "other", "10.99.0.2")
    assert nb.remote_port is None  # Omini finds the router's interface by the address


def test_reached_via_must_be_an_address(fake, clock, tmp_path):
    with pytest.raises(PluginError, match="Reached via"):
        collect(ssh_cfg(tmp_path, reached_via="gw.lan"))


def test_required_fields(fake, clock, tmp_path):
    with pytest.raises(PluginError, match="host key is required"):
        collect(ssh_cfg(tmp_path, ssh_host_key=""))
    with pytest.raises(PluginError, match="private key is required"):
        collect(ssh_cfg(tmp_path, ssh_key=""))
    with pytest.raises(PluginError, match="SSH host is required"):
        collect(ssh_cfg(tmp_path, ssh_host="-oProxyCommand=x"))
    assert fake.targets == []


# --- the refresh interval and staleness ---------------------------------------


def test_the_snapshot_is_kept_between_pulls(fake, clock, tmp_path):
    cfg = ssh_cfg(tmp_path)
    for _ in range(14):  # a round a minute, within the 15 minutes
        collect(cfg)
        clock["t"] += 60
    assert len(fake.targets) == 1
    clock["t"] = NOW + 15 * 60
    fake.body = engine_snapshot(taken=clock["t"])
    collect(cfg)
    assert len(fake.targets) == 2
    state = (tmp_path / "state" / remote.STATE_FILE).stat()
    assert state.st_mode & 0o777 == 0o600


def test_another_host_or_key_starts_over(fake, clock, tmp_path):
    collect(ssh_cfg(tmp_path))
    collect(ssh_cfg(tmp_path, ssh_host="192.168.1.51"))
    assert len(fake.targets) == 2


def test_a_failed_pull_keeps_the_last_snapshot_then_the_host_is_unreachable(fake, clock, tmp_path):
    cfg = ssh_cfg(tmp_path)
    good = collect(cfg)
    fake.error = ssh.SshError("could not connect to omini-snap@192.168.1.50:22: timed out")
    clock["t"] += 15 * 60
    assert dump(collect(cfg)) == dump(good)  # failure 1: last snapshot kept
    clock["t"] += 60
    assert dump(collect(cfg)) == dump(good)  # waiting a third of the interval: no pull
    assert len(fake.targets) == 2
    clock["t"] += 5 * 60
    assert dump(collect(cfg)) == dump(good)  # failure 2
    clock["t"] += 5 * 60
    with pytest.raises(PluginError, match=r"unreachable over SSH since 2026-12-07 10:00 UTC"):
        collect(cfg)  # failure 3
    clock["t"] += 60
    with pytest.raises(PluginError, match="3 failed pulls in a row; last: could not connect"):
        collect(cfg)  # still unreachable, without a pull
    assert len(fake.targets) == 4
    # Back: the next pull clears it.
    fake.error = None
    fake.body = engine_snapshot(taken=clock["t"] + 4 * 60)
    clock["t"] += 5 * 60
    assert dump(collect(cfg)) == dump(good)


def test_the_first_pull_failing_says_why(fake, clock, tmp_path):
    fake.error = ssh.SshError("omini-snap@192.168.1.50:22 refused the key")
    with pytest.raises(PluginError, match="refused the key"):
        collect(ssh_cfg(tmp_path))
    clock["t"] += 60
    with pytest.raises(PluginError, match="refused the key"):
        collect(ssh_cfg(tmp_path))  # no pull while waiting, the same error
    assert len(fake.targets) == 1


def test_a_snapshot_taken_long_ago_is_refused(fake, clock, tmp_path):
    # The timer on the host stopped: the file it wrote is 46 minutes old.
    fake.body = engine_snapshot(taken=NOW - 46 * 60)
    with pytest.raises(PluginError, match="more than 3 refresh intervals ago"):
        collect(ssh_cfg(tmp_path))
    clock["t"] += 5 * 60  # the timer runs again: the next try takes the new file
    fake.body = engine_snapshot(taken=clock["t"] - 60)
    assert collect(ssh_cfg(tmp_path))
    assert len(fake.targets) == 2


def test_a_kept_snapshot_ages_too(fake, clock, tmp_path):
    cfg = ssh_cfg(tmp_path, refresh_min=60)
    collect(cfg)
    fake.body = engine_snapshot(taken=NOW)  # the host keeps serving the old file
    clock["t"] += 3 * 3600 + 60
    with pytest.raises(PluginError, match="snapshot timer on the host"):
        collect(cfg)


def test_the_refresh_interval_is_kept_within_bounds():
    assert remote.refresh_s(Config({"refresh_min": 0})) == 15 * 60
    assert remote.refresh_s(Config({"refresh_min": -5})) == 60
    assert remote.refresh_s(Config({"refresh_min": 100000})) == 1440 * 60


# --- what the host sends is untrusted -------------------------------------------


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"", "printed nothing"),
        (b"not json", "did not print a JSON snapshot"),
        (b"\xff\xfe", "did not print a JSON snapshot"),
        (b"[" * 100000, "did not print a JSON snapshot"),
        (json.dumps({"snapshot": 2}).encode(), "did not print a Docker snapshot"),
        (json.dumps([1, 2]).encode(), "did not print a Docker snapshot"),
        (
            json.dumps(engine_snapshot() | {"containers": {"a": 1}}).encode(),
            "containers is missing or not a list",
        ),
        (
            json.dumps(engine_snapshot() | {"taken_at": "yesterday"}).encode(),
            "not an RFC 3339 time",
        ),
        (
            json.dumps(engine_snapshot() | {"taken_at": "2026-12-07T10:00:00"}).encode(),
            "no time zone",
        ),
    ],
)
def test_garbled_snapshots_are_refused(fake, clock, tmp_path, body, error):
    fake.body = body
    with pytest.raises(PluginError, match=error):
        collect(ssh_cfg(tmp_path))


def test_an_oversized_snapshot_is_refused():
    with pytest.raises(PluginError, match="larger than"):
        snap.parse(b" " * 11, cap=10)


def test_values_of_the_wrong_type_are_dropped(fake, clock, tmp_path):
    body = engine_snapshot()
    body["info"] = {"Name": ["not", "a", "name"], "NCPU": "4", "MemTotal": True, "Swarm": []}
    body["containers"][0]["Labels"] = ["x"]
    body["containers"][0]["Ports"] = [{"PublicPort": "80"}, "x", {"PublicPort": 8080}]
    body["containers"][0]["NetworkSettings"] = {"Networks": {"lan": "x"}}
    body["containers"].append("not a container")
    body["networks"].append({"Name": 5})
    fake.body = body
    devices = collect(ssh_cfg(tmp_path))
    host = devices[0]
    assert host.name == "192.168.1.50" and host.cpu_count is None and host.mem_total_bytes is None


def test_only_the_read_labels_are_kept():
    body = engine_snapshot()
    body["containers"][0]["Labels"] = {
        "com.docker.compose.project": "acme",
        "com.example.secret": "hunter2",
    }
    data = snap.parse(json.dumps(body).encode())
    assert data["containers"][0]["Labels"] == {"com.docker.compose.project": "acme"}
    assert "Command" not in data["containers"][0] and "Mounts" not in data["containers"][0]


def test_paths_outside_the_snapshot_are_not_found():
    from omini_sdk.http import NotFound

    s = snap.Snapshot(data=snap.parse(json.dumps(engine_snapshot()).encode()), host="h", base="b")
    with pytest.raises(NotFound):
        s.get("/services")
    s.get("/info")["Name"] = "changed"
    assert s.get("/info")["Name"] != "changed"


# --- the connection test -----------------------------------------------------------


def test_connection_test_always_pulls(fake, clock, tmp_path, monkeypatch):
    monkeypatch.setattr(remote.time, "time", lambda: NOW + 60)
    cfg = ssh_cfg(tmp_path)
    collect(cfg)
    msg = connection_test(cfg)
    assert len(fake.targets) == 2
    assert msg.startswith(
        "Connected to Docker Engine 27.3.1 over SSH (ssh://omini-snap@192.168.1.50:22, "
        "snapshot taken 2026-12-07 10:00 UTC): "
    )


# --- keys -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "ssh-ed25519 AAAAC3Nz comment",
        "vps1,192.0.2.10 ssh-ed25519 AAAAC3Nz",
        "[192.0.2.10]:2222 ecdsa-sha2-nistp256 AAAAE2Vj",
        "ssh-rsa AAAAB3Nz root@vps1",
    ],
)
def test_host_key_lines(line):
    kind, blob = ssh.host_key_line(line).split()
    assert kind in ssh.HOST_KEY_TYPES and blob.startswith("AAAA")


@pytest.mark.parametrize(
    "line",
    ["", "AAAAC3Nz", "ssh-dss AAAAB3Nz", "@cert-authority * ssh-ed25519 AAAA", "ssh-ed25519"],
)
def test_bad_host_key_lines(line):
    with pytest.raises(PluginError, match="pinned host key"):
        ssh.host_key_line(line)


def test_a_key_pasted_without_line_breaks_is_put_back():
    body = "b3BlbnNzaC1rZXktdjEAAAAA" * 10
    one_line = f"-----BEGIN OPENSSH PRIVATE KEY-----{body}-----END OPENSSH PRIVATE KEY-----"
    text = ssh.private_key_text(one_line)
    lines = text.splitlines()
    assert lines[0] == "-----BEGIN OPENSSH PRIVATE KEY-----"
    assert lines[-1] == "-----END OPENSSH PRIVATE KEY-----"
    assert "".join(lines[1:-1]) == body and all(len(x) <= 70 for x in lines[1:-1])
    with pytest.raises(PluginError, match="not an OpenSSH private key"):
        ssh.private_key_text("hunter2")


def test_host_name_names_the_host(fake, clock, tmp_path):
    devices = collect(ssh_cfg(tmp_path, ssh_host="10.99.0.1", host_name=" vps1 "))
    host = devices[0]
    assert host.name == "vps1"
    assert host.key == "docker:10.99.0.1"  # the key stays the address: renaming moves nothing


def test_without_host_name_the_host_keeps_dockers_name(fake, clock, tmp_path):
    assert collect(ssh_cfg(tmp_path, host_name=""))[0].name == "docker1"
