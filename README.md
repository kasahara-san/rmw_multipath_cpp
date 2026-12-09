# rmw_multipath_cpp

English | [日本語](README.ja.md)

`rmw_multipath_cpp` is a ROS 2 Humble RMW based on `rmw_zenoh_cpp`. It keeps application code unchanged while applying an explicit WAN policy and using multiple IP paths through existing MPTCP and MPQUIC implementations.

The implementation is application independent. Robot names, ROS namespaces, interface names, addresses, and application policies live in one JSON5 file per PC. This repository is self-contained: it fetches and builds its pinned dependencies (rmw_zenoh, a private Zenoh SDK) itself.

## What it provides

- A real ROS 2 RMW implementation identifier: `rmw_multipath_cpp`.
- Topic, Service, and Action policy rules with direction and allow/deny decisions.
- Communication classes with priority, reliability intent, rate and bandwidth limits, queue size, timeout, and transport selection.
- Separate WAN flows per communication class instead of one shared TCP stream.
- MPTCP through OpenMPTCProuter and MPQUIC through MQVPN/XQUIC.
- Automatic discovery, admission, loss, and recovery of enrolled Ethernet, Wi-Fi, cellular, and routed IP paths.
- A privileged network service separated from unprivileged ROS processes.
- Freshness-aware Router, VPN, path, and ROS observations.
- A schema-v3 configuration that rejects unsupported or unsafe combinations.

MPTCP is a reliable byte stream even when a ROS publisher uses Best Effort QoS. MPQUIC can preserve the distinction using QUIC streams and datagrams when the installed backend supports them. The validator and capability data report such differences rather than silently changing ROS QoS.

## Architecture

There are two diagrams. The first shows the path ROS data takes. The second shows what sets up and maintains that path.

### Data path

```mermaid
flowchart LR
  subgraph ROBOT["Robot PC (OMR Router side)"]
    RA["ROS 2 nodes<br/>rmw_multipath_cpp"]
    RZ["Zenoh Router<br/>allow/deny, priority, classes"]
    subgraph RVM["OMR Router (QEMU VM)"]
      RSS["Shadowsocks (sslocal)<br/>MPTCP"]
      RMQ["MQVPN client<br/>MPQUIC"]
    end
    RA <-->|"Unix socket"| RZ
    RZ <-->|"history :28001"| RSS
    RZ <-->|"command :28000<br/>state :28002"| RMQ
  end
  subgraph LINKS["Physical links (now Wi-Fi x2; planned wired x2 + Rajant)"]
    L1["link 1"]
    L2["link 2"]
  end
  subgraph CONTROL["Control PC (OMR Server side)"]
    subgraph CNS["OMR Server (nspawn container)"]
      CSS["Shadowsocks (ssserver)<br/>MPTCP"]
      CMQ["MQVPN server<br/>MPQUIC"]
    end
    CZ["Zenoh Router<br/>allow/deny, delivery"]
    CA["ROS 2 nodes<br/>rmw_multipath_cpp"]
    CSS <--> CZ
    CMQ <--> CZ
    CZ <-->|"Unix socket"| CA
  end
  RSS & RMQ <--> LINKS
  LINKS <--> CSS & CMQ
```

The work is split into two stages.

- **The Zenoh Router decides what is sent and by which transport.** It sorts ROS traffic into classes and gives each class a port, a priority, a DSCP value, and MPTCP or MPQUIC. Traffic that no rule allows stops here and never leaves the PC.
- **OMR decides which physical link carries each packet.** The kernel scheduler (default) spreads MPTCP, and the MQVPN scheduler (wlb) spreads MPQUIC, across the links.

| Class | Carries | Port | Transport | Priority / DSCP |
|---|---|---|---|---|
| command | Services and Actions | 28000 | MPQUIC | 1 / 46 (EF) |
| history | history Topics (reliable) | 28001 | MPTCP | 1 / 46 (EF) |
| state | state Topics (best effort) | 28002 | MPQUIC | 3 / 26 (AF31) |

### Configuration and management

```mermaid
flowchart TB
  CFG["config/node.json5<br/>the only file a user writes"]
  CFG -->|"generated when the Router starts"| ZR["Zenoh Router settings<br/>allow rules, priorities, class ports"]
  CFG -->|"generated when the Router starts"| RS["RMW settings<br/>domain mapping, Router connection"]
  CFG -->|"sudo ./multipath omr"| ROOT["root settings<br/>/etc/rmw-multipath"]
  ZR -->|"class, port, DSCP, transport"| AG["OMR agent (root)"]
  ROOT --> NM["network services (root)<br/>NIC detection, addressing, peer authentication, path registration"]
  AG --> OMR["OMR / MQVPN / Shadowsocks"]
  NM --> OMR
```

