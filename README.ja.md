# rmw_multipath_cpp

[English](README.md) | **日本語**

**既存の ROS 2 アプリケーションのコードを変えずに、複数の回線（有線・Wi-Fi・Rajant など）を束ねて安全・高信頼に通信できる ROS 2 Humble 用 RMW 実装**です（`rmw_zenoh_cpp` ベース）。

- **アプリ変更不要**: 既存の `ros2 run` やノードをそのまま動かせます（RMW 識別子: `rmw_multipath_cpp`）。
- **複数回線を自動活用**: 既存の **MPTCP**（OpenMPTCProuter）と **MPQUIC**（MQVPN / XQUIC）を使い、回線断の耐性向上と帯域活用を行います。
- **設定は PC ごとに 1 ファイルだけ**: ロボット名・NIC・通信ポリシーは `config/node.json5` に集約。証明書・鍵・OMR 環境はコマンド 1 つで自動構築します。
- **単独ビルド可能**: 固定バージョンの依存ソフト（`rmw_zenoh`、プライベート Zenoh SDK 等）は初回セットアップ時に自動取得・ビルドされます。

---

## 目次

- [できること・特長](#できること特長)
- [仕組み（アーキテクチャ）](#仕組みアーキテクチャ)
  - [全体のデータ経路](#全体のデータ経路)
  - [通信クラスとルールによる仕分け](#通信クラスとルールによる仕分け)
  - [権限分離と安全設計](#権限分離と安全設計)
- [対応環境](#対応環境)
- [クイックスタート（導入〜動作確認）](#クイックスタート導入動作確認)
  - [PC の役割と手順の全体像](#pc-の役割と手順の全体像)
  - [Step 1. 事前準備（初回のみ）](#step-1-事前準備初回のみ)
  - [Step 2. ビルドとペアリング（全 PC）](#step-2-ビルドとペアリング全-pc)
  - [Step 3. OMR の構築（管制 PC のみ・初回）](#step-3-omr-の構築管制-pc-のみ初回)
  - [Step 4. 動作確認](#step-4-動作確認)
  - [Step 5. 普段どおり ROS 2 を使う](#step-5-普段どおり-ros-2-を使う)
- [よく使うコマンド早見表](#よく使うコマンド早見表)
- [データ用回線の準備（NIC と配線）](#データ用回線の準備nic-と配線)
- [複数台のロボット（建設機械など）をつなぐ](#複数台のロボット建設機械などをつなぐ)
- [設定ファイルリファレンス（`config/node.json5`）](#設定ファイルリファレンスconfignodejson5)
  - [ファイルの配置と探索順](#ファイルの配置と探索順)
  - [`communication`：通信クラスと許可ルール](#communication通信クラスと許可ルール)
  - [`omr`：回線とトランスポート](#omr回線とトランスポート)
  - [`node`：この PC 自身](#nodeこの-pc-自身)
  - [`peers`：相手の PC](#peers相手の-pc)
  - [その他の項目](#その他の項目)
- [運用・詳細仕様](#運用詳細仕様)
  - [root での手動登録](#root-での手動登録)
  - [ネットワークの振る舞い](#ネットワークの振る舞い)
  - [リポジトリの構成](#リポジトリの構成)
  - [テスト・文書・ライセンス](#テスト文書ライセンス)

---

## できること・特長

| 課題（一般的な ROS 2 の無線・WAN 運用） | `rmw_multipath_cpp` の解決策 |
|---|---|
| 1 本の無線回線が切れると遠隔操作が止まる | **MPTCP / MPQUIC** で複数の物理回線を束ね、回線断・復帰へ自動追従 |
| カメラ映像などの大容量データで制御指令が詰まる | **通信クラス分離**により、指令・状態・履歴などを独立フロー＆優先度・DSCP 付きで転送 |
| 不要なローカル Topic まで外部回線に流れてしまう | **ホワイトリスト制御**により、ルールで許可した Topic / Service / Action だけを外部へ送出 |
| 回線ごとの IP 設定やトンネル構築が煩雑 | **IPv4 Link-Local 自動割り当て**と `sudo ./multipath omr` による自動構築・自動設定反映 |
| ROS アプリに強いネットワーク権限を渡したくない | **権限分離**により、一般ユーザの ROS プロセスと root のネットワーク管理サービスを厳格に分離 |

そのほかの特長：
- **正式な ROS 2 RMW**: `RMW_IMPLEMENTATION=rmw_multipath_cpp` として動作します。
- **細粒度ポリシー制御**: Topic・Service・Action ごとに方向（`from` → `to`）と許可／拒否を設定できます。
- **鮮度管理付きの観測**: Router・VPN・物理経路・ROS 配送のそれぞれに取得時刻と有効期限を持たせ、古い状態（`STALE` / `UNKNOWN`）を誤用しません。
- **厳格な設定検証（schema v3）**: 未対応・危険な組み合わせを適用前に弾きます。

> [!NOTE]
> ROS の Publisher が Best Effort でも、MPTCP は信頼性のあるバイトストリームとして動作します。一方 MPQUIC はバックエンドが対応していれば QUIC のストリームとデータグラムで Reliable / Best Effort を区別できます。こうした違いは ROS の QoS を黙って書き換えるのではなく、検証結果と機能情報として明示的に報告されます。

---

## 仕組み（アーキテクチャ）

通信処理は大きく **2 段階** に分かれています。

1. **Zenoh Router（「何を・どの優先度と方式で」送るかを決定）**  
   ROS 2 の通信をルールに照らして選別し、クラスごとにポート・優先度・DSCP・トランスポート（MPTCP / MPQUIC）を割り当てます。許可されていない通信はここで止まり、PC の外に出ません。
2. **OMR（OpenMPTCProuter：「どの物理回線で」運ぶかを決定）**  
   MPTCP はカーネルのスケジューラ（`default`）、MPQUIC は MQVPN のスケジューラ（`wlb` 等）が、利用可能な物理回線へパケットを自動振り分けします。

### 全体のデータ経路

```mermaid
flowchart LR
  subgraph ROBOT["ロボット PC（OMR Router 側）"]
    direction TB
    subgraph R_USER["一般ユーザ権限"]
      RA["ROS 2 ノード<br/>rmw_multipath_cpp"]
      RZ["Zenoh Router<br/>許可・遮断 / 優先度 / クラス分け"]
      RA <-->|"Unix ソケット"| RZ
    end
    subgraph R_ROOT["root 管理：OMR Router（QEMU VM）"]
      RSS["Shadowsocks (sslocal)<br/>MPTCP"]
      RMQ["MQVPN クライアント<br/>MPQUIC"]
    end
    RZ <-->|"history :28001"| RSS
    RZ <-->|"command :28000<br/>state :28002"| RMQ
  end

  subgraph LINKS["物理データ回線（複数本）"]
    L1["回線 1<br/>有線 / Wi-Fi 等"]
    L2["回線 2<br/>有線 / Rajant 等"]
  end

  subgraph CONTROL["管制 PC（OMR Server 側）"]
    direction TB
    subgraph C_ROOT["root 管理：OMR Server（nspawn コンテナ）"]
      CSS["Shadowsocks (ssserver)<br/>MPTCP"]
      CMQ["MQVPN サーバ<br/>MPQUIC"]
    end
    subgraph C_USER["一般ユーザ権限"]
      CZ["Zenoh Router<br/>許可・遮断 / 配送"]
      CA["ROS 2 ノード<br/>rmw_multipath_cpp"]
      CZ <-->|"Unix ソケット"| CA
    end
    CSS <--> CZ
    CMQ <--> CZ
  end

  RSS <--> L1 & L2
  RMQ <--> L1 & L2
  L1 & L2 <--> CSS
  L1 & L2 <--> CMQ

  classDef userBox fill:#eef6ff,stroke:#3b82f6,color:#1e3a5f
  classDef rootBox fill:#fff7ed,stroke:#ea580c,color:#7c2d12
  classDef linkBox fill:#f0fdf4,stroke:#16a34a,color:#14532d
  class RA,RZ,CA,CZ userBox
  class RSS,RMQ,CSS,CMQ rootBox
  class L1,L2 linkBox
```

### 通信クラスとルールによる仕分け

1 本の TCP コネクションに全データを混ぜると、カメラ映像やログの遅延が制御指令まで巻き込みます（Head-of-Line Blocking）。`rmw_multipath_cpp` はクラスごとに別々のフローへ分離します。

```mermaid
flowchart LR
  ROS["ROS 2 通信<br/>Topic / Service / Action"] --> CHECK{"communication.rules<br/>に一致するか？"}
  CHECK -->|"いいえ（unlisted: deny）"| LOCAL["PC 内にとどまる<br/>（WAN へは送出しない）"]
  CHECK -->|"はい"| CLS{"割り当てクラス"}

  CLS -->|"command<br/>優先度 1 / Reliable"| P0["MPQUIC :28000<br/>DSCP 46 (EF)"]
  CLS -->|"history<br/>優先度 1 / Reliable"| P1["MPTCP :28001<br/>DSCP 46 (EF)"]
  CLS -->|"state<br/>優先度 3 / Best Effort"| P2["MPQUIC :28002<br/>DSCP 26 (AF31)"]

  P0 & P2 --> MQ["MQVPN (MPQUIC)<br/>スケジューラで回線振り分け"]
  P1 --> MT["Shadowsocks (MPTCP)<br/>サブフローで回線振り分け"]
  MQ & MT --> NIC["複数の物理 NIC へ送出"]

  classDef deny fill:#fef2f2,stroke:#dc2626,color:#7f1d1d
  classDef hi fill:#eff6ff,stroke:#2563eb,color:#1e3a8a
  classDef mid fill:#f0fdf4,stroke:#16a34a,color:#14532d
  class LOCAL deny
  class P0,P1 hi
  class P2 mid
```

**標準クラス構成の例**

| クラス | 主な用途 | 自動割当ポート | 方式 | 優先度 / DSCP |
|---|---|---:|---|---|
| `command` | Service・Action・制御指令 | `28000` | MPQUIC | 1 / 46 (EF) |
| `history` | 履歴・ログ Topic（Reliable） | `28001` | MPTCP | 1 / 46 (EF) |
| `state` | 状態・センサ Topic（Best Effort） | `28002` | MPQUIC | 3 / 26 (AF31) |

### 権限分離と安全設計

設定・管理系は ROS メッセージを運びません。利用者が編集する **`config/node.json5`** から回線・トンネルを生成し、切断時の復旧を自動で行います。

- **権限境界**: ROS プロセスは root 権限を持たず、root の OMR エージェントには定型要求（クラス・ポート・DSCP・方式）しか送れません。
- **デフォルトローカル**: `rules` を書いた場合、明示的に許可しない通信はすべて PC 内にとどまります。
- **Action 自動展開**: `kind: "action"` のルールを 1 件書くだけで、`SendGoal`・`CancelGoal`・`GetResult`・`Feedback`・`Status` の全エンドポイントが自動展開されます。

---

## 対応環境

| 項目 | 内容 |
|---|---|
| 保守対象 OS / ROS | Ubuntu 22.04 / ROS 2 Humble |
| データ経路トランスポート | `mptcp`（OpenMPTCProuter） / `mpquic`（MQVPN / XQUIC） |
| 検証証跡 | `x86_64` 実機検証の証跡あり（以前の `aarch64` ビルド証跡も含む） |

> [!NOTE]
> カーネル・OpenMPTCProuter・MQVPN・NIC の機能は機種ごとに異なるため、対象機種ごとのビルドと検証が必要です。

---

## クイックスタート（導入〜動作確認）

1 台の PC だけで使う場合は `rmw_zenoh` と同じく設定ファイル不要です。  
**管制 PC とロボット PC を OMR 経由でつなぐ場合**は、以下の **Step 1〜5** を順に進めます。証明書・鍵・パスワード・OMR 本体（コンテナ / VM）は `sudo ./multipath omr` が自動生成します。

### PC の役割と手順の全体像

| 呼び名 | `node.role` | OMR 上の役割 |
|---|---|---|
| **管制 PC**（オペレータ側） | `server` | OMR Server（`systemd-nspawn` コンテナ。ロボットごとに MQVPN サーバを稼働） |
| **ロボット PC**（機体側） | `router` | OMR Router（公式 OpenMPTCProuter イメージを QEMU VM で稼働） |

**どちらの PC で何を実行するか（初回セットアップの流れ）：**

```mermaid
flowchart TD
  S1["Step 1. 全 PC で事前準備<br/>ROS 2 Humble 導入・NIC 接続・リポジトリ clone"]

  S1 --> R2["ロボット PC（各台・一般ユーザ）<br/>./multipath setup<br/>./multipath pair code"]
  S1 --> C2["管制 PC（一般ユーザ）<br/>./multipath setup --role server<br/>./multipath pair code"]

  R2 <-->|"コードを交換して<br/>./multipath pair add CODE"| C2

  R2 --> R2B["ロボット PC（任意）<br/>node.json5 に communication を記述"]
  C2 --> C2B["管制 PC（任意）<br/>node.json5 に同じ communication を記述"]

  R2B & C2B --> C3["Step 3. 管制 PC のみ（初回・約 15 分）<br/>sudo ./multipath omr<br/>※管制 PC を構築後、各ロボットも SSH 経由で自動構築"]

  C3 --> S4["Step 4. 動作確認<br/>全 PC: ./multipath status<br/>管制 PC: ./multipath verify"]
  S4 --> S5["Step 5. 普段どおり ROS 2 を実行<br/>新しい端末で ros2 run / ros2 topic 等をそのまま使用"]

  classDef robot fill:#f0fdf4,stroke:#16a34a,color:#14532d
  classDef ctrl fill:#eff6ff,stroke:#2563eb,color:#1e3a8a
  classDef both fill:#f8fafc,stroke:#64748b,color:#0f172a
  class R2,R2B robot
  class C2,C2B,C3 ctrl
  class S1,S4,S5 both
```

---

### Step 1. 事前準備（初回のみ）

すべての PC で以下を確認・準備します。

- [ ] **ROS 2 Humble（`/opt/ros/humble`）を導入済み**であること  
  その他の必要パッケージは `./multipath setup` や `./multipath pair add` が `sudo apt-get install` で自動導入します（パスワード入力あり。`omr` / `omr-router` 実行時にも役割ごとに再確認し、不足があれば要件名を示して `ERROR` で停止します）。
- [ ] **ディスク空き容量（約 6 GB）とインターネット接続**  
  初回ビルド時に `rmw_zenoh`・Zenoh・Rust ツールチェーンを `.deps/` へ取得します。初回 `omr` 実行時には公式 OpenMPTCProuter イメージ（固定 SHA-256 で検証）とサーバコンテナ用 Debian も取得します。
- [ ] **データ用 NIC を接続**  
  データ回線ごとに NIC を 1 つ用意します。既定の `omr.interfaces: "auto"` が自動検出し、IPv4 Link-Local と `ipv4.never-default` も自動設定します（詳細は「[データ用回線の準備](#データ用回線の準備nic-と配線)」）。
- [ ] **管理用 NIC（SSH・インターネット用）を 1 つ確保**  
  管制 PC から管理用 NIC 経由で各ロボット PC の ROS ユーザへ `ssh` でき（パスワード認証可：ロボットごとに 1 回入力）、ロボット側の ROS ユーザが `sudo` 権限を持つ必要があります。
- [ ] **全 PC に本リポジトリを clone**  
  配置パスは PC ごとに異なって構いません（ペアリングコードが `peers[].ssh.repository` として自動伝達します）。

<details>
<summary>参考：自動導入される Ubuntu パッケージ一覧</summary>

| 対象 | パッケージ |
|---|---|
| 全 PC | `ros-humble-zenoh-cpp-vendor` `python3-colcon-common-extensions` `python3-json5` `patchelf` `build-essential` `cmake` `git` `openssh-client` |
| 管制 PC | `libevent-dev` `debootstrap` `systemd-container` `avahi-autoipd` |
| ロボット PC | `qemu-system-x86` `qemu-utils` `netcat-openbsd` `avahi-autoipd` `openssh-server` |

</details>

---

### Step 2. ビルドとペアリング（全 PC）

すべての PC で **ROS を使う一般ユーザ** として実行します（`sudo` は付けません）。

```bash
# 1) ビルド、config/node.json5 作成、Router 起動、~/.bashrc 設定
./multipath setup                # 管制 PC は `--role server` を付けると確実

# 2) この PC のペアリング用コードを表示
./multipath pair code

# 3) 相手の PC のコードを登録（管制 PC・ロボット PC の順番不問）
./multipath pair add <相手PCのCODE>
```

**ペアリング時のポイント：**
- **管制 PC** では各ロボットのコードを、**各ロボット PC** では管制 PC のコードを `pair add` します。
- 対話端末で `setup` を実行すると「管制 PC かどうか」を尋ねられます。管制 PC では `yes` と答えるか `--role server` を指定してください（複数台接続時に重要）。
- 2 台の PC でホスト名が重複している場合、`pair add` が停止して案内を出します。片方で `./multipath init --force --id <別名>` を実行してから `pair code` を再発行してペアリングしてください。
- 通信クラスや許可ルールを最初から使いたい場合は、この段階で全 PC の `config/node.json5` に同じ `communication` を書き、`./multipath validate` で検証できます（サンプル: [`examples/control-pc.json5`](examples/control-pc.json5)、[`examples/robot-pc.json5`](examples/robot-pc.json5)、複数台: [`examples/README.md`](examples/README.md)）。

<details>
<summary>シェル環境（<code>~/.bashrc</code>）の設定オプション</summary>

`setup` は `~/.bashrc` の末尾に管理用ブロックを 1 つ追記します。以後は新しい端末を開くだけで `rmw_multipath_cpp` と `node.json5` の `ros_domain_id` が有効になります（既存の端末では `source ~/.bashrc`）。

- 自分のワークスペース（`ros_tcp_endpoint` など）を重ねる: `./multipath setup --overlay ~/ros2_ws`
- それより前に書かれた `RMW_IMPLEMENTATION=rmw_zenoh_cpp`、`ZENOH_CONFIG_OVERRIDE`、別の `ROS_DOMAIN_ID` は末尾ブロックが上書きします（該当行は一覧表示されます）。
- 書き直し: `./multipath shell [--overlay WS]...` ／ 解除: `./multipath shell --remove`（元のファイルは `~/.bashrc.before-multipath-<時刻>` に保存）。
- `~/.bashrc` を変更しない場合: `--no-shell` を付け、端末ごとに `source bringup/activate-rmw.sh` を実行します。

</details>

---

### Step 3. OMR の構築（管制 PC のみ・初回）

管制 PC で次を実行します。

```bash
sudo ./multipath omr
```

この 1 コマンドで管制 PC を構築した後、`peers` に登録された全ロボット PC も SSH 経由で自動構築します（初回は約 15 分。ロボットごとに SSH / sudo パスワードを聞かれることがあります）。

| 構築先 | `sudo ./multipath omr` が自動で行うこと |
|---|---|
| **管制 PC** | MQVPN ランタイムのビルド、CA・証明書・MQVPN PSK・Shadowsocks パスワード生成（`/etc/rmw-multipath/credentials/`）、OMR Server コンテナとロボットごとの MQVPN サーバ構築、認証付き相手探索と ROS ネットワークサービスの登録 |
| **各ロボット PC** | 証明書・鍵を SSH で受け取り、公式イメージから OMR Router VM を作成、データ用 NIC を接続、VM 内で MQVPN クライアントと MPTCP プロキシを起動、ROS ネットワークサービスを登録（`sudo ./multipath omr-router` を自動実行） |

- 終了時に JSON 要約が出力され、すべてのロボットが **`"ready": true`** なら完了です。
- 一部のロボットが失敗しても他のロボットの構築は継続します。表示された問題を修正して再実行してください。
- べき等に動作するため、再実行しても変更のない稼働中コンポーネントは維持されます。

<details>
<summary>SSH で届かないロボットを手動で構築する手順（フォールバック）</summary>

管制 PC の `~/rmw-multipath-bundles/<ロボット>.tar` に登録バンドルが保存されます。これを対象ロボットの `~/.cache/rmw_multipath/omr-bundle.tar`（パーミッション `0600`）へコピーし、ロボット側で次を実行してください。

```bash
sudo ./multipath omr-router
```

</details>

#### 構築後の設定変更と自動反映（いつ `omr` を再実行するか）

初回 `sudo ./multipath omr` の後は、**`config/node.json5` を保存するだけで数秒以内に自動反映されます**（`rmw-multipath-apply.path`）。

```mermaid
flowchart LR
  EDIT["config/node.json5 を編集・保存"] --> WATCH["自動監視が検知<br/>(rmw-multipath-apply.path)"]
  WATCH --> VAL{"構文・整合性チェック"}
  VAL -->|"正常"| APPLY["Router と回線設定を自動反映<br/>status: applied"]
  VAL -->|"設定ミス"| INV["変更せず現状維持<br/>status: invalid（エラー表示）"]
  VAL -->|"要再構築条件に該当"| BLK["自動反映を保留<br/>status: blocked"]

  BLK --> RERUN["管制 PC で再実行<br/>sudo ./multipath omr"]

  classDef ok fill:#f0fdf4,stroke:#16a34a,color:#14532d
  classDef warn fill:#fff7ed,stroke:#ea580c,color:#7c2d12
  classDef err fill:#fef2f2,stroke:#dc2626,color:#7f1d1d
  class APPLY ok
  class BLK,RERUN warn
  class INV err
```

> [!IMPORTANT]
> 反映結果は `./multipath status` の `config_apply`（`applied` / `invalid` / `failed` / `blocked`）で確認できます。`communication` など全 PC 共通の項目は、各 PC で保存してください。
>
> **`sudo ./multipath omr` の再実行が必要なのは次の 3 ケースだけです：**
> 1. ロボットを追加したとき（`config_apply` に該当ロボットが表示されます）
> 2. `git pull` の後（root コード更新のため反映までは `blocked`。ソース変更時は `install/` も再ビルドされます）
> 3. 前回 SSH で届かなかったロボットがあるとき

---

### Step 4. 動作確認

```bash
./multipath status           # 全 PC：Router・回線・config_apply の状態確認
./multipath verify           # 管制 PC：全ロボットとの Topic / Service / Action 疎通試験
```

> [!NOTE]
> `verify` は各ロボットに SSH で試験用サーバを起動し、Reliable・Transient Local・Best Effort の Topic、Service、Action を確認します。試験用トピックは `/multipath_test/*` を使うため、`rules` のない `communication`（未記載通信を許可）の状態で実行してください。

---

### Step 5. 普段どおり ROS 2 を使う

新しい端末を開き、既存の ROS 2 ノードやコマンドをそのまま実行します。

```bash
# 例：ロボット PC 側で発行
ros2 run demo_nodes_cpp talker

# 例：管制 PC 側で購読
ros2 topic echo /chatter
```

Zenoh Router はログイン時に自動起動します。手動で再起動したい場合は次を実行します：

```bash
systemctl --user restart rmw-multipath-router
```

---

## よく使うコマンド早見表

| コマンド | 実行する PC | 用途 |
|---|---|---|
| `./multipath setup [--role server] [--overlay WS]` | 全 PC（一般ユーザ） | ビルド、`config/node.json5` 作成、Router 起動、`~/.bashrc` 設定 |
| `./multipath pair code` | 全 PC（一般ユーザ） | この PC のペアリングコードを表示 |
| `./multipath pair add <CODE>` | 全 PC（一般ユーザ） | 相手 PC を `peers` へ追加 |
| `sudo ./multipath omr` | 管制 PC のみ | OMR Server・全ロボットの OMR Router VM・証明書・サービスを構築 |
| `./multipath status` | 全 PC（一般ユーザ） | Router・物理回線・トンネル・設定反映（`config_apply`）の状態確認 |
| `./multipath verify` | 管制 PC | 全ロボットとの Topic / Service / Action を一括検証 |
| `./multipath validate [ファイル]` | 全 PC（一般ユーザ） | `node.json5` を反映前に構文・制約チェック |
| `./multipath shell [--overlay WS] [--remove]` | 全 PC（一般ユーザ） | `~/.bashrc` の管理ブロックを再作成または削除 |
| `sudo ./multipath enroll` | 対象 PC | その PC の ROS ネットワークサービスのみ再登録 |
| `./multipath help` | 全 PC | その他のサブコマンド一覧を表示 |

---

## データ用回線の準備（NIC と配線）

ROS 通信を流す回線（有線・Wi-Fi・Rajant 等）は、PC から見ると **1 回線 = 1 NIC** です。NIC が足りない場合は USB-Ethernet アダプタ等で増設できます。

### 管理用 NIC とデータ用 NIC の役割分担

```mermaid
flowchart TB
  subgraph PC["各 PC（管制 PC / ロボット PC）"]
    MGMT["管理用 NIC<br/>omr.management_interfaces<br/>・SSH / インターネット用<br/>・デフォルトルートあり<br/>・ROS データは流さない"]
    D1["データ用 NIC 1<br/>有線 / USB-Ethernet 等"]
    D2["データ用 NIC 2<br/>Wi-Fi / Rajant 等"]
  end

  MGMT --- NET_M["管理ネットワーク / インターネット"]
  D1 ---|"Link-Local 169.254.x.x（自動）<br/>デフォルトルートなし"| NET_D1["データ回線 1<br/>（DHCP なしでも動作）"]
  D2 ---|"Link-Local 169.254.x.x（自動）<br/>デフォルトルートなし"| NET_D2["データ回線 2<br/>（DHCP なしでも動作）"]

  classDef mgmt fill:#fef3c7,stroke:#d97706,color:#78350f
  classDef data fill:#ecfdf5,stroke:#059669,color:#064e3b
  class MGMT mgmt
  class D1,D2 data
```

### IPv4 Link-Local の自動割り当て（DHCP・手動 IP 不要）

> [!TIP]
> OMR のデータ経路（MPTCP・MPQUIC）は自動付与される **IPv4 Link-Local（RFC 3927、`169.254.x.x`）** 上に張られます。そのため **DHCP サーバなし・手動 IP 設定なし** で動作します（PC 直結有線や Rajant メッシュも含む）。

- **割り当て担当**（`sudo ./multipath omr` が導入する root 常駐サービス）：
  - **管制 PC**: ホストの `multipath-addresses` サービスと OMR Server コンテナ内の IPVLAN
  - **ロボット PC**: OMR Router VM 内の NIC
  - **アドレス選択と衝突検出**: Avahi（`avahi-autoipd`）
- 両 PC で Link-Local アドレスが偶然重なっても、回線ごとに独立した経路表を使うため区別されます。
- DHCP や固定 IP があっても Link-Local と共存します。DHCP／固定 IP が必要なのは次の 2 ケースのみです：
  1. `omr.discovery: static` を使い `peers[].addresses` に相手 IP を書く場合（Link-Local は再起動で変わるため不可）
  2. 切り分け用に決まったアドレスへ `ping` したい場合

### データ用 NIC の 2 つの条件

1. **`omr.interfaces` に含まれていること（両 PC）**  
   既定の `"auto"` は `omr.management_interfaces` と携帯回線モデムを除く全物理 Ethernet 系 NIC（有線・USB-Ethernet、管制 PC では Wi-Fi も含む）を自動対象にします。ロボット側は OMR VM が有線 NIC をブリッジするため有線のみ対象です。抜き差しにも自動追従します。配列で明示指定した場合は列挙した NIC のみ使います。
2. **デフォルトルートを持たないこと（`ipv4.never-default yes`）**  
   デフォルトルートを持つ NIC は管理用とみなされ、Link-Local が付かず ROS 通信にも使われません。NetworkManager 管理下の接続には `omr` とアドレスサービスが `never-default` を自動設定します。NetworkManager 外で管理されデフォルトルートを持つデータ用 NIC があると `omr` は `ERROR` で停止します。

| 回線の種類 | Link-Local | DHCP・固定 IP | `never-default yes` |
|---|---|---|---|
| DHCP サーバのある網（ルータ配下の Wi-Fi・有線） | 自動 | DHCP で自動 | **必要** |
| PC どうしの直結有線 | 自動 | 不要（付与可） | デフォルトルートは来ないが念のため設定 |
| Rajant などのメッシュ無線 | 自動 | 不要（DHCP があれば自動） | DHCP があれば必要 |

DHCP のある Wi-Fi 等で既存プロファイルからデフォルトルートを外す例：

```bash
sudo nmcli connection modify "<プロファイル名>" ipv4.never-default yes
sudo nmcli connection up "<プロファイル名>"
```

NIC を挿した際に NetworkManager が自動作成する DHCP プロファイル（「有線接続 1」「Profile 1」等）は、DHCP サーバのない回線では Link-Local を妨げません。DHCP サーバのある回線では上の設定を加えるか `sudo nmcli connection delete "<名前>"` で削除します。

<details>
<summary>固定 IP を付ける手順（任意：<code>static</code> 探索や切り分け用）</summary>

回線ごとにサブネットを分けると切り分けしやすくなります。

| 回線 | 管制 PC | ロボット PC |
|---|---|---|
| 有線 1 | `192.168.70.1/24` | `192.168.70.10/24` |
| 有線 2 | `192.168.71.1/24` | `192.168.71.10/24` |
| Rajant | `192.168.72.1/24` | `192.168.72.10/24` |

```bash
nmcli device status                    # NIC 名を確認（enx… / enp… など）

# 回線ごとに作成（例: 管制 PC の有線 1）。ゲートウェイは指定しない
sudo nmcli connection add type ethernet ifname <NIC名> con-name multipath-wired1 \
  ipv4.method manual ipv4.addresses 192.168.70.1/24 \
  ipv4.never-default yes ipv6.method disabled
sudo nmcli connection up multipath-wired1
```

</details>

### 回線の確認と `node.json5` への反映

```bash
ip -br addr                                 # データ用各 NIC に 169.254.x.x が付いているか
ip route                                    # default 行にデータ用 NIC が出ていないか
cat /run/multipath-addresses/status.json    # 管制 PC：NIC ごとのアドレスとエラー
./multipath status                          # 回線とトンネルの状態
```

回線単体の疎通は、相手 PC の `ip -br addr` で確認した Link-Local アドレスへ `ping -I <自分のNIC名> 169.254.x.x`（または固定 IP へ `ping`）で確認できます。

- `omr.interfaces`: `"auto"` なら NIC の追加・削除でも編集不要。配列指定なら両 PC のデータ用 NIC をすべて列挙してください。
- `peers[].addresses`: **相手 PC の** DHCP／固定 IP（既定の `multicast` なら省略可、`static` では必須・Link-Local 不可）。
- `application_address`: OMR トンネル内アドレスのため、物理回線を変えても書き換え不要です。

---

## 複数台のロボット（建設機械など）をつなぐ

管制 PC 1 台に複数台のロボット PC（建設機械等）を接続できます。Rajant メッシュ・Wi-Fi AP・L2 スイッチなどの **共有ネットワーク** を想定しており、管制 PC の 1 つの NIC で複数台を収容できるため、**ロボットが増えても管制 PC の NIC を増やす必要はありません**。

### 複数台構成の仕組み

```mermaid
flowchart LR
  subgraph ROBOTS["複数のロボット PC（最大 32 台）"]
    RA["ロボット A (robot-a)<br/>OMR Router VM<br/>application_address: 10.200.0.1"]
    RB["ロボット B (robot-b)<br/>OMR Router VM<br/>application_address: 10.200.0.1"]
  end

  subgraph SHARED["共有 L2 ネットワーク<br/>（Rajant メッシュ / Wi-Fi AP / L2 スイッチ）"]
    NET["Link-Local 169.254.x.x<br/>1 本の NIC を全台で共有可能"]
  end

  subgraph CTRL["管制 PC（1 台）"]
    NIC["データ用 NIC / IPVLAN<br/>（全台で共有）"]
    subgraph CNS["OMR Server コンテナ"]
      MQA["MQVPN サーバ robot-a<br/>（A 専用スケジューラ）"]
      MQB["MQVPN サーバ robot-b<br/>（B 専用スケジューラ）"]
      SS["Shadowsocks ssserver<br/>（MPTCP：全台で共有）"]
    end
    CZ["Zenoh Router<br/>10.249.0.1<br/>from / to ルールで機体分離"]
    NIC <--> MQA & MQB & SS
    MQA & MQB & SS <--> CZ
  end

  RA & RB <--> NET <--> NIC

  classDef rNode fill:#f0fdf4,stroke:#16a34a,color:#14532d
  classDef cNode fill:#eff6ff,stroke:#2563eb,color:#1e3a8a
  classDef sNode fill:#fff7ed,stroke:#ea580c,color:#7c2d12
  class RA,RB rNode
  class MQA,MQB,CZ cNode
  class SS,NIC sNode
```

### 1 台構成と複数台構成の違い

| 要素 | 1 台のとき | 複数台のとき |
|---|---|---|
| MQVPN サーバ（MPQUIC） | 1 つ（`multipath-mqvpn-auto-server`） | **ロボットごとに 1 つ**（`multipath-mqvpn-auto-server-<ロボットの node.id>`）。UDP ポート・トンネル内サブネット・TUN は双方で同じ値が自動算出されるため、ロボット側の設定手順は 1 台時と同じ |
| 回線選択（スケジューラ） | 1 つ | ロボットごとの MQVPN サーバがその機体の回線のみを独立して振り分け |
| 回線の受け入れ | 1 台分 | 1 NIC につきロボットごとに 1 本まで受け入れ（同一 NIC を複数台で共有可能） |
| Shadowsocks（MPTCP） | 1 つ | 全台で共有（同じポートへ各台が MPTCP 接続） |
| MPQUIC スケジューラ・輻輳制御 | ロボット側から変更可 | ロボットごとに自身の MQVPN サーバ分のみ変更可 |
| MPTCP スケジューラ・輻輳制御 | ロボット側から変更可 | 全台共有のため**管制 PC の `omr.transports.mptcp` が決定**。ロボット側は同一値の要求のみ許可（異なる値は拒否）。全 PC で統一すること |
| `application_address` | 管制 `10.249.0.1` / ロボット `10.200.0.1` | 同じ（全台 `10.200.0.1` のままで可。管制 PC は受付ソケットで返信するため衝突しない） |

> [!NOTE]
> 管制 PC の共有 NIC（Rajant など）での台数間帯域配分は MQVPN サーバ同士で協調制御せず、各トンネルの輻輳制御（既定: `bbr2`）に委ねられます。

### 複数台セットアップ手順

1. **管制 PC の役割を固定**します（ホスト名順による自動決定を防ぐため）：
   ```bash
   ./multipath setup --role server      # 管制 PC
   ```
2. **ペアリング**: 管制 PC でロボットごとに `./multipath pair add <コード>` を実行します（`peers` に全台が並びます）。各ロボットでは管制 PC のコードのみ `pair add` します。
3. **ポリシーの統一**: 管制 PC の `communication` は全台共通とし、`rules` の `from` / `to` でロボットごとに書き分けます。各ロボットには自分に関係するルールを含む同じ `communication` を配置します（例: [`examples/multi-robot-control.json5`](examples/multi-robot-control.json5)）。
4. **一括構築**: 管制 PC で `sudo ./multipath omr` を実行し、`peers` の全台を構築します。

ロボットの追加・削除後は `peers` 更新（または `pair add`）のうえ `sudo ./multipath omr` を再実行します。1 台構成から複数台構成へ移行すると、1 台用 MQVPN サーバが停止して機体別サーバへ置き換わります（トンネルが一度張り直されます）。

### 制限事項

- 1 台の管制 PC に接続できるロボットは **最大 32 台**、MQVPN サーバ 1 つあたりの経路は **最大 8 本**。
- 2 台のロボットで Link-Local アドレスが偶然重複するとその経路は受け入れられません（同一 L2 ネットワーク内では Avahi が重複を防止）。
- LTE・5G 等の携帯網は L2 共有でなくキャリア NAT を越えるため別扱いとなります（ロボット側の `routed_dhcp` と管制側の `routed_ingress` 部品はありますが、`omr` による自動設定は未対応。管制室側に到達可能な固定 IP 等が必要）。
- `./multipath verify` はロボットを 1 台ずつ順に検証します。
- 複数台の実機検証はロボット 2 台＋有線 L2 スイッチで実施済みです。

---

## 設定ファイルリファレンス（`config/node.json5`）

### ファイルの配置と探索順

利用者が編集するのは各 PC の **`config/node.json5`**（`.gitignore` で管理外）だけです。他の設定や証明書はすべてここから自動生成されるため、手で編集する必要はありません。

| 種類 | 置き場所 | 作成方法 |
|---|---|---|
| 利用者の設定 | `config/node.json5`（リポジトリ内） | `setup` / `pair` で生成し、必要箇所のみ編集 |
| 全項目の注釈付き見本 | [`examples/reference.json5`](examples/reference.json5) | — |
| root 用の生成物 | `/etc/multipath/*.json`、`/etc/rmw-multipath/` | `sudo ./multipath omr` が自動生成 |
| 秘密情報 | `/etc/rmw-multipath/credentials/`（MQVPN PSK・TLS、Shadowsocks）、`/var/lib/multipath/pki`（CA） | 管制 PC で `omr` が生成し各ロボットへ SSH 配布（git 除外・画面非表示） |

**探索順**（最初に見つかったファイルを使用）：  
`RMW_MULTIPATH_CONFIG_FILE` → `<リポジトリ>/config/node.json5` → `~/.config/rmw_multipath/node.json5`（旧配置） → `/etc/rmw-multipath/node.json5`  
（リポジトリパスはビルド時に埋め込まれ、`RMW_MULTIPATH_REPOSITORY` で上書き可能）

> [!TIP]
> 通常、利用者が手で編集するのは **`communication`** セクションだけです。`node`・`peers`・`omr` は `setup` と `pair add` が自動生成します。編集後は `./multipath validate` で事前チェックでき、保存すると数秒後に自動反映されます（`./multipath status` の `config_apply` で確認）。

---

### `communication`：通信クラスと許可ルール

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

#### クラス定義（`classes.<名前>`）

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

#### 許可ルール（`rules[]`）

| キー | 選択肢 | 効果 |
|---|---|---|
| `kind` | `topic` / `service` / `action` | `action` 1 件で SendGoal・Cancel・Result・Feedback・Status をまとめて許可 |
| `name`, `type` | 完全一致の ROS 名と型（例: `std_msgs/msg/String`）。両方必須 | 対象通信（ワイルドカード不可）。`type` の種別（`msg`/`srv`/`action`）を `kind` と一致させる |
| `class` | `classes` で定義した名前 | 適用する通信クラス |
| `from`, `to` | `node.id` / `peers[].id` | 方向（Topic: 発行側→購読側、Service/Action: 呼出側→提供側） |
| `allow` | `true`（既定） / `false` | `false` で明示的に遮断 |
| `bidirectional` | 既定: Service・Action は `true`、Topic は `false` | 逆方向も許可 |
| `timeout_ms` | `1`〜`3600000`（既定: クラスの `timeout_ms`） | 当該 Service・Action 個別の応答待ち上限 |

#### 全体設定（`communication` 直下）

| キー | 選択肢 | 効果 |
|---|---|---|
| `unlisted` | `allow` / `deny`（既定: `rules` なし=`allow`、あり=`deny`） | 未記載通信の送出可否（`rules` と `allow` の併用は現在不可） |
| `defaults.class` | クラス名（既定: 単一クラスならそれ、他は `default`） | `class` 省略ルールおよび `unlisted: "allow"` 時の適用クラス |

---

### `omr`：回線とトランスポート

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

### `node`：この PC 自身

| キー | 選択肢 | 効果 |
|---|---|---|
| `id` | 英小文字で始まる識別子（既定: ホスト名） | ルールの `from` / `to` で使う名前 |
| `role` | `server` / `router` | `server` = OMR Server（管制側）、`router` = OMR Router（ロボット側）。`pair` が自動決定 |
| `ros_domain_id` | 整数（既定: `ROS_DOMAIN_ID`） | この PC の ROS ドメイン |
| `logical_domain` | 整数（既定: `ros_domain_id`） | 2 台間で共有するドメイン。各 PC の `ROS_DOMAIN_ID` が異なっても、この値を揃えれば通信可能 |
| `router_id` | 英小文字 16 進数 32 桁まで（既定: `id` から自動算出） | Zenoh Router 識別子。通常省略。指定時は相手の `peers[].zenoh_id` も同一値にする |

---

### `peers`：相手の PC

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

### その他の項目

<details>
<summary>ファイル先頭・<code>zenoh</code>・将来予約項目（通常は記述不要）</summary>

#### ファイルの先頭

| キー | 選択肢 | 効果 |
|---|---|---|
| `schema_version` | `3`（既定） | ファイル形式の版（`setup` が記述） |

#### `zenoh`：Zenoh の動作

| キー | 選択肢 | 効果 |
|---|---|---|
| `queries_default_timeout_ms` | `1000`〜`3600000`（既定: `600000`） | Zenoh クエリ（Service の基盤）の既定タイムアウト |
| `shared_memory` | `true` / `false`（既定） | 同一 PC 内通信での共有メモリ利用（上流でも試験的機能） |
| `local_socket` | `"auto"`（既定） / 絶対パス | ROS ノードと Router 間の UNIX ソケット（`auto` は `XDG_RUNTIME_DIR` 配下） |

#### 受け付けるが、現在は効果のない項目（将来予約）

記述してもエラーにはなりませんが現行版では動作に影響しないため、書く必要はありません。

| キー | 現状 |
|---|---|
| `monitoring.enabled`, `monitoring.interval_seconds`, `monitoring.history_database` | 回線と VPN の観測は root サービスが固定周期で実施 |
| `security.ca_file`, `security.certificate_file`, `security.private_key_file`, `security.peer_state_directory` | 証明書と鍵は `sudo ./multipath omr` が生成・配布し固定場所に配置（「[ファイルの配置と探索順](#ファイルの配置と探索順)」参照） |
| `zenoh.multicast_scouting` | 相手探索は OMR の認証付き探索が担い、Zenoh マルチキャスト探索は常に無効 |
| `omr.server`, `omr.state_directory` | root サービスが自律管理 |
| `peers[].namespaces` | 記録用。ROS 名の制限には不使用（制限は `rules` で記述） |
| `peers[].certificate_common_name` | 記録用。相手認証は `omr` 発行の証明書と識別子で実施 |

全項目に注釈を付けた見本は [`examples/reference.json5`](examples/reference.json5) を参照してください。

</details>

---

## 運用・詳細仕様

### root での手動登録

`sudo ./multipath omr` は各 PC で `sudo ./multipath enroll` を自動実行します。`enroll` を単体で実行すると、その PC の ROS ネットワークサービスを `node.json5` と `omr` が生成した委任設定から再登録します。

<details>
<summary><code>enroll</code> が内部で実行する個別ステップ（独自構成向け）</summary>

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

</details>

登録内容は root サービスが使ってよいインタフェース・相手 PC・経路・ポート・認証情報を制限しており、一般ユーザの設定ファイルからこの権限を広げることはできません。

### ネットワークの振る舞い

- **分離観測と鮮度管理**: 権限を持つ管理部は、物理接続・相手到達性・VPN 確立・利用可能経路・ROS 配送・要求/応答の成功を独立した観測として扱います。すべての観測に取得時刻と有効期限があり、期限切れは `STALE` または `UNKNOWN` になります。
- **経路の動的追従とフェイルオーバー**: 管理者登録済みの候補から管理用経路を常に除外して選択し、リンク追加／削除、1 経路縮退、全経路断の待機、復帰経路への再参加を行います。プロトコル固有のフェイルオーバーが使える場合はそれを利用します。なお、サブフローや経路が表示されているだけではペイロード通過の証拠とはみなしません。
- **トランザクション的な設定適用**: 生成ファイル・経路・トラフィック制御・バックエンド状態・サービスをまたいでトランザクション的に適用します。失敗時は前回の設定へロールバックし、復旧しきれなかった場合は明示的に報告します。

### リポジトリの構成

| パス | 内容 |
|---|---|
| [`multipath`](multipath) | コマンドの入口（CLI） |
| [`ros2_ws/src/rmw_multipath_cpp/`](ros2_ws/src/rmw_multipath_cpp/) | C++ の RMW と Router の中核 |
| [`control/multipath/`](control/multipath/) | 設定、ポリシー、Router 実行時処理、OMR 境界、root サービス |
| [`bringup/`](bringup/) | ビルド、登録、OMR Server/Router 構築、サービス、障害注入・評価起動 |
| [`examples/`](examples/) | 設定サンプル（[`examples/README.md`](examples/README.md)） |
| [`tests/`](tests/) | 単体テスト（`python3 -m pytest`）、2 台検証、実機試験、性能評価 |
| [`docs/`](docs/) | 仕様、検証記録、制約、ライセンス（[`docs/README.md`](docs/README.md)） |
| [`patches/`](patches/) | 第三者ソフトへのパッチ記録 |
| `.deps/`, `build/`, `install/`, `log/`, `evidence/`, `state/` | ローカル生成物（git 管理外） |

### テスト・文書・ライセンス

#### テスト

```bash
python3 -m pytest            # 単体テスト（ネットワーク変更なし）
./multipath verify           # 管制 PC：全ロボットとの Topic・Service・Action 検証
```

開発用の 1 台向け詳細検証（クラス別負荷、回線別バイト数、DSCP）には `tests/omr_two_pc_verify.py` があります（検証用ポリシーの `/multipath_test/*` ルールを前提とし、`--interfaces` と `--robot` を指定、両 PC で `sudo -n` が必要）。

#### 文書

全体索引は [`docs/README.md`](docs/README.md) を参照してください。現在の通信経路の詳細は [`docs/COMMUNICATION_SPEC_FOR_AI_20261208.md`](docs/COMMUNICATION_SPEC_FOR_AI_20261208.md)、複数台対応の詳細は [`docs/MULTI_ROBOT_SPEC_FOR_AI_20261208.md`](docs/MULTI_ROBOT_SPEC_FOR_AI_20261208.md) にまとまっています。

#### ライセンス

- 本リポジトリは **Apache-2.0** です（例外：`bringup/omr-multipath-mqvpn` は OMR 内で動作し OMR スクリプトを拡張するため **GPL-2.0-only**）。
- OpenMPTCProuter・Zenoh・MQVPN 本体は本リポジトリに含まれず、ビルド・構築時にそれぞれのライセンスのもとで取得されます。

> [!WARNING]
> 組み上がった OMR の VM イメージを第三者へ配布する場合は、OpenMPTCProuter の GPL に基づく義務を負います。詳細は [`LICENSE`](LICENSE)、[`NOTICE`](NOTICE)、[`docs/DEPENDENCIES.txt`](docs/DEPENDENCIES.txt) を参照してください。
