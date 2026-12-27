# 詳細ガイド

[English](GUIDE.md) | **日本語**

仕組み、セットアップの詳細、配線、複数台構成、運用をまとめています。手短な手順は [README](../README.ja.md)、`config/node.json5` の全項目は [CONFIGURATION.ja.md](CONFIGURATION.ja.md) にあります。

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
  - [管理用 NIC とデータ用 NIC の役割分担](#管理用-nic-とデータ用-nic-の役割分担)
  - [IPv4 Link-Local の自動割り当て（DHCP・手動 IP 不要）](#ipv4-link-local-の自動割り当てdhcp手動-ip-不要)
  - [データ用 NIC の 2 つの条件](#データ用-nic-の-2-つの条件)
  - [回線の確認と `node.json5` への反映](#回線の確認と-nodejson5-への反映)
- [複数台のロボット（建設機械など）をつなぐ](#複数台のロボット建設機械などをつなぐ)
  - [複数台構成の仕組み](#複数台構成の仕組み)
  - [1 台構成と複数台構成の違い](#1-台構成と複数台構成の違い)
  - [複数台セットアップ手順](#複数台セットアップ手順)
  - [制限事項](#制限事項)
- [運用・詳細仕様](#運用詳細仕様)
  - [root での手動登録](#root-での手動登録)
  - [ネットワークの振る舞い](#ネットワークの振る舞い)
  - [リポジトリの構成](#リポジトリの構成)
  - [テスト・文書](#テスト文書)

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

  S1 --> R2["ロボット PC（各台・一般ユーザ）<br/>./multipath setup"]
  S1 --> C2["管制 PC（一般ユーザ）<br/>./multipath setup"]

  R2 -->|"表示された 1 行を<br/>管制 PC に貼る"| C2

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

**ROS を使う一般ユーザ** として実行します（`sudo` は付けません）。先に各ロボット PC、最後に管制 PC の順が簡単です。

```bash
./multipath setup
```

`setup` は人が決めることだけを最初に尋ね、残りは自動で決めて `config/node.json5` に書きます。その後のビルド中は操作不要です。

| 質問 | 尋ねる PC | 既定値（Enter） | 事前に指定するオプション |
|---|---|---|---|
| 役割（`1` 管制 / `2` ロボット） | 全 PC | なし | `--role server` / `--role router` |
| `ROS_DOMAIN_ID` | 管制 PC | 現在の値 | `--domain <番号>` |
| ロボットのコード | 管制 PC（台数分、空行で終了） | なし | 後から `./multipath pair add <CODE>` |
| 全ロボット PC の `ROS_DOMAIN_ID` を管制 PC に揃えるか（yes / no） | 管制 PC（初回のみ） | yes | 後から `./multipath domain --robots same`（揃える）/ `own`（個別） |

名前（`node.id`）は尋ねず、「ホスト名 + この PC 固有の 4 桁」（例: `common-a3f2`）を自動で付けます。ログやルールの `from` / `to` に出る名前なので、分かりやすくしたい場合だけ `./multipath setup --id <名前>` で指定してください。

**ペアリングの仕組み：**
- ロボット PC の `setup` は最後に `./multipath pair add rmwmp1-…` という 1 行を表示します。これを管制 PC に貼ります（`setup` の入力欄でも、コマンドとしてでも可）。再表示は `./multipath pair code` です。
- コードには名前・SSH 接続先・リポジトリの場所などが入っています。パスワードや鍵は含みません。
- **ロボット側に管制 PC のコードを貼る必要はありません。** `sudo ./multipath omr` が SSH 経由で登録します（ロボット側の `./multipath pair join`）。変更前の `node.json5` は `node.json5.before-<時刻>` に残します。
- ロボットが別の管制 PC に登録済みのときは、移してよいかを確認してから切り替えます。
- `ROS_DOMAIN_ID` を揃えると答えると、`sudo ./multipath omr` が各ロボットの `node.json5` と `~/.bashrc` の管理用ブロックを管制 PC の値に変えます。ロボットで動作中のノードは、新しい端末で起動し直すまで元の値のままです。
- 揃えない場合、ロボット自身のノードは今までの `ROS_DOMAIN_ID` のまま使えます。値が違っても、回線上のドメイン（`logical_domain`）を管制 PC に合わせるので通信できます。1 台だけ変えるには、その PC で `./multipath domain <番号>` を実行します。
- 通信クラスや許可ルールを使う場合は、全 PC の `config/node.json5` に同じ `communication` を書き、`./multipath validate` で検証できます（`setup` が作るファイルに、`/chatter` だけを双方向に通す例がコメントで入っています。全項目は [`reference.json5`](reference.json5)）。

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

管制 PC の `~/rmw-multipath-bundles/<ロボット>.tar` に登録バンドルが保存されます。これを対象ロボットの `~/.cache/rmw_multipath/omr-bundle.tar`（パーミッション `0600`）へコピーし、ロボット側で次を実行してください（`<管制PCのコード>` は、管制 PC の `omr` が失敗時に表示します。`./multipath pair code` でも確認できます）。

```bash
./multipath pair join <管制PCのコード>
sudo ./multipath omr-router
```

</details>

#### 役割やペアの変更

PC の役割（管制 / ロボット）を変えるときは、`./multipath init --force --role <server|router>` で `node.json5` を作り直してペアリングします。次の `omr` / `omr-router` は、前の役割や、`node.json5` にない相手との接続サービスが残っていれば一覧を表示し、確認のうえ停止・無効化します。端末がない場合は止めずに終了するので、`--yes` を付けて実行してください。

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
| `./multipath setup [--role server\|router] [--id NAME] [--domain N] [--overlay WS]` | 全 PC（一般ユーザ） | 役割などの質問、ビルド、`config/node.json5` 作成、Router 起動、`~/.bashrc` 設定 |
| `./multipath pair code` | ロボット PC（一般ユーザ） | 管制 PC に貼るコードを再表示 |
| `./multipath pair add <CODE>` | 管制 PC（一般ユーザ） | ロボットを `peers` へ追加（まとめて貼るなら `pair ask`） |
| `./multipath pair join <CODE>` | ロボット PC（一般ユーザ） | 管制 PC を登録（通常は `omr` が SSH 経由で実行） |
| `sudo ./multipath omr` | 管制 PC のみ | OMR Server・全ロボットの OMR Router VM・証明書・サービスを構築 |
| `./multipath status` | 全 PC（一般ユーザ） | Router・物理回線・トンネル・設定反映（`config_apply`）の状態確認 |
| `./multipath domain [番号]` | 全 PC（一般ユーザ） | この PC の `ROS_DOMAIN_ID` を表示 / 変更 |
| `./multipath domain --robots same\|own` | 管制 PC（一般ユーザ） | ロボット PC の値を管制 PC に揃える / 個別のままにする（`same` は次の `omr` で反映） |
| `./multipath verify` | 管制 PC | 全ロボットとの Topic / Service / Action を一括検証 |
| `./multipath validate [ファイル]` | 全 PC（一般ユーザ） | `node.json5` を反映前に構文・制約チェック |
| `./multipath stop` / `start` | 全 PC（一般ユーザ） | Router の一時停止 / 再開 |
| `sudo ./multipath omr-stop` / `omr-start` | 対象 PC | その PC の OMR（コンテナ / VM）と root サービスを停止・再開（設定は残り、PC 起動時にも再開） |
| `sudo ./multipath down` | 対象 PC | Router・OMR・ネットワークサービスをすべて停止し、自動起動と `~/.bashrc` の設定も外す（設定ファイルと証明書は残す）。再開は README の「起動」の手順 1 から |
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

1. **各ロボット PC** で `./multipath setup` を実行し、役割に `2` と答えます。最後に管制 PC に貼る 1 行が表示されます。
2. **管制 PC** で `./multipath setup` を実行し、役割に `1` と答えて、各ロボットの 1 行を順に貼ります（`peers` に全台が並びます）。後からの追加は `./multipath pair add <コード>` です。
3. **ポリシーの統一**: 管制 PC の `communication` は全台共通とし、`rules` の `from` / `to` でロボットごとに書き分けます。各ロボットには自分に関係するルールを含む同じ `communication` を配置します。
4. **一括構築**: 管制 PC で `sudo ./multipath omr` を実行し、`peers` の全台を構築します。

ロボットの追加・削除後は `peers` 更新（または `pair add`）のうえ `sudo ./multipath omr` を再実行します。1 台構成から複数台構成へ移行すると、1 台用 MQVPN サーバが停止して機体別サーバへ置き換わります（トンネルが一度張り直されます）。

### 制限事項

- 1 台の管制 PC に接続できるロボットは **最大 32 台**、MQVPN サーバ 1 つあたりの経路は **最大 8 本**。
- 2 台のロボットで Link-Local アドレスが偶然重複するとその経路は受け入れられません（同一 L2 ネットワーク内では Avahi が重複を防止）。
- LTE・5G 等の携帯網は L2 共有でなくキャリア NAT を越えるため別扱いとなります（ロボット側の `routed_dhcp` と管制側の `routed_ingress` 部品はありますが、`omr` による自動設定は未対応。管制室側に到達可能な固定 IP 等が必要）。
- `./multipath verify` はロボットを 1 台ずつ順に検証します。
- 複数台の実機検証はロボット 2 台＋有線 L2 スイッチで実施済みです。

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
| [`multipath`](../multipath) | コマンドの入口（CLI） |
| [`ros2_ws/src/rmw_multipath_cpp/`](../ros2_ws/src/rmw_multipath_cpp/) | C++ の RMW と Router の中核 |
| [`control/multipath/`](../control/multipath/) | 設定、ポリシー、Router 実行時処理、OMR 境界、root サービス |
| [`bringup/`](../bringup/) | ビルド、登録、OMR Server/Router 構築、サービス、障害注入・評価起動 |
| [`tests/`](../tests/) | 単体テスト（`python3 -m pytest`）、2 台検証、実機試験、性能評価 |
| [`docs/`](.) | 仕様、検証記録、制約、ライセンス（[`docs/README.md`](README.md)） |
| [`patches/`](../patches/) | 第三者ソフトへのパッチ記録 |
| `.deps/`, `build/`, `install/`, `log/`, `evidence/`, `state/` | ローカル生成物（git 管理外） |

### テスト・文書

#### テスト

```bash
python3 -m pytest            # 単体テスト（ネットワーク変更なし）
./multipath verify           # 管制 PC：全ロボットとの Topic・Service・Action 検証
```

開発用の 1 台向け詳細検証（クラス別負荷、回線別バイト数、DSCP）には `tests/omr_two_pc_verify.py` があります（検証用ポリシーの `/multipath_test/*` ルールを前提とし、`--interfaces` と `--robot` を指定、両 PC で `sudo -n` が必要）。

#### 文書

全体索引は [`docs/README.md`](README.md) を参照してください。現在の通信経路の詳細は [`docs/COMMUNICATION_SPEC_FOR_AI_20261208.md`](COMMUNICATION_SPEC_FOR_AI_20261208.md)、複数台対応の詳細は [`docs/MULTI_ROBOT_SPEC_FOR_AI_20261208.md`](MULTI_ROBOT_SPEC_FOR_AI_20261208.md) にまとまっています。
