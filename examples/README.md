# Generic configuration examples

Files in this directory describe the reusable middleware without assuming a robot model, ROS namespace, NIC name, or address.

| File | Use |
|---|---|
| `simple-server.json5` | Two-PC setup as written by `multipath init` and `multipath pair`; all ROS traffic crosses the WAN |
| `minimal.json5` | Smallest example with explicit classes and WAN rules (deny-by-default) |
| `reference.json5` | All supported schema-v3 fields with comments |
| `multi-robot-control.json5` | One control PC with multiple peers |
| `multi-robot-a.json5`, `multi-robot-b.json5` | Peer configurations for the multi-robot example |
| `generic-loopback.yaml` | Internal schema used by the root backend request validator tests |
| `omr-delegation.example.json` | Administrator enrollment example |
| `performance-evaluation-paths.json` | Test-path description for repeatable evaluation |
| `letnote-v3-*.json5` | A recorded physical testbed profile; replace its hardware values |

Normally no file needs to be written by hand: `multipath init` creates `config/node.json5` in the repository and `multipath pair` adds the other PC. Edit the file only to set priorities or to restrict which ROS names cross the WAN; the other examples show those fields.

Validate a file before rendering or starting it:

```bash
./multipath validate examples/minimal.json5
```
