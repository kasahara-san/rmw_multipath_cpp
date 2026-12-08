# rmw_multipath_cpp

[English](README.md) | 日本語

`rmw_multipath_cpp` は、`rmw_zenoh_cpp` を基にした ROS 2 Humble 用のRMWです。アプリケーションのコードを変えずに、明示的なWANポリシーを適用し、既存のMPTCP・MPQUIC実装を通して複数のIP経路を使います。

実装はアプリケーションに依存しません。ロボット名、ROSの名前空間、インタフェース名、アドレス、アプリケーションのポリシーは、PCごとに1つのJSON5ファイルに書きます。このリポジトリは単独で動作します。固定バージョンの依存ソフト（rmw_zenoh、プライベートZenoh SDK）は、ビルド時に自分で取得してビルドします。

## 提供する機能

- ROS 2の正式なRMW実装識別子 `rmw_multipath_cpp`。
- Topic・Service・Actionごとの、方向と許可/拒否を持つポリシールール。
- 優先度、信頼性、周波数・帯域の上限、キュー長、タイムアウト、トランスポートを持つ通信クラス。
- 1本のTCPを共有せず、通信クラスごとに別のWANフローを使う。
- OpenMPTCProuterによるMPTCPと、MQVPN/XQUICによるMPQUIC。
- 登録済みのEthernet・Wi-Fi・携帯網・ルーティングされたIP経路の自動検出、受け入れ、喪失、復旧。
- 権限を持つネットワークサービスを、一般ユーザのROSプロセスから分離。
- Router・VPN・経路・ROSの観測に鮮度（取得時刻と有効期限）を持たせる。
- 未対応・危険な組み合わせを拒否する schema v3 の設定。

ROSのPublisherがBest Effortでも、MPTCPは信頼性のあるバイトストリームです。MPQUICは、バックエンドが対応していれば、QUICのストリームとデータグラムで両者を区別できます。こうした違いは、ROSのQoSを黙って変えるのではなく、検証結果と機能情報で報告します。

## アーキテクチャ

図は2枚に分けています。1枚目はROSのデータが通る経路、2枚目はその経路を設定・維持する仕組みです。

### データの経路

```mermaid
flowchart LR
  subgraph ROBOT["ロボットPC（OMR Router側）"]
    RA["ROS 2ノード<br/>rmw_multipath_cpp"]
    RZ["Zenoh Router<br/>許可・遮断／優先度／クラス分け"]
    subgraph RVM["OMR Router（QEMU VM）"]
      RSS["Shadowsocks（sslocal）<br/>MPTCP"]
      RMQ["MQVPNクライアント<br/>MPQUIC"]
    end
    RA <-->|"Unixソケット"| RZ
    RZ <-->|"history :28001"| RSS
    RZ <-->|"command :28000<br/>state :28002"| RMQ
  end
  subgraph LINKS["物理回線（現在 Wi-Fi×2、予定 有線×2＋Rajant）"]
    L1["回線1"]
    L2["回線2"]
  end
  subgraph CONTROL["管制PC（OMR Server側）"]
    subgraph CNS["OMR Server（nspawnコンテナ）"]
      CSS["Shadowsocks（ssserver）<br/>MPTCP"]
      CMQ["MQVPNサーバ<br/>MPQUIC"]
    end
    CZ["Zenoh Router<br/>許可・遮断／配送"]
    CA["ROS 2ノード<br/>rmw_multipath_cpp"]
    CSS <--> CZ
    CMQ <--> CZ
    CZ <-->|"Unixソケット"| CA
  end
  RSS & RMQ <--> LINKS
  LINKS <--> CSS & CMQ
```

役割は2段に分かれています。

- **Zenoh Router が「何を・どの方式で」送るかを決めます。** ROSの通信をクラスに分け、クラスごとにポート・優先度・DSCP・MPTCP/MPQUICを割り当てます。許可されていない通信はここで止まり、PCの外に出ません。
- **OMR が「どの物理回線で」送るかを決めます。** MPTCPはカーネルのスケジューラ（default）、MPQUICはMQVPNのスケジューラ（wlb）が、パケットを各回線に振り分けます。

