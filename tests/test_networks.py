"""Container networks: each network with running containers is a device under
its host, and every running container links to the networks it is on."""

import json
from pathlib import Path

import pytest

from omini_docker.collect import collect
from omini_docker.collect import test as connection_test
from omini_docker.networks import SUPPORTED

pytestmark = pytest.mark.skipif(not SUPPORTED, reason="the SDK has no container networks")

ACME = Path(__file__).parent / "fixtures" / "networks"
HOST = "192.168.1.50"


@pytest.fixture
def acme(docker):
    """docker1 runs the acme stack: a proxy that publishes 8080 on the front
    network, an app on front and back (internal), a database on back, a cache
    left on the default bridge, a VPN client with its own LAN address
    (macvlan), a downloader that shares the VPN client's network stack, and a
    stopped migration job. acme_spare, host and none have no containers."""
    docker.engine["/containers/json"] = json.loads((ACME / "containers.json").read_text())
    docker.engine["/networks"] = json.loads((ACME / "networks.json").read_text())
    return docker


def devices_of(cfg):
    return {d.key: d for d in collect(cfg)}


def key(name):
    return f"docker:{HOST}:{name}"


def links(device):
    return sorted((nb.local_port, nb.remote_key) for nb in device.neighbors)


def test_networks_with_running_containers_are_drawn(acme, net_cfg):
    devices = devices_of(net_cfg)
    nets = sorted(k for k, d in devices.items() if d.virtual_network is not None)
    # acme_spare, host and none: no container. bridge: the cache is on it.
    assert nets == [key("net:acme_back"), key("net:acme_front"), key("net:bridge"), key("net:lan")]


def test_a_network_says_its_driver_subnets_and_whether_it_is_internal(acme, net_cfg):
    devices = devices_of(net_cfg)
    back, front = devices[key("net:acme_back")], devices[key("net:acme_front")]
    assert (back.name, back.vendor, back.model) == ("acme_back", "Docker", "Docker network")
    assert back.role is None  # no switch: a network inside the host
    vn = back.virtual_network
    assert (vn.driver, vn.internal, vn.subnets, vn.scope) == (
        "bridge",
        True,
        ["172.21.0.0/16"],
        "local",
    )
    # IPv4 first, IPv6 in its short form.
    assert front.virtual_network.subnets == ["172.20.0.0/16", "fd00:ac:0:1::/64"]
    assert front.virtual_network.internal is False


def test_a_network_hangs_under_its_host_on_its_bridge(acme, net_cfg):
    devices = devices_of(net_cfg)
    [nb] = devices[key("net:acme_back")].neighbors
    assert (nb.protocol, nb.remote_key, nb.remote_name, nb.remote_ip) == (
        "other",
        f"docker:{HOST}",
        "docker1",
        HOST,
    )
    assert nb.remote_platform == "Docker"
    assert nb.remote_port == "br-9f8e7d6c5b4a"  # Docker's name for a user-defined bridge
    assert devices[key("net:bridge")].neighbors[0].remote_port == "docker0"
    assert devices[key("net:lan")].neighbors[0].remote_port == "eth0"  # macvlan's parent


def test_a_container_on_two_networks_is_one_device_with_two_links(acme, net_cfg):
    app = devices_of(net_cfg)[key("acme-app-1")]
    assert links(app) == [
        ("acme_back", key("net:acme_back")),
        ("acme_front", key("net:acme_front")),
    ]
    assert app.role == "server" and app.model == "Docker container"
    c = app.container
    assert (c.name, c.image, c.stack, c.state, c.ports) == (
        "acme-app-1",
        "registry.example/acme/app:2.1",
        "acme",
        "running",
        None,
    )
    # Its addresses on the networks are private to the host: never reported.
    assert app.ips is None and app.macs is None and app.interfaces is None and app.host is None


def test_a_container_outside_its_stack_network_shows_it(acme, net_cfg):
    cache = devices_of(net_cfg)[key("acme-cache-1")]
    assert cache.container.stack == "acme"
    assert links(cache) == [("bridge", key("net:bridge"))]


