<div align="center">

**English** | [日本語](README.ja.md)

<img src="docs/hero.svg" width="960" alt="ROS 2 traffic between a robot and a control PC over three links. One link drops, the other two carry on, and it rejoins.">

</div>

An RMW for ROS 2 Humble that connects robots to a control PC over several links at once, such as wired, Wi-Fi and mesh radio. Your nodes run unchanged.

- **Survives link loss.** Traffic moves to the remaining links, and a restored link rejoins on its own.
- **Keeps commands moving.** Commands, state and logs travel in separate flows, each with its own priority.
- **Sends only what you allow.** List the topics, services and actions that may leave the PC. The rest stays local.

It builds on [rmw_zenoh](https://github.com/ros2/rmw_zenoh), and uses MPTCP and MPQUIC through [OpenMPTCProuter](https://www.openmptcprouter.com/) (OMR).

## Setup

You need one **control PC** (operator side) and one or more **robot PCs**, up to 32. Every PC needs:

- Ubuntu 22.04 with [ROS 2 Humble](https://docs.ros.org/en/humble/Installation/Ubuntu-Install-Debs.html), and about 6 GB of free disk space
- One network interface for SSH and internet access
- One more interface per data link (robot PCs: wired or USB-Ethernet only)

The control PC must be able to SSH into each robot PC, as a user who can run `sudo` there.

---

**1.** On **every PC**, download and build

```sh
sudo apt install -y git
git clone https://github.com/kasahara-san/rmw_multipath_cpp.git
cd rmw_multipath_cpp
./multipath setup
```

When asked if this is the control PC, answer `y` on the control PC only. Setup ends by printing this PC's pairing code.

**2.** Pair the PCs by exchanging codes

```sh
./multipath pair add <CODE>
```

On the control PC, run this once for each robot's code. On each robot PC, run it with the control PC's code.

**3.** On the **control PC**, build the multipath network

```sh
sudo ./multipath omr
```

This sets up the control PC, then every robot over SSH. The first run takes about 15 minutes. It is done when every robot reports `"ready": true`.

**4.** On the **control PC**, check the connection

```sh
./multipath verify
```

**5.** Open a new terminal on each PC and use ROS 2 as usual

```sh
ros2 run demo_nodes_cpp talker    # robot PC
ros2 topic echo /chatter          # control PC
```

---

<details>
<summary><b>If something fails</b></summary>
<br>

Start with `./multipath status`, which shows the Router, the links and whether your settings were applied.

| Symptom | What to do |
|---|---|
| `pair add` says two PCs share a name | On one of them, run `./multipath init --force --id <NAME>`, then `./multipath pair code`, and pair again |
| `omr` failed for one robot | Fix the reported problem and run `sudo ./multipath omr` again. It is safe to repeat |
| `omr` cannot reach a robot over SSH | [Install it by hand](docs/GUIDE.md#step-3-build-omr-control-pc-only-once) |
| `verify` fails after you added rules | It uses `/multipath_test/*`, which your rules block. Run it with `rules` removed |
| A link is not used | Check that its interface [has no default route](docs/GUIDE.md#two-requirements-for-every-data-nic) |
| `config_apply` is `blocked` | Run `sudo ./multipath omr` on the control PC. This is needed after `git pull` or adding a robot |

</details>

## Choose what crosses the network

Out of the box, all ROS 2 traffic crosses with the same priority. To control it, add a `communication` section to `config/node.json5`, identical on every PC:

```json5
communication: {
  classes: {
    command: { priority: 1, reliability: "reliable",    transport: "mpquic" },
    state:   { priority: 3, reliability: "best_effort", transport: "mpquic" },
  },
  rules: [
    { kind: "action", name: "/robot/move",  type: "example_interfaces/action/Fibonacci",
      class: "command", from: "control", to: "robot" },
    { kind: "topic",  name: "/robot/state", type: "std_msgs/msg/String",
      class: "state",   from: "robot",   to: "control" },
  ],
}
```

`from` and `to` are the `node.id` of each PC, which is its hostname by default. Once you add a rule, anything not listed stays on its own PC.

Saving the file applies it within seconds. Check it first with `./multipath validate`. Ready-made samples are in [examples](examples/README.md).

## How it works

```mermaid
flowchart LR
  A["ROS 2 nodes"] <--> B["Zenoh Router<br/>what to send, at what priority"]
  B <--> C["OMR<br/>which link carries it"]
  C <--> L1["Link 1"] & L2["Link 2"] & L3["Link 3"]
  L1 & L2 & L3 <--> D["OMR"]
  D <--> E["Zenoh Router"]
  E <--> F["ROS 2 nodes"]
```

ROS 2 nodes and the Zenoh Router run without root. Only OMR, isolated in a VM on the robot and a container on the control PC, and its management services run as root.

## Documentation

| | |
|---|---|
| [Guide](docs/GUIDE.md) | Architecture, wiring, several robots, all commands, operations |
| [Configuration](docs/CONFIGURATION.md) | Every key of `config/node.json5` |
| [Limitations](docs/LIMITATIONS.txt) | Constraints and unverified behavior |
| [All documents](docs/README.md) | Specifications and validation records |

## License

[Apache License 2.0](LICENSE), except `bringup/omr-multipath-mqvpn`, which is GPL-2.0-only. No warranty.

OpenMPTCProuter, Zenoh and MQVPN are downloaded during setup under their own licenses. If you redistribute a built OMR image, you must meet the GPL obligations of OpenMPTCProuter. See [NOTICE](NOTICE) and [dependencies](docs/DEPENDENCIES.txt).