| クラス | 中身 | ポート | 方式 | 優先度 / DSCP |
|---|---|---|---|---|
| command | Service・Action | 28000 | MPQUIC | 1 / 46 (EF) |
| history | 履歴Topic（reliable） | 28001 | MPTCP | 1 / 46 (EF) |
| state | 状態Topic（best effort） | 28002 | MPQUIC | 3 / 26 (AF31) |

### 設定と管理の経路

```mermaid
flowchart TB
  CFG["config/node.json5<br/>利用者が書く唯一の設定"]
  CFG -->|"Router起動時に生成"| ZR["Zenoh Router の設定<br/>許可ルール・優先度・クラスのポート"]
  CFG -->|"Router起動時に生成"| RS["RMW の設定<br/>ドメイン対応・Routerへの接続"]
  CFG -->|"sudo ./multipath enroll"| ROOT["root の設定<br/>/etc/rmw-multipath"]
  ZR -->|"クラス・ポート・DSCP・方式"| AG["OMRエージェント（root）"]
  ROOT --> NM["ネットワーク管理サービス（root）<br/>NIC検出 → アドレス付与 → ピア認証 → 経路登録"]
  AG --> OMR["OMR / MQVPN / Shadowsocks"]
  NM --> OMR
```

この経路はROSのメッセージを運びません。回線とトンネルを用意し、切れたら張り直す役割です。ROSのプロセスはroot権限を持たず、OMRエージェントには決まった形式の要求（クラス・ポート・DSCP・方式）しか送れません。

ルールでWAN転送を許可しない限り、ROSの通信はPC内にとどまります。Actionのルール1件は、SendGoal・CancelGoal・GetResult・Feedback・Statusに展開されます。Actionの内部名を利用者が列挙する必要はありません。

## 対応環境

保守しているビルド対象は Ubuntu 22.04 と ROS 2 Humble です。リポジトリには、x86_64での実機検証の証跡と、以前のaarch64ビルドの証跡があります。カーネル、OpenMPTCProuter、MQVPN、NICの機能は機種ごとに違うため、対象の機種ごとにビルドと検証が必要です。

データ経路は `mptcp` と `mpquic` です。

## 起動手順

rmw_zenoh と同じ使い方です。1台だけなら設定ファイルは不要です。2台をOpenMPTCProuter（OMR）経由でつなぐ場合は、①〜⑤を上から順に実行します。

| 役割 | このリポジトリでの呼び名 | OMR上の役割 |
|---|---|---|
| 管制側のPC | 管制PC（`node.role: server`） | OMR Server（nspawnコンテナ） |
| ロボット側のPC | ロボットPC（`node.role: router`） | OMR Router（QEMU上のOMR VM） |

**① 事前準備（両方のPC、初回のみ）**

```bash
sudo apt install ros-humble-zenoh-cpp-vendor python3-colcon-common-extensions python3-json5 patchelf
```

初回のビルドでは、rmw_zenoh、Zenoh、Rustツールチェーンを `.deps/` にダウンロードします（インターネット接続と約6 GBの空き容量が必要）。

