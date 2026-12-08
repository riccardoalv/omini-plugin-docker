"""ssh.pull against a real SSH server (asyncssh's, in-process on 127.0.0.1):
key authentication only, the pinned host key, the size cap, the timeout."""

import asyncio
import json
import threading
import warnings
from pathlib import Path

import pytest
from omini_sdk import PluginError

from omini_docker import ssh

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    import asyncssh

FIXTURES = Path(__file__).parent / "fixtures"
BODY = json.dumps({"snapshot": 1}).encode()


class Server:
    """An SSH server in a thread: it answers every command (and records
    it) with ``body``, as a host whose authorized_keys forces a command does."""

    def __init__(self, client_key, body=BODY, delay=0.0):
        self.host_key = asyncssh.generate_private_key("ssh-ed25519")
        self.client_key = client_key
        self.body, self.delay = body, delay
        self.commands, self.auth, self.terminals = [], [], []
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self.start())
        self.ready.set()
        self.loop.run_forever()

    async def start(self):
        server = self

        class Auth(asyncssh.SSHServer):
            def begin_auth(self, username):
                server.auth.append(("begin", username))
                return True

            def password_auth_supported(self):
                server.auth.append(("password?",))
                return True

            def validate_password(self, username, password):
                server.auth.append(("password", password))
                return True  # a server that would let a password in

            def kbdint_auth_supported(self):
                server.auth.append(("kbdint?",))
                return False

        authorized = asyncssh.import_authorized_keys(self.client_key.export_public_key().decode())
        self.acceptor = await asyncssh.listen(
            "127.0.0.1",
            0,
            server_factory=Auth,
            server_host_keys=[self.host_key],
            authorized_client_keys=authorized,
            process_factory=self.process,
            allow_pty=False,
            encoding=None,
        )
        self.port = self.acceptor.sockets[0].getsockname()[1]

    async def process(self, process):
        self.commands.append(process.command)
        self.terminals.append(process.get_terminal_type())
        if self.delay:
            await asyncio.sleep(self.delay)
        process.stdout.write(self.body)
        process.exit(0)

    def __enter__(self):
        self.thread.start()
        self.ready.wait(10)
        return self

    def __exit__(self, *exc):
        self.loop.call_soon_threadsafe(self.acceptor.close)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)

    def host_key_line(self):
        return self.host_key.export_public_key().decode().strip()


@pytest.fixture
def client_key():
    return asyncssh.generate_private_key("ssh-ed25519")


def target(server, client_key, **kw):
    values = {
        "host": "127.0.0.1",
        "port": server.port,
        "user": "omini-snap",
        "key": client_key.export_private_key().decode(),
        "host_key": server.host_key_line(),
        "command": "omini-docker-snapshot",
        "timeout_s": 15,
    } | kw
    return ssh.Target(**values)


def test_pulls_with_the_key_and_the_pinned_host_key(client_key):
    with Server(client_key) as server:
        out = ssh.pull(target(server, client_key))
    assert out == BODY
    assert server.commands == ["omini-docker-snapshot"]
    assert server.terminals == [None]  # no terminal asked for
    # Public key only: the password the server would take is never offered.
    assert not any(a[0] == "password" for a in server.auth)


def test_a_key_pasted_on_one_line_works(client_key):
    with Server(client_key) as server:
        one_line = client_key.export_private_key().decode().replace("\n", "")
        assert ssh.pull(target(server, client_key, key=one_line)) == BODY


def test_another_host_key_is_refused(client_key):
    other = asyncssh.generate_private_key("ssh-ed25519").export_public_key().decode()
    with Server(client_key) as server:
        with pytest.raises(PluginError, match="does not match the pinned one"):
            ssh.pull(target(server, client_key, host_key=other))
        assert server.commands == []


def test_a_host_key_of_another_type_is_refused(client_key):
    # The server has only an ed25519 key; the pin says ECDSA.
    other = asyncssh.generate_private_key("ecdsa-sha2-nistp256").export_public_key().decode()
    with Server(client_key) as server, pytest.raises(PluginError, match="offers no ecdsa"):
        ssh.pull(target(server, client_key, host_key=other))


def test_a_known_hosts_line_pins_too(client_key):
    with Server(client_key) as server:
        line = f"vps1,192.0.2.10 {server.host_key_line()}"
        assert ssh.pull(target(server, client_key, host_key=line)) == BODY


def test_another_client_key_is_refused(client_key):
    stranger = asyncssh.generate_private_key("ssh-ed25519")
    with Server(client_key) as server, pytest.raises(PluginError, match="refused the key"):
        ssh.pull(target(server, client_key, key=stranger.export_private_key().decode()))


def test_output_over_the_cap_is_refused(client_key):
    big = Server(client_key, body=b"x" * 300_000)
    with big as server, pytest.raises(PluginError, match="larger than"):
        ssh.pull(target(server, client_key), cap=200_000)


def test_a_slow_host_times_out(client_key, monkeypatch):
    monkeypatch.setattr(ssh, "CONNECT_TIMEOUT_S", 1.0)
    slow = Server(client_key, delay=5)
    with slow as server, pytest.raises(PluginError, match=r"did not answer within 1 s"):
        ssh.pull(target(server, client_key, timeout_s=1))


def test_nobody_listening(client_key):
    with Server(client_key) as server:
        port = server.port
    t = ssh.Target(
        host="127.0.0.1",
        port=port,
        user="omini-snap",
        key=client_key.export_private_key().decode(),
        host_key=server.host_key_line(),
        command="x",
    )
    with pytest.raises(PluginError, match=r"could not connect|failed"):
        ssh.pull(t)


@pytest.mark.parametrize("fmt", ["openssh", "pkcs8-pem"])
def test_a_key_with_a_passphrase_is_refused(client_key, fmt):
    if fmt == "openssh":  # made by ssh-keygen -N secret (a throwaway key)
        locked = (FIXTURES / "ssh_key_with_passphrase").read_text()
    else:
        locked = client_key.export_private_key(fmt, passphrase="secret").decode()
    with pytest.raises(PluginError, match="has a passphrase"):
        ssh.load_private_key(locked)
