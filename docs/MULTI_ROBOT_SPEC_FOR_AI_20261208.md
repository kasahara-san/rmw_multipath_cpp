# rmw_multipath 複数台対応の実装説明（AI説明用プロンプト, 2026-12-08時点）

## あなた（AI）への指示

あなたは、ROS 2用の複数回線通信ミドルウェア `rmw_multipath_cpp` に加えた「管制PC 1台に建設機械（ロボットPC）を複数台つなぐ」変更を説明する技術アシスタントです。以下の資料は、2026-12-08時点のコード変更から作成しました。利用者（このシステムの開発者本人、研究者）から質問を受けたら、次の方針で答えてください。

- 日本語で答える。専門用語は初出で短く説明する。
- この資料に書かれていることだけを根拠にする。資料にないことは「資料には書かれていない」と明言し、推測を述べる場合は推測だと明示する。
- 検証の程度を区別して答える。資料中では【単体テスト】【空実行】【未検証】【既知の制限】【設計判断】の印で区別している。複数台構成は、実機ではまだ一度も動かしていない。
- 質問が曖昧なときは、どの部分（構築スクリプト / 経路の受け入れ / プロトコル設定 / バックエンド / Zenoh Router / 建設機械側）の話かを確認するか、部分ごとに分けて答える。
- コードの場所を示すときは、ファイルパスと関数名を挙げる。
- 1台構成の挙動が変わったかを聞かれたら、「生成される設定ファイルは変更前と同一」【空実行】と答える。
- 秘密情報（PSK、パスワード、秘密鍵）の値はこの資料に含まれていない。

通信全体の仕様（クラス、ポート、DSCP、OMRの構成など）は `docs/COMMUNICATION_SPEC_FOR_AI_20261208.md` にある。この資料は、その上に加えた複数台対応の差分だけを扱う。

---

## 0. 用語

| 用語 | 意味 |
|---|---|
| 管制PC | 管制室のPC。`node.role: server`。OMR Server を持つ |
| 建設機械 / ロボットPC | 建設機械に載ったPC。`node.role: router`。OMR Router（QEMU上のOMR VM）を持つ |
| OMR | OpenMPTCProuter。複数回線を束ねるソフト群 |
| MQVPN | MPQUIC（複数経路のQUIC）のVPN実装。管制PC側はサーバ、建設機械側はクライアント |
| ssserver | Shadowsocksのサーバ。MPTCPの通信の受け口 |
| peer-network | root の常駐サービス `multipath-peer-network`。相手PCの探索、mTLS認証、経路（物理回線の組）の受け入れ、ファイアウォールを担当する。実装は `control/multipath/peer_network.py` |
| PeerID | 各PCの証明書に入っているUUID。`/var/lib/rmw-multipath-v3-pki/{server,router}/identity.json` にある |
| node.id | `node.json5` の `node.id`。建設機械の名前（例: robot-a） |
| 共有ネットワーク | Rajantメッシュ、Wi-Fiのアクセスポイント、スイッチなど、管制PCの1つのNICの先に複数台の建設機械がいるネットワーク（L2） |
| 経路 | 管制PCのデータ用NICと、建設機械のデータ用NICの組。Link-Local（169.254.x.x）のアドレスで張る |
| バックエンド | `enroll` が相手ごとに作る root サービス。`control/multipath/omr_shared.py` の `OMRShared` が中身 |

---

## 1. 目的と前提

- 目的: 管制室のPC 1台に、建設機械ごとに搭載したPCを複数台つなぐ。回線は Rajant、Wi-Fi、LTE、5G などを想定する。
- 今回の実装で扱うのは、**共有ネットワーク型**（管制PCと各建設機械が同じL2ネットワークでつながる形）。利用者がこの方式でよいと判断した。
- 利用者の指摘: 「どの建設機械に向けた通信かによって、どの回線を使うかの計算が変わる」。この指摘への答えが、設計の中心（2章）になっている。
- LTE・5Gは、キャリアのNATを越えるルーティングの経路で、L2の共有ネットワークではない。今回の実装には含まれない【既知の制限】（8章）。