データ用の回線（NIC）を用意し、IPアドレスを付けて `ipv4.never-default yes` にしておきます。手順は[データ用回線の準備](#データ用回線の準備)を参照してください。

**② ビルドとペアリング（両方のPC、一般ユーザで実行）**

```bash
./multipath setup            # ビルド、config/node.json5 の生成、Routerの常駐化
./multipath pair code        # このPCのペアリングコードを表示する
./multipath pair add CODE    # 相手PCのコードを貼り付ける（どちらが先でもよい）
```

通信クラスと許可ルールを使う場合は、ここで両方のPCの `node.json5` に同じ `communication` を書き、`./multipath validate` で確認します（[パラメータ](#パラメータ)を参照）。

**③ OMR Serverの構築（管制PC）**

```bash
sudo ./multipath omr-server --peer-id <ロボットPCのPeerID>
sudo ./multipath enroll
```

- PeerIDは、ロボットPCの `/var/lib/rmw-multipath-v3-pki/router/identity.json` にあります。
- `omr-server` は何度実行しても安全です。動いているトンネルは止めません。
- `node.json5` を変更したら、もう一度実行します。

**④ OMR Routerの登録（ロボットPC）**

```bash
sudo ./multipath enroll
```

OMR Router本体（OMR VM、NICの割り当て、VM内のMQVPNクライアント）は、まだ1コマンドで構築できません。`bringup/` の `install-addresses.py`、`provision-omr-router-vm.py`、`install-omr-links.py`、`install-omr-router-runtime.py`、`install-peer-network.py` を順に使って構築します。

**⑤ 確認と利用**

```bash
./multipath status           # 両方のPC: Routerと回線の状態
./multipath verify           # 管制PC: 2台をまたぐ機能試験と負荷試験（ロボットPCはSSHで自動操作）

export RMW_IMPLEMENTATION=rmw_multipath_cpp
ros2 run demo_nodes_cpp talker   # 既存のROS 2ノードをそのまま起動する
```

Routerはログイン時に自動で起動します。再起動は `systemctl --user restart rmw-multipath-router` です。

## データ用回線の準備

ROSの通信を流す回線（有線、Wi-Fi、Rajantなど）は、PCから見るとそれぞれ1つのNICです。回線の数だけNICが必要です。SSHやインターネットに使っている回線（`omr.management_interfaces`）は、データ用には使えません。NICが足りなければ、USB-Ethernetアダプタなどで足します。

### NICごとに必要なこと

どの回線でも、次の2つが必要です。

1. **NICにIPアドレスが付いていること。**
2. **そのNICにデフォルトルートがないこと（`ipv4.never-default yes`）。** デフォルトルートを持つNICは管理用（SSH・インターネット）とみなされ、ROSの通信には使われません。DHCPはふつうIPと一緒にデフォルトルートも配るので、DHCPの回線でもこの設定は必要です。

| 回線の種類 | IPアドレス | `never-default yes` |
|---|---|---|
| DHCPサーバのあるネットワーク（ルータ配下のWi-Fi・有線） | 自動で付く。固定IPにもできる | 必要 |
| PC同士の直結の有線 | 手で付ける（推奨） | 必要 |
| Rajantなどのメッシュ無線 | 機器の設定による。DHCPがなければ手で付ける | 必要 |

PC同士の直結のようにDHCPサーバがない回線でも、ロボットPCのアドレス付与サービスは、DHCPで取れなければ IPv4 Link-Local（169.254.x.x）を自動で付けます。ただしアドレスを予測しにくく、問題の切り分けが難しくなるため、固定IPを推奨します。DHCPで配られたIPは変わることがあるため、`omr.discovery: static` で `peers[].addresses` にIPを書く場合も、固定IPにしておきます。

### 固定IPを付ける（nmcli）

回線ごとにサブネットを分けると、問題の切り分けが楽になります。例:

| 回線 | 管制PC | ロボットPC |
|---|---|---|
| 有線1 | 192.168.70.1/24 | 192.168.70.10/24 |
| 有線2 | 192.168.71.1/24 | 192.168.71.10/24 |
| Rajant | 192.168.72.1/24 | 192.168.72.10/24 |

```bash
nmcli device status                    # NIC名を確認する（enx… / enp… など）

# 回線ごとに1つ作る（例: 管制PCの有線1）。ゲートウェイは指定しない
sudo nmcli connection add type ethernet ifname <NIC名> con-name multipath-wired1 \
  ipv4.method manual ipv4.addresses 192.168.70.1/24 \
  ipv4.never-default yes ipv6.method disabled
sudo nmcli connection up multipath-wired1
```

Wi-Fiなどで、DHCPのIPをそのまま使う場合は、既存のプロファイルにデフォルトルートを持たせない設定だけを加えます:

```bash
sudo nmcli connection modify "<プロファイル名>" ipv4.never-default yes
sudo nmcli connection up "<プロファイル名>"
```

NICを挿すと、NetworkManagerがDHCPのプロファイル（「有線接続 1」「Profile 1」など）を自動で作ることがあります。このプロファイルが有効になると、固定IPやデフォルトルートなしの設定が外れます。`nmcli connection show` で探し、`sudo nmcli connection delete "<名前>"` で削除します。

### 確認

```bash
ip -br addr              # 各NICにIPが付いているか
ip route                 # default の行に、データ用のNICが出てこないこと
ping 192.168.70.10       # 回線ごとに、相手PCに届くか
```

### node.json5 への反映

- `omr.interfaces`：データ用のNIC名をすべて書きます（両方のPC）。
- `peers[].addresses`：**相手PCの**IPを書きます。`omr.discovery` が既定の `multicast` なら省略できます。`static` のときは必須です。
- `application_address`：OMRトンネル内のアドレスです。回線を変えても書き換えません。

回線を変えたら、管制PCで `sudo ./multipath omr-server ...` を、両方のPCで `sudo ./multipath enroll` を再実行します。ロボットPCでは、`/etc/multipath/addressing.json` と `/etc/multipath/omr-links.json` のNIC一覧も手で直します（まだ1コマンドで更新できません）。

## パラメータ

### どこに書くか

利用者が編集するのは、PCごとの、このリポジトリ内の **`config/node.json5`** の1ファイルだけです。このファイルは `.gitignore` でgit管理外にしています。他の設定はすべてこのファイルから生成されるため、手で編集しません。

| 種類 | 置き場所 | 作成方法 |
|---|---|---|
| 利用者の設定 | `config/node.json5`（リポジトリ内） | `setup` / `pair` で生成し、必要な部分だけ手で編集する |
| 全項目の見本 | [examples/reference.json5](examples/reference.json5) | — |
| root用の生成物 | `/etc/multipath/*.json`、`/etc/rmw-multipath/` | `omr-server` / `enroll` が生成する |
| 秘密情報 | `/etc/rmw-multipath/credentials/`（MQVPNのPSKとTLS、Shadowsocks）、`/var/lib/multipath/pki`（CA） | 管理者が一度だけ用意する。gitには入れない |

設定ファイルは、`RMW_MULTIPATH_CONFIG_FILE` → `<リポジトリ>/config/node.json5` → `~/.config/rmw_multipath/node.json5`（旧配置） → `/etc/rmw-multipath/node.json5` の順に探し、最初に見つかったものを使います。リポジトリの場所はビルド時に埋め込まれ、`RMW_MULTIPATH_REPOSITORY` で上書きできます。

### node：このPC自身

| キー | 選択肢 | 効果 |
|---|---|---|
| `id` | 英小文字で始まる識別子（既定: ホスト名） | ルールの `from` / `to` で使う名前 |
| `role` | `server` / `router` | `server` は OMR Server（管制側）、`router` は OMR Router（ロボット側）。`pair` が自動で決める |
| `ros_domain_id` | 整数（既定: `ROS_DOMAIN_ID`） | このPCのROSドメイン |
| `logical_domain` | 整数（既定: `ros_domain_id`） | 2台の間で共有するドメイン。2台の `ROS_DOMAIN_ID` が異なっても、この値をそろえればつながる |

### peers：相手のPC（`pair add` が自動で書く）

| キー | 選択肢 | 効果 |
|---|---|---|
| `id` | 相手の `node.id` | ルールで相手を指す名前 |
| `addresses` | IPアドレスの配列 | 相手を探す候補のアドレス（`omr.discovery: static` のときは必須） |
| `transports` | `mpquic` / `mptcp` の部分集合（既定: 両方） | この相手との通信に使えるトランスポート |
| `application_address` | IPv4アドレス | OMRトンネル内での相手のアドレス。`omr.application_address` と同時に指定する |

### omr：回線とトランスポート

| キー | 選択肢 | 効果 |
|---|---|---|
| `interfaces` | `"auto"` / NIC名の配列 | データを流す回線。`auto` はリンクアップしていてIPアドレスを持つNICを使う。**回線を変えたらここを直す** |
| `management_interfaces` | NIC名の配列 | ROSの通信には絶対に使わない回線（SSH・インターネット用） |
| `discovery` | `multicast`（既定） / `static` | 相手の探し方。`static` は `peers[].addresses` だけを使う |
| `application_address` | IPv4アドレス（例: `10.249.0.1`） | OMRトンネル内での自分のアドレス |
| `transports.mpquic.scheduler` | `wlb`（既定） / `minrtt` / `wlb_udp_pin` / `backup_fec` | MPQUICでパケットをどの回線に送るか。`wlb`: 回線の状態に応じて重み付けして分散する。`minrtt`: 最も遅延が小さい回線を優先する。`wlb_udp_pin`: wlbを基本に、UDPのフローを同じ回線に固定する。`backup_fec`: 予備回線と前方誤り訂正で冗長化する |
| `transports.mpquic.congestion_control` | `bbr2`（既定） / `bbr` / `cubic` / `none` | MPQUICの輻輳制御。`bbr2`/`bbr` は帯域と遅延を推定し、遅延を抑える。`cubic` は損失を基準に調整する。`none` は制御しない（試験用） |
| `transports.mptcp.scheduler` | `default` | MPTCPのサブフロー選択。現在のOMR VMのカーネルで使えるのは `default` だけ |
| `transports.mptcp.congestion_control` | `cubic`（既定） / `reno` | MPTCPの輻輳制御。両方のPCで使えるものに限られる |
| `transports.*.enabled` | `true` / `false` | そのトランスポートを使うかどうか |
| `overlay_ipv4` | プライベートな/16以上のネットワーク（既定: `10.248.0.0/15`） | トンネルのアドレス帯。他の網と重なるときだけ変える |

### communication：通信クラスと許可ルール（優先度制御と遮断）

`communication` を書かなければ、全通信が1つの `default` クラス（優先度5、MPQUIC）で相手に届きます（rmw_zenohと同じ）。`rules` を1つでも書くと、**書いていないTopic・Service・ActionはPCの外に出なくなります**（`unlisted: "deny"`）。同じPC内のROS通信には影響しません。

**クラス**（`classes.<名前>`）：通信の扱い方を決めます。

| キー | 選択肢 | 効果 |
|---|---|---|
| `priority` | 1（最高）〜7 | Zenoh内の送信順序と、回線に出るときのDSCPが決まる。1→46(EF)、2→34(AF41)、3→26(AF31)、4→18(AF21)、5→0(BE)、6→8(CS1)、7→1(LE)。DSCPとポートは自動で決まり、書く必要はない |
| `reliability` | `reliable` / `best_effort` / `inherit` | `reliable`: 回線が詰まると送信側で待ち、取りこぼさない。`best_effort`: 詰まったら古いものを捨て、遅延を優先する。`inherit`: 各Publisherの設定に従う（MPQUICのみ）。ServiceとActionには `reliable` か `inherit` が必要 |
| `transport` | `mpquic` / `mptcp` | `mpquic`: UDPベースで、遅延と損失に強い。`mptcp`: TCPベースの確実なバイトストリーム。`best_effort` とは組み合わせられない |
| `express` | `true` / `false`（既定: 優先度2以下で `true`） | まとめて送らず、すぐ送信する。遅延は減るが、送信効率は下がる |
| `maximum_frequency_hz` | 正の数 | 送信側でこの周波数まで間引く（Topicのみ） |
| `bandwidth_limit_mbps` | 正の数 | 回線に出るときに、このクラスの帯域を上限で制限する（超えた分は破棄） |
| `queue_size` | 1〜16（既定: 2） | 送信待ちのバッファ数。大きいとバーストに強くなるが、遅延が増える。Zenohの優先度ごとに1つなので、同じ `priority` のクラスが複数あると、後に書いたクラスの値になる |
| `timeout_ms` | 1〜3600000 | ServiceとActionの応答待ちの上限 |

**ルール**（`rules[]`）：どのROS通信をどのクラスで外に出すかを決めます。

| キー | 選択肢 | 効果 |
|---|---|---|
| `kind` | `topic` / `service` / `action` | `action` 1件で、SendGoal・Cancel・Result・Feedback・Statusをまとめて許可する |
| `name`, `type` | 完全一致のROS名と型（例: `std_msgs/msg/String`） | 対象の通信（ワイルドカード不可） |
| `class` | `classes` で定義した名前 | 適用する扱い |
| `from`, `to` | `node.id` / `peers[].id` | 方向。Topicは発行側→購読側、Service・Actionは呼び出し側→提供側 |
| `allow` | `true`（既定） / `false` | `false` で明示的に遮断する |
| `bidirectional` | 既定: Service・Actionは `true`、Topicは `false` | 逆方向も許可する |

2台の `communication` は同じ内容にしてください。設定例（論文の3クラス）:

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

### その他

| セクション | 主なキー | 効果 |
|---|---|---|
| `zenoh` | `queries_default_timeout_ms`（既定: 600000）、`shared_memory`（既定: false） | Zenohのクエリのタイムアウトと、共有メモリの使用 |
| `monitoring` | `enabled`（既定: true）、`interval_seconds`（既定: 2） | 回線とVPNの状態を観測する周期 |

設定を変えたら `./multipath validate` で確認し、Routerを再起動します。回線やOMRに関わる項目（`omr`、クラスの追加・削除）を変えた場合は、管制PCで `sudo ./multipath omr-server ...` を、両方のPCで `sudo ./multipath enroll` を再実行します。

## rootでの手動登録

`multipath enroll` は次の手順を自動化したものです。独自の構成では、これらを個別に使うこともできます:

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

登録内容は、rootのサービスが使ってよいインタフェース、相手PC、経路、ポート、認証情報を制限します。設定ファイルからこの権限を広げることはできません。

## ネットワークの振る舞い

権限を持つ管理部は、物理的な接続、相手への到達性、VPNの確立、使える経路、ROSの配送、要求/応答の成功を、別々の観測として扱います。どの観測にも取得時刻と有効期限があり、期限切れの情報は `STALE` または `UNKNOWN` になります。

インタフェースは、管理者が登録した候補から選ばれます。管理用の経路は常に除外されます。管理部は、リンクの追加と削除、1経路への縮退、全経路断の待機、復帰した経路への再参加を行います。プロトコル固有のフェイルオーバーが使える場合はそれを使います。サブフローや経路が表示されているだけでは、その経路でペイロードが流れた証拠とは見なしません。

設定の適用は、生成ファイル、経路、トラフィック制御、バックエンドの状態、サービスをまたいでトランザクション的に行います。適用に失敗した場合は前回の設定に戻し、復旧しきれなかった場合はそれを明示的に報告します。

## リポジトリの構成

| パス | 内容 |
|---|---|
| [`multipath`](multipath) | コマンドの入口 |
| [`ros2_ws/src/rmw_multipath_cpp/`](ros2_ws/src/rmw_multipath_cpp/) | C++のRMWとRouterの中核 |
| [`control/multipath/`](control/multipath/) | 設定、ポリシー、Routerの実行時処理、OMRとの境界、rootサービス |
| [`bringup/`](bringup/) | ビルド、登録、OMR Server/Routerの構築、サービス、障害注入と評価の起動 |
| [`examples/`](examples/) | 設定例 |
| [`tests/`](tests/) | 単体テスト（`python3 -m pytest`）、2台検証、実機試験、性能評価 |
| [`docs/`](docs/) | 仕様、検証記録、制約、ライセンス |
| [`patches/`](patches/) | 第三者ソフトへのパッチ記録 |
| `.deps/`, `build/`, `install/`, `log/`, `evidence/`, `state/` | ローカルで生成されるもの。git管理外 |

## テスト

```bash
python3 -m pytest            # 単体テスト（ネットワークは変更しない）
./multipath verify           # 管制PC: 2台をまたぐ機能・遮断・負荷・DSCPの検証
```

`verify` はロボットPCをSSHで操作し、実行中は両方のPCで `sudo -n`（tcpdumpとコンテナ内カウンタの読み取り）が必要です。

## 文書

[`docs/README.md`](docs/README.md) を参照してください。現在の通信経路の詳細は [`docs/COMMUNICATION_SPEC_FOR_AI_20261208.md`](docs/COMMUNICATION_SPEC_FOR_AI_20261208.md) にあります。

## ライセンス

Apache-2.0。[`LICENSE`](LICENSE)、[`NOTICE`](NOTICE)、[`docs/DEPENDENCIES.txt`](docs/DEPENDENCIES.txt) を参照してください。
