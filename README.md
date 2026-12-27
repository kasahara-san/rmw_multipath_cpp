<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.svg">
  <img src="docs/logo-light.svg" width="720" alt="rmw_multipath_cpp">
</picture>

**English** | [日本語](README.ja.md)

</div>

> [!WARNING]
> **Prototype.** This is an unstable version under development. Behavior, configuration format and commands may change without notice. Do not use it in production or for safety-critical purposes.

## Features

- **No code changes**: existing ROS 2 Humble nodes run as they are
- **Several links at once**: wired, Wi-Fi and mesh radio, combined with MPTCP / MPQUIC
- **Priority per communication**: set it for each topic, service and action
- **Control over what is sent**: add rules, and only the traffic you allow leaves the PC
- **One-command network setup**: run it on the control PC to set up as many as 32 robots

Blue: commands, green: state, yellow: logs, gray: traffic not allowed

### Send and receive over multiple links

<p align="center"><img src="docs/hero.svg" width="960" alt="A robot and a control PC exchange ROS 2 traffic over wired, Wi-Fi and mesh links at the same time."></p>

### Prioritize each ROS 2 communication at L3, L4 and L7

<p align="center"><img src="docs/priority.svg" width="960" alt="ROS 2 traffic is sorted by topic at L7, given its own port at L4 and a DSCP mark at L3. Commands pass while logs wait, and a topic that is not allowed stops at L7."></p>

### Recover seamlessly when any link is lost

<p align="center"><img src="docs/failover.svg" width="960" alt="Wi-Fi is cut, traffic continues over the wired and mesh links, and Wi-Fi rejoins. 99.7% was delivered in a test with a 12 second cut."></p>

<details>
<summary><b>How it differs from other RMWs</b></summary>
<br>

<img src="docs/compare.svg" width="960" alt="Top: rmw_zenoh with default settings sends everything over one link and stops while it is cut. Bottom: rmw_multipath_cpp stops a topic that is not allowed at the sender and keeps the rest flowing over other links.">

| | rmw_zenoh (default settings) | rmw_multipath_cpp |
|---|---|---|
| Links to one peer | One | Several at once |
| Priority | Same for all traffic | Per topic, service and action |
| What leaves the PC | Everything | Only what your rules allow |