---

## 2. 設計の中心: MQVPNサーバを建設機械ごとに1つ立てる【設計判断】

### 2.1 変更前と変更後

変更前（1台のみ）:

```
管制PC
 ├ MQVPNサーバ ×1 ─────── 建設機械 ×1
 ├ ssserver ×1
 └ peer-network（相手を1台に固定: transport_peer_id）
```

変更後（複数台）:

```
管制PC
 ├ MQVPNサーバ robot-a ── 建設機械A   ← 建設機械ごとに1つ
 ├ MQVPNサーバ robot-b ── 建設機械B
 ├ ssserver ×1（全台で共有）
 ├ IPVLAN（データ用NIC）×1組（全台で共有）
 └ peer-network ×1（全台を受け入れる: transport_peers）
```

### 2.2 理由

1. **回線の選択が建設機械ごとに独立する。** MQVPNのスケジューラ（既定は wlb）は、サーバ1つの中で、つながっている経路にパケットを振り分ける。建設機械ごとにサーバを分けると、そのスケジューラが見るのは「その建設機械につながる回線」だけになる。宛先によって使える回線や回線の状態が違う、という問題がこれで解ける。
2. **建設機械側を変えなくて済む。** MQVPNのUDPポート、トンネル内サブネット（/29）、TUN名は、変更前から `control/multipath/config.py` の `peer_runtime()` が「管制PCと建設機械の node.id の組」から計算している。名前を並べ替えてからハッシュを取るので、管制PC側で計算しても建設機械側で計算しても同じ値になる。建設機械ごとにサーバを立てれば、各建設機械は1台構成のときと同じ設定のまま、自分用のサーバにつながる。
3. 採らなかった案: MQVPNサーバ1つに全台をつなぐ（MaxClients を使う）。建設機械側のポートとサブネットの計算まで変える必要があるため採らなかった。

### 2.3 共有にしたもの

- データ用NICとOMR Serverコンテナ内のIPVLAN: 1つのNICで複数台に届くので共有。
- ssserver（MPTCP, TCP 65281）: 各建設機械が同じポートに自分のMPTCP接続を張る。
- peer-network: 1つのサービスで全台を受け入れる。
- Zenoh Router: 管制PCの Zenoh は、どの建設機械に対しても `10.249.0.1:<クラスのポート>` で待ち受ける。

---

## 3. データの流れ（建設機械Bからの MPQUIC 通信の例）

```
建設機械B ─(Rajant/Wi-Fi の各回線, 169.254.x.x)─→ 管制PCのデータ用NIC
   → OMR Serverコンテナ内の IPVLAN
   → UDP <Bのポート> で待つ MQVPNサーバ robot-b
   → TUN <BのTUN>（トンネル内サブネット <Bの/29>）
   → 転送許可「BのTUN から、Bの/29 発、10.249.0.1 のクラスのポート宛てだけ」
   → 管制PCの Zenoh Router（10.249.0.1:28000〜）
```

- 戻りの通信: 各MQVPNサーバの起動スクリプトが「その建設機械の /29 宛てはコンテナ経由」という経路を入れる（`return_route`）。/29 は建設機械ごとに違うので、戻り先を取り違えない。
- MPTCPのクラス: 建設機械の sslocal → 各回線のMPTCPサブフロー → 共有の ssserver → 10.249.0.1。返信は受け付けたソケットで返る。
- `application_address`: 全台が 10.200.0.1 のままでよい。管制PCは受け付けたソケットで返信し、建設機械のこのアドレスへの経路は使わない（`omr_shared.py` の `host_routing()` は server 役では何もしない）。
  - 補足: 会話の途中で「建設機械ごとに分ける必要がある」と一度説明したが、コードを確認した結果、誤りだったと訂正している。

---

## 4. ファイルごとの変更

### 4.0 2026-12-09 の更新：`sudo ./multipath omr` に一本化

4.1 以降の `--peer-id`、`--peer-bootstrap`、`--apply-changes` は廃止した。いまの入口は次の2つで、どちらも引数を取らない。