This path carries no ROS messages. It prepares the links and tunnels and rebuilds them when they fail. ROS processes run without root; they can send the OMR agent only fixed-format requests (class, port, DSCP, transport).

Local ROS traffic remains local unless a rule permits WAN transfer. An Action rule expands to SendGoal, CancelGoal, GetResult, Feedback, and Status traffic. Users do not have to list hidden Action endpoints.

## Supported environment

The maintained build targets Ubuntu 22.04 and ROS 2 Humble. The current repository contains x86_64 physical validation evidence and earlier aarch64 build evidence. Rebuilding and validating on each target machine remains required because kernel, OpenMPTCProuter, MQVPN, and NIC capabilities differ.

The normal data plane supports `mptcp` and `mpquic`.

## Getting started

It is used like rmw_zenoh. A single PC needs no configuration file. To connect PCs through OpenMPTCProuter (OMR), follow steps 1 to 5. The only file you edit is `config/node.json5`; OMR itself, certificates, keys and passwords are created by `sudo ./multipath omr`.

| Machine | Name in this repository | OMR role |
|---|---|---|
| Operator side | control PC (`node.role: server`) | OMR Server (systemd-nspawn container, one MQVPN server per robot) |
| Robot side | robot PC (`node.role: router`) | OMR Router (official OpenMPTCProuter image as a QEMU VM) |

**1. Prerequisites (once)**

Install ROS 2 Humble (`/opt/ros/humble`). The commands below install everything else:

- `./multipath setup` and `./multipath pair add` install the missing Ubuntu packages with `sudo apt-get install` (asking for your password); `omr` and `omr-router` check again for their role. When a requirement cannot be met they stop with an `ERROR` that names it.
- The packages, for reference: every PC `ros-humble-zenoh-cpp-vendor python3-colcon-common-extensions python3-json5 patchelf build-essential cmake git openssh-client`; control PC `libevent-dev debootstrap systemd-container avahi-autoipd`; robot PC `qemu-system-x86 qemu-utils netcat-openbsd avahi-autoipd openssh-server`.

