# Configuration examples

`./multipath setup` and `./multipath pair add` generate `config/node.json5` for you. By hand, you normally edit only the `communication` section (which ROS names cross the network, with what priority and transport).

## Standard samples

| File | Use |
|---|---|
| [`control-pc.json5`](control-pc.json5) | Control PC with one robot: output of `setup` & `pair` plus a `communication` section (topics both ways, a Service, an Action, four classes) |
| [`robot-pc.json5`](robot-pc.json5) | Matching robot PC (same `communication`) |
| [`multi-robot-control.json5`](multi-robot-control.json5) | Control PC with two robots (`rules` separate them via `from` / `to`) |
| [`multi-robot-a.json5`](multi-robot-a.json5), [`multi-robot-b.json5`](multi-robot-b.json5) | Matching two robot PCs |
| [`simple-server.json5`](simple-server.json5) | Minimal config: no `communication`, so every ROS name crosses the network in one class |
| [`reference.json5`](reference.json5) | Full annotated reference of every field |

### How to apply a sample

Replace node IDs, management NIC (`eno1`), and `ssh` entries with yours—or keep what `pair add` generated and copy only `communication`. Validate before saving as `config/node.json5`:

```bash
./multipath validate examples/control-pc.json5
```

> [!TIP]
> Once `sudo ./multipath omr` has run, saving `config/node.json5` applies it automatically on that PC; check `./multipath status` (`config_apply`).

## Test and development files

Not needed for normal use:

| File | Use |
|---|---|
| [`minimal.json5`](minimal.json5) | Explicit classes and rules with fixed Zenoh IDs (live tests) |
| [`letnote-v3-control.json5`](letnote-v3-control.json5), [`letnote-v3-robot.json5`](letnote-v3-robot.json5) | Recorded physical testbed profiles (`letnote-v3-*.json5`) |
| [`generic-loopback.yaml`](generic-loopback.yaml) | Internal schema for root backend request validator tests |
| [`omr-delegation.example.json`](omr-delegation.example.json) | Administrator enrollment example (written by `omr`) |
| [`performance-evaluation-paths.json`](performance-evaluation-paths.json) | Test-path description for repeatable evaluation |