- `sudo ./multipath omr`（`bringup/provision-omr-server.py`、管制PCで実行）
  - 4段階: (1) MQVPNランタイムのビルドとShadowsocksの取得、(2) 秘密情報の生成（`ensure_credentials()`: CA、サーバ証明書、PSK、Shadowsocksのパスワード）、(3) コンテナ・MQVPNサーバ・peer-networkの導入、(4) 管制PCの `enroll`。
  - 建設機械の PeerID は管制PCのCAで発行した証明書から決まる（`robot_identities()`）。指定は不要。
  - bootstrap は `node.json5` の `peers[].addresses` のうち、管制PCのデータ用NICのサブネットに入るものから作る（`bootstrap_entries()`）。
  - 建設機械ごとに決定的なtar（`bundle()`: bundle.json、PKI、credentials、MQVPNランタイム）を作り、`peers[].ssh` を使ってSSHで `~/.cache/rmw_multipath/omr-bundle.tar` に送り、`sudo ./multipath omr-router` を実行する（`deliver()`。ControlMasterでパスワードは1回）。SSHできない建設機械は `~/rmw-multipath-bundles/<id>.tar` に残す。
  - 変更は常に適用する（`--apply-changes` 相当が既定）。インストール済みの設定と違うときは退避してから入れ直す。リポジトリが更新されたとき（`provision.code_digest()` とスタンプの比較）も入れ直す。
- `sudo ./multipath omr-router`（`bringup/provision-omr-router.py`、建設機械で実行。普段は管制PCが呼ぶ）
  - 6段階: アドレス、公式OMRイメージのVM（初回起動用のuci-defaultsを焼き込む）、NICの接続、peer-network、VM内のMQVPNクライアントとMPTCPプロキシ、委任設定と `enroll`。
- 共通部品は `control/multipath/provision.py`。`ensure_build()` は `install/` がソースより古いとき、呼び出したユーザとして作り直す（Routerは `install/` のPythonパッケージを使うため）。
- `application_address` を書かない `node.json5`（`setup` と `pair` が作る既定）では、管制PCは 10.249.0.1、建設機械は 10.200.0.1 を使う（`config.SERVER_APPLICATION_ADDRESS` / `ROUTER_APPLICATION_ADDRESS`。`router.py` と両方の構築スクリプトが同じ値を使う）。
- 公式OMRイメージは `rp_filter=2`。トンネルから届く 10.249.0.1 の応答に戻りの経路がなく捨てられるため、`bringup/omr-application-routing` は同じ優先度に `to <宛先> iif <入力NIC> lookup <表>` の規則も置く（転送パケットの逆引きは出力側NICを iif として行われる）。
- `install-backend-instance.sh` は、動いているバックエンドが古いコードのままにならないよう、コードとプロファイルのスタンプが変わったら再起動する。
- 実機検証（2026-12-09、管制PC＋建設機械2台、有線L2スイッチ3台、各経路 4 Mbit/s）: クリーンな状態から `sudo ./multipath omr` で2台とも `ready`。mpquic・mptcp とも、2台それぞれで pose・joint_states・サービス・アクションが100%届いた（image_raw は帯域制限のため 66〜77%）。
- 複数台では、建設機械の Router はVM内のMPTCPの設定を管制PCの共有値に合わせる（`ClientProtocols.validate()`。公式イメージの既定は `bbr` で、そのままだと管制PCに拒否される）。

#### 4.0.1 要件の自動確認・回線の自動追従・`node.json5` の自動反映（2026-12-09）

