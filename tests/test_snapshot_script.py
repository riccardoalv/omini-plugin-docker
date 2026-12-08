"""contrib/omini-docker-snapshot, run against a fake Docker socket that
answers from the fixtures: what it asks, what it keeps, how it writes."""

import json
import os
import socketserver
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from omini_docker import snapshot as snap

ROOT = Path(__file__).parent.parent
SCRIPT = ROOT / "contrib" / "omini-docker-snapshot"
FIXTURES = Path(__file__).parent / "fixtures"


def answers():
    def read(name):
        return json.loads((FIXTURES / name).read_text())

    containers = read("containers__json.json")
    containers[0]["Labels"] = {
        "com.docker.compose.project": "acme",
        "com.docker.compose.service": "web",
        "traefik.http.routers.web.rule": "Host(`web.acme.example`)",
    }
    containers[0]["Command"] = "/entrypoint --password=hunter2"
    networks = read("networks.json")
    networks[0]["Labels"] = {"com.docker.compose.network": "back"}
    networks[0]["Options"] = dict(networks[0].get("Options") or {}, **{"encryption.key": "s3cret"})
    networks[0]["Peers"] = [{"Name": "node-b", "IP": "192.0.2.7"}]
    containers[1]["HostConfig"] = "unexpected"
    info = read("info.json") | {"HttpProxy": "http://user:pw@proxy.acme.example:3128"}
    return {
        "/version": read("version.json"),
        "/info": info,
        "/containers/json": containers,
        "/networks": networks,
    }


class FakeDocker(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path):
        self.answers, self.asked = answers(), []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(h):
                self.asked.append(h.path)
                body = self.answers.get(h.path.split("?", 1)[0])
                data = json.dumps(body if body is not None else {"message": "no"}).encode()
                h.send_response(200 if body is not None else 404)
                h.send_header("Content-Type", "application/json")
                h.send_header("Content-Length", str(len(data)))
                h.end_headers()
                h.wfile.write(data)

            def address_string(h):
                return "docker.sock"

            def log_message(h, *args):
                pass

        super().__init__(str(path), Handler)


@pytest.fixture
def docker_sock():
    # A short path: a Unix socket's path is limited to about 100 bytes.
    import tempfile

    folder = tempfile.mkdtemp(prefix="dk")
    path = Path(folder) / "d.sock"
    server = FakeDocker(path)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server, path
    server.shutdown()
    server.server_close()
    path.unlink(missing_ok=True)
    os.rmdir(folder)


def run(*args):
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *args],
        capture_output=True,
        timeout=30,
        check=False,
    )


def test_prints_a_snapshot_the_plugin_reads(docker_sock):
    server, path = docker_sock
    r = run("--socket", str(path))
    assert r.returncode == 0, r.stderr
    body = json.loads(r.stdout)
    assert body["snapshot"] == 1 and body["taken_at"].endswith("Z")
    assert sorted(server.asked) == sorted(
        ["/version", "/info", "/containers/json?all=1", "/networks"]
    )  # lists only: never inspect, logs or images
    data = snap.parse(r.stdout)  # what the plugin accepts
    assert len(data["containers"]) == len(server.answers["/containers/json"])


def test_keeps_only_what_omini_reads(docker_sock):
    _, path = docker_sock
    body = json.loads(run("--socket", str(path)).stdout)
    first = body["containers"][0]
    assert first["Labels"] == {"com.docker.compose.project": "acme"}
    assert "Command" not in first and "Mounts" not in first
    assert set(first["HostConfig"]) <= {"NetworkMode"}
    assert first["NetworkSettings"]["Networks"]  # addresses kept
    assert all("Labels" not in n for n in body["networks"])
    assert any(n.get("Options") for n in body["networks"])  # parent, bridge name kept
    assert "HttpProxy" not in body["info"]
    # networks: an allowlist, not a denylist
    assert all("Peers" not in n for n in body["networks"])
    assert all("encryption.key" not in n.get("Options", {}) for n in body["networks"])
    assert body["containers"][1]["HostConfig"] == {}
    assert body["info"]["Name"] and body["info"]["NCPU"]


def test_writes_atomically_for_everyone_to_read(docker_sock, tmp_path):
    _, path = docker_sock
    out = tmp_path / "docker.json"
    out.write_text("old")
    r = run("--socket", str(path), "--write", str(out))
    assert r.returncode == 0, r.stderr
    assert r.stdout == b""
    assert stat.S_IMODE(out.stat().st_mode) == 0o644
    assert json.loads(out.read_text())["snapshot"] == 1
    assert [p.name for p in tmp_path.iterdir()] == ["docker.json"]  # no temporary left


def test_docker_out_of_reach_fails_without_writing(tmp_path):
    out = tmp_path / "docker.json"
    r = run("--socket", str(tmp_path / "none.sock"), "--write", str(out))
    assert r.returncode != 0
    assert b"cannot read Docker" in r.stderr
    assert not out.exists()


def test_the_script_is_standard_library_only():
    imports = {
        line.split()[1].split(".")[0]
        for line in SCRIPT.read_text().splitlines()
        if line.startswith(("import ", "from "))
    }
    assert imports <= set(sys.stdlib_module_names)
