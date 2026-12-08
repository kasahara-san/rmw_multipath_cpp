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
  CFG -->|"sudo ./multipath enroll"| ROOT["root settings<br/>/etc/rmw-multipath"]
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

It is used like rmw_zenoh. A single PC needs no configuration file. To connect two PCs through OpenMPTCProuter (OMR), run steps 1 to 5 in order.

| Machine | Name in this repository | OMR role |
|---|---|---|
| Operator side | control PC (`node.role: server`) | OMR Server (systemd-nspawn container) |
| Robot side | robot PC (`node.role: router`) | OMR Router (OMR VM on QEMU) |

**1. Prerequisites (both PCs, once)**

```bash
sudo apt install ros-humble-zenoh-cpp-vendor python3-colcon-common-extensions python3-json5 patchelf
```

The first build downloads rmw_zenoh, Zenoh and a Rust toolchain into `.deps/` (Internet access and about 6 GB of disk are needed).

Prepare one NIC per data path, give it an IP address, and set `ipv4.never-default yes`. See [Preparing data paths](#preparing-data-paths).

**2. Build and pair (both PCs, as the ROS user)**

```bash
./multipath setup            # build, write config/node.json5, start the Router service
./multipath pair code        # print this PC's pairing code
./multipath pair add CODE    # paste the other PC's code (either order)
```

To use communication classes and allow rules, write the same `communication` section into `node.json5` on both PCs now and check it with `./multipath validate` (see [Parameters](#parameters)).

**3. Provision the OMR Server (control PC)**

```bash
sudo ./multipath omr-server --peer-id <robot PC PeerID>
sudo ./multipath enroll
```

- The PeerID is in `/var/lib/rmw-multipath-v3-pki/router/identity.json` on the robot PC.
- `omr-server` is safe to rerun; it does not stop a running tunnel.
- Rerun it after changing `node.json5`.

**4. Enroll the OMR Router (robot PC)**

```bash
sudo ./multipath enroll
```

The OMR Router itself (OMR VM, NIC attachment, MQVPN client inside the VM) cannot yet be built with one command. Build it with `install-addresses.py`, `provision-omr-router-vm.py`, `install-omr-links.py`, `install-omr-router-runtime.py` and `install-peer-network.py` in `bringup/`, in that order.

**5. Check and use**

```bash
./multipath status           # both PCs: Router and path status
./multipath verify           # control PC: two-PC functional and load test (drives the robot PC over SSH)

export RMW_IMPLEMENTATION=rmw_multipath_cpp
ros2 run demo_nodes_cpp talker   # any existing ROS 2 node, unchanged
```

The Router starts automatically at login. Restart it with `systemctl --user restart rmw-multipath-router`.

## Preparing data paths

Each path that carries ROS traffic (wired, Wi-Fi, Rajant, ...) is one NIC on each PC, so you need one NIC per path. Interfaces used for SSH or the Internet (`omr.management_interfaces`) cannot be data paths. Add USB-Ethernet adapters if you are short of NICs.

### What every data NIC needs

1. **An IP address.**
2. **No default route (`ipv4.never-default yes`).** An interface with a default route is treated as management (SSH/Internet) and never carries ROS traffic. DHCP normally hands out a default route together with the address, so DHCP paths need this setting too.

| Kind of path | IP address | `never-default yes` |
|---|---|---|
| Network with a DHCP server (Wi-Fi or wired behind a router) | Assigned automatically; static also works | Required |
| Direct PC-to-PC cable | Assign manually (recommended) | Required |
| Rajant or other mesh radio | Depends on the radio's configuration; assign manually if it has no DHCP | Required |

On paths without a DHCP server, the robot PC's address service falls back to IPv4 link-local (169.254.x.x). Those addresses are hard to predict and make troubleshooting harder, so static addresses are recommended. DHCP addresses can change, so use static addresses as well when `omr.discovery: static` lists IPs in `peers[].addresses`.

### Assigning a static address (nmcli)

A separate subnet per path makes troubleshooting easier. Example:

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

To keep a DHCP address (for example on Wi-Fi), only remove the default route from the existing profile:

```bash
sudo nmcli connection modify "<profile>" ipv4.never-default yes
sudo nmcli connection up "<profile>"
```

When a NIC is plugged in, NetworkManager may auto-create a DHCP profile ("Wired connection 1", "Profile 1", ...). If it becomes active, the static address and the no-default-route setting are lost. Find it with `nmcli connection show` and remove it with `sudo nmcli connection delete "<name>"`.

### Checking

```bash
ip -br addr              # every data NIC has an address
ip route                 # no data NIC appears on a default line
ping 192.168.70.10       # the peer answers on each path
```

### Updating node.json5

- `omr.interfaces`: list all data NIC names (both PCs).
- `peers[].addresses`: the **peer's** IPs. Optional with the default `omr.discovery: multicast`; required with `static`.
- `application_address`: the address inside the OMR tunnel. Do not change it when paths change.

After changing paths, rerun `sudo ./multipath omr-server ...` on the control PC and `sudo ./multipath enroll` on both PCs. On the robot PC, also edit the NIC lists in `/etc/multipath/addressing.json` and `/etc/multipath/omr-links.json` by hand (there is no single command for this yet).

## Parameters

### Where parameters live

The only file a user edits is **`config/node.json5`** in this repository on each PC. It is ignored by Git (`.gitignore`). Everything else is generated from it and is not edited by hand.

| Kind | Location | Created by |
|---|---|---|
| User configuration | `config/node.json5` (in the repository) | `setup` / `pair`; edit only what you need |
| Every field, annotated | [examples/reference.json5](examples/reference.json5) | — |
| Generated root files | `/etc/multipath/*.json`, `/etc/rmw-multipath/` | `omr-server` / `enroll` |
| Secrets | `/etc/rmw-multipath/credentials/` (MQVPN PSK and TLS, Shadowsocks), `/var/lib/multipath/pki` (CA) | prepared once by the administrator; never in Git |

The configuration is looked up in this order and the first file found is used: `RMW_MULTIPATH_CONFIG_FILE` → `<repository>/config/node.json5` → `~/.config/rmw_multipath/node.json5` (older location) → `/etc/rmw-multipath/node.json5`. The repository path is embedded at build time; `RMW_MULTIPATH_REPOSITORY` overrides it.

### node: this PC

| Key | Values | Effect |
|---|---|---|
| `id` | identifier starting with a lowercase letter (default: host name) | name used in rule `from` / `to` |
| `role` | `server` / `router` | `server` is the OMR Server (control side), `router` the OMR Router (robot side). Set by `pair` |
| `ros_domain_id` | integer (default: `ROS_DOMAIN_ID`) | this PC's ROS domain |
| `logical_domain` | integer (default: `ros_domain_id`) | domain shared by both PCs. The PCs connect even with different `ROS_DOMAIN_ID` values as long as this matches |

### peers: the other PC (written by `pair add`)

| Key | Values | Effect |
|---|---|---|
| `id` | the other PC's `node.id` | name of the peer in rules |
| `addresses` | array of IP addresses | candidate addresses for finding the peer (required with `omr.discovery: static`) |
| `transports` | subset of `mpquic` / `mptcp` (default: both) | transports allowed with this peer |
| `application_address` | IPv4 address | the peer's address inside the OMR tunnel. Set together with `omr.application_address` |

### omr: paths and transports

| Key | Values | Effect |
|---|---|---|
| `interfaces` | `"auto"` / array of NIC names | paths that carry data. `auto` uses NICs that are up and have an IP address. **Change this when the paths change** |
| `management_interfaces` | array of NIC names | paths never used for ROS traffic (SSH/Internet) |
| `discovery` | `multicast` (default) / `static` | how the peer is found. `static` uses only `peers[].addresses` |
| `application_address` | IPv4 address (e.g. `10.249.0.1`) | this PC's address inside the OMR tunnel |
| `transports.mpquic.scheduler` | `wlb` (default) / `minrtt` / `wlb_udp_pin` / `backup_fec` | which path MPQUIC sends each packet on. `wlb`: weighted spreading by path state. `minrtt`: prefer the lowest-latency path. `wlb_udp_pin`: wlb, but each UDP flow stays on one path. `backup_fec`: redundancy with backup paths and forward error correction |
| `transports.mpquic.congestion_control` | `bbr2` (default) / `bbr` / `cubic` / `none` | MPQUIC congestion control. `bbr2`/`bbr` estimate bandwidth and delay and keep latency low. `cubic` reacts to loss. `none` disables it (testing only) |
| `transports.mptcp.scheduler` | `default` | MPTCP subflow selection. The current OMR VM kernel offers only `default` |
| `transports.mptcp.congestion_control` | `cubic` (default) / `reno` | MPTCP congestion control; limited to what both PCs support |
| `transports.*.enabled` | `true` / `false` | whether the transport is used |
| `overlay_ipv4` | private network of /16 or larger (default: `10.248.0.0/15`) | tunnel address range. Change it only if it overlaps another network |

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
| `timeout_ms` | 1 to 3600000 | reply timeout for Services and Actions |

**Rules** (`rules[]`) select which ROS traffic leaves the PC and in which class.

| Key | Values | Effect |
|---|---|---|
| `kind` | `topic` / `service` / `action` | one `action` rule allows SendGoal, Cancel, Result, Feedback and Status together |
| `name`, `type` | exact ROS name and type (e.g. `std_msgs/msg/String`) | the traffic concerned (no wildcards) |
| `class` | a name defined in `classes` | treatment applied |
| `from`, `to` | `node.id` / `peers[].id` | direction. Topic: publisher → subscriber; Service/Action: caller → server |
| `allow` | `true` (default) / `false` | `false` blocks explicitly |
| `bidirectional` | default `true` for Service/Action, `false` for Topic | also allow the reverse direction |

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

### Other sections

| Section | Main keys | Effect |
|---|---|---|
| `zenoh` | `queries_default_timeout_ms` (default: 600000), `shared_memory` (default: false) | Zenoh query timeout and shared memory |
| `monitoring` | `enabled` (default: true), `interval_seconds` (default: 2) | how often path and VPN state is observed |

After a change, run `./multipath validate` and restart the Router. If you changed paths or OMR-related items (`omr`, adding or removing classes), rerun `sudo ./multipath omr-server ...` on the control PC and `sudo ./multipath enroll` on both PCs.

## Manual root enrollment

`multipath enroll` automates the following reviewed steps, which remain available for custom deployments:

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
./multipath verify           # control PC: two-PC functional, filtering, load and DSCP check
```

`verify` drives the robot PC over SSH and needs `sudo -n` (tcpdump and container counters) on both PCs while it runs.

## Documentation

See [`docs/README.md`](docs/README.md). [`docs/COMMUNICATION_SPEC_FOR_AI_20261208.md`](docs/COMMUNICATION_SPEC_FOR_AI_20261208.md) describes the current communication path in detail.

## License

Apache-2.0. See [`LICENSE`](LICENSE), [`NOTICE`](NOTICE) and [`docs/DEPENDENCIES.txt`](docs/DEPENDENCIES.txt).
