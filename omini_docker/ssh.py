"""One pull of a Docker snapshot over SSH: a fresh connection, the key given
in the form and nothing else (no password, no keyboard-interactive, no
agent, no forwarding, no terminal), the host key pinned in the form, one
command, its standard output read up to a size cap, the connection closed.

The server may force its own command (``command="cat …"`` in
authorized_keys, the hardened setup): what it prints is read the same way.
Nothing here is built from what the server sends."""

from __future__ import annotations

import asyncio
import re
import warnings
from dataclasses import dataclass, field
from typing import Any

from omini_sdk import PluginError

# Limits of one pull.
CONNECT_TIMEOUT_S = 10.0  # TCP connect, key exchange and login
MAX_PULL_S = 90.0  # the whole pull, below the plugin's own 120 s
MAX_SNAPSHOT_BYTES = 20 * 1024 * 1024
READ_CHUNK = 64 * 1024

# Host key types accepted in the pinned key (a known_hosts line or a public key).
HOST_KEY_TYPES = (
    "ssh-ed25519",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "ssh-rsa",
)

PEM = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----(.*?)-----END \1-----", re.S)
PEM_WIDTH = 70


class SshError(PluginError):
    """A pull that failed: out of reach, refused, or the wrong host."""


@dataclass(frozen=True)
class Target:
    host: str
    port: int
    user: str
    key: str = field(repr=False)  # the private key, OpenSSH or PEM text
    host_key: str  # the pinned host key line
    command: str
    timeout_s: float = 30.0  # the whole pull