- 要件: `multipath setup` / `pair add` は足りないUbuntuパッケージを `sudo apt-get install` で入れ（`provision.PACKAGES`、失敗時は `apt-get update` して再試行）、ROS 2 Humble が無ければ `ERROR`。`omr` / `omr-router` は root で同じ確認をする（`p.ensure_packages(role)`）。`install/` がソースより古ければ呼び出したユーザで作り直す（`p.ensure_build()`、`install/.built` スタンプ）。`setup` は端末で `--role` 無しなら管制PCかを尋ねる。
- `omr.interfaces: "auto"`（`init` の既定）: `p.data_interfaces()` が、管理用NIC・携帯回線モデム（`DEVTYPE=wwan` または `IFF_NOARP`）を除く物理Ethernet系NICを選ぶ（建設機械は有線のみ）。サービスへは include `*` を渡すので、後から挿したNICも加わる。`p.ensure_data_nics()` と addressing の `data_never_default` が NetworkManager の接続に `ipv4.never-default` を設定する（IPv6は設定がある場合のみ）。
- 建設機械VM: `omr_links.sync_vpn_paths()` が carrier のある `eth[1-9]` を `multipath_mqvpn.multipath.path` に加えてMQVPNクライアントを再起動する（増えたときだけ）。autoip フックの `cleanup_stale_generations()` がNIC抜き差しで残った古い 169.254/16 の規則と表を消す（残るとMQVPNの経路ゲートが通らず回線が戻らない）。
- 自動反映: `omr` / `omr-router` の最後に `p.install_config_watch()` が `rmw-multipath-apply.path`（`PathChanged=<repo>/config/node.json5`）と `.service`（oneshot、`SUDO_UID` 等で元のユーザを渡す）を入れる。`bringup/apply-config.py` が書き込みの落ち着くのを待ち、管制PCは `provision-omr-server.py --local`（ロボットへは接続しない）、建設機械は `provision-omr-router.py` を実行する。
  - 結果は `/var/lib/rmw-multipath-apply/status.json`（`applied` / `invalid` / `failed` / `blocked` / `applying`）で、`./multipath status` の `config_apply` に出る（保存後まだ反映していなければ `pending`）。
  - リポジトリのコード（`p.code_digest()`）が最後の sudo 実行時と違えば `blocked`。ユーザが書けるコードを root が勝手に実行しないため。
  - 管制PCは配布したバンドルのSHA-256を `/var/lib/multipath-peer-network/delivered-bundles.json` に記録し、`--local` で違うロボット（新しいロボット）を `notes` に挙げる。
  - 手動実行と自動反映は `/run/rmw-multipath-apply.lock` で直列化する。
- `unlisted: allow` のACL・QoSに `<domain>/**/@adv/**` を追加した。Zenohの `**` は `@` で始まるチャンクに一致しないため、ルール無しの既定設定では Transient Local の履歴問い合わせが遮断されていた。
- `./multipath verify` は `tests/verify_robots.py`（`node.json5` の `peers[].ssh` から全ロボットを順に、Topic・Transient Local・Service・Action）。従来の負荷・DSCP検証は `tests/omr_two_pc_verify.py`（開発用）。
- 実機確認（2026-12-09、3台）: PC1で `enp0s31f6` が eth4 として自動追加。PC2でUSB-NICを抜き差しして3回線に復帰。`node.json5` の保存で3台とも `applied`、壊れた保存は `invalid`、コード変更後は `blocked`、未配布ロボットは `notes` に出た。`verify` は2台ともPASS。


### 4.1 `bringup/provision-omr-server.py`（`sudo ./multipath omr-server` の本体）

- `--peer-id` を複数回指定できる。形式は `<node.id>=<PeerID>`。1台のときは従来どおり名前なしの `--peer-id <PeerID>` も受け付ける。関数 `peer_identities()` が `node.json5` の `peers` と突き合わせ、指定漏れ・重複・UUID形式の誤りを拒否する。
- `--peer-bootstrap` も `<node.id>=ADDRESS@INTERFACE` の形で建設機械を指定する（関数 `bootstrap_entries()`）。
- 建設機械ごとに次を作る（複数台のとき。1台のときは従来の名前のまま）:
  - `/etc/multipath/mqvpn-server-<node.id>.conf`（関数 `mqvpn_configuration()` が生成）
  - `/etc/multipath/shared-server-<node.id>.input.json` → インストール後 `shared-server-<node.id>.json`
  - サービス `multipath-mqvpn-auto-server-<node.id>.service`
  - プロトコル上書きファイル `/var/lib/multipath-peer-network/protocol-overrides-<node.id>.json`
