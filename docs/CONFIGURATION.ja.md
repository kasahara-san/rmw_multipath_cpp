# 設定リファレンス

[English](CONFIGURATION.md) | **日本語**

`config/node.json5` の全項目です。セットアップと運用は [GUIDE.ja.md](GUIDE.ja.md) にあります。

## 目次

- [ファイルの配置と探索順](#ファイルの配置と探索順)
- [`communication`：通信クラスと許可ルール](#communication通信クラスと許可ルール)
  - [クラス定義（`classes.<名前>`）](#クラス定義classes名前)
  - [許可ルール（`rules[]`）](#許可ルールrules)
  - [全体設定（`communication` 直下）](#全体設定communication-直下)
- [`omr`：回線とトランスポート](#omr回線とトランスポート)
- [`node`：この PC 自身](#nodeこの-pc-自身)
- [`peers`：相手の PC](#peers相手の-pc)
- [その他の項目](#その他の項目)
  - [ファイルの先頭](#ファイルの先頭)
  - [`zenoh`：Zenoh の動作](#zenohzenoh-の動作)
  - [受け付けるが、現在は効果のない項目（将来予約）](#受け付けるが現在は効果のない項目将来予約)

---

## ファイルの配置と探索順

利用者が編集するのは各 PC の **`config/node.json5`**（`.gitignore` で管理外）だけです。他の設定や証明書はすべてここから自動生成されるため、手で編集する必要はありません。

| 種類 | 置き場所 | 作成方法 |
|---|---|---|
| 利用者の設定 | `config/node.json5`（リポジトリ内） | `setup` / `pair` で生成し、必要箇所のみ編集 |
| 全項目の注釈付き見本 | [`docs/reference.json5`](reference.json5) | — |
| root 用の生成物 | `/etc/multipath/*.json`、`/etc/rmw-multipath/` | `sudo ./multipath omr` が自動生成 |
| 秘密情報 | `/etc/rmw-multipath/credentials/`（MQVPN PSK・TLS、Shadowsocks）、`/var/lib/multipath/pki`（CA） | 管制 PC で `omr` が生成し各ロボットへ SSH 配布（git 除外・画面非表示） |

**探索順**（最初に見つかったファイルを使用）：  
`RMW_MULTIPATH_CONFIG_FILE` → `<リポジトリ>/config/node.json5` → `~/.config/rmw_multipath/node.json5`（旧配置） → `/etc/rmw-multipath/node.json5`  
（リポジトリパスはビルド時に埋め込まれ、`RMW_MULTIPATH_REPOSITORY` で上書き可能）

> [!TIP]
> 通常、利用者が手で編集するのは **`communication`** セクションだけです。`node`・`peers`・`omr` は `setup` と `pair add` が自動生成します。編集後は `./multipath validate` で事前チェックでき、保存すると数秒後に自動反映されます（`./multipath status` の `config_apply` で確認）。

---

## `communication`：通信クラスと許可ルール

`communication` を書かない場合、全通信が 1 つの `default` クラス（優先度 5、MPQUIC）で転送されます（`rmw_zenoh` と同等）。

> [!IMPORTANT]
> `rules` を 1 件でも記述すると、**記載のない Topic・Service・Action は PC の外に出なくなります**（既定で `unlisted: "deny"`）。同一 PC 内の ROS 通信には影響しません。  
> 通信する PC どうしで `communication` の内容は揃えてください。

**設定例（3 クラス構成）**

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

### クラス定義（`classes.<名前>`）

| キー | 選択肢 | 効果 |
|---|---|---|
| `priority` | `1`（最高）〜`7` | Zenoh 内送信順と DSCP を自動決定：`1→46(EF)`, `2→34(AF41)`, `3→26(AF31)`, `4→18(AF21)`, `5→0(BE)`, `6→8(CS1)`, `7→1(LE)`。DSCP とポートは自動決定のため記述不要 |
| `reliability` | `reliable` / `best_effort` / `inherit` | `reliable`: 混雑時に送信側で待機し取りこぼさない。`best_effort`: 古いデータを捨てて低遅延優先。`inherit`: Publisher 設定に従う（MPQUIC のみ）。Service・Action は `reliable` か `inherit` が必須 |
| `transport` | `mpquic` / `mptcp` | `mpquic`: UDP ベースで遅延・損失に強い。`mptcp`: TCP ベースの確実なバイトストリーム（`best_effort` 不可） |
| `express` | `true` / `false`（既定: 優先度 2 以下で `true`） | まとめ送りせず即時送信（低遅延だが送信効率は低下） |
| `maximum_frequency_hz` | 正の数 | 送信側で指定周波数へ間引き（Topic のみ） |
| `bandwidth_limit_mbps` | 正の数 | 送出時にクラスの帯域上限を制限（超過分は破棄） |
| `queue_size` | `1`〜`16`（既定: `2`） | 送信待ちバッファ数（大きいとバーストに強いが遅延増）。Zenoh 優先度ごとに 1 つのため、同一 `priority` に複数クラスがあると後書きの値が有効 |
| `timeout_ms` | `1`〜`3600000`（既定: `300000`） | Service・Action の応答待ち上限 |
| `congestion_control` | `block` / `drop`（既定: `reliable` は `block`、他は `drop`） | 送信キュー満杯時に待機（`block`）するか新規破棄（`drop`）するか（`reliability` と独立設定可） |
| `allow_reliable_compatibility` | `true` / `false`（既定） | `transport: "mptcp"` で `best_effort` / `inherit` を許可（`omr.transports.mptcp.reliable_compatibility` も `true` にする） |

### 許可ルール（`rules[]`）

| キー | 選択肢 | 効果 |
|---|---|---|
| `kind` | `topic` / `service` / `action` | `action` 1 件で SendGoal・Cancel・Result・Feedback・Status をまとめて許可 |
| `name`, `type` | 完全一致の ROS 名と型（例: `std_msgs/msg/String`）。両方必須 | 対象通信（ワイルドカード不可）。`type` の種別（`msg`/`srv`/`action`）を `kind` と一致させる |
| `class` | `classes` で定義した名前 | 適用する通信クラス |
| `from`, `to` | `node.id` / `peers[].id` | 方向（Topic: 発行側→購読側、Service/Action: 呼出側→提供側） |
| `allow` | `true`（既定） / `false` | `false` で明示的に遮断 |
| `bidirectional` | 既定: Service・Action は `true`、Topic は `false` | Topic: 逆方向も許可。Service・Action は応答が常に返る（`to` 側からの呼び出しは許可しない） |
| `timeout_ms` | `1`〜`3600000`（既定: クラスの `timeout_ms`） | 当該 Service・Action 個別の応答待ち上限 |

### 全体設定（`communication` 直下）

| キー | 選択肢 | 効果 |
|---|---|---|
| `unlisted` | `allow` / `deny`（既定: `rules` なし=`allow`、あり=`deny`） | 未記載通信の送出可否（`rules` と `allow` の併用は現在不可） |
| `defaults.class` | クラス名（既定: 単一クラスならそれ、他は `default`） | `class` 省略ルールおよび `unlisted: "allow"` 時の適用クラス |

---

## `omr`：回線とトランスポート

| キー | 選択肢 | 効果 |
|---|---|---|
| `interfaces` | `"auto"`（既定） / NIC 名配列 | データ用回線。`auto` は `management_interfaces` と携帯モデムを除く全物理 NIC（ロボットは有線のみ・抜き差し自動追従）。配列指定なら列挙 NIC のみ |
| `management_interfaces` | NIC 名配列 | ROS 通信に絶対使わない回線（SSH・インターネット用） |
| `discovery` | `multicast`（既定） / `static` | 相手探索方式。`static` は `peers[].addresses` のみ使用 |
| `application_address` | IPv4 アドレス（例: `10.249.0.1`） | OMR トンネル内での自 PC のアドレス |
| `transports.mpquic.scheduler` | `wlb`（既定） / `minrtt` / `wlb_udp_pin` / `backup_fec` | MPQUIC の経路振り分け。`wlb`: 状態に応じた重み付き分散、`minrtt`: 最小遅延優先、`wlb_udp_pin`: `wlb` ベースで UDP フローを同一回線固定、`backup_fec`: 予備回線＋FEC 冗長化 |
| `transports.mpquic.congestion_control` | `bbr2`（既定） / `bbr` / `cubic` / `none` | MPQUIC の輻輳制御。`bbr2`/`bbr`: 帯域・遅延推定で低遅延維持、`cubic`: 損失基準、`none`: 無制御（試験用） |
| `transports.mptcp.scheduler` | `default` | MPTCP サブフロー選択（現行 OMR VM カーネルは `default` のみ） |
| `transports.mptcp.congestion_control` | `cubic`（既定） / `reno` | MPTCP の輻輳制御（両 PC で対応するものに限る） |
| `transports.*.enabled` | `true` / `false` | そのトランスポートを有効にするか |
| `overlay_ipv4` | プライベート `/16` 以上（既定: `10.248.0.0/15`） | トンネル用アドレス帯（他ネットワークと重複時のみ変更） |
| `transports.*.reliable_compatibility` | `true` / `false`（既定） | `true` で `best_effort` / `inherit` クラスもこのトランスポートで転送可（MPTCP は常に再送するため実態は `reliable`）。クラス側 `allow_reliable_compatibility` と両方 `true` が必要 |
| `role` | `server` / `router`（既定: `node.role`） | 通常省略。書く場合は `node.role` と同一値 |
| `control_socket` | 絶対パス（既定: `/run/rmw-multipath/omr.sock`） | Router と root 管理サービス間のソケット（通常省略） |

---

## `node`：この PC 自身

| キー | 選択肢 | 効果 |
|---|---|---|
| `id` | 英小文字で始まる識別子（既定: ホスト名） | ルールの `from` / `to` で使う名前 |
| `role` | `server` / `router` | `server` = OMR Server（管制側）、`router` = OMR Router（ロボット側）。`pair` が自動決定 |
| `ros_domain_id` | 整数（既定: `ROS_DOMAIN_ID`） | この PC の ROS ドメイン |
| `logical_domain` | 整数（既定: `ros_domain_id`） | 2 台間で共有するドメイン。各 PC の `ROS_DOMAIN_ID` が異なっても、この値を揃えれば通信可能 |
| `align_robot_domains` | `true` / `false`（既定: `false`） | 管制 PC のみ。`true` なら `sudo ./multipath omr` が全ロボット PC の `ros_domain_id` をこの PC の値に揃える。`false` なら各ロボットの値を保つ |
| `router_id` | 英小文字 16 進数 32 桁まで（既定: `id` から自動算出） | Zenoh Router 識別子。通常省略。指定時は相手の `peers[].zenoh_id` も同一値にする |

---

## `peers`：相手の PC

通常は `./multipath pair add` が自動記述します。

| キー | 選択肢 | 効果 |
|---|---|---|
| `id` | 相手の `node.id` | ルールで相手を指す名前 |
| `addresses` | IP アドレス配列 | 相手探索の候補アドレス（`omr.discovery: static` 時は必須） |
| `transports` | `mpquic` / `mptcp` の部分集合（既定: 両方） | この相手との通信に許可するトランスポート |
| `application_address` | IPv4 アドレス | OMR トンネル内の相手アドレス（`omr.application_address` と同時に指定） |
| `zenoh_id` | 英小文字 16 進数（既定: 相手 `id` から自動算出） | 相手の Zenoh Router 識別子。相手が `node.router_id` を明示したときのみ合わせる |
| `interfaces` | `"auto"`（既定） / NIC 名配列 | 相手からの Zenoh 接続を受け付ける自 PC の NIC。`auto` は NIC で絞らず認証済み Zenoh 識別子のみで判定 |
| `overlay_slot` | `0`〜`8191`（既定: 2 台の `id` から自動算出） | トンネル用 `/29` 番号。`validate` が衝突を報告したときのみ指定 |
| `mpquic_udp_port` | `1024`〜`65535`（既定: 2 台の `id` から自動算出） | ロボット用 MQVPN サーバの UDP ポート。`validate` が衝突を報告したときのみ指定 |
| `ssh` | `{user, host, repository}` | 管制 PC のみ：`omr` がロボットへ SSH する接続先とリポジトリパス（ペアリングコードから自動設定。別経路時は書き換え） |

---

## その他の項目

<details>
<summary>ファイル先頭・<code>zenoh</code>・将来予約項目（通常は記述不要）</summary>

### ファイルの先頭

| キー | 選択肢 | 効果 |
|---|---|---|
| `schema_version` | `3`（既定） | ファイル形式の版（`setup` が記述） |

### `zenoh`：Zenoh の動作

| キー | 選択肢 | 効果 |
|---|---|---|
| `queries_default_timeout_ms` | `1000`〜`3600000`（既定: `600000`） | Zenoh クエリ（Service の基盤）の既定タイムアウト |
| `shared_memory` | `true` / `false`（既定） | 同一 PC 内通信での共有メモリ利用（上流でも試験的機能） |
| `local_socket` | `"auto"`（既定） / 絶対パス | ROS ノードと Router 間の UNIX ソケット（`auto` は `XDG_RUNTIME_DIR` 配下） |

### 受け付けるが、現在は効果のない項目（将来予約）

記述してもエラーにはなりませんが現行版では動作に影響しないため、書く必要はありません。

| キー | 現状 |
|---|---|
| `monitoring.enabled`, `monitoring.interval_seconds`, `monitoring.history_database` | 回線と VPN の観測は root サービスが固定周期で実施 |
| `security.ca_file`, `security.certificate_file`, `security.private_key_file`, `security.peer_state_directory` | 証明書と鍵は `sudo ./multipath omr` が生成・配布し固定場所に配置（「[ファイルの配置と探索順](#ファイルの配置と探索順)」参照） |
| `zenoh.multicast_scouting` | 相手探索は OMR の認証付き探索が担い、Zenoh マルチキャスト探索は常に無効 |
| `omr.server`, `omr.state_directory` | root サービスが自律管理 |
| `peers[].namespaces` | 記録用。ROS 名の制限には不使用（制限は `rules` で記述） |
| `peers[].certificate_common_name` | 記録用。相手認証は `omr` 発行の証明書と識別子で実施 |

全項目に注釈を付けた見本は [`docs/reference.json5`](reference.json5) を参照してください。

</details>
