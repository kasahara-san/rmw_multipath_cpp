# `config/`

## English

`node.json5` in this directory is the default node configuration for this PC.

- Created by `./multipath init` (or `./multipath setup`)
- Updated by `./multipath pair add`
- Everything in this directory except this `README.md` is ignored by Git

**Config lookup order** (first file found is used):

1. `RMW_MULTIPATH_CONFIG_FILE`
2. `config/node.json5` *(this directory)*
3. `~/.config/rmw_multipath/node.json5`
4. `/etc/rmw-multipath/node.json5`

---

## 日本語

このディレクトリの `node.json5` が、この PC の既定の設定ファイルです。

- `./multipath init`（または `./multipath setup`）が作成し、`./multipath pair add` が更新します
- この `README.md` 以外は Git の管理対象外です

**設定ファイルの探索順**（最初に見つかったファイルを使用）：

1. `RMW_MULTIPATH_CONFIG_FILE`
2. `config/node.json5` *（このディレクトリ）*
3. `~/.config/rmw_multipath/node.json5`
4. `/etc/rmw-multipath/node.json5`