- MQVPNの制御ポート（ローカルホストのTCP、状態の読み取り専用）: 1台のときは従来の 9091。複数台のときは、その建設機械の UDP ポートと同じ番号にする。UDP ポートは `config.py` の `_check_runtime_allocations()` が台数分すべて違うことを保証しているので、TCP の制御ポートも衝突しない。
- 関数 `retire_mqvpn_units()`: 今回の構成で使わないMQVPNサービス（`multipath-mqvpn-auto-server*.service`）を止める。1台構成から複数台構成に移るとき、1台用のサービスが同じUDPポートを掴んだまま残らないようにするため。`--apply-changes` を付けたときだけ実際に止め、付けていなければ警告だけ出す。
- `--apply-changes`: 関数 `ensure()` の挙動を変える。インストール済みの設定と新しい設定が食い違うとき、
  - 付けていない: 警告を出して何もしない（変更前と同じ挙動）。
  - 付けた: インストール済みの設定を `<名前>.replaced-<日時>` に退避してから、インストーラを再実行する（そのサービスは再起動する）。
  - 理由: 変更前は、建設機械を追加するたびに手作業が必要だった。
- peer-network の設定（`/etc/multipath/peer-network.input.json`）:
  - 1台: 従来どおり `udp_port`、`vpn_control_port`、`transport_peer_id`、`firewall_forward`（TUNとサブネット込み）、`protocol_control`（単一）。
  - 複数台: `transport_peers`、`shared_mptcp_protocol`、`firewall_forward`（TUNとサブネットなし）、`protocol_control`（`instances` 付き）。中身は5章。
- `enroll` 用の委任設定（`/etc/rmw-multipath/omr-delegation.json`）: 建設機械ごとに `omr_shared` を書く。`route_table` は 24720, 24722, …、`rule_priority` は 24721, 24723, … と建設機械ごとにずらす。複数台のときは `transport_peer_id` も書く。
- 上限: 32台。`mpquic` を無効にした建設機械は拒否する（OMR Server は全台を MQVPN で運ぶため）。
- 1台構成の出力は変更前と同一【空実行】: 変更前のスクリプトと変更後のスクリプトを、同じ1台構成の設定で空実行し、書き出す全ファイルの中身を比較して一致を確認した。

### 4.2 `bringup/install-omr-shared-server.py`（MQVPNサーバのインストーラ）

- `--instance <node.id>` を付けると、プロファイル `/etc/multipath/shared-server-<node.id>.json`、ユニット `multipath-mqvpn-auto-server-<node.id>.service`、実行時ディレクトリ `/run/multipath-shared-server-<node.id>` を使う。付けなければ従来の名前。
- 起動スクリプト `/usr/local/libexec/multipath-mqvpn-namespace` は、読むプロファイルを引数で受け取る（`/etc/multipath/shared-server` で始まるパスだけ受け付ける）。実効設定 `effective.conf` は各ユニットの実行時ディレクトリに書く。

### 4.3 `control/multipath/peer_network.py`（経路の受け入れ）

- 設定キー `transport_peers` を追加（server 役のみ）。PeerID ごとに `udp_port`、`vpn_control_port`、`input_interface`（TUN名）、`source_network`（/29）を持つ。検証は `_transport_peers()`: 承認済みのPeerIDであること、各値が台数分すべて違うこと。
- 1台のときは、従来の `transport_peer_id`、`udp_port`、`vpn_control_port`、`firewall_forward` から同じ形の `self.transport_peers` を内部で作る。以降の処理は、1台でも複数台でも同じコードを通る。
- `selections()`（どの経路を受け入れるか）:
  - 変更前: 経路の重複判定を「ローカルNIC」単位で行い、1つのNICに経路1本だけ。
  - 変更後: 「建設機械×ローカルNIC」単位。Rajant の1つのNICから、建設機械Aにも建設機械Bにも1本ずつ経路を張れる。同じ建設機械に対しては、1つのNICに1本まで。
  - 各経路の宛先ポートは、その建設機械の MQVPN の UDP ポート。
  - MQVPN の「経路は8本まで」の制限は、建設機械ごとに数える。
  - 承認されていないPeerIDの経路は受け入れない。
  - 2台の建設機械の経路で Link-Local のアドレスが偶然重なると、エラーにする（コンテナ内の /32 経路が区別できないため。変更前からある制限）。