def test_a_published_container_keeps_its_host_and_its_networks(acme, net_cfg):
    proxy = devices_of(net_cfg)[key("acme-proxy-1")]
    [port] = proxy.container.ports
    assert (port.port, port.protocol, port.target_port) == (8080, "tcp", 80)
    host, *nets = proxy.neighbors
    # Its ports are on its host: Omini shows it as the app found there.
    assert (host.remote_key, host.remote_ip, host.local_port, host.remote_port) == (
        f"docker:{HOST}",
        HOST,
        "acme_front",
        "br-0a1b2c3d4e5f",
    )
    assert [(n.local_port, n.remote_key) for n in nets] == [("acme_front", key("net:acme_front"))]


def test_a_port_published_on_loopback_only_makes_no_host_link(acme, net_cfg):
    admin = devices_of(net_cfg)[key("acme-admin-1")]
    assert links(admin) == [("acme_back", key("net:acme_back"))]
    assert admin.container.ports is None  # nothing on the network reaches it
    assert [s.name for s in admin.services] == ["8081/tcp"]


def test_a_container_with_its_own_address_hangs_from_its_network(acme, net_cfg):
    vpn = devices_of(net_cfg)["02:42:c0:a8:01:46"]
    assert vpn.ips == ["192.168.1.70"]
    assert links(vpn) == [("lan", key("net:lan"))]


def test_a_container_sharing_another_network_stack_hangs_from_its_host(acme, net_cfg):
    dl = devices_of(net_cfg)[key("downloader")]
    [nb] = dl.neighbors
    assert (nb.local_port, nb.remote_key) == ("container", f"docker:{HOST}")


def test_stopped_containers_stay_the_host_services(acme, net_cfg):
    devices = devices_of(net_cfg)
    host = devices[f"docker:{HOST}"]
    assert [(s.name, s.running) for s in host.services] == [("acme-migrate-1", False)]
    assert key("acme-migrate-1") not in devices


def test_every_link_points_at_a_device_reported(acme, net_cfg):
    devices = devices_of(net_cfg)
    for d in devices.values():
        for nb in d.neighbors or []:
            assert nb.remote_key in devices, (d.key, nb.remote_key)


def test_off_without_the_networks_section(acme, net_cfg):
    acme.errors["/networks"] = 403  # a socket proxy without NETWORKS=1
    devices = devices_of(net_cfg)
    assert all(d.virtual_network is None for d in devices.values())
    # As before networks: a port published on loopback still makes a device.
    assert sorted(devices) == [f"docker:{HOST}", key("acme-admin-1"), key("acme-proxy-1")]


def test_off_by_default(acme):
    from omini_sdk import Config

    devices = devices_of(Config({"source": "Docker Engine", "url": f"http://{HOST}:2375"}))
    assert all(d.virtual_network is None for d in devices.values())
    assert key("acme-db-1") not in devices  # the host's service, as before
    assert all(nb.remote_key is None for d in devices.values() for nb in d.neighbors or [])


def test_the_manifest_leaves_it_off():
    manifest = (Path(__file__).parent.parent / "plugin.yaml").read_text()
    field = manifest.split("\n  - key: networks\n", 1)[1].split("\n  - key: ", 1)[0]
    assert "default: false" in field


def test_off_when_the_field_says_so(acme, net_cfg):
    net_cfg["networks"] = False
    devices = devices_of(net_cfg)
    assert all(d.virtual_network is None for d in devices.values())
    assert "02:42:c0:a8:01:46" in devices and key("acme-db-1") not in devices
    assert all(nb.remote_key is None for d in devices.values() for nb in d.neighbors or [])


def test_only_the_list_endpoints_are_read(acme, net_cfg):
    collect(net_cfg)
    connection_test(net_cfg)
    # A read-only socket proxy that allows CONTAINERS and NETWORKS lists only
    # (no inspect of a container or a network) is enough.
    assert set(acme.calls) == {"/info", "/containers/json", "/networks", "/version"}
    assert acme.methods == {"GET"}


def test_connection_test_counts_the_networks(acme, net_cfg):
    assert connection_test(net_cfg) == (
        "Connected to Docker Engine 27.3.1: 7 running containers (2 reachable on their own)"
        " on 4 networks"
    )
