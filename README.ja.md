<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.svg">
  <img src="docs/logo-light.svg" width="720" alt="rmw_multipath_cpp">
</picture>

[English](README.md) | **日本語**

</div>

> [!WARNING]
> **プロトタイプ版です。** 現在は開発途中の不安定版で、動作・設定形式・コマンドは予告なく変わることがあります。

## 本RMWの特性

- **コード変更不要**：既存のROS 2 Humbleのノードがそのまま動く
- **複数回線を同時利用**：有線・Wi-Fi・メッシュ無線をMPTCP / MPQUICで束ねる
- **通信ごとの優先制御**：Topic・Service・Actionごとに優先度を設定
- **送る通信を限定**：ルールを書けば、許可した通信だけがPCの外に出る
- **一括構築**：管制PCのコマンド1つで、最大32台のロボットまで構築

青：指令　緑：状態　黄：ログ　灰：許可していない通信

### 複数回線を用いたデータ送受信

<p align="center"><img src="docs/hero.svg" width="960" alt="ロボットと管制PCが、有線・Wi-Fi・メッシュの3回線で同時にROS 2通信をしている。"></p>

### L3・L4・L7を用いたROS 2通信ごとの優先制御

<p align="center"><img src="docs/priority.svg" width="960" alt="ROS 2の通信をL7でTopicごとに選別し、L4でポートを分け、L3でDSCPを付ける。ログが待つ間に指令が先に通り、許可していないTopicはL7で止まる。"></p>

### 任意の回線の通信途絶時のシームレスな復旧

<p align="center"><img src="docs/failover.svg" width="960" alt="Wi-Fiが切れると、有線とメッシュに通信が移って途切れず続き、Wi-Fiは復旧後に戻る。12秒の遮断試験で99.7%を受信した。"></p>

<details>
<summary><b>他のRMWとの違い</b></summary>
<br>

<img src="docs/compare.svg" width="960" alt="上はrmw_zenohの既定設定。1回線に全通信を流し、回線が切れている間は止まる。下はrmw_multipath_cpp。許可していないTopicを送信元で止め、残りは別の回線で流れ続ける。">

| | rmw_zenoh（既定設定） | rmw_multipath_cpp |
|---|---|---|
| 相手1台との回線 | 1本 | 複数を同時に使用 |
| 優先度 | 全通信で共通 | Topic・Service・Actionごと |
| PCの外に出す通信 | すべて | ルールで許可したものだけ |