- `management_paths()`: SSH 用の管理経路の候補も、建設機械ごとに最大16件にした。
- `local_endpoints()`（新規）: MPTCP のエンドポイントは、ローカルNICごとに1つあれば足りる。1つのNICが複数台に経路を持っていても、エンドポイントは1つにまとめてから `MPTCPPaths.reconcile()` に渡す。
- `server_forwarding()`（転送許可）: 経路が生きている建設機械ごとに、その建設機械の TUN と /29 で nftables のルールを1本ずつ作る。
- `server_firewall()`: 受け入れる経路の集合の重複を除くようにした。
- `vpn_observation()`: 制御ポートを引数で受け取る。状態ファイル `/run/multipath-peer-network/status.json` に、建設機械ごとの MQVPN の状態を `shared_mqvpn_by_peer`（PeerID → 観測値）として書く。1台のときは従来の `shared_mqvpn` も書く。
- `shared_mptcp_settings()`（新規）: 複数台のとき、コンテナ内の MPTCP のスケジューラと輻輳制御（sysctl）を、`shared_mptcp_protocol`（管制PCの `node.json5` の `omr.transports.mptcp`）の値にそろえ続ける。

### 4.4 `control/multipath/protocol_control.py`（スケジューラ・輻輳制御のリモート変更）

- 背景: 建設機械は設定を適用するたびに、MPQUIC と MPTCP のスケジューラと輻輳制御の値を管制PCへ送る（`control/multipath/omr_agent.py` の要求生成、`omr_shared.py` の `apply()`）。複数台でもこれを失敗させないため、リモート変更は止めずに範囲を絞った。
- `ServerProtocols` の変更:
  - 設定に `instances`（PeerID → `shared_server_profile`、`override_file`、`unit`）を受け付ける。1台のときは従来の `shared_server_profile` と `override_file` で、ユニットは `multipath-mqvpn-auto-server.service`。
  - トランザクションの記録（ジャーナル）も、建設機械ごとに別ファイル。
  - **MPQUIC**: 要求してきた建設機械の MQVPN サーバの上書きファイルだけを書き、そのサーバだけを再起動する。
  - **MPTCP**: 複数台のときは全台で共有の sysctl なので変えない。今と同じ値の要求は「変更なし」として通し、違う値の要求は `PermissionError`（「全台で共有。管制PCと全建設機械の node.json5 で omr.transports.mptcp をそろえる」という内容）で拒否する。
  - 1台のときは従来どおり、両方とも建設機械から変えられる。
  - ポートの自動割り当て（`ports`）は、複数台では受け付けない。
- 建設機械側の `ClientProtocols` は変更していない。

### 4.5 `control/multipath/omr_shared.py` と `bringup/render-root-v3.py`（バックエンド）

- `enroll` は変更前から建設機械ごとにバックエンドを1つずつ作る。ただ、バックエンドが読む peer-network の状態ファイルには全台の経路が入る。
- 委任設定の `omr_shared` に任意キー `transport_peer_id` を追加。`OMRShared.status()` は、このPeerIDの経路（`selected_paths`、`peer_management_paths`）と、`shared_mqvpn_by_peer` のこのPeerIDの観測だけを見る。キーがなければ従来どおり全件を見る。
- `render-root-v3.py` の `validate_shared()` は、このキーを許可する。

### 4.6 `control/multipath/router.py`（Zenoh Router の設定生成）

