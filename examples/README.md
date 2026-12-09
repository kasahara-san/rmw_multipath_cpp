# Configuration examples

`./multipath setup` and `./multipath pair add` write `config/node.json5` for you. By hand you normally write only the `communication` section: which ROS names cross the network, with which priority and transport. Start from these samples:

| File | Use |
|---|---|
| [`control-pc.json5`](control-pc.json5) | Control PC with one robot: what `setup` and `pair` write, plus a `communication` section (topics both ways, a Service and an Action, four classes) |
| [`robot-pc.json5`](robot-pc.json5) | The robot PC that goes with it (same `communication`) |
| [`multi-robot-control.json5`](multi-robot-control.json5) | Control PC with two robots; `rules` separate them with `from` / `to` |
| [`multi-robot-a.json5`](multi-robot-a.json5), [`multi-robot-b.json5`](multi-robot-b.json5) | The two robot PCs that go with it |
| [`simple-server.json5`](simple-server.json5) | The smallest file: no `communication`, so every ROS name crosses the network in one class |
| [`reference.json5`](reference.json5) | Every field, with comments |

Replace the node ids, the management NIC (`eno1`) and the `ssh` entries with yours, or keep the ones `pair add` wrote and copy only `communication`. Check a file before saving it as `config/node.json5`:

```bash
./multipath validate examples/control-pc.json5
```

Once `sudo ./multipath omr` has run, saving `config/node.json5` applies it on that PC; `./multipath status` shows the result (`config_apply`).

Used by tests and development, not needed for normal use:

| File | Use |
|---|---|
| `minimal.json5` | Explicit classes and rules with fixed Zenoh ids (live tests) |
| `letnote-v3-*.json5` | A recorded physical testbed profile |
| `generic-loopback.yaml` | Internal schema of the root backend request validator tests |
| `omr-delegation.example.json` | Administrator enrollment example (written by `omr`) |
| `performance-evaluation-paths.json` | Test-path description for repeatable evaluation |