rmw_zenoh can also do access control and priorities if you add them to its [configuration file](https://github.com/ros2/rmw_zenoh/blob/rolling/rmw_zenoh_cpp/config/DEFAULT_RMW_ZENOH_ROUTER_CONFIG.json5). Among the DDS-based RMWs, Fast DDS uses [all network interfaces](https://fast-dds.docs.eprosima.com/en/latest/fastdds/transport/interfaces.html) by default, and Cyclone DDS has an option to send [the same data over several](https://cyclonedds.io/docs/cyclonedds/latest/config/config_file_reference.html). This RMW uses MPTCP and MPQUIC to schedule traffic across the links.

</details>

## Get started

<p align="center"><img src="docs/roles.svg" width="960" alt="The control PC is the computer an operator uses at a desk. A robot PC is the computer on board each robot. One control PC connects to 1 to 32 robot PCs."></p>

<details>
<summary><b>What you need</b></summary>
<br>

- Ubuntu 22.04 with [ROS 2 Humble](https://docs.ros.org/en/humble/Installation/Ubuntu-Install-Debs.html), and about 6 GB of free disk space
- One network interface for SSH and internet access
- One more interface per data link (robot PCs: wired or USB-Ethernet only, so connect Wi-Fi and mesh through a radio with a wired port)
- SSH access from the control PC to each robot PC, as a user who can run `sudo` there

</details>

**1.** Each robot PC: install (answer `2` for the role). It ends by printing one line for the control PC

```sh
sudo apt install -y git
git clone https://github.com/kasahara-san/rmw_multipath_cpp.git
cd rmw_multipath_cpp
./multipath setup
```

**2.** Control PC: install with the same commands (answer `1`), then paste the line from each robot. Finish with an empty line and answer `Y` to build the network, robots included (about 15 minutes the first time; it asks for each robot's SSH and `sudo` passwords)

```text
> ./multipath pair add rmwmp1-...     <- one line per robot
>                                     <- empty line: done
ROS_DOMAIN_ID is 10 on this PC. Set the same value on all robot PCs?
yes or no [yes]:                      <- no: each robot keeps its own
Set up this PC and these robots now ...? [Y/n]
```

**3.** Control PC: check the connection

```sh
./multipath verify
```

**4.** Open a new terminal and use ROS 2 as usual

```sh
ros2 run demo_nodes_cpp talker    # robot PC
ros2 topic echo /chatter          # control PC
```

<details>
<summary><b>Stop and restart</b></summary>
<br>

After `setup`, everything starts by itself at every login. Run these on the PC you want to stop.

| To | Stop | Start again |
|---|---|---|
| Pause it | `./multipath stop` (until the next login) | `./multipath start` |
| Pause the container or VM too | `./multipath stop`, then `sudo ./multipath omr-stop` (until the next boot) | `sudo ./multipath omr-start`, then `./multipath start` |
| Use another RMW in one terminal | `export RMW_IMPLEMENTATION=rmw_fastrtps_cpp` | Open a new terminal |
| Turn it off, also after a reboot | `sudo ./multipath down` | Repeat the steps above from **1** |

`stop` stops the Router that relays ROS 2 traffic. `down` also stops OpenMPTCProuter and the network services, and removes the `~/.bashrc` block. Stop your ROS 2 nodes first.

`start` does not work after `down`. Run `./multipath setup` on each robot PC you shut down, then on the control PC (no `git clone` needed). The control PC needs it even if you shut down only a robot. `node.json5` and the pairing are kept, so `setup` does not ask for the role; skip the pasting with an empty line and answer `Y`.

</details>

<details>
<summary><b>If something fails</b></summary>
<br>

Start with `./multipath status`, which shows the Router, the links and whether your settings were applied.

| Symptom | What to do |
|---|---|
| You want to add a robot later | Run `./multipath setup` on it, run the line it prints on the control PC, then `sudo ./multipath omr` |
| You want another `ROS_DOMAIN_ID` | `./multipath domain <N>` on that PC. PCs with different values still communicate. To give every robot the same value: `./multipath domain --robots same` on the control PC, then `sudo ./multipath omr` |
| You need a robot's line again | Run `./multipath pair code` on the robot |
| Two PCs share a name | On the robot, run `./multipath init --force --role router --id <NAME>`, then `./multipath pair code`, and paste the new code on the control PC |
| `omr` failed for one robot | Fix the reported problem and run `sudo ./multipath omr` again. It is safe to repeat |
| `omr` cannot reach a robot over SSH | [Install it by hand](docs/GUIDE.md#step-3-build-omr-control-pc-only-once) |
| `verify` fails after you added rules | It uses `/multipath_test/*`, which your rules block. Run it with `rules` removed |
| A link is not used | Check that its interface [has no default route](docs/GUIDE.md#two-requirements-for-every-data-nic) |
| `config_apply` is `blocked` | Run `sudo ./multipath omr` on the control PC. This is needed after `git pull` or adding a robot |

</details>

<details>
<summary><b>Set priorities and choose what is sent</b></summary>
<br>

With nothing set, all traffic crosses with the same priority.

To pass only some of it, start from the example in the `config/node.json5` that `setup` wrote: it is commented out and already names your PCs. Remove the `//` on both PCs, and only `/chatter` crosses, in both directions.

```json5
communication: {
  rules: [
    { kind: "topic", name: "/chatter", type: "std_msgs/msg/String",
      from: "control", to: "robot", bidirectional: true },
  ],
}
```

To give traffic different priorities as well, add `classes`:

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

`from` and `to` are the `node.id` of each PC, by default its hostname plus four digits. Once you add a rule, anything not listed stays on its own PC.

Saving the file applies it within seconds. Check it first with `./multipath validate`. Every field is described in [reference.json5](docs/reference.json5).

</details>

<details>
<summary><b>About the numbers and priorities shown</b></summary>
<br>

- **99.7%** is the share of messages received in a hardware test that cut one of three links, a Wi-Fi link, for 12 seconds under 20 Mbps of ROS 2 traffic. It was 99.7% with MPQUIC and 99.8% with MPTCP, one run each, over two Wi-Fi links and a mesh radio ([test record](docs/PERFORMANCE_EVALUATION_20261207.txt)).
- Priorities decide the order of sending. They do not guarantee delivery or a maximum delay ([limitations](docs/LIMITATIONS.txt)).
- The links, ports and DSCP values are examples. Ports and DSCP are set automatically from your classes and priorities.

</details>

<details>
<summary><b>Learn more</b></summary>
<br>

- [Guide](docs/GUIDE.md): architecture, wiring, several robots, all commands, operations
- [Configuration](docs/CONFIGURATION.md): every key of `config/node.json5`
- [All documents](docs/README.md): specifications and validation records

Built on [rmw_zenoh](https://github.com/ros2/rmw_zenoh), with MPTCP and MPQUIC through [OpenMPTCProuter](https://www.openmptcprouter.com/) (OMR).

</details>

## License

[Apache License 2.0](LICENSE), except `bringup/omr-multipath-mqvpn`, which is GPL-2.0-only. No warranty.

OpenMPTCProuter, Zenoh and MQVPN are downloaded during setup under their own licenses. If you redistribute a built OMR image, you must meet the GPL obligations of OpenMPTCProuter. See [NOTICE](NOTICE) and [dependencies](docs/DEPENDENCIES.txt).