- `_wan_endpoints()`: 管制PCの待ち受けアドレスが台数分重複して並ばないように、同じエンドポイントは1回だけ入れる。
- `transport.unicast.max_links` の計算を、待ち受けの数から実際のリンク数に基づくものにした（重複除去で待ち受けの数が減るため）。
- アクセス制御（ACL）は変更前から相手ごとの subject を作る作りで、変更していない。

### 4.7 その他

- `multipath`（コマンドの入口）と `bringup/enroll.sh`: ヘルプとエラーメッセージに複数台の書き方を追加。
- `README.md` と `README.ja.md`: 「建設機械を複数台つなぐ / Connecting several robots」の節（仕組み、手順、制限）を追加。③の手順に `--apply-changes` の説明を追加。

---

## 5. 新しい設定の形（管制PC, 複数台のとき）【設定値】

peer-network の設定（`/etc/multipath/peer-network.json`）の、複数台で増えた部分:

```json
{
  "transport_peers": {
    "<robot-aのPeerID>": {"udp_port": <Aのポート>, "vpn_control_port": <Aのポート>,
                          "input_interface": "<AのTUN>", "source_network": "<Aの/29>"},
    "<robot-bのPeerID>": {"udp_port": <Bのポート>, "vpn_control_port": <Bのポート>,
                          "input_interface": "<BのTUN>", "source_network": "<Bの/29>"}
  },
  "shared_mptcp_protocol": {"scheduler": "default", "congestion_control": "cubic"},
  "firewall_forward": {"family": "inet", "table": "rmw_omr", "chain": "forward",
                       "output_interface": "host0", "destination": "10.249.0.1", "ports": [...]},
  "protocol_control": {
    "writers": ["<robot-aのPeerID>", "<robot-bのPeerID>"],
    "shadowsocks_unit": "multipath-ss-auto-server.service",
    "instances": {
      "<robot-aのPeerID>": {"shared_server_profile": "/etc/multipath/shared-server-robot-a.json",
                            "override_file": "/var/lib/multipath-peer-network/protocol-overrides-robot-a.json",
                            "unit": "multipath-mqvpn-auto-server-robot-a.service"}
    }
  }
}
```

- 複数台のときは `udp_port`、`vpn_control_port`、`transport_peer_id` を書かない（書くと拒否する）。
- 委任設定 `omr-delegation.json` の各建設機械の `omr_shared` に `"transport_peer_id": "<PeerID>"` が入る。

---

## 6. 利用者の手順（README と同じ内容）

1. 管制PCの役割を固定する: `./multipath setup --role server`。複数台とペアリングすると、役割がPC名の順で自動に決まると困るため。
2. 管制PCで、建設機械ごとに `./multipath pair add <コード>` を実行する。`node.json5` の `peers` に台数分が並ぶ。各建設機械では、管制PCのコードを `pair add` する（建設機械の `peers` は管制PCの1件だけ。`control/multipath/onboarding.py` が router 役で2件目を拒否する）。
3. `communication` は全台に共通の内容にし、建設機械ごとの方向は `rules` の `from` / `to` で書き分ける。
4. 管制PCで `sudo ./multipath omr`。各建設機械もSSH経由で構築される。
- 建設機械を追加・削除したら、`peers` を直して `sudo ./multipath omr` を再実行する。
- 1台構成から複数台構成に移ると、1台用の MQVPN サーバは止まり、建設機械ごとのサーバに置き換わる。その建設機械のトンネルは一度張り直される。

---

## 7. 検証の状況

- 【単体テスト】`python3 -m pytest` で 167件すべて成功（変更前からの159件と、新規の `tests/test_multi_robot.py` の8件）。既存の `tests/test_protocol_control.py` の1件は、内部構造（`instances`）の変更に合わせてテスト側を直した。
- 新規テストが確かめていること:
  - 共有NICから2台それぞれに経路が張られ、宛先ポートが建設機械ごとに正しい。承認されていない証明書の経路は受け入れない。同じ建設機械には1つのNICにつき1本だけ。
  - MPTCP のエンドポイントがローカルNICごとに1つにまとまる。
  - `transport_peers` の未承認PeerIDや重複したポートを拒否する。
  - 転送許可が建設機械ごとの TUN と /29 で作られる。
  - バックエンドが自分の担当の建設機械の経路と MQVPN の状態だけを読む。
  - MPQUIC の変更は要求した建設機械のサーバだけに効き、MPTCP の違う値は拒否、同じ値は通る。
  - 管制PCの Zenoh の待ち受けが重複しない。ACL に全台の subject がある。
  - `--peer-id` と `--peer-bootstrap` の解釈、指定漏れの検出。
  - 3台分の UDP ポート・/29・TUN がすべて違い、建設機械側でも同じ値が計算される。
