# config/

`node.json5` in this directory is the default node configuration of this PC.
`./multipath init` (or `./multipath setup`) writes it and `./multipath pair add`
updates it. Everything in this directory except this README is ignored by Git.

Lookup order: `RMW_MULTIPATH_CONFIG_FILE` → `config/node.json5` (this directory)
→ `~/.config/rmw_multipath/node.json5` → `/etc/rmw-multipath/node.json5`.

このディレクトリの `node.json5` が、このPCの既定の設定ファイルです。
`./multipath init`（または `./multipath setup`）が作成し、`./multipath pair add` が更新します。
この README 以外は Git の管理対象外です。
