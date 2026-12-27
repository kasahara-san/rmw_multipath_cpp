# Configuration examples

You normally need none of these: `./multipath setup` writes `config/node.json5`, and every ROS name then crosses the network.

| File | Use |
|---|---|
| [`control-pc.json5`](control-pc.json5) | What `setup` writes, plus a `communication` section that chooses which names cross and with what priority |
| [`reference.json5`](reference.json5) | Every field, annotated |

To choose what crosses, copy only the `communication` section into `config/node.json5` on the control PC and on each robot it names, and use your own node ids in `from` / `to`. With several robots, add rules for each of them. Check the file before saving it:

```bash
./multipath validate config/node.json5
```

Once `sudo ./multipath omr` has run, saving applies the file on that PC; `./multipath status` shows the result (`config_apply`).