- 【空実行】root 権限や実機が要る操作を差し替えて、`provision-omr-server.py` を1台構成と2台構成で実行した。生成された設定を、実際の検証関数（`PeerNetwork._transport_peers()`、`render-root-v3.py` の `validate_shared()`）がそのまま受け付けることを確認した。1台構成の生成ファイルは変更前と同一。
- 【未検証】複数台での実機の動作。管制PC 1台と建設機械2台以上での確認が必要。確認してほしい点:
  1. 1台構成のまま `sudo ./multipath omr-server --peer-id <PeerID>` を再実行し、「= already running」と出て何も変わらないこと。
  2. 2台目を足して `--apply-changes` 付きで実行したあと、`systemctl status 'multipath-mqvpn-auto-server-*'` で建設機械ごとのサーバが動いていること。
  3. `/run/multipath-peer-network/status.json` の `selected_paths` に、両方の建設機械の経路が出ていること。
  4. 2台それぞれと管制PCの間で ROS の通信が届くこと。

---

## 8. 制限と未対応【既知の制限】

- **LTE・5G（携帯網）**: キャリアのNATを越えるルーティングの経路で、共有ネットワーク（L2）ではない。部品（建設機械側の `routed_dhcp`、管制PC側の UPnP による受け口 `control/multipath/routed_ingress.py`）はあるが、`omr-server` はまだ自動で設定しない。管制室側に、建設機械から到達できるアドレス（固定IPなど）も必要。次に取り組む候補。
- **共有回線の帯域配分**: 管制PC側の回線（たとえば Rajant のNIC）を複数台で共有するとき、建設機械ごとの MQVPN サーバ同士は連携しない。台数の間の配分は各トンネルの輻輳制御（既定は BBRv2）に任せる。
- **MPTCP の設定は全台共通**: 建設機械ごとに変えられない。全PCの `omr.transports.mptcp` をそろえる必要がある。
- **上限**: 管制PC 1台につき建設機械32台。MQVPN サーバ1つあたり経路8本。
- **Link-Local の重複**: 2台の建設機械の経路で 169.254.x.x が偶然重なると、その経路は受け入れない（同じネットワーク上では Avahi が重複を防ぐ）。
- **`./multipath verify`**: 今のところ管制PCと建設機械1台の組だけを検証する。
- **個別回線型**（建設機械ごとに管制PC側の専用NICを持つ形）は、今回の対象外。経路の受け入れの作り上は動く見込みだが、検証していない【未検証】。

---

## 9. よくある質問への答え方の例

- 「宛先の建設機械によって使う回線はどう決まるのか」→ 2.2 の1。建設機械ごとの MQVPN サーバのスケジューラが、その建設機械につながる経路だけを対象に振り分ける。
- 「建設機械側の設定は変わるのか」→ 変わらない。2.2 の2（`peer_runtime()` が両側で同じ値を計算する）。
- 「1台構成は壊れていないか」→ 生成ファイルは変更前と同一【空実行】。単体テストも全件成功【単体テスト】。実機での再確認は 7章の1。
- 「application_address は建設機械ごとに変える必要があるか」→ ない。3章。
- 「建設機械からスケジューラを変えたい」→ MPQUIC は建設機械ごとに変えられる。MPTCP は全台共通で、管制PCの `node.json5` で決まる。4.4。
- 「LTE・5Gは使えるか」→ 今回の実装には含まれない。8章。
