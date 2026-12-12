# rmw_multipath_cpp

**English** | [日本語](README.ja.md)

**A ROS 2 Humble RMW implementation** (based on `rmw_zenoh_cpp`) that lets existing ROS 2 applications run **unchanged** over **multiple physical links** (wired, Wi-Fi, Rajant mesh, etc.) with explicit WAN allowlists and per-class traffic prioritization.

- **Zero application changes**: Run existing `ros2 run` commands and nodes as-is (RMW identifier: `rmw_multipath_cpp`).
- **Automatic multipath transport**: Uses existing **MPTCP** (OpenMPTCProuter) and **MPQUIC** (MQVPN / XQUIC) implementations to survive link outages and aggregate capacity.
- **One config file per PC**: Robot names, NICs, and communication policies live in `config/node.json5`. Certificates, keys, and OMR appliances are built automatically by a single command.
- **Self-contained build**: Pinned dependencies (`rmw_zenoh`, private Zenoh SDK, Rust toolchain) are fetched and built automatically on first setup.

---

## Table of contents

- [Why use it](#why-use-it)
- [Architecture](#architecture)
  - [End-to-end data path](#end-to-end-data-path)
  - [Traffic classes and rule-based filtering](#traffic-classes-and-rule-based-filtering)
  - [Privilege separation and safety design](#privilege-separation-and-safety-design)
- [Supported environment](#supported-environment)
- [Quick start](#quick-start)
  - [Machine roles and setup flow](#machine-roles-and-setup-flow)
  - [Step 1. Prerequisites (once)](#step-1-prerequisites-once)
  - [Step 2. Build and pair (every PC)](#step-2-build-and-pair-every-pc)
  - [Step 3. Build OMR (control PC only, once)](#step-3-build-omr-control-pc-only-once)
  - [Step 4. Verify](#step-4-verify)
  - [Step 5. Use ROS 2 as usual](#step-5-use-ros-2-as-usual)
- [Common commands cheat sheet](#common-commands-cheat-sheet)
- [Preparing data paths (NICs and wiring)](#preparing-data-paths-nics-and-wiring)
- [Connecting several robots (multi-robot setup)](#connecting-several-robots-multi-robot-setup)
- [Configuration reference (`config/node.json5`)](#configuration-reference-confignodejson5)
  - [File location and lookup order](#file-location-and-lookup-order)
  - [`communication`: classes and allow rules](#communication-classes-and-allow-rules)
  - [`omr`: paths and transports](#omr-paths-and-transports)
  - [`node`: this PC](#node-this-pc)
  - [`peers`: remote PCs](#peers-remote-pcs)
  - [Other keys](#other-keys)
- [Operations and technical details](#operations-and-technical-details)
  - [Manual root enrollment](#manual-root-enrollment)
  - [Network behavior](#network-behavior)
  - [Repository layout](#repository-layout)
  - [Tests, documentation, and license](#tests-documentation-and-license)

---

## Why use it

| Common challenge in remote ROS 2 over wireless / WAN | How `rmw_multipath_cpp` solves it |
|---|---|
| Losing a single wireless link breaks teleoperation | Aggregates multiple links via **MPTCP / MPQUIC** with automatic path discovery, failover, and recovery |
| Heavy camera or log traffic stalls control commands | **Communication classes** isolate commands, telemetry, and logs into separate flows with priority and DSCP |
| Unwanted local topics leak across the WAN | **Explicit allowlists** ensure only listed Topics, Services, and Actions leave the PC |
| Configuring per-link IPs and tunnels is error-prone | **Automatic IPv4 link-local addressing** and one-command provisioning (`sudo ./multipath omr`) with live config auto-apply |
| ROS nodes should not require root network privileges | **Strict privilege separation** isolates unprivileged ROS processes from root network services |

Additional highlights:
- **Official ROS 2 RMW**: Registers as `RMW_IMPLEMENTATION=rmw_multipath_cpp`.
- **Fine-grained policy rules**: Directional (`from` → `to`) allow/deny rules for Topics, Services, and Actions.
- **Freshness-aware observations**: Tracks Router, VPN, physical paths, and ROS delivery separately with acquisition timestamps and expiry (`STALE` / `UNKNOWN`).
- **Strict validation (schema v3)**: Rejects unsupported or unsafe combinations before applying changes.

> [!NOTE]
> MPTCP is always a reliable byte stream even when a ROS publisher uses Best Effort QoS. MPQUIC can preserve Reliable vs. Best Effort using QUIC streams and datagrams when supported by the installed backend. The validator and capability output report such differences rather than silently altering ROS QoS.

---

## Architecture

Traffic handling is split into **two stages**:

1. **Zenoh Router (decides *what* is sent, at *what priority*, and over *which transport*)**  
   Filters ROS traffic against policy rules and assigns each class a dedicated port, priority, DSCP value, and transport (MPTCP or MPQUIC). Traffic not allowed by any rule stops here and never leaves the PC.
2. **OMR (OpenMPTCProuter: decides *which physical link* carries each packet)**  
   The kernel scheduler (`default`) distributes MPTCP subflows, and the MQVPN scheduler (`wlb`, etc.) distributes MPQUIC packets across available physical links.

### End-to-end data path

```mermaid
flowchart LR
  subgraph ROBOT["Robot PC (OMR Router side)"]
    direction TB
    subgraph R_USER["Unprivileged user"]
      RA["ROS 2 nodes<br/>rmw_multipath_cpp"]
      RZ["Zenoh Router<br/>allow/deny, priority, classes"]
      RA <-->|"Unix socket"| RZ
    end
    subgraph R_ROOT["Root-managed: OMR Router (QEMU VM)"]
      RSS["Shadowsocks (sslocal)<br/>MPTCP"]
      RMQ["MQVPN client<br/>MPQUIC"]
    end
    RZ <-->|"history :28001"| RSS
    RZ <-->|"command :28000<br/>state :28002"| RMQ
  end

  subgraph LINKS["Physical data links (multiple)"]
    L1["Link 1<br/>Wired / Wi-Fi / etc."]
    L2["Link 2<br/>Wired / Rajant / etc."]
  end

  subgraph CONTROL["Control PC (OMR Server side)"]
    direction TB
    subgraph C_ROOT["Root-managed: OMR Server (nspawn container)"]
      CSS["Shadowsocks (ssserver)<br/>MPTCP"]
      CMQ["MQVPN server<br/>MPQUIC"]
    end
    subgraph C_USER["Unprivileged user"]
      CZ["Zenoh Router<br/>allow/deny, delivery"]
      CA["ROS 2 nodes<br/>rmw_multipath_cpp"]
      CZ <-->|"Unix socket"| CA
    end
    CSS <--> CZ
    CMQ <--> CZ
  end

  RSS <--> L1 & L2
  RMQ <--> L1 & L2
  L1 & L2 <--> CSS
  L1 & L2 <--> CMQ

  classDef userBox fill:#eef6ff,stroke:#3b82f6,color:#1e3a5f
  classDef rootBox fill:#fff7ed,stroke:#ea580c,color:#7c2d12
  classDef linkBox fill:#f0fdf4,stroke:#16a34a,color:#14532d
  class RA,RZ,CA,CZ userBox
  class RSS,RMQ,CSS,CMQ rootBox
  class L1,L2 linkBox
```

### Traffic classes and rule-based filtering

Multiplexing all ROS traffic onto one TCP stream allows bulk data delays to stall control commands (head-of-line blocking). `rmw_multipath_cpp` separates traffic into independent per-class WAN flows.

```mermaid
flowchart LR
  ROS["ROS 2 traffic<br/>Topic / Service / Action"] --> CHECK{"Matches<br/>communication.rules?"}
  CHECK -->|"No (unlisted: deny)"| LOCAL["Stays local on this PC<br/>(never sent over WAN)"]
  CHECK -->|"Yes"| CLS{"Assigned class"}

  CLS -->|"command<br/>Priority 1 / Reliable"| P0["MPQUIC :28000<br/>DSCP 46 (EF)"]
  CLS -->|"history<br/>Priority 1 / Reliable"| P1["MPTCP :28001<br/>DSCP 46 (EF)"]
  CLS -->|"state<br/>Priority 3 / Best Effort"| P2["MPQUIC :28002<br/>DSCP 26 (AF31)"]

  P0 & P2 --> MQ["MQVPN (MPQUIC)<br/>Scheduled across links"]
  P1 --> MT["Shadowsocks (MPTCP)<br/>Scheduled across subflows"]
  MQ & MT --> NIC["Multiple physical NICs"]

  classDef deny fill:#fef2f2,stroke:#dc2626,color:#7f1d1d
  classDef hi fill:#eff6ff,stroke:#2563eb,color:#1e3a8a
  classDef mid fill:#f0fdf4,stroke:#16a34a,color:#14532d
  class LOCAL deny
  class P0,P1 hi
  class P2 mid
```

**Example class layout**

| Class | Typical payload | Auto port | Transport | Priority / DSCP |
|---|---|---:|---|---|
| `command` | Services, Actions, control commands | `28000` | MPQUIC | 1 / 46 (EF) |
| `history` | History / log Topics (reliable) | `28001` | MPTCP | 1 / 46 (EF) |
| `state` | State / sensor Topics (best effort) | `28002` | MPQUIC | 3 / 26 (AF31) |

### Privilege separation and safety design

The configuration and management plane carries no ROS messages. Driven solely from `config/node.json5`, it builds links and tunnels and recovers them automatically after failures.

- **Privilege boundary**: ROS processes run without root and can send the root OMR agent only fixed-format requests (class, port, DSCP, transport).
- **Local by default**: When `rules` are present, any unlisted ROS traffic stays strictly local on the PC.
- **Automatic Action expansion**: One `kind: "action"` rule automatically expands to `SendGoal`, `CancelGoal`, `GetResult`, `Feedback`, and `Status`; no need to list hidden Action endpoints.

---

## Supported environment

| Item | Details |
|---|---|
| Target OS / ROS | Ubuntu 22.04 / ROS 2 Humble |
| Data plane transports | `mptcp` (OpenMPTCProuter) / `mpquic` (MQVPN / XQUIC) |
| Validation evidence | `x86_64` physical hardware evidence (plus earlier `aarch64` build evidence) |

> [!NOTE]
> Rebuilding and validating on each target machine remains required because kernel, OpenMPTCProuter, MQVPN, and NIC capabilities differ across hardware.

---

## Quick start

On a single PC, usage matches `rmw_zenoh` (no configuration file needed).  
To connect PCs through OpenMPTCProuter (OMR), follow **Steps 1–5** below. Certificates, keys, passwords, and the OMR container/VM are generated automatically by `sudo ./multipath omr`.

### Machine roles and setup flow

| Machine | `node.role` | OMR role |
|---|---|---|
| **Control PC** (operator side) | `server` | OMR Server (`systemd-nspawn` container; one MQVPN server per robot) |
| **Robot PC** (robot side) | `router` | OMR Router (official OpenMPTCProuter image running as a QEMU VM) |

**Which command runs on which PC (initial setup flow):**

```mermaid
flowchart TD
  S1["Step 1. Prerequisites on every PC<br/>ROS 2 Humble, NIC wiring, git clone"]

  S1 --> R2["Robot PC (each, as ROS user)<br/>./multipath setup<br/>./multipath pair code"]
  S1 --> C2["Control PC (as ROS user)<br/>./multipath setup --role server<br/>./multipath pair code"]

  R2 <-->|"Exchange codes via<br/>./multipath pair add CODE"| C2

  R2 --> R2B["Robot PC (optional)<br/>Add communication section to node.json5"]
  C2 --> C2B["Control PC (optional)<br/>Add matching communication section to node.json5"]

  R2B & C2B --> C3["Step 3. Control PC only (first run ~15 min)<br/>sudo ./multipath omr<br/>Provisions control PC, then every robot over SSH"]

  C3 --> S4["Step 4. Verify<br/>Every PC: ./multipath status<br/>Control PC: ./multipath verify"]
  S4 --> S5["Step 5. Use ROS 2 as usual<br/>Open a new terminal and run ros2 run / ros2 topic unchanged"]

  classDef robot fill:#f0fdf4,stroke:#16a34a,color:#14532d
  classDef ctrl fill:#eff6ff,stroke:#2563eb,color:#1e3a8a
  classDef both fill:#f8fafc,stroke:#64748b,color:#0f172a
  class R2,R2B robot
  class C2,C2B,C3 ctrl
  class S1,S4,S5 both
```

---

### Step 1. Prerequisites (once)

Check the following on every PC:

- [ ] **ROS 2 Humble (`/opt/ros/humble`) installed**  
  Remaining Ubuntu packages are installed automatically via `sudo apt-get install` during `./multipath setup` and `./multipath pair add` (prompts for password; `omr` and `omr-router` re-check per role and stop with a named `ERROR` if anything is missing).
- [ ] **~6 GB free disk space & Internet access (first build)**  
  Downloads `rmw_zenoh`, Zenoh, and a Rust toolchain into `.deps/`. The first `omr` run also fetches the official OpenMPTCProuter image (verified against a pinned SHA-256) and Debian for the server container.
- [ ] **Data NICs connected**  
  One NIC per data path. The default `omr.interfaces: "auto"` discovers all of them, assigns IPv4 link-local addresses, and configures `ipv4.never-default` automatically (see [Preparing data paths](#preparing-data-paths-nics-and-wiring)).
- [ ] **One management NIC per PC (SSH / Internet)**  
  The control PC must be able to `ssh` to each robot PC as the robot's ROS user (password auth works; asked once per robot), and the robot's ROS user needs `sudo`.
- [ ] **Clone this repository on every PC**  
  Any directory path works; the pairing code transmits it automatically (`peers[].ssh.repository`).

<details>
<summary>Reference: Ubuntu packages installed automatically</summary>

| Scope | Packages |
|---|---|
| Every PC | `ros-humble-zenoh-cpp-vendor` `python3-colcon-common-extensions` `python3-json5` `patchelf` `build-essential` `cmake` `git` `openssh-client` |
| Control PC | `libevent-dev` `debootstrap` `systemd-container` `avahi-autoipd` |
| Robot PC | `qemu-system-x86` `qemu-utils` `netcat-openbsd` `avahi-autoipd` `openssh-server` |

</details>

---

### Step 2. Build and pair (every PC)

Run on every PC **as the unprivileged ROS user** (do not use `sudo`):

```bash
# 1) Build, create config/node.json5, start Router, configure ~/.bashrc
./multipath setup                # on control PC, pass `--role server` to pin the role

# 2) Print this PC's pairing code
./multipath pair code

# 3) Add the other PC's code (either order)
./multipath pair add <OTHER_PC_CODE>
```

**Pairing notes:**
- On the **control PC**, `pair add` each robot's code; on **each robot PC**, `pair add` the control PC's code.
- In an interactive terminal, `setup` asks whether this PC is the control PC—answer `yes` or pass `--role server` (important for multi-robot setups).
- Each PC's `node.id` defaults to its hostname. If two PCs share a hostname, `pair add` stops and prompts you to run `./multipath init --force --id <NAME>` on one of them, then re-print its code and pair again.
- To enable communication classes and allow rules right away, add the same `communication` section to `config/node.json5` on every PC and check with `./multipath validate` (samples: [`examples/control-pc.json5`](examples/control-pc.json5), [`examples/robot-pc.json5`](examples/robot-pc.json5); multi-robot: [`examples/README.md`](examples/README.md)).

<details>
<summary>Shell environment (<code>~/.bashrc</code>) options</summary>

`setup` appends one managed block at the end of `~/.bashrc`. Every new terminal then uses `rmw_multipath_cpp` and the `ros_domain_id` from `node.json5` (or run `source ~/.bashrc`).

- Overlay your own workspace (e.g., `ros_tcp_endpoint`): `./multipath setup --overlay ~/ros2_ws`
- Earlier lines such as `RMW_IMPLEMENTATION=rmw_zenoh_cpp`, `ZENOH_CONFIG_OVERRIDE`, or another `ROS_DOMAIN_ID` are overridden because the managed block comes last (overridden lines are printed).
- Rewrite: `./multipath shell [--overlay WS]...` / Remove: `./multipath shell --remove` (backup saved at `~/.bashrc.before-multipath-<time>`).
- Leave `~/.bashrc` untouched: pass `--no-shell` and run `source bringup/activate-rmw.sh` in each terminal.

</details>

---

### Step 3. Build OMR (control PC only, once)

Run on the control PC:

```bash
sudo ./multipath omr
```

This single command provisions the control PC and then every robot listed in `peers` over SSH (the first run takes ~15 minutes and may ask for each robot's SSH and sudo password).

| Target | What `sudo ./multipath omr` automates |
|---|---|
| **Control PC** | Builds the MQVPN runtime, creates CA, certificates, MQVPN PSK, and Shadowsocks password in `/etc/rmw-multipath/credentials/`, creates the OMR Server container and one MQVPN server per robot, configures authenticated peer discovery, and enrolls the ROS network service |
| **Each robot PC** | Receives certificates and keys over SSH, creates the OMR Router VM from the official image, attaches data NICs, starts the MQVPN client and MPTCP proxies inside the VM, and enrolls the ROS network service (runs `sudo ./multipath omr-router` automatically) |

- Finishes with a JSON summary; every robot must report **`"ready": true`**.
- If one robot fails, the remaining robots still finish—fix the reported issue and rerun.
- Idempotent: safe to rerun without disrupting unchanged running components.

<details>
<summary>Manual fallback for a robot unreachable over SSH</summary>

The control PC saves the robot's enrollment bundle at `~/rmw-multipath-bundles/<robot>.tar`. Copy it to the robot as `~/.cache/rmw_multipath/omr-bundle.tar` (mode `0600`) and run:

```bash
sudo ./multipath omr-router
```

</details>

#### Ongoing configuration changes (auto-apply vs. rerunning `omr`)

After the first `sudo ./multipath omr` run, **saving `config/node.json5` automatically applies changes** within a few seconds on that PC (`rmw-multipath-apply.path`).

```mermaid
flowchart LR
  EDIT["Edit & save config/node.json5"] --> WATCH["Auto-watcher detects save<br/>(rmw-multipath-apply.path)"]
  WATCH --> VAL{"Validate syntax & policy"}
  VAL -->|"Valid"| APPLY["Auto-apply to Router & links<br/>status: applied"]
  VAL -->|"Invalid"| INV["Keep previous config unchanged<br/>status: invalid (shows error)"]
  VAL -->|"Requires reprovisioning"| BLK["Auto-apply paused<br/>status: blocked"]

  BLK --> RERUN["Rerun on control PC:<br/>sudo ./multipath omr"]

  classDef ok fill:#f0fdf4,stroke:#16a34a,color:#14532d
  classDef warn fill:#fff7ed,stroke:#ea580c,color:#7c2d12
  classDef err fill:#fef2f2,stroke:#dc2626,color:#7f1d1d
  class APPLY ok
  class BLK,RERUN warn
  class INV err
```

> [!IMPORTANT]
> Check the apply state with `./multipath status` (`config_apply`: `applied`, `invalid`, `failed`, or `blocked`). Shared sections such as `communication` still must be saved on every PC.
>
> **Rerun `sudo ./multipath omr` only in these 3 cases:**
> 1. Adding a new robot (`config_apply` names the pending robot)
> 2. After `git pull` (auto-apply stays `blocked` until then because root code runs from the repo; `omr` also rebuilds `install/` when sources change)
> 3. A robot was previously unreachable over SSH

---

### Step 4. Verify

```bash
./multipath status           # every PC: Router, paths, and config_apply status
./multipath verify           # control PC: Topic / Service / Action test with every robot
```

> [!NOTE]
> `verify` starts a test server on each robot over SSH and checks reliable, Transient Local, and best-effort Topics, a Service, and an Action. Because it uses `/multipath_test/*`, run it with a `communication` section without `rules` (unlisted traffic allowed).

---

### Step 5. Use ROS 2 as usual

Open a new terminal and run any existing ROS 2 node or CLI command unchanged:

```bash
# Example: publish on robot PC
ros2 run demo_nodes_cpp talker

# Example: subscribe on control PC
ros2 topic echo /chatter
```

The Zenoh Router starts automatically at login. To restart it manually:

```bash
systemctl --user restart rmw-multipath-router
```

---

## Common commands cheat sheet

| Command | Where to run | Purpose |
|---|---|---|
| `./multipath setup [--role server] [--overlay WS]` | Every PC (ROS user) | Build, create `config/node.json5`, start Router, update `~/.bashrc` |
| `./multipath pair code` | Every PC (ROS user) | Print this PC's pairing code |
| `./multipath pair add <CODE>` | Every PC (ROS user) | Add remote PC to `peers` |
| `sudo ./multipath omr` | Control PC only | Provision OMR Server, every robot's OMR Router VM, PKI, and services |
| `./multipath status` | Every PC (ROS user) | Inspect Router, physical links, tunnels, and `config_apply` status |
| `./multipath verify` | Control PC | End-to-end Topic / Service / Action check against every robot |
| `./multipath validate [FILE]` | Every PC (ROS user) | Validate `node.json5` syntax and constraints without applying |
| `./multipath shell [--overlay WS] [--remove]` | Every PC (ROS user) | Rewrite or remove the managed `~/.bashrc` block |
| `sudo ./multipath enroll` | Target PC | Re-enroll that PC's ROS network service only |
| `./multipath help` | Every PC | Show all available subcommands |

---

## Preparing data paths (NICs and wiring)

Each physical link carrying ROS traffic (wired, Wi-Fi, Rajant, etc.) maps to **one NIC per PC**. Add USB-Ethernet adapters if you need more links.

### Management NIC vs. data NICs

```mermaid
flowchart TB
  subgraph PC["Each PC (Control PC / Robot PC)"]
    MGMT["Management NIC<br/>omr.management_interfaces<br/>- SSH / Internet access<br/>- Has default route<br/>- Never carries ROS data"]
    D1["Data NIC 1<br/>Wired / USB-Ethernet / etc."]
    D2["Data NIC 2<br/>Wi-Fi / Rajant / etc."]
  end

  MGMT --- NET_M["Management network / Internet"]
  D1 ---|"Auto IPv4 link-local 169.254.x.x<br/>No default route"| NET_D1["Data link 1<br/>(works without DHCP)"]
  D2 ---|"Auto IPv4 link-local 169.254.x.x<br/>No default route"| NET_D2["Data link 2<br/>(works without DHCP)"]

  classDef mgmt fill:#fef3c7,stroke:#d97706,color:#78350f
  classDef data fill:#ecfdf5,stroke:#059669,color:#064e3b
  class MGMT mgmt
  class D1,D2 data
```

### Automatic IPv4 link-local addressing (no DHCP or static IP needed)

> [!TIP]
> OMR data paths (MPTCP and MPQUIC) run over automatically assigned **IPv4 link-local addresses (RFC 3927, `169.254.x.x`)**, so **paths work without a DHCP server and without manual IP setup**—including direct PC-to-PC cables and Rajant radios.

- **Assigned by root services (installed by `sudo ./multipath omr`)**:
  - **Control PC**: host `multipath-addresses` service and IPVLAN interfaces in the OMR Server container
  - **Robot PC**: NICs inside the OMR Router VM
  - **Selection & conflict detection**: Avahi (`avahi-autoipd`)
- Overlapping link-local addresses across links remain distinct because each path uses its own routing table.
- Link-local coexists with any DHCP or static IP. You only need DHCP/static IPs when:
  1. Using `omr.discovery: static` with `peers[].addresses` (link-local addresses can change across boots)
  2. Troubleshooting with fixed addresses (e.g., `ping` per path)

### Two requirements for every data NIC

1. **Selected by `omr.interfaces` (both PCs)**: The default `"auto"` includes every physical Ethernet-type NIC (wired, USB-Ethernet, and on the control PC also Wi-Fi) except `omr.management_interfaces` and cellular modems. Robots take wired NICs only because the OMR VM bridges wired NICs. Hot-plugged NICs join and leave automatically. An explicit array restricts usage to the listed NICs.
2. **No default route (`ipv4.never-default yes`)**: Any NIC with a default route is treated as management (SSH/Internet) and never receives link-local or ROS traffic. `omr` and the address service set `never-default` on NetworkManager profiles automatically; a non-NetworkManager data NIC with a default route stops `omr` with an `ERROR`.

| Kind of path | Link-local | DHCP / static | `never-default yes` |
|---|---|---|---|
| Network with a DHCP server (Wi-Fi or wired behind a router) | Automatic | Assigned by DHCP | **Required** |
| Direct PC-to-PC cable | Automatic | Not needed (allowed) | No default route without DHCP; set anyway |
| Rajant or other mesh radio | Automatic | Not needed (assigned if DHCP runs) | Required if DHCP runs |

Remove the default route from an existing DHCP profile (such as Wi-Fi):

```bash
sudo nmcli connection modify "<profile>" ipv4.never-default yes
sudo nmcli connection up "<profile>"
```

Auto-created NetworkManager DHCP profiles ("Wired connection 1", "Profile 1", etc.) do not interfere with link-local when no DHCP server exists; on DHCP networks, apply the setting above or delete them with `sudo nmcli connection delete "<name>"`.

<details>
<summary>Assigning a static address (optional: for <code>static</code> discovery or troubleshooting)</summary>

Using a distinct subnet per path simplifies troubleshooting:

| Path | Control PC | Robot PC |
|---|---|---|
| Wired 1 | `192.168.70.1/24` | `192.168.70.10/24` |
| Wired 2 | `192.168.71.1/24` | `192.168.71.10/24` |
| Rajant | `192.168.72.1/24` | `192.168.72.10/24` |

```bash
nmcli device status                    # find the NIC name (enx..., enp..., ...)

# one profile per path (example: control PC, wired 1); no gateway
sudo nmcli connection add type ethernet ifname <NIC> con-name multipath-wired1 \
  ipv4.method manual ipv4.addresses 192.168.70.1/24 \
  ipv4.never-default yes ipv6.method disabled
sudo nmcli connection up multipath-wired1
```

</details>

### Checking paths & updating `node.json5`

```bash
ip -br addr                                 # every data NIC has a 169.254.x.x address
ip route                                    # no data NIC appears on a default line
cat /run/multipath-addresses/status.json    # control PC: addresses and errors per NIC
./multipath status                          # path and tunnel state
```

Test a single path with `ping -I <your NIC> 169.254.x.x` (using the peer NIC's link-local address from `ip -br addr` on the peer), or ping its static IP.

- `omr.interfaces`: no edits needed with `"auto"` when adding/removing NICs; with an explicit array, list every data NIC on both PCs.
- `peers[].addresses`: the **peer's** DHCP or static IPs (optional for `multicast`, required for `static`; link-local not allowed).
- `application_address`: OMR tunnel address; do not change when physical paths change.

---

## Connecting several robots (multi-robot setup)

One control PC can serve multiple robots over a **shared L2 network** (Rajant mesh, Wi-Fi AP, or L2 switch). One control-PC NIC can reach multiple robots, so **adding robots does not require adding NICs on the control PC**.

### Multi-robot topology

```mermaid
flowchart LR
  subgraph ROBOTS["Multiple Robot PCs (up to 32)"]
    RA["Robot A (robot-a)<br/>OMR Router VM<br/>application_address: 10.200.0.1"]
    RB["Robot B (robot-b)<br/>OMR Router VM<br/>application_address: 10.200.0.1"]
  end

  subgraph SHARED["Shared L2 network<br/>(Rajant mesh / Wi-Fi AP / L2 switch)"]
    NET["Link-local 169.254.x.x<br/>Single NIC shared across robots"]
  end

  subgraph CTRL["Control PC (1 machine)"]
    NIC["Data NIC / IPVLAN<br/>(shared across robots)"]
    subgraph CNS["OMR Server container"]
      MQA["MQVPN server robot-a<br/>(independent scheduler for A)"]
      MQB["MQVPN server robot-b<br/>(independent scheduler for B)"]
      SS["Shadowsocks ssserver<br/>(MPTCP: shared by all)"]
    end
    CZ["Zenoh Router<br/>10.249.0.1<br/>from / to rules separate robots"]
    NIC <--> MQA & MQB & SS
    MQA & MQB & SS <--> CZ
  end

  RA & RB <--> NET <--> NIC

  classDef rNode fill:#f0fdf4,stroke:#16a34a,color:#14532d
  classDef cNode fill:#eff6ff,stroke:#2563eb,color:#1e3a8a
  classDef sNode fill:#fff7ed,stroke:#ea580c,color:#7c2d12
  class RA,RB rNode
  class MQA,MQB,CZ cNode
  class SS,NIC sNode
```

### Single-robot vs. multi-robot

| Part | One robot | Several robots |
|---|---|---|
| MQVPN server (MPQUIC) | One (`multipath-mqvpn-auto-server`) | **One per robot** (`multipath-mqvpn-auto-server-<robot node.id>`). UDP port, overlay subnet, and TUN derive deterministically from the control/robot pair, so robot setup is unchanged |
| Path scheduling | One scheduler | Each robot's MQVPN server schedules over that robot's paths independently |
| Path admission | One robot | At most one path per robot on each NIC; multiple robots may share a NIC |
| Shadowsocks (MPTCP) | One | Shared; every robot opens its own MPTCP connections to the same port |
| MPQUIC scheduler & CC | Robot can change them | Each robot changes only its own MQVPN server |
| MPTCP scheduler & CC | Robot can change them | Shared, so **the control PC's `omr.transports.mptcp` decides**. Matching robot requests pass; different values are refused. Keep identical on all PCs |
| `application_address` | Control `10.249.0.1`, robot `10.200.0.1` | Unchanged; every robot keeps `10.200.0.1` (control PC replies on the accepted socket and never routes to that address) |

> [!NOTE]
> When robots share a control-PC NIC (e.g., Rajant), the MQVPN servers do not coordinate bandwidth sharing; each tunnel's congestion control (`bbr2` by default) manages it.

### Steps

1. **Pin the control PC's role** so hostname ordering cannot override it:
   ```bash
   ./multipath setup --role server      # control PC
   ```
2. **Pair every robot**: On the control PC, run `./multipath pair add <code>` once per robot (`peers` lists all robots). On each robot, `pair add` only the control PC's code.
3. **Share policy**: Use one `communication` across all robots on the control PC and separate robots with `from` / `to` in `rules`. Put the matching `communication` (including relevant rules) on each robot (example: [`examples/multi-robot-control.json5`](examples/multi-robot-control.json5)).
4. **Provision all robots**: Run `sudo ./multipath omr` on the control PC.

After adding or removing a robot, update `peers` (or `pair add`) and rerun `sudo ./multipath omr`. Moving from one robot to several stops the single-robot MQVPN server and replaces it with per-robot servers (reconnecting that robot's tunnel once).

### Limits

- Up to **32 robots** per control PC and up to **8 paths** per MQVPN server.
- Duplicate link-local addresses across two robots prevent admission of that path (Avahi prevents duplicates on one L2 network).
- Cellular paths (LTE/5G) traverse carrier NAT rather than shared L2; building blocks exist (`routed_dhcp` on robot, `routed_ingress` on control), but `omr` does not auto-configure them yet and the control room requires a reachable address (e.g., fixed IP).
- `./multipath verify` checks robots sequentially.
- Hardware multi-robot testing was performed with two robots on wired L2 switches.

---

## Configuration reference (`config/node.json5`)

### File location and lookup order

The only user-edited file is **`config/node.json5`** in this repository on each PC (ignored by `.gitignore`). Everything else is generated from it.

| Kind | Location | Created by |
|---|---|---|
| User configuration | `config/node.json5` (in repo) | `setup` / `pair`; edit only what you need |
| Every field, annotated | [`examples/reference.json5`](examples/reference.json5) | — |
| Generated root files | `/etc/multipath/*.json`, `/etc/rmw-multipath/` | `sudo ./multipath omr` |
| Secrets | `/etc/rmw-multipath/credentials/` (MQVPN PSK & TLS, Shadowsocks), `/var/lib/multipath/pki` (CA) | Generated by `omr` on control PC and copied over SSH; never in Git or printed |

**Lookup order** (first match wins):  
`RMW_MULTIPATH_CONFIG_FILE` → `<repository>/config/node.json5` → `~/.config/rmw_multipath/node.json5` (legacy) → `/etc/rmw-multipath/node.json5`  
(Repository path is embedded at build time and overridable with `RMW_MULTIPATH_REPOSITORY`.)

> [!TIP]
> In everyday use you only hand-edit the **`communication`** section (`node`, `peers`, and `omr` are populated by `setup` and `pair add`). Validate with `./multipath validate` before saving; after the first `sudo ./multipath omr`, saving `node.json5` auto-applies within seconds (check `config_apply` in `./multipath status`).

---

### `communication`: classes and allow rules

Without `communication`, all traffic crosses in one `default` class (priority 5, MPQUIC), like `rmw_zenoh`.

> [!IMPORTANT]
> Once at least one rule is listed, **unlisted Topics, Services, and Actions never leave the PC** (default `unlisted: "deny"`). Local ROS traffic within one PC is unaffected.  
> Keep `communication` identical on communicating PCs.

**Example (three-class setup)**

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

#### Classes (`classes.<name>`)

| Key | Values | Effect |
|---|---|---|
| `priority` | `1` (highest)–`7` | Zenoh send order and wire DSCP: `1→46(EF)`, `2→34(AF41)`, `3→26(AF31)`, `4→18(AF21)`, `5→0(BE)`, `6→8(CS1)`, `7→1(LE)`. DSCP and ports are derived automatically |
| `reliability` | `reliable` / `best_effort` / `inherit` | `reliable`: wait under congestion, no drops. `best_effort`: drop old samples for latency. `inherit`: follow publisher QoS (MPQUIC only). Services/Actions require `reliable` or `inherit` |
| `transport` | `mpquic` / `mptcp` | `mpquic`: UDP-based, robust to delay/loss. `mptcp`: TCP reliable byte stream (incompatible with `best_effort`) |
| `express` | `true` / `false` (default: `true` for priority ≤ 2) | Send immediately without batching (lower latency, lower efficiency) |
| `maximum_frequency_hz` | positive number | Sender-side rate cap (Topics only) |
| `bandwidth_limit_mbps` | positive number | Egress bandwidth cap for this class (excess dropped) |
| `queue_size` | `1`–`16` (default: `2`) | Send buffer count (larger absorbs bursts, adds latency). Shared per Zenoh priority; last class written with the same `priority` wins |
| `timeout_ms` | `1`–`3600000` (default: `300000`) | Reply timeout for Services and Actions |
| `congestion_control` | `block` / `drop` (default: `block` for `reliable`, else `drop`) | Queue-full behavior: wait (`block`) or drop new message (`drop`), independent of `reliability` |
| `allow_reliable_compatibility` | `true` / `false` (default) | Allows `best_effort`/`inherit` with `transport: "mptcp"` (also set `omr.transports.mptcp.reliable_compatibility: true`) |

#### Rules (`rules[]`)

| Key | Values | Effect |
|---|---|---|
| `kind` | `topic` / `service` / `action` | One `action` rule permits SendGoal, Cancel, Result, Feedback, and Status together |
| `name`, `type` | exact ROS name & type (e.g., `std_msgs/msg/String`); both required | Target traffic (no wildcards); `type` category (`msg`/`srv`/`action`) must match `kind` |
| `class` | name defined in `classes` | Communication class applied |
| `from`, `to` | `node.id` / `peers[].id` | Direction (Topic: publisher → subscriber; Service/Action: caller → server) |
| `allow` | `true` (default) / `false` | `false` blocks explicitly |
| `bidirectional` | default `true` for Service/Action, `false` for Topic | Also allow the reverse direction |
| `timeout_ms` | `1`–`3600000` (default: class `timeout_ms`) | Override reply timeout for this Service or Action |

#### Section-wide settings (directly under `communication`)

| Key | Values | Effect |
|---|---|---|
| `unlisted` | `allow` / `deny` (default: `allow` without `rules`, else `deny`) | Whether unlisted traffic leaves the PC (`allow` + `rules` not supported yet) |
| `defaults.class` | class name (default: sole class, else `default`) | Class for rules omitting `class` and for `unlisted: "allow"` traffic |

---

### `omr`: paths and transports

| Key | Values | Effect |
|---|---|---|
| `interfaces` | `"auto"` (default) / array of NIC names | Data paths (`auto`: all physical NICs except `management_interfaces` and cellular modems; robot: wired only; hot-plug aware). Explicit list restricts to named NICs |
| `management_interfaces` | array of NIC names | Interfaces never used for ROS traffic (SSH/Internet) |
| `discovery` | `multicast` (default) / `static` | Peer discovery mode (`static` uses only `peers[].addresses`) |
| `application_address` | IPv4 address (e.g., `10.249.0.1`) | This PC's address inside the OMR tunnel |
| `transports.mpquic.scheduler` | `wlb` (default) / `minrtt` / `wlb_udp_pin` / `backup_fec` | MPQUIC packet scheduling: `wlb` weighted spreading by path state, `minrtt` lowest-latency path, `wlb_udp_pin` `wlb` with per-UDP-flow path pinning, `backup_fec` backup paths + FEC |
| `transports.mpquic.congestion_control` | `bbr2` (default) / `bbr` / `cubic` / `none` | MPQUIC CC: `bbr2`/`bbr` bandwidth+delay estimation for low latency, `cubic` loss-based, `none` disabled (testing only) |
| `transports.mptcp.scheduler` | `default` | MPTCP subflow selection (current OMR VM kernel offers `default` only) |
| `transports.mptcp.congestion_control` | `cubic` (default) / `reno` | MPTCP CC (limited to algorithms supported by both PCs) |
| `transports.*.enabled` | `true` / `false` | Enable or disable the transport |
| `overlay_ipv4` | private network `/16` or larger (default: `10.248.0.0/15`) | Tunnel address range (change only on overlap) |
| `transports.*.reliable_compatibility` | `true` / `false` (default) | Allows `best_effort`/`inherit` classes on this transport (MPTCP always retransmits, delivering as `reliable`); requires class-level `allow_reliable_compatibility: true` as well |
| `role` | `server` / `router` (default: `node.role`) | Omit; if written, must equal `node.role` |
| `control_socket` | absolute path (default: `/run/rmw-multipath/omr.sock`) | Socket between Router and root management service (normally omitted) |

---

### `node`: this PC

| Key | Values | Effect |
|---|---|---|
| `id` | identifier starting with lowercase letter (default: hostname) | Name used in rule `from` / `to` |
| `role` | `server` / `router` | `server` = OMR Server (control), `router` = OMR Router (robot). Set by `pair` |
| `ros_domain_id` | integer (default: `ROS_DOMAIN_ID`) | This PC's ROS domain |
| `logical_domain` | integer (default: `ros_domain_id`) | Domain shared by both PCs; PCs connect even with differing `ROS_DOMAIN_ID` if this matches |
| `router_id` | lowercase hex, up to 32 digits (default: derived from `id`) | Zenoh Router id. Normally omitted; if set, match it in the peer's `peers[].zenoh_id` |

---

### `peers`: remote PCs

Normally populated automatically by `./multipath pair add`.

| Key | Values | Effect |
|---|---|---|
| `id` | peer's `node.id` | Name of the peer in rules |
| `addresses` | array of IP addresses | Candidate addresses for peer discovery (required with `omr.discovery: static`) |
| `transports` | subset of `mpquic` / `mptcp` (default: both) | Transports allowed with this peer |
| `application_address` | IPv4 address | Peer's address inside the OMR tunnel (set together with `omr.application_address`) |
| `zenoh_id` | lowercase hex (default: derived from peer `id`) | Peer's Zenoh Router id; set only when peer sets `node.router_id` |
| `interfaces` | `"auto"` (default) / array of NIC names | Local NICs accepting Zenoh connections from this peer (`auto` authenticates by Zenoh id without NIC filtering) |
| `overlay_slot` | `0`–`8191` (default: derived from both `id`s) | Tunnel `/29` slot; set only if `validate` reports a collision |
| `mpquic_udp_port` | `1024`–`65535` (default: derived from both `id`s) | UDP port of this robot's MQVPN server; set only if `validate` reports a collision |
| `ssh` | `{user, host, repository}` | Control PC only: how `omr` reaches this robot (populated from pairing code; edit if reached differently) |

---

### Other keys

<details>
<summary>Top-level, <code>zenoh</code>, and reserved keys (normally omitted)</summary>

#### Top level

| Key | Values | Effect |
|---|---|---|
| `schema_version` | `3` (default) | File format version (written by `setup`) |

#### `zenoh`: Zenoh behavior

| Key | Values | Effect |
|---|---|---|
| `queries_default_timeout_ms` | `1000`–`3600000` (default: `600000`) | Default timeout of Zenoh queries (underlying Services) |
| `shared_memory` | `true` / `false` (default) | Use shared memory for intra-PC traffic (experimental upstream) |
| `local_socket` | `"auto"` (default) / absolute path | UNIX socket between ROS nodes and Router (`auto` uses `XDG_RUNTIME_DIR`) |

#### Accepted but currently without effect (reserved)

Accepted without error but currently no-ops—no need to write them.

| Key | Current behavior |
|---|---|
| `monitoring.enabled`, `monitoring.interval_seconds`, `monitoring.history_database` | Root services observe paths and VPNs at fixed intervals |
| `security.ca_file`, `security.certificate_file`, `security.private_key_file`, `security.peer_state_directory` | Certificates and keys are created and distributed by `sudo ./multipath omr` into fixed locations (see [File location and lookup order](#file-location-and-lookup-order)) |
| `zenoh.multicast_scouting` | Peer discovery is handled by OMR authenticated discovery; Zenoh multicast scouting is always off |
| `omr.server`, `omr.state_directory` | Managed directly by root services |
| `peers[].namespaces` | Informational only; restrict traffic using `rules` |
| `peers[].certificate_common_name` | Informational only; peers authenticate by `omr`-issued certificates and ids |

Annotated full reference: [`examples/reference.json5`](examples/reference.json5).

</details>

---

## Operations and technical details

### Manual root enrollment

`sudo ./multipath omr` runs `sudo ./multipath enroll` on every PC. Running `enroll` alone re-enrolls one PC's ROS network service from its `node.json5` and the delegation written by `omr`.

<details>
<summary>Individual steps automated by <code>enroll</code> (for custom deployments)</summary>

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

</details>

Enrollment bounds which interfaces, peers, routes, ports, and credentials the root service may use; the node file cannot expand that authority.

### Network behavior

- **Separate freshness-aware observations**: The privileged manager tracks physical connectivity, peer reachability, VPN establishment, usable paths, ROS delivery, and request/reply success separately. Every observation carries an acquisition time and expiry; expired data becomes `STALE` or `UNKNOWN`.
- **Dynamic path lifecycle & failover**: Interfaces are chosen only from administrator-enrolled candidates with management paths excluded. The manager handles link addition/removal, degradation to a single path, waiting through total loss, and rejoining restored paths, using protocol-native failover where available. A displayed subflow or path alone is not treated as proof that payload bytes traversed it.
- **Transactional configuration apply**: Apply spans generated files, routing, traffic control, backend state, and services transactionally. Failures roll back to the last known configuration and report incomplete recovery explicitly.

### Repository layout

| Path | Purpose |
|---|---|
| [`multipath`](multipath) | Command-line entry point |
| [`ros2_ws/src/rmw_multipath_cpp/`](ros2_ws/src/rmw_multipath_cpp/) | C++ RMW and Router core |
| [`control/multipath/`](control/multipath/) | Configuration, policy, Router runtime, OMR boundary, and root services |
| [`bringup/`](bringup/) | Build, enrollment, OMR Server/Router provisioning, services, fault injection, and evaluation launchers |
| [`examples/`](examples/) | Configuration examples ([`examples/README.md`](examples/README.md)) |
| [`tests/`](tests/) | Unit tests (`python3 -m pytest`), two-PC verification, live and performance tests |
| [`docs/`](docs/) | Specifications, validation records, limitations, and licenses ([`docs/README.md`](docs/README.md)) |
| [`patches/`](patches/) | Third-party patch records |
| `.deps/`, `build/`, `install/`, `log/`, `evidence/`, `state/` | Generated locally; not tracked |

### Tests, documentation, and license

#### Tests

```bash
python3 -m pytest            # unit tests, no network changes
./multipath verify           # control PC: Topic / Service / Action with every robot
```

For detailed single-robot development checks (per-class load, per-path bytes, DSCP), use `tests/omr_two_pc_verify.py` (expects `/multipath_test/*` verification policy rules, `--interfaces`, `--robot`, and `sudo -n` on both PCs).

#### Documentation

See [`docs/README.md`](docs/README.md). [`docs/COMMUNICATION_SPEC_FOR_AI_20261208.md`](docs/COMMUNICATION_SPEC_FOR_AI_20261208.md) describes the current communication path in detail, and [`docs/MULTI_ROBOT_SPEC_FOR_AI_20261208.md`](docs/MULTI_ROBOT_SPEC_FOR_AI_20261208.md) covers the multi-robot architecture.

#### License

- **Apache-2.0**, except `bringup/omr-multipath-mqvpn` (**GPL-2.0-only**, as it runs inside the OMR appliance and extends an OMR script).
- OpenMPTCProuter, Zenoh, and MQVPN are not included in this repository; they are downloaded at build or setup time under their own licenses.

> [!WARNING]
> Whoever redistributes a built OMR appliance image takes on the GPL obligations of OpenMPTCProuter. See [`LICENSE`](LICENSE), [`NOTICE`](NOTICE), and [`docs/DEPENDENCIES.txt`](docs/DEPENDENCIES.txt).