- The first build downloads rmw_zenoh, Zenoh and a Rust toolchain into `.deps/` (Internet access and about 6 GB of disk). The first `omr` also downloads the official OpenMPTCProuter image (checked against a pinned SHA-256) and Debian for the server container.
- Prepare one NIC per data path. The default `omr.interfaces: "auto"` uses every one of them, IPv4 link-local assigns the addresses, and `omr` sets `ipv4.never-default` on them. See [Preparing data paths](#preparing-data-paths).
- Keep one management NIC (SSH/Internet) on each PC. The control PC must be able to `ssh` to each robot PC through it as the robot's ROS user; a password is fine (it is asked once per robot). The robot's ROS user needs `sudo`.
- The repository can be at any path on each PC: the pairing code carries it (`peers[].ssh.repository`).

**2. Build and pair (every PC, as the ROS user)**

```bash
./multipath setup            # build, write config/node.json5, start the Router service, set up terminals
./multipath pair code        # print this PC's pairing code
./multipath pair add CODE    # paste the other PC's code (either order)
```

On the control PC, `pair add` each robot's code; on each robot, `pair add` the control PC's code. In a terminal, `setup` asks whether this PC is the control PC; answer yes there (or pass `--role server`), which matters with several robots (see [Connecting several robots](#connecting-several-robots)).

`setup` writes one managed block at the end of `~/.bashrc`. Every new terminal then uses rmw_multipath_cpp and the `ros_domain_id` of `node.json5` (or run `source ~/.bashrc`).

- Add your own workspace (for example ros_tcp_endpoint) with `--overlay`: `./multipath setup --overlay ~/ros2_ws`
- Earlier lines such as `RMW_IMPLEMENTATION=rmw_zenoh_cpp`, `ZENOH_CONFIG_OVERRIDE` or another `ROS_DOMAIN_ID` are overridden, because the block comes last (they are listed).
- Rewrite it with `./multipath shell [--overlay WS]...`, remove it with `./multipath shell --remove`. The previous file is kept as `~/.bashrc.before-multipath-<time>`.
- To leave `~/.bashrc` alone, pass `--no-shell` and run `source bringup/activate-rmw.sh` in each terminal.

To use communication classes and allow rules, write the same `communication` section into `node.json5` on every PC now and check it with `./multipath validate` (see [Parameters](#parameters)).

**3. Build OMR (control PC only, once)**

```bash
sudo ./multipath omr
```

This one command sets up the control PC and then every robot in `peers` over SSH:

| Where | What `omr` does |
|---|---|
| control PC | builds the MQVPN runtime, creates the CA, certificates, MQVPN PSK and Shadowsocks password in `/etc/rmw-multipath/credentials/`, creates the OMR Server container and one MQVPN server per robot, the authenticated peer discovery and the ROS network service |
| each robot PC | receives its certificate and keys over SSH, creates the OMR Router VM from the official image, attaches the data NICs, starts the MQVPN client and MPTCP proxies inside the VM and enrolls the ROS network service (`sudo ./multipath omr-router`, run for you) |

- The first run takes about 15 minutes (MQVPN build, image download, VM boot). It may ask for each robot's SSH and sudo password.
- It ends with a JSON summary; every robot must show `"ready": true`. If a robot fails, the others are still set up; fix the reported problem and rerun.
- It is safe to rerun: what is already running with the same settings is left alone.
- **After this first run, saving `node.json5` applies it by itself**, on the PC whose file you saved, a few seconds after saving (`rmw-multipath-apply.path`, installed by `omr`). The result is `config_apply` in `./multipath status`: `applied`, `invalid` (with the error; nothing was changed), `failed` (with the last messages), or `blocked`. A file that is shared, such as `communication`, is saved on every PC as before.
- Rerun `sudo ./multipath omr` only: after adding a robot (`config_apply` names it), after `git pull` (the watch is `blocked` until then, because it runs root code from the repository; `omr` rebuilds `install/` when the sources changed), or when a robot could not be reached.
- A robot that cannot be reached over SSH gets its enrollment file in `~/rmw-multipath-bundles/<robot>.tar` on the control PC. Copy it to the robot as `~/.cache/rmw_multipath/omr-bundle.tar` (mode 0600) and run `sudo ./multipath omr-router` there.

**4. Check**

```bash
./multipath status           # every PC: Router and path status
./multipath verify           # control PC: Topic / Service / Action with every robot (over SSH)
```

`verify` starts a test server on each robot over SSH and checks reliable, Transient Local and best-effort Topics, a Service and an Action. Its test topics are `/multipath_test/*`, so it needs a `communication` without `rules` (unlisted traffic allowed).

**5. Use**

```bash
# in a new terminal, any existing ROS 2 node or command, unchanged
ros2 run demo_nodes_cpp talker
ros2 topic echo /chatter
```

The Router starts automatically at login. Restart it with `systemctl --user restart rmw-multipath-router`.

## Preparing data paths

Each path that carries ROS traffic (wired, Wi-Fi, Rajant, ...) is one NIC on each PC, so you need one NIC per path. Interfaces used for SSH or the Internet (`omr.management_interfaces`) cannot be data paths. Add USB-Ethernet adapters if you are short of NICs.

### Addresses: IPv4 link-local is assigned automatically

On both PCs, every data NIC automatically gets an IPv4 link-local address (RFC 3927, `169.254.x.x`). Root services assign it: on the control PC, the host's `multipath-addresses` service and the IPVLAN interfaces in the OMR Server container; on the robot PC, the NICs inside the OMR VM. Avahi (`avahi-autoipd`) chooses the address and detects conflicts. `sudo ./multipath omr` installs both sides.

The OMR data paths (MPTCP and MPQUIC) are established over these link-local addresses, so **paths work without a DHCP server and without assigning IPs by hand**, including direct PC-to-PC cables and Rajant radios. If both PCs pick overlapping link-local addresses, each path still has its own routing table, so the paths stay distinct.

Link-local addresses are added alongside any DHCP or static address. DHCP or static addresses are needed only when:

- `omr.discovery: static` lists the peer's IPs in `peers[].addresses`. Link-local addresses can change between boots, so they cannot be listed there.
- You want a fixed address, for example to `ping` each path while troubleshooting.

### What every data NIC needs

1. **It is selected by `omr.interfaces`** (both PCs). The default `"auto"` takes every physical Ethernet-type NIC (wired, USB-Ethernet, and on the control PC also Wi-Fi) except `omr.management_interfaces` and cellular modems. The robot takes wired NICs only, because the OMR VM bridges wired NICs. A NIC plugged in later joins by itself, and one that is unplugged leaves; plugging it back in restores the path. An explicit list of NIC names takes only those.
2. **No default route (`ipv4.never-default yes`).** An interface with a default route is treated as management (SSH/Internet): it gets no link-local address and never carries ROS traffic. DHCP normally hands out a default route together with the address. `omr` and the address service set `never-default` for you on NetworkManager connections; a data NIC outside NetworkManager that holds a default route stops `omr` with an `ERROR`.

| Kind of path | Link-local | DHCP / static | `never-default yes` |
|---|---|---|---|
| Network with a DHCP server (Wi-Fi or wired behind a router) | Automatic | Assigned by DHCP | Required |
| Direct PC-to-PC cable | Automatic | Not needed (allowed) | No default route arrives without DHCP; set it anyway |
| Rajant or other mesh radio | Automatic | Not needed (assigned if the radio runs DHCP) | Required if it runs DHCP |

On DHCP paths such as Wi-Fi, remove the default route from the existing profile:

```bash
sudo nmcli connection modify "<profile>" ipv4.never-default yes
sudo nmcli connection up "<profile>"
```

When a NIC is plugged in, NetworkManager may auto-create a DHCP profile ("Wired connection 1", "Profile 1", ...). On a path without a DHCP server it simply gets no address and does not interfere with link-local. On a path with a DHCP server, apply the setting above or remove it with `sudo nmcli connection delete "<name>"`.

### Assigning a static address (optional)

Add a static address only for `omr.discovery: static` or for troubleshooting with fixed addresses. A separate subnet per path makes troubleshooting easier. Example:

| Path | Control PC | Robot PC |
|---|---|---|
| Wired 1 | 192.168.70.1/24 | 192.168.70.10/24 |
| Wired 2 | 192.168.71.1/24 | 192.168.71.10/24 |
| Rajant | 192.168.72.1/24 | 192.168.72.10/24 |

```bash
nmcli device status                    # find the NIC name (enx..., enp..., ...)

# one profile per path (example: control PC, wired 1); no gateway
sudo nmcli connection add type ethernet ifname <NIC> con-name multipath-wired1 \
  ipv4.method manual ipv4.addresses 192.168.70.1/24 \
  ipv4.never-default yes ipv6.method disabled
sudo nmcli connection up multipath-wired1
```

### Checking

```bash
ip -br addr              # every data NIC has a 169.254.x.x address
ip route                 # no data NIC appears on a default line
cat /run/multipath-addresses/status.json   # control PC: addresses and errors per NIC
./multipath status       # path and tunnel state
```

To test one path, `ping` the peer NIC's link-local address (run `ip -br addr` on the peer to find it) through your NIC: `ping -I <your NIC> 169.254.x.x`. With static addresses you can also ping those.

### Updating node.json5

- `omr.interfaces`: nothing to do with `"auto"`. With an explicit list, list every data NIC name (both PCs).
- `peers[].addresses`: the **peer's** DHCP or static IPs. Optional with the default `omr.discovery: multicast`; required with `static`, and link-local addresses cannot be listed.
- `application_address`: the address inside the OMR tunnel. Do not change it when paths change.

Saving `node.json5` applies it on that PC (see step 3 of [Getting started](#getting-started)); with `"auto"`, adding or removing a NIC needs no edit at all.

## Connecting several robots

One control PC can serve several robots (machine PCs). The intended layout is a **shared network**, such as a Rajant mesh, a Wi-Fi access point or a switch, between the control PC and every robot. One control-PC NIC may reach several robots, so adding robots does not add NICs on the control PC.

### How it works

| Part | One robot | Several robots |
|---|---|---|
| MQVPN server (MPQUIC) | One (`multipath-mqvpn-auto-server`) | **One per robot** (`multipath-mqvpn-auto-server-<robot node.id>`). The UDP port, overlay subnet and TUN follow from the control/robot node pair, and the robot derives the same values, so robots are configured exactly as with one robot |
| Path scheduling | One scheduler | Each robot's MQVPN server schedules over that robot's paths only, independently of the others |
| Path admission | One robot | At most one path per robot on each NIC; several robots can share a NIC |
| Shadowsocks (MPTCP) | One | Shared; every robot opens its own MPTCP connections to the same port |
| MPQUIC scheduler and CC | The robot can change them | Each robot changes only its own MQVPN server |
| MPTCP scheduler and CC | The robot can change them | Shared by every robot, so **the control PC's `omr.transports.mptcp` decides**. A robot request with the same values passes; different values are refused. Keep the value identical on every PC |
| `application_address` | Control 10.249.0.1, robot 10.200.0.1 | Unchanged; every robot may keep 10.200.0.1. The control PC replies on the accepted socket and never routes to that robot address |

When robots share a control-PC NIC (for example the Rajant NIC), the MQVPN servers do not coordinate how they split its bandwidth; each tunnel's congestion control (BBRv2 by default) does.

### Steps

1. Fix the control PC's role, so that pairing with several robots cannot pick the role from the PC names:

   ```bash
   ./multipath setup --role server      # control PC
   ```

2. On the control PC, run `./multipath pair add <code>` once per robot; `peers` in `node.json5` lists every robot. On each robot, `pair add` the control PC's code (a robot's `peers` holds only the control PC).
3. Use one `communication` for all robots on the control PC and separate the robots with `from` / `to` in `rules`. Give each robot the same `communication`, including the rules that concern it.
4. On the control PC, run `sudo ./multipath omr`. It sets up every robot in `peers`.

After adding or removing a robot, edit `peers` (or `pair add`), then rerun `sudo ./multipath omr`. Moving from one robot to several stops the single-robot MQVPN server and replaces it with per-robot servers (that robot's tunnel reconnects once).

### Limits

- At most 32 robots per control PC, and at most 8 paths per MQVPN server.
- If two robots happen to pick the same link-local address for a path, that path is not admitted (Avahi prevents duplicates within one network).
- Cellular paths (LTE, 5G) are routed through carrier NAT rather than shared at L2. The parts exist (robot-side routed paths, `routed_dhcp`, and a control-side ingress, `routed_ingress`), but `omr` does not configure them yet, and the control room needs an address the robots can reach (for example a fixed IP).
- `./multipath verify` checks the robots one after another.
- Several robots have been tested on hardware with two robots on wired L2 switches.

## Parameters

### Where parameters live

The only file a user edits is **`config/node.json5`** in this repository on each PC. It is ignored by Git (`.gitignore`). Everything else is generated from it and is not edited by hand.

| Kind | Location | Created by |
|---|---|---|
| User configuration | `config/node.json5` (in the repository) | `setup` / `pair`; edit only what you need |
| Every field, annotated | [examples/reference.json5](examples/reference.json5) | — |
| Generated root files | `/etc/multipath/*.json`, `/etc/rmw-multipath/` | `sudo ./multipath omr` |
| Secrets | `/etc/rmw-multipath/credentials/` (MQVPN PSK and TLS, Shadowsocks), `/var/lib/multipath/pki` (CA) | generated by `omr` on the control PC and copied to each robot over SSH; never in Git, never printed |

The configuration is looked up in this order and the first file found is used: `RMW_MULTIPATH_CONFIG_FILE` → `<repository>/config/node.json5` → `~/.config/rmw_multipath/node.json5` (older location) → `/etc/rmw-multipath/node.json5`. The repository path is embedded at build time; `RMW_MULTIPATH_REPOSITORY` overrides it.

### node: this PC

| Key | Values | Effect |
|---|---|---|
| `id` | identifier starting with a lowercase letter (default: host name) | name used in rule `from` / `to` |
| `role` | `server` / `router` | `server` is the OMR Server (control side), `router` the OMR Router (robot side). Set by `pair` |
| `ros_domain_id` | integer (default: `ROS_DOMAIN_ID`) | this PC's ROS domain |
| `logical_domain` | integer (default: `ros_domain_id`) | domain shared by both PCs. The PCs connect even with different `ROS_DOMAIN_ID` values as long as this matches |
| `router_id` | lowercase hexadecimal, up to 32 digits (default: derived from `id`) | this PC's Zenoh Router id. Normally omitted; if set, write the same value into the other PC's `peers[].zenoh_id` |

### peers: the other PC (written by `pair add`)

| Key | Values | Effect |
|---|---|---|
| `id` | the other PC's `node.id` | name of the peer in rules |
| `addresses` | array of IP addresses | candidate addresses for finding the peer (required with `omr.discovery: static`) |
| `transports` | subset of `mpquic` / `mptcp` (default: both) | transports allowed with this peer |
| `application_address` | IPv4 address | the peer's address inside the OMR tunnel. Set together with `omr.application_address` |
| `zenoh_id` | lowercase hexadecimal (default: derived from the peer's `id`) | the peer's Zenoh Router id. Set it only when the peer sets `node.router_id` |
| `interfaces` | `"auto"` (default) / array of NIC names | this PC's NICs that accept Zenoh connections from this peer. `auto` does not filter by NIC; the authenticated Zenoh id decides |
| `overlay_slot` | 0 to 8191 (default: derived from both `id`s) | number of the tunnel /29. Set it only when `validate` reports a collision |
| `mpquic_udp_port` | 1024 to 65535 (default: derived from both `id`s) | UDP port of this robot's MQVPN server. Set it only when `validate` reports a collision |
| `ssh` | `{user, host, repository}` | control PC only: how `omr` reaches this robot (user and management address of the robot, and the repository path there). Taken from the robot's pairing code; edit it if the robot is reached differently |

### omr: paths and transports

| Key | Values | Effect |
|---|---|---|
| `interfaces` | `"auto"` (default) / array of NIC names | paths that carry data. `auto`: every physical NIC except `management_interfaces` and cellular modems (robot: wired only); NICs plugged in later join by themselves. A list takes only the named NICs |
| `management_interfaces` | array of NIC names | paths never used for ROS traffic (SSH/Internet) |
| `discovery` | `multicast` (default) / `static` | how the peer is found. `static` uses only `peers[].addresses` |
| `application_address` | IPv4 address (e.g. `10.249.0.1`) | this PC's address inside the OMR tunnel |
| `transports.mpquic.scheduler` | `wlb` (default) / `minrtt` / `wlb_udp_pin` / `backup_fec` | which path MPQUIC sends each packet on. `wlb`: weighted spreading by path state. `minrtt`: prefer the lowest-latency path. `wlb_udp_pin`: wlb, but each UDP flow stays on one path. `backup_fec`: redundancy with backup paths and forward error correction |
| `transports.mpquic.congestion_control` | `bbr2` (default) / `bbr` / `cubic` / `none` | MPQUIC congestion control. `bbr2`/`bbr` estimate bandwidth and delay and keep latency low. `cubic` reacts to loss. `none` disables it (testing only) |
| `transports.mptcp.scheduler` | `default` | MPTCP subflow selection. The current OMR VM kernel offers only `default` |
| `transports.mptcp.congestion_control` | `cubic` (default) / `reno` | MPTCP congestion control; limited to what both PCs support |
| `transports.*.enabled` | `true` / `false` | whether the transport is used |
| `overlay_ipv4` | private network of /16 or larger (default: `10.248.0.0/15`) | tunnel address range. Change it only if it overlaps another network |
| `transports.*.reliable_compatibility` | `true` / `false` (default) | `true` lets `best_effort` / `inherit` classes use this transport (MPTCP always retransmits, so they are delivered as `reliable`). Effective only together with the class's `allow_reliable_compatibility` |
| `role` | `server` / `router` (default: `node.role`) | omit it; if written it must equal `node.role` |
| `control_socket` | absolute path (default: `/run/rmw-multipath/omr.sock`) | socket between the Router and the root management service. Normally omitted |

### communication: classes and allow rules (priority and filtering)

Without `communication`, all traffic reaches the peer in one `default` class (priority 5, MPQUIC), as with rmw_zenoh. Once at least one rule is listed, **unlisted Topics, Services and Actions never leave the PC** (`unlisted: "deny"`). ROS traffic inside the PC is not affected.

**Classes** (`classes.<name>`) define how traffic is treated.

| Key | Values | Effect |
|---|---|---|
| `priority` | 1 (highest) to 7 | send order inside Zenoh and the DSCP on the wire: 1→46 (EF), 2→34 (AF41), 3→26 (AF31), 4→18 (AF21), 5→0 (BE), 6→8 (CS1), 7→1 (LE). DSCP and ports are derived; do not write them |
| `reliability` | `reliable` / `best_effort` / `inherit` | `reliable`: the sender waits when the path is congested and nothing is dropped. `best_effort`: old samples are dropped under congestion; latency first. `inherit`: follow each publisher's QoS (MPQUIC only). Services and Actions require `reliable` or `inherit` |
| `transport` | `mpquic` / `mptcp` | `mpquic`: UDP-based, robust to delay and loss. `mptcp`: TCP-based reliable byte stream; cannot be combined with `best_effort` |
| `express` | `true` / `false` (default: `true` for priority ≤ 2) | send immediately without batching; lower latency, lower efficiency |
| `maximum_frequency_hz` | positive number | the sender downsamples to this rate (Topics only) |
| `bandwidth_limit_mbps` | positive number | caps the class bandwidth where it leaves on a path; excess is dropped |
| `queue_size` | 1 to 16 (default: 2) | send buffer count; larger absorbs bursts but adds latency. There is one queue per Zenoh priority, so classes with the same `priority` share it and the class written last wins |
| `timeout_ms` | 1 to 3600000 (default: 300000) | reply timeout for Services and Actions |
| `congestion_control` | `block` / `drop` (default: `block` for `reliable`, otherwise `drop`) | when the send queue is full, wait for space (`block`) or drop the new message (`drop`). Independent of `reliability` |
| `allow_reliable_compatibility` | `true` / `false` (default) | allows `best_effort` / `inherit` with `transport: "mptcp"`. Set `omr.transports.mptcp.reliable_compatibility` to `true` as well |

**Rules** (`rules[]`) select which ROS traffic leaves the PC and in which class.

| Key | Values | Effect |
|---|---|---|
| `kind` | `topic` / `service` / `action` | one `action` rule allows SendGoal, Cancel, Result, Feedback and Status together |
| `name`, `type` | exact ROS name and type (e.g. `std_msgs/msg/String`); both required | the traffic concerned (no wildcards). The kind in `type` (`msg` / `srv` / `action`) must match `kind` |
| `class` | a name defined in `classes` | treatment applied |
| `from`, `to` | `node.id` / `peers[].id` | direction. Topic: publisher → subscriber; Service/Action: caller → server |
| `allow` | `true` (default) / `false` | `false` blocks explicitly |
| `bidirectional` | default `true` for Service/Action, `false` for Topic | also allow the reverse direction |
| `timeout_ms` | 1 to 3600000 (default: the class's `timeout_ms`) | reply timeout for this Service or Action only |

**Section-wide settings** (directly under `communication`)

| Key | Values | Effect |
|---|---|---|
| `unlisted` | `allow` / `deny` (default: `allow` without `rules`, otherwise `deny`) | whether traffic not listed in a rule leaves the PC. `allow` cannot be combined with `rules` yet |
| `defaults.class` | class name (default: the only class, otherwise `default`) | class of rules without `class`, and of traffic under `unlisted: "allow"` |

Keep `communication` identical on both PCs. Example (the three classes from the paper):

```json5
communication: {
  classes: {
    command: { priority: 1, reliability: "reliable",    transport: "mpquic", queue_size: 8 },
    history: { priority: 1, reliability: "reliable",    transport: "mptcp" },
    state:   { priority: 3, reliability: "best_effort", transport: "mpquic", maximum_frequency_hz: 30 },
  },
  rules: [
    { kind: "topic",  name: "/robot/state", type: "std_msgs/msg/String",
      class: "state",   from: "robot", to: "control" },
    { kind: "action", name: "/robot/move",  type: "example_interfaces/action/Fibonacci",
      class: "command", from: "control", to: "robot" },
  ],
}
```

### Top level

| Key | Values | Effect |
|---|---|---|
| `schema_version` | `3` (default) | version of the file format; `setup` writes it |

### zenoh: Zenoh behavior

| Key | Values | Effect |
|---|---|---|
| `queries_default_timeout_ms` | 1000 to 3600000 (default: 600000) | default timeout of Zenoh queries (the mechanism under Services) |
| `shared_memory` | `true` / `false` (default) | use shared memory for traffic within one PC (experimental upstream) |
| `local_socket` | `"auto"` (default) / absolute path | UNIX socket between ROS nodes and the Router. `auto` creates it under `XDG_RUNTIME_DIR` |

### Accepted but currently without effect

These keys are accepted without error but do not change behavior in this version (they are reserved). There is no need to write them.

| Key | Current behavior |
|---|---|
| `monitoring.enabled`, `monitoring.interval_seconds`, `monitoring.history_database` | the root services observe paths and VPNs at their own fixed intervals |
| `security.ca_file`, `security.certificate_file`, `security.private_key_file`, `security.peer_state_directory` | certificates and keys are created and distributed by `sudo ./multipath omr` and kept in fixed locations (see [Where parameters live](#where-parameters-live)) |
| `zenoh.multicast_scouting` | peers are found by OMR's authenticated discovery; Zenoh multicast scouting is always off |
| `omr.server`, `omr.state_directory` | the root services manage these themselves |
| `peers[].namespaces` | informational; it does not restrict ROS names (restrict traffic with `rules`) |
| `peers[].certificate_common_name` | informational; peers are authenticated by the certificates and ids that `omr` issues |

Every field, annotated: [examples/reference.json5](examples/reference.json5).

Saving `node.json5` applies it on that PC, including the Router, once `sudo ./multipath omr` has run (`./multipath status` shows the outcome as `config_apply`). `./multipath validate` checks a file without applying it. A new robot in `peers` still needs `sudo ./multipath omr` on the control PC.

## Manual root enrollment

`sudo ./multipath omr` runs `sudo ./multipath enroll` on every PC. `enroll` alone re-enrolls the ROS network service of one PC from its `node.json5` and the delegation that `omr` wrote. It automates the following reviewed steps, which remain available for custom deployments:

```bash
python3 bringup/render-root-v3.py \
  --config ~/rmw_multipath_cpp/config/node.json5 \
  --omr-delegation /etc/rmw-multipath/omr-delegation.json \
  --output /tmp/rmw-multipath-enrollment
sudo bash bringup/install-backend-instance.sh \
  INSTANCE /tmp/rmw-multipath-enrollment/backend-PEER.json
sudo bash bringup/install-omr-agent.sh \
  /tmp/rmw-multipath-enrollment/omr-agent.json
```

Enrollment limits which interfaces, peers, routes, ports and credentials the root service may use. The node file cannot expand that authority.

## Network behavior

The privileged manager treats physical connectivity, peer reachability, VPN establishment, usable paths, ROS delivery, and request/reply success as separate observations. Every observation has an acquisition time and expiry. Expired information is `STALE` or `UNKNOWN`.

Interfaces are selected from administrator-enrolled candidates. Management paths stay excluded. The manager can add and remove links, degrade to one path, wait through total loss, and rejoin restored paths. Protocol-native failover is used where available. A displayed subflow or path alone is not treated as proof that payload bytes used that path.

Configuration apply is transactional across generated files, routing, traffic control, backend state, and services. Failed apply attempts restore the last known configuration and report incomplete recovery explicitly.

## Repository layout

| Path | Purpose |
|---|---|
| [`multipath`](multipath) | command-line entry point |
| [`ros2_ws/src/rmw_multipath_cpp/`](ros2_ws/src/rmw_multipath_cpp/) | C++ RMW and Router core |
| [`control/multipath/`](control/multipath/) | configuration, policy, Router runtime, OMR boundary and root services |
| [`bringup/`](bringup/) | build, enrollment, OMR Server/Router provisioning, services, fault injection and evaluation launchers |
| [`examples/`](examples/) | configuration examples |
| [`tests/`](tests/) | unit tests (`python3 -m pytest`), two-PC verification, live and performance tests |
| [`docs/`](docs/) | specifications, validation records, limitations and licenses |
| [`patches/`](patches/) | third-party patch records |
| `.deps/`, `build/`, `install/`, `log/`, `evidence/`, `state/` | generated locally; not tracked |

## Tests

```bash
python3 -m pytest            # unit tests, no network changes
./multipath verify           # control PC: Topic / Service / Action with every robot
```

`tests/omr_two_pc_verify.py` is the development check for one robot: load per class, per-path bytes and DSCP. It expects the `/multipath_test/*` rules of the verification policy, names the capture NICs with `--interfaces` and the robot with `--robot`, and needs `sudo -n` on both PCs.

## Documentation

See [`docs/README.md`](docs/README.md). [`docs/COMMUNICATION_SPEC_FOR_AI_20261208.md`](docs/COMMUNICATION_SPEC_FOR_AI_20261208.md) describes the current communication path in detail.

## License

Apache-2.0, except `bringup/omr-multipath-mqvpn` (GPL-2.0-only; it runs inside the OMR appliance and extends an OMR script). This repository does not include OpenMPTCProuter, Zenoh or MQVPN: they are downloaded at build or setup time under their own licenses. Whoever redistributes a built OMR appliance image takes on the GPL obligations of OpenMPTCProuter. See [`LICENSE`](LICENSE), [`NOTICE`](NOTICE) and [`docs/DEPENDENCIES.txt`](docs/DEPENDENCIES.txt).
