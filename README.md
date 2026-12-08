# omini-plugin-docker

[Omini](https://github.com/riccardoalv/omini) plugin for **Docker**: one host through the **Docker Engine API** over TCP (ideally behind a read-only socket proxy), every Docker environment of a **Portainer** server through its API with an access token, or a host on another site (a VPS) with no Docker API open at all, from a **snapshot read over SSH**. Each running container that can be reached on its own, and each Swarm service that publishes ports, is reported **under the host that runs it**, with what it runs and publishes, so that Omini shows a self-hosted app as **one node: the app its network scan found on that port** (Jellyfin, with its icon and its link), carrying the container or service behind it. Each Docker **network** that has running containers is drawn under its host (driver, subnets, internal or not), with **every running container linked to the networks it is on**: a container on two networks is one node with two links, and one left outside its stack's network shows it. Stopped containers are listed as the host's services.

It reads with `GET` requests only, and never starts, stops, pulls or inspects anything inside a container. Over SSH it runs one command (or reads one file), and nothing else.

Needs **Omini 1.7 or later** (it uses the HTTP client, optional reads and errors of the plugin SDK that ships with it). With **Omini 1.9 or later**, each container and Swarm service is shown as the app the network scan found on its port (with its icon and web link) and Swarm services are read; on 1.7 and 1.8 containers are listed as before. Container networks need an Omini whose SDK has `Device.virtual_network` and `Neighbor.remote_key`; with an older one, containers without an address of their own or published ports stay the host's services.

> **Experimental.** This plugin was built from the official API documentation and tested against answers shaped like the documented ones, not on a real Docker host or Portainer server yet. Reports from real hosts are welcome.

## What it reads

| Data | Used for |
|---|---|
| The host: name, operating system, number of CPUs, installed memory (`/info`) | One device per Docker host |
| Every container: name, image, state, networks, ports (`/containers/json?all=1`) | Container devices, or the host's services |
| Networks: name, driver, internal, subnets, scope (`/networks`) | Which containers have an address of their own (macvlan, ipvlan); the networks drawn under the host |
| A Swarm manager's services: name, stack, image, mode and replicas, published ports (`/services?status=true`) | One device per service that publishes ports |
| Their running tasks (`/tasks`, desired state running) | Running replicas, and the nodes a service published in host mode runs on |
| The swarm's nodes and their addresses (`/nodes`) | The other nodes the routing mesh publishes a service's ports on |

### Which containers are devices

| Container | Reported as |
|---|---|
| Running, with an address on a **macvlan** network | A device keyed by its **MAC**, with its IPv4 and IPv6 addresses, the ports it exposes as services |
| Running, with an address on an **ipvlan** network | A device keyed `docker:<host>:<name>` (ipvlan shares the MAC of the host's interface), with its addresses |
| Running, with **published ports** (`-p 8096:8096`) on a bridge | A device keyed `docker:<host>:<name>`, its published ports as services (`8096/tcp`, "published from container port 8096/tcp"), **without addresses**: its bridge address (`172.17.0.x`) and MAC (`02:42:ac:…`) are private to the host and repeat on every Docker host, so they would merge unrelated containers |
| A **Swarm service** that publishes ports (read from a manager) | A device keyed `docker:<manager>:<service>` (`docker:192.168.1.42:homelab_jellyfin`), its published ports as services; its tasks on the manager are not containers of their own |
| Running on a bridge without published ports, or on the host network, **networks drawn** | A device keyed `docker:<host>:<name>` (`Docker container`, with its image, stack and state), linked to each network it is on, **without addresses** (they are private to the host) |
| Running in another container's network stack (`network_mode: container:<id>`) | The same, linked to its host |
| Running without an address of its own or published ports, **networks not drawn** | A **service of the host** (name, image, running), not a device: it has no address of its own on the network |
| Stopped (exited, created, paused, restarting) | A service of the host, not running |

The host itself is keyed `docker:<address>` (the Engine API has no MAC addresses) and reported at that address, so Omini merges it with the machine its network scan finds there. A host given by name (`http://server1.lan:2375`) is reported at the address its name resolves to (IPv4 first). A socket proxy on `127.0.0.1` is reported at `127.0.0.1`: Omini takes that for the machine it runs on and merges the host with that machine's node (when Omini runs with host networking, as it should). A host on a network Omini does not scan stays a node of its own, with its networks below it. Each container device declares a link to it (a neighbor of protocol `other`), like the Proxmox plugin does for guests:

```json
{"local_port": "lan", "protocol": "other", "remote_name": "docker1", "remote_port": "eth0",
 "remote_ip": "192.168.1.50", "remote_platform": "Docker"}
```

`local_port` is the container's network; `remote_port` is the host's interface behind a macvlan/ipvlan network (`parent`), or its bridge (`docker0`). A Swarm service's `local_port` is `ingress` (the routing mesh) or `host` (published in host mode).

### Container networks

With **Show container networks** on (the default), `/networks` readable and an Omini that has them, each network with at least one running container drawn on it is a device keyed `docker:<host>:net:<name>` (`Docker network`), with `virtual_network`: its `driver` (`bridge`, `overlay`, `macvlan`, `ipvlan`, `host`, `null`), `internal` (its containers reach only each other), `subnets` (IPv4 first) and `scope` (`local`, `swarm`). It hangs from its host on the host's interface for it (`docker0`, `br-<network id>`, a macvlan's `parent`). The default `bridge`, `host` and `none` networks only show up when a container uses them; a network without running containers is not drawn.

Every running container links to each network it is on, naming it by its key (`remote_key`), since every host has a network called `bridge`:

```json
{"local_port": "acme_back", "protocol": "other", "remote_name": "acme_back",
 "remote_key": "docker:192.168.1.50:net:acme_back", "remote_platform": "Docker"}
```

A container with an address of its own links to its networks only (the macvlan network hangs from the host's interface). A container that publishes ports keeps its link to the host (Omini shows it as the app found there, and moves its network links to that app). A container's addresses inside a bridge or overlay network (`172.18.0.x`, `02:42:…`) repeat on every host and are never reported; the network's subnets say the range.

### What Omini shows

Each container device and Swarm service also says what it is (`container`: its name, image without digest, stack (`com.docker.stack.namespace`, or the Compose project), state, replicas and running replicas of a service, the ports it publishes, and for a service the other nodes its ports answer on). Omini matches it with the apps its network scan found **by host and published port**:

| Case | On the map |
|---|---|
| The scan found an app on a published port (Jellyfin on `192.168.1.42:8096`) | That app's node, with its icon and link; its panel shows **Container**: `homelab_jellyfin`, `lscr.io/linuxserver/jellyfin:latest`, running 1/1 replicas, stack `homelab`, published ports. The container is no node of its own |
| A Swarm service through the routing mesh | The same app found on any node of the swarm carries the service |
| Published ports, no app found on them | An app node of its own under the host, with its image's icon when Omini's app catalog knows it (`jc21/nginx-proxy-manager` → Nginx Proxy Manager) and a link to its port |
| An address of its own (macvlan, ipvlan) | A device of its own; its apps come from scanning its address |
| No published ports, networks drawn | A container under each network it is on |
| No published ports, networks not drawn | A service in the host's panel |

A port published on the host's loopback only (`127.0.0.1:3002:3001`) is not one the network reaches: it is listed as a service, not matched with an app.

Container names (not IDs) are used in keys, so a container recreated by `docker compose up` stays the same device. A Docker Swarm task (`stack_web.1.<task id>`, or `stack_agent.<node id>.<task id>` for a global service) is named after its service (`stack_web`, `stack_web.2` for its second replica), since the task id changes on every deploy.

## Install

**Integrations → Add → Docker** (when it is in Omini's plugin catalog), or install it from its address, `https://github.com/riccardoalv/omini-plugin-docker`.

## Docker Engine: a read-only socket proxy

The Docker API has no accounts: whoever reaches it controls the host (`-H tcp://0.0.0.0:2375` gives root on it to the whole network). Do **not** expose the daemon itself. Put a filtering proxy in front of the socket that only allows reads, such as [tecnativa/docker-socket-proxy](https://github.com/Tecnativa/docker-socket-proxy):

```yaml
# docker-compose.yml on the Docker host
services:
  socket-proxy:
    image: tecnativa/docker-socket-proxy
    restart: unless-stopped
    environment:
      CONTAINERS: 1   # list the containers (required)
      NETWORKS: 1     # networks: macvlan/ipvlan containers as devices, the networks drawn
      INFO: 1         # host name, CPUs, memory, operating system
      SERVICES: 1     # a Swarm manager's services and the ports they publish
      TASKS: 1        # where they run, how many replicas are running
      NODES: 1        # the swarm's nodes (the routing mesh's addresses)
      POST: 0         # no changes (the default)
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    ports:
      - "192.168.1.50:2375:2375"   # the host's LAN address only
```

Then use `http://192.168.1.50:2375` as the address. `VERSION` and `PING` are allowed by the proxy by default. With `POST: 0` the proxy refuses every change, whatever else is allowed. Without `NETWORKS`, no network is drawn and containers with their own address are listed as the host's services (only published ports make devices); without `INFO`, the host is named by its address. `SERVICES`, `TASKS` and `NODES` only matter on a Swarm manager (a worker is never asked): without `SERVICES` a service's tasks are the containers of the node they run on, as on a host without Swarm; without `TASKS` a service's running replicas come from its status (Docker 24+) or stay unknown; without `NODES` its ports are matched on the manager only. **Test connection** says which of them the proxy refuses.

A Docker API over TLS (`https://host:2376`) works when it does not ask for a client certificate; client certificates are not supported (yet).

## Portainer: an access token

1. In Portainer, create a user for Omini (**Settings → Users → Add user**) and give it access to the environments to read (**Environments → (environment) → Manage access**, or through a team).
   - **Portainer Business Edition** has a **Read-only user** role: use it.
   - **Portainer Community Edition** has no read-only role: a standard user can change the containers of the environments it has access to. The plugin only reads, but the token could do more; keep it in Omini only.
2. Sign in as that user, then **My account → Access tokens → Add access token**. Copy the token (shown once).
3. In Omini: **Read through** Portainer, the address of Portainer (`https://192.168.1.50:9443`), the token, and optionally one environment ID (else every Docker environment the user sees).

Docker environments (local socket, Portainer agent, Edge agent) are read; Kubernetes and Azure ACI environments and environments Portainer reports down are skipped. An environment reached on a local socket (`unix://`) is the host Portainer runs on; one behind an agent (`tcp://192.168.1.60:9001`) is that agent's address; an Edge agent without an address is keyed by its environment ID (`docker:portainer-environment-<id>`) and named after the environment. One environment failing never fails the others.

## SSH: a snapshot from a remote host

For a Docker host Omini cannot reach on a Docker API: a VPS reached through a WireGuard tunnel, say. The host runs [`contrib/omini-docker-snapshot`](contrib/omini-docker-snapshot) (Python 3 standard library only), which reads the local Docker socket and prints one JSON object:

```json
{"snapshot": 1, "taken_at": "2026-12-07T10:00:00Z", "version": {…}, "info": {…},
 "containers": […], "networks": […]}
```

These are the Engine API's answers to `GET /version`, `/info`, `/containers/json?all=1` and `/networks`, so the plugin reads them exactly as it reads the API: the same devices, keys and links. The script leaves out what Omini does not read: container labels other than `com.docker.compose.project`, `com.docker.stack.namespace`, `com.docker.swarm.service.name` and `com.docker.swarm.task.name`, the containers' commands and mounts (a command line may hold a password), network labels (their options stay: `parent`, the bridge's name), and everything in `/info` but the host's name, system, CPUs, memory and Swarm role (`/info` holds proxy settings, which may hold credentials). It never inspects a container, reads logs or lists images.

Omini connects with a fresh SSH connection per pull, closed afterwards, authenticating with the **private key in the form only** (no password, no keyboard-interactive, no SSH agent, no forwarding of any kind, no terminal), and only to a host whose key is the **pinned host key** (no trust on first use: a host with another key is refused). Between pulls (every **Refresh interval**, 15 minutes by default) the last snapshot is reused from the integration's state folder, so a round every minute does not connect every minute.

### Hardened setup (recommended): a timer writes the file, the key can only read it

Root's timer writes the snapshot every 5 minutes; Omini's key can do nothing but read that file.

1. On the host, install the script and the units:

   ```bash
   install -m 0755 contrib/omini-docker-snapshot /usr/local/bin/
   install -m 0644 contrib/omini-docker-snapshot.service contrib/omini-docker-snapshot.timer /etc/systemd/system/
   systemctl daemon-reload && systemctl enable --now omini-docker-snapshot.timer
   cat /var/lib/omini-snapshot/docker.json | head -c 200   # check it
   ```

   The service runs as root (to read the Docker socket) with no network and nothing writable but `/var/lib/omini-snapshot`; the file it writes (atomically, mode 0644) holds no secrets, and its folder is `root:omini-snap` 0750, so only root and the SSH user read it. Create the user (step 2) before starting the timer.

2. A user for Omini, without a password: `useradd --system --create-home --shell /bin/sh omini-snap` (a shell is needed to run the forced command; the key's options forbid everything else). Make its `~/.ssh` and `authorized_keys` owned by root (`root:omini-snap`, 0750 and 0640), so the user cannot change its own key line.

3. On Omini's side, a key for this host alone: `ssh-keygen -t ed25519 -N '' -C omini@home -f omini-vps1`.

4. In `~omini-snap/.ssh/authorized_keys` on the host, the public key with the command forced and everything else off:

   ```
   restrict,from="10.99.0.2",command="cat /var/lib/omini-snapshot/docker.json" ssh-ed25519 AAAA… omini@home
   ```

   For a second lock, also force the command in `sshd_config`:

   ```
   Match User omini-snap
       ForceCommand /bin/cat /var/lib/omini-snapshot/docker.json
       AllowTcpForwarding no
       X11Forwarding no
       PermitTTY no
   ```

   `restrict` turns off port, agent and X11 forwarding and terminals; `from=` accepts the key only from the address Omini connects from (as the host sees it: through a tunnel, the home router's tunnel address, or Omini's when the tunnel is routed); `command=` makes any command Omini sends run that `cat` instead (Omini's **Remote command** is then ignored).

5. The host key to pin: on the host, `cat /etc/ssh/ssh_host_ed25519_key.pub` (`ssh-ed25519 AAAA… root@vps1`); or, from a machine you trust on the path, `ssh-keyscan -t ed25519 10.99.0.1`. ECDSA and RSA host keys work too; pin the type the host offers.

6. In Omini: **Read through** SSH; **SSH host** the address Omini dials (`10.99.0.1`); **SSH user** `omini-snap`; **SSH private key** the content of `omini-vps1`; **Pinned host key** the line from step 5; optionally **Reached via** (below) and a **Host name** (`vps1`: a VPS often reports its provider's machine ID as its name). **Test connection** pulls once and tells when the snapshot was taken.

### Simple setup: the user runs the script live

Without a timer, the SSH user runs the script itself, so it needs read access to the Docker socket (the `docker` group, which on most hosts is as good as root: prefer the hardened setup). Install the script as in step 1 (without the units), add the user to the `docker` group, and use `authorized_keys` with the command forced to the script:

```
restrict,from="10.99.0.2",command="/usr/local/bin/omini-docker-snapshot" ssh-ed25519 AAAA… omini@home
```

Without `command=`, Omini runs its **Remote command** (`omini-docker-snapshot`, found on the user's `PATH`).

### Reached via: where the host hangs on the map

A VPS is not on any network Omini scans: without more, its node floats apart. Set **Reached via** to the address of your router's end of the tunnel it is reached through (the router's WireGuard address, `10.99.0.2` on `wg-vps1`): the host declares a link to that address (`{"local_port": "tunnel", "protocol": "other", "remote_ip": "10.99.0.2"}`), and Omini hangs it under the router that reports that address, on the interface holding it (on that interface with an Omini after 1.11.1; with 1.11.1 or older, under the router without the port). It works for **Docker Engine** too (an API reached through a tunnel); Portainer ignores it.

The host is keyed `docker:<SSH host>` and reported at that address (`10.99.0.1`, its end of the tunnel), which nothing on the LAN shares; its containers and networks are keyed under it, so two VPSes with the same `bridge` (`172.17.0.0/16`) stay apart.

### When the host stops answering

A failed pull keeps the last snapshot and is tried again a third of the interval later (at least a minute: no reconnecting every round, which fail2ban would punish). After **3 failed pulls in a row** the integration fails with `10.99.0.1 is unreachable over SSH since 2026-12-07 10:00 UTC (3 failed pulls in a row; last: …)`; a snapshot taken more than **3 refresh intervals** ago (the timer stopped, or the host's clock is off) fails it too. Omini then shows the host offline with that message, as for any integration that fails; a pull that works again clears it. Pulls are capped at 20 MB and 90 seconds (connecting and logging in: 10 seconds); a snapshot that is not one (garbled JSON, another format, a value of the wrong type) is refused or the value dropped, never trusted.

## Form fields

| Field | Example | Notes |
|---|---|---|
| Read through | `Docker Engine` | `Docker Engine`, `Portainer` or `SSH` |
| Address | `http://192.168.1.50:2375` / `https://192.168.1.50:9443` | Docker Engine and Portainer. Without a scheme: `http://` and port 2375 for Docker Engine (2376 for `https://`), `https://` and port 9443 for Portainer. `tcp://host:2375` (as in `DOCKER_HOST`) is accepted. IPv6: `http://[fd00::50]:2375` |
| Portainer access token | `ptr_…` | Portainer only. Stored encrypted by Omini, never logged |
| Portainer environment ID | `2` | Portainer only, optional: empty reads every Docker environment |
| Reached via | `10.99.0.2` | Optional, Docker Engine and SSH: the address of your router's end of the tunnel the host is reached through; the host hangs under that router's interface |
| Host name | `vps1` | Optional, Docker Engine and SSH: the host's name on the map instead of Docker's; ignored for a host at `127.0.0.1` (Omini recognizes its own machine by Docker's name) |
| SSH host (SSH) | `10.99.0.1` | The address (or name) Omini dials; the host is reported at it |
| SSH port (SSH) | `22` | |
| SSH user (SSH) | `omini-snap` | |
| SSH private key (SSH) | `-----BEGIN OPENSSH PRIVATE KEY-----…` | Without a passphrase, pasted whole (a paste that lost its line breaks is fine). Stored encrypted by Omini, never logged |
| Pinned host key (SSH) | `ssh-ed25519 AAAA…` | Required: a public key or a `known_hosts` line; `ssh-ed25519`, `ecdsa-sha2-nistp256/384/521` or `ssh-rsa` |
| Remote command (SSH) | `omini-docker-snapshot` | Ignored when `authorized_keys` forces a command |
| Refresh interval, minutes (SSH) | `15` | 1 to 1440 |
| Show container networks | on | Draws the networks with running containers and links every running container to its networks; off, only containers reachable on their own are drawn |
| Verify the TLS certificate (Advanced) | off | Portainer uses a self-signed certificate by default |
| Timeout, seconds (Advanced) | `15` | How long to wait for each answer (5 to 120); over SSH, for the command's output after the 10 seconds of connecting. A refused connection or a busy API (429, 503) is asked again, twice, with a pause; a read that timed out, once |

## How it works

Every request is a `GET`. Hosts and containers are reported with the vendor `Docker`. A section the API refuses (403) or does not have (404), or that answers another error, is skipped and logged, never failing the collection, except the container list; **Test connection** lists what a refusal needs (a socket proxy section, or a Portainer user's access to an environment). Docker Engine: to the address itself, unversioned (the daemon answers with its own API version). Portainer: to `<address>/api/…` with the header `X-API-Key: <token>`, and the Engine API of each environment through Portainer's proxy, `/api/endpoints/{id}/docker/…`.

| Endpoint | Socket proxy section | Read for |
|---|---|---|
| [`/version`](https://docs.docker.com/reference/api/engine/version/v1.47/#tag/System/operation/SystemVersion) | `VERSION` (on by default) | The connection test: checks it is a Docker API |
| [`/info`](https://docs.docker.com/reference/api/engine/version/v1.47/#tag/System/operation/SystemInfo) | `INFO` | `Name`, `OperatingSystem`, `NCPU`, `MemTotal` |
| [`/containers/json?all=1`](https://docs.docker.com/reference/api/engine/version/v1.47/#tag/Container/operation/ContainerList) | `CONTAINERS` | `Names`, `Image`, `State`, `Ports`, `HostConfig.NetworkMode`, `NetworkSettings.Networks` (`IPAddress`, `IPPrefixLen`, `GlobalIPv6Address`, `GlobalIPv6PrefixLen`, `MacAddress`) |
| [`/networks`](https://docs.docker.com/reference/api/engine/version/v1.47/#tag/Network/operation/NetworkList) | `NETWORKS` | `Name`, `Id`, `Driver`, `Internal`, `Scope`, `IPAM.Config[].Subnet`, `Options.parent`, `Options["com.docker.network.bridge.name"]` |
| [`/services?status=true`](https://docs.docker.com/reference/api/engine/version/v1.47/#tag/Service/operation/ServiceList) | `SERVICES` | A manager only (`/info` `Swarm.ControlAvailable`): `ID`, `Spec.Name`, `Spec.Labels["com.docker.stack.namespace"]`, `Spec.TaskTemplate.ContainerSpec.Image`, `Spec.Mode` (`Replicated.Replicas`, `Global`), `Endpoint.Ports` (`PublishedPort`, `TargetPort`, `Protocol`, `PublishMode`), `ServiceStatus` (`RunningTasks`, `DesiredTasks`) |
| [`/tasks?filters={"desired-state":["running"]}`](https://docs.docker.com/reference/api/engine/version/v1.47/#tag/Task/operation/TaskList) | `TASKS` | `ServiceID`, `NodeID`, `Status.State` |
| [`/nodes`](https://docs.docker.com/reference/api/engine/version/v1.47/#tag/Node/operation/NodeList) | `NODES` | `ID`, `Status.State`, `Status.Addr` (a manager's `0.0.0.0`: `ManagerStatus.Addr`) |
| [Portainer `/api/system/status`](https://app.swaggerhub.com/apis/portainer/portainer-ce/) (or `/api/status`) | | Portainer's version, for the connection test |
| [Portainer `/api/endpoints`](https://app.swaggerhub.com/apis/portainer/portainer-ce/) | | Environments: `Id`, `Name`, `Type` (1, 2, 4: Docker), `URL`, `Status` (2: down) |
| Portainer `/api/endpoints/{id}/docker/…` | | The Engine endpoints above, for each environment |

IPv6 is first-class: a container's global and ULA IPv6 addresses are reported next to its IPv4 (link-local stays out), in their short form; an IPv6 Docker host (`http://[fd00::50]:2375`) is keyed and linked by its IPv6 address.

## Known limitations

- **No MAC address for the Docker host**: the Engine API has none. The host is keyed by its address and merged by it with what the network scan finds there.
- **No host storage, CPU or memory use**: `/system/df` computes the size of every image and volume (slow on a large host) and is not read; the API has no live CPU or memory figures for the host (per-container stats are a slow, per-container stream). They are left empty, never estimated.
- **No container uptimes or health**: they are not in the container list (`Status` is a sentence, "Up 3 days (healthy)", not a value), and inspecting each container is one more request per container.
- **ipvlan containers** have no MAC of their own; the network scan sees their addresses with the host's MAC.
- **Kubernetes** is not read.
- **Only the lists are read**: a network's or a container's inspect (`/networks/{id}`, `/containers/{id}/json`) is never asked, so a proxy that allows only the lists works. A container's aliases and its addresses inside a network are not shown.
- **A Swarm service that publishes ports** has no links to its overlay networks (it is read from the manager's service list); its tasks without published ports, and other services' tasks, link to theirs.
- **Swarm services** are read from a manager only; a worker's tasks show up as the containers of the node they run on. Two managers added to Omini report each service twice; Omini shows each app once.
- **Device.container** comes with the Omini release after 1.8.1: with an older one the plugin reads no Swarm services and reports as before.
- **Client TLS certificates** for the Docker API are not supported.
- **Over SSH, no Swarm services**: a snapshot has no `/services`, `/tasks` or `/nodes`, so a manager read over SSH shows its tasks as the containers of the host, as on a host without Swarm.
- **Over SSH, the snapshot's age** is judged by its `taken_at` against Omini's clock: a host whose clock is off by more than 3 refresh intervals is reported unreachable.

### Not verified on hardware

- That `tecnativa/docker-socket-proxy` answers `403` for a section it does not allow (as its documentation says), which the plugin reports as the section to turn on.
- That Portainer's agent environments report their agent's address in `URL` (`tcp://host:9001`), and that Edge agents in asynchronous mode refuse the Docker proxy (they are then skipped with a log line, not failed).
- That `/api/system/status` stays readable without a token (it is documented as public).
- Swarm services, tasks and nodes were tested against answers shaped like the API docs and like the maintainer's swarm, not through a socket proxy or Portainer's agent yet.
- That a macvlan container's `MacAddress` is filled in the container list on Docker 26+ (it moved in the API: the plugin reads the per-network one).

## Development

The plugin uses [uv](https://docs.astral.sh/uv/) and expects the Omini repository next to it (the SDK is in `../omini/sdk/python`):

```bash
uv run pytest          # tests, against answers shaped like the API docs (tests/fixtures)
uv run ruff check .    # lint
uv run ruff format .   # format
```

Run it from a local Omini without installing it: `OMINI_PLUGIN_DIRS=../omini-plugin-docker make run` in the Omini repository; every collection uses the current code.

## License

MIT