def asyncssh() -> Any:
    """asyncssh, imported only for the SSH source (cryptography warns about
    DSA on import: that is not the user's concern)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import asyncssh as lib
    return lib


def private_key_text(value: str) -> str:
    """The pasted private key as a PEM block. A one-line form field drops the
    line breaks ("-----BEGIN OPENSSH PRIVATE KEY-----b3Blbn…-----END …"):
    they are put back."""
    text = value.replace("\\n", "\n").replace("\r", "").strip()
    m = PEM.search(text)
    if not m:
        raise PluginError(
            "the private key is not an OpenSSH private key "
            "(it starts with -----BEGIN OPENSSH PRIVATE KEY-----)"
        )
    label, body = m.group(1), re.sub(r"\s+", "", m.group(2))
    if ":" in m.group(2):  # an old PEM key with a passphrase (Proc-Type: …)
        raise PluginError("the private key has a passphrase: give one without")
    lines = [body[i : i + PEM_WIDTH] for i in range(0, len(body), PEM_WIDTH)]
    return "\n".join([f"-----BEGIN {label}-----", *lines, f"-----END {label}-----", ""])


def load_private_key(value: str) -> Any:
    lib = asyncssh()
    try:
        return lib.import_private_key(private_key_text(value))
    except lib.KeyEncryptionError as e:
        raise PluginError("the private key has a passphrase: give one without") from e
    except lib.KeyImportError as e:
        if "passphrase" in str(e).lower() or "encrypt" in str(e).lower():
            raise PluginError("the private key has a passphrase: give one without") from e
        raise PluginError(f"the private key could not be read: {e}") from e


def host_key_line(value: str) -> str:
    """The pinned host key as "<type> <base64>": a known_hosts line
    ("vps1,192.0.2.10 ssh-ed25519 AAAA… comment") or a public key
    ("ssh-ed25519 AAAA…"). Hashed and marker lines are refused."""
    words = value.strip().split()
    for i, word in enumerate(words[:3]):
        if word in HOST_KEY_TYPES and i + 1 < len(words):
            if i and words[0].startswith("@"):  # @cert-authority, @revoked
                break
            return f"{word} {words[i + 1]}"
    raise PluginError(
        "the pinned host key must be a line like 'ssh-ed25519 AAAA…' (from ssh-keyscan "
        "or /etc/ssh/ssh_host_ed25519_key.pub on the host); "
        f"types: {', '.join(HOST_KEY_TYPES)}"
    )


def load_host_key(value: str) -> Any:
    if not value.strip():
        raise PluginError(
            "the host key is required: Omini connects only to the host whose key is pinned "
            "(run ssh-keyscan -t ed25519 <host> from a trusted machine, "
            "or read /etc/ssh/ssh_host_ed25519_key.pub on the host)"
        )
    lib = asyncssh()
    try:
        return lib.import_public_key(host_key_line(value))
    except lib.KeyImportError as e:
        raise PluginError(f"the pinned host key could not be read: {e}") from e


def connect_options(target: Target) -> dict[str, Any]:
    """Public key authentication with the given key only, the pinned host key
    only; nothing read from ~/.ssh or an agent; nothing forwarded."""
    return {
        "host": target.host,
        "port": target.port,
        "username": target.user,
        "client_keys": [load_private_key(target.key)],
        "known_hosts": ([load_host_key(target.host_key)], [], []),
        "config": None,
        "agent_path": None,
        "agent_forwarding": False,
        "x11_forwarding": False,
        "password": None,
        "password_auth": False,
        "kbdint_auth": False,
        "host_based_auth": False,
        "gss_auth": False,
        "gss_kex": False,
        "preferred_auth": "publickey",
        "connect_timeout": CONNECT_TIMEOUT_S,
        "login_timeout": CONNECT_TIMEOUT_S,
        "keepalive_interval": 0,
    }


async def read_capped(stream: Any, cap: int) -> bytes:
    data = bytearray()
    while True:
        chunk = await stream.read(READ_CHUNK)
        if not chunk:
            return bytes(data)
        data += chunk
        if len(data) > cap:
            raise SshError(f"the snapshot is larger than {cap // (1024 * 1024)} MB: refused")


async def run(target: Target, cap: int) -> bytes:
    lib = asyncssh()
    options = connect_options(target)
    async with lib.connect(**options) as conn:
        process = await conn.create_process(
            target.command,
            encoding=None,
            stdin=lib.DEVNULL,
            stderr=lib.DEVNULL,
            request_pty=False,
        )
        try:
            out = await read_capped(process.stdout, cap)
            done = await process.wait()
        finally:
            process.close()
        status = done.exit_status
        if status not in (0, None):
            raise SshError(f"the command on {target.host} exited with status {status}")
        return out


def pull(target: Target, cap: int = MAX_SNAPSHOT_BYTES) -> bytes:
    """Connects, runs the command (or the one the server forces), returns its
    standard output, and closes the connection."""
    lib = asyncssh()
    where = f"{target.user}@{target.host}:{target.port}"
    total = min(max(target.timeout_s, CONNECT_TIMEOUT_S), MAX_PULL_S)
    try:
        return asyncio.run(asyncio.wait_for(run(target, cap), total))
    except (SshError, PluginError):
        raise
    except lib.HostKeyNotVerifiable as e:
        raise SshError(
            f"the host key of {target.host} does not match the pinned one: refused "
            "(if the host was reinstalled, pin its new key)"
        ) from e
    except lib.KeyExchangeFailed as e:
        if "host key" not in str(e.reason).lower():
            raise SshError(f"SSH to {where} failed: {e.reason}") from e
        kind = host_key_line(target.host_key).split()[0]
        raise SshError(
            f"{target.host} offers no {kind} host key, the type pinned: refused "
            "(pin the key of the type the host has, e.g. its ssh-ed25519 key)"
        ) from e
    except lib.PermissionDenied as e:
        raise SshError(f"{where} refused the key (check authorized_keys and the user)") from e
    except (asyncio.TimeoutError, TimeoutError) as e:
        raise SshError(f"{where} did not answer within {total:.0f} s") from e
    except lib.Error as e:
        raise SshError(f"SSH to {where} failed: {e.reason or type(e).__name__}") from e
    except OSError as e:
        raise SshError(f"could not connect to {where}: {e.strerror or e}") from e


__all__ = [
    "CONNECT_TIMEOUT_S",
    "HOST_KEY_TYPES",
    "MAX_SNAPSHOT_BYTES",
    "SshError",
    "Target",
    "host_key_line",
    "private_key_text",
    "pull",
]