rmw_zenohでも、アクセス制御や優先度は[設定ファイル](https://github.com/ros2/rmw_zenoh/blob/rolling/rmw_zenoh_cpp/config/DEFAULT_RMW_ZENOH_ROUTER_CONFIG.json5)に書けば使えます。DDS系では、Fast DDSは既定で[すべてのインタフェース](https://fast-dds.docs.eprosima.com/en/latest/fastdds/transport/interfaces.html)を使い、Cyclone DDSには複数回線へ[同じデータを送る設定](https://cyclonedds.io/docs/cyclonedds/latest/config/config_file_reference.html)があります。このRMWは、MPTCPとMPQUICで回線ごとに通信を振り分けます。

</details>

## 起動

<p align="center"><img src="docs/roles.svg" width="960" alt="管制PCは、操作者が机で使うPC。ロボットPCは、各ロボットに載っているPC。管制PC 1台にロボットPCを1〜32台つなぐ。"></p>

<details>
<summary><b>必要なもの</b></summary>
<br>

- Ubuntu 22.04と[ROS 2 Humble](https://docs.ros.org/en/humble/Installation/Ubuntu-Install-Debs.html)、約6 GBの空き容量
- SSHとインターネットに使うネットワークインタフェース 1つ
- データ回線1本につき、インタフェースをもう1つ（ロボットPCは有線かUSB-Ethernetのみ。Wi-Fiやメッシュは有線でつなぐ無線機を使う）
- 管制PCから各ロボットPCへの、`sudo`を使えるユーザでのSSH接続

</details>

**1.** 各ロボットPC：入れる（役割は`2`）。最後に、管制PCに貼る1行が表示される

```sh
sudo apt install -y git
git clone https://github.com/kasahara-san/rmw_multipath_cpp.git
cd rmw_multipath_cpp
./multipath setup
```

**2.** 管制PC：同じコマンドで入れ（役割は`1`）、ロボットごとに表示された1行を貼る。空行で終えて`Y`と答えると、全ロボットまで一括で構築する（初回は約15分。各ロボットのSSHと`sudo`のパスワードを聞かれる）

```text
> ./multipath pair add rmwmp1-...     ← ロボット1台につき1行
>                                     ← 空行で終了
ROS_DOMAIN_ID is 10 on this PC. Set the same value on all robot PCs?
yes or no [yes]:                      ← 揃えるならyes、個別のままならno
Set up this PC and these robots now ...? [Y/n]
```

**3.** 管制PC：つながったか確認する

```sh
./multipath verify
```

**4.** 新しいターミナルで、いつもどおり使う

```sh
ros2 run demo_nodes_cpp talker    # ロボットPC
ros2 topic echo /chatter          # 管制PC
```

<details>
<summary><b>止める・再開する</b></summary>
<br>

`setup`の後は、ログインのたびに自動で起動します。止めたいPCで実行してください。

| やりたいこと | 止める | 再開する |
|---|---|---|
| 一時的に止める | `./multipath stop`（次のログインまで） | `./multipath start` |
| コンテナやVMも一時的に止める | `./multipath stop`の後に`sudo ./multipath omr-stop`（次のPC起動まで） | `sudo ./multipath omr-start`の後に`./multipath start` |
| このターミナルだけ別のRMWを使う | `export RMW_IMPLEMENTATION=rmw_fastrtps_cpp` | 新しいターミナルを開く |
| 完全に止める（再起動後も動かさない） | `sudo ./multipath down` | 上の手順**1**からやり直す |

`stop`が止めるのは、ROS 2の通信を中継するRouterです。`down`は、OpenMPTCProuterやネットワークのサービスも止め、`~/.bashrc`の設定も外します。止める前に、ROS 2のノードを終了してください。

`down`の後は、`start`では再開しません。`git clone`は不要で、止めたロボットPC、管制PCの順に`./multipath setup`を実行します。ロボットPCだけを止めた場合も、管制PCでの実行が必要です。`node.json5`とペアリングは残っているので、役割は聞かれず、貼り付けは空行で飛ばして`Y`と答えます。

</details>

<details>
<summary><b>うまくいかないとき</b></summary>
<br>

まず`./multipath status`で、Router・回線・設定の反映状況を確認します。

| 症状 | 対処 |
|---|---|
| ロボットを後から追加したい | そのロボットで`./multipath setup`を実行し、表示された1行を管制PCで実行してから`sudo ./multipath omr` |
| `ROS_DOMAIN_ID`を変えたい | 変えたいPCで`./multipath domain <番号>`。PCごとに違っていても通信できる。全ロボットを揃えるなら管制PCで`./multipath domain --robots same`、続けて`sudo ./multipath omr` |
| ロボットの1行をもう一度見たい | ロボットPCで`./multipath pair code` |
| 名前の重複を指摘された | ロボットPCで`./multipath init --force --role router --id <別名>`、`./multipath pair code`の順に実行し、新しいコードを管制PCに貼る |
| 一部のロボットで`omr`が失敗した | 表示された問題を直し、`sudo ./multipath omr`を再実行する（何度実行しても安全） |
| ロボットにSSHで届かない | [手動で構築する](docs/GUIDE.ja.md#step-3-omr-の構築管制-pc-のみ初回) |
| ルールを書いた後に`verify`が失敗する | 試験用の`/multipath_test/*`がルールで遮断されるため、`rules`を外して実行する |
| 使われない回線がある | そのインタフェースが[デフォルトルートを持っていないか](docs/GUIDE.ja.md#データ用-nic-の-2-つの条件)確認する |
| `config_apply`が`blocked`になった | 管制PCで`sudo ./multipath omr`を実行する（`git pull`やロボット追加の後に必要） |

</details>

<details>
<summary><b>優先度と、送る通信を決める</b></summary>
<br>

何も設定しなければ、すべての通信が同じ優先度で相手に届きます（全通）。

通す通信を絞る例は、`setup`が作る`config/node.json5`に、自分のPCと相手の名前入りでコメントアウトしてあります。両方のPCで`//`を外すと、`/chatter`だけが双方向に通ります。

```json5
communication: {
  rules: [
    { kind: "topic", name: "/chatter", type: "std_msgs/msg/String",
      from: "control", to: "robot", bidirectional: true },
  ],
}
```

通信ごとに優先度も変えるには、`classes`を加えます。

```json5
communication: {
  classes: {
    command: { priority: 1, reliability: "reliable",    transport: "mpquic" },
    state:   { priority: 3, reliability: "best_effort", transport: "mpquic" },
  },
  rules: [
    { kind: "action", name: "/robot/move",  type: "example_interfaces/action/Fibonacci",
      class: "command", from: "control", to: "robot" },
    { kind: "topic",  name: "/robot/state", type: "std_msgs/msg/String",
      class: "state",   from: "robot",   to: "control" },
  ],
}
```

`from`と`to`には各PCの`node.id`（初期値はホスト名 + 4桁）を書きます。ルールを1つでも書くと、書いていない通信はPCの外に出なくなります。

保存すると数秒で反映されます。事前の確認には`./multipath validate`を使います。全項目の説明は[reference.json5](docs/reference.json5)にあります。

</details>

<details>
<summary><b>動画の数字と優先制御の範囲</b></summary>
<br>

- **99.7%**は、3回線のうちWi-Fi 1本を12秒遮断した実機試験の受信率です。20 MbpsのROS 2通信を流し、MPQUICで99.7%、MPTCPで99.8%でした。各1回の結果で、回線はWi-Fi 2本とメッシュ無線です（[試験記録](docs/PERFORMANCE_EVALUATION_20261207.txt)）。
- 優先制御は送る順番を決めるもので、到達や最大遅延を保証するものではありません（[制約](docs/LIMITATIONS.txt)）。
- 回線・ポート・DSCPの組み合わせは一例です。ポートとDSCPは、クラスと優先度から自動で決まります。

</details>

<details>
<summary><b>もっと詳しく</b></summary>
<br>

- [詳細ガイド](docs/GUIDE.ja.md)：仕組み、配線、複数台構成、全コマンド、運用
- [設定リファレンス](docs/CONFIGURATION.ja.md)：`config/node.json5`の全項目
- [文書一覧](docs/README.md)（英語）：仕様と検証記録

[rmw_zenoh](https://github.com/ros2/rmw_zenoh)をベースに、[OpenMPTCProuter](https://www.openmptcprouter.com/)（OMR）を介してMPTCPとMPQUICを使います。

</details>

## ライセンス

[Apache License 2.0](LICENSE)。ただし`bringup/omr-multipath-mqvpn`のみ[GPL-2.0-only](LICENSES/GPL-2.0-only.txt)です。無保証です。

OpenMPTCProuter・Zenoh・MQVPNは、セットアップ時にそれぞれのライセンスのもとで取得されます。構築済みのOMRイメージを再配布する場合は、OpenMPTCProuterのGPLに基づく義務を負います。詳しくは[NOTICE](NOTICE)と[依存関係](docs/DEPENDENCIES.txt)をご覧ください。
