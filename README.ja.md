<div align="center">

[English](README.md) | **日本語**

<img src="docs/hero.svg" width="960" alt="ロボットと管制PCが3本の回線でROS 2通信をしている。1本が切れても残りの2本で続き、復旧すると元に戻る。">

</div>

有線・Wi-Fi・メッシュ無線など、複数の回線を同時に使ってロボットと管制PCをつなぐ、ROS 2 Humble用のRMWです。ノードのコードは変更不要です。

- **回線が切れても続く。** 残りの回線に通信が移り、復旧した回線は自動で戻ります。
- **指令が詰まらない。** 指令・状態・ログを別々の流れに分け、それぞれに優先度を付けて送ります。
- **許可したものだけを送る。** PCの外に出すTopic・Service・Actionを指定できます。それ以外はPC内にとどまります。

[rmw_zenoh](https://github.com/ros2/rmw_zenoh)をベースに、[OpenMPTCProuter](https://www.openmptcprouter.com/)（OMR）を介してMPTCPとMPQUICを使います。

## セットアップ

**管制PC**（操作する側）1台と、**ロボットPC** 1〜32台を使います。どのPCにも次が必要です。

- Ubuntu 22.04と[ROS 2 Humble](https://docs.ros.org/en/humble/Installation/Ubuntu-Install-Debs.html)、約6 GBの空き容量
- SSHとインターネットに使うネットワークインタフェース 1つ
- データ回線1本につき、インタフェースをもう1つ（ロボットPCは有線かUSB-Ethernetのみ）

管制PCから各ロボットPCへ、`sudo`を使えるユーザでSSH接続できるようにしておきます。

---

**1.** **すべてのPC**で、ダウンロードしてビルドする

```sh
sudo apt install -y git
git clone https://github.com/kasahara-san/rmw_multipath_cpp.git
cd rmw_multipath_cpp
./multipath setup
```

管制PCかどうかを聞かれたら、管制PCでだけ`y`と答えます。最後に、そのPCのペアリングコードが表示されます。

**2.** コードを交換してペアリングする

```sh
./multipath pair add <CODE>
```

管制PCでは、ロボットごとにそのコードを登録します。各ロボットPCでは、管制PCのコードを登録します。

**3.** **管制PC**で、マルチパス回線を構築する

```sh
sudo ./multipath omr
```

管制PCに続いて、全ロボットもSSH経由で構築します。初回は約15分かかります。すべてのロボットが`"ready": true`になれば完了です。

**4.** **管制PC**で、接続を確認する

```sh
./multipath verify
```

**5.** 各PCで新しいターミナルを開き、いつもどおりROS 2を使う

```sh
ros2 run demo_nodes_cpp talker    # ロボットPC
ros2 topic echo /chatter          # 管制PC
```

---

<details>
<summary><b>うまくいかないとき</b></summary>
<br>

まず`./multipath status`で、Router・回線・設定の反映状況を確認します。

| 症状 | 対処 |
|---|---|
| `pair add`で名前の重複を指摘された | 片方のPCで`./multipath init --force --id <別名>`、`./multipath pair code`の順に実行し、ペアリングし直す |
| 一部のロボットで`omr`が失敗した | 表示された問題を直し、`sudo ./multipath omr`を再実行する（何度実行しても安全） |
| ロボットにSSHで届かない | [手動で構築する](docs/GUIDE.ja.md#step-3-omr-の構築管制-pc-のみ初回) |
| ルールを書いた後に`verify`が失敗する | 試験用の`/multipath_test/*`がルールで遮断されるため、`rules`を外して実行する |
| 使われない回線がある | そのインタフェースが[デフォルトルートを持っていないか](docs/GUIDE.ja.md#データ用-nic-の-2-つの条件)確認する |
| `config_apply`が`blocked`になった | 管制PCで`sudo ./multipath omr`を実行する（`git pull`やロボット追加の後に必要） |

</details>

## 送る通信を選ぶ

初期状態では、すべてのROS 2通信が同じ優先度で相手に届きます。細かく決めるには、`config/node.json5`に`communication`を追加します。内容は全PCで揃えてください。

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

`from`と`to`には各PCの`node.id`（初期値はホスト名）を書きます。ルールを1つでも書くと、書いていない通信はPCの外に出なくなります。

保存すると数秒で反映されます。事前の確認には`./multipath validate`を使います。そのまま使える見本は[examples](examples/README.md)にあります。

## 仕組み

```mermaid
flowchart LR
  A["ROS 2ノード"] <--> B["Zenoh Router<br/>何を、どの優先度で送るか"]
  B <--> C["OMR<br/>どの回線で運ぶか"]
  C <--> L1["回線1"] & L2["回線2"] & L3["回線3"]
  L1 & L2 & L3 <--> D["OMR"]
  D <--> E["Zenoh Router"]
  E <--> F["ROS 2ノード"]
```

ROS 2ノードとZenoh Routerはroot権限なしで動きます。rootで動くのはOMRとその管理サービスだけで、OMRはロボットPCではVM、管制PCではコンテナの中に隔離されます。

## ドキュメント

| | |
|---|---|
| [詳細ガイド](docs/GUIDE.ja.md) | 仕組み、配線、複数台構成、全コマンド、運用 |
| [設定リファレンス](docs/CONFIGURATION.ja.md) | `config/node.json5`の全項目 |
| [制約](docs/LIMITATIONS.txt)（英語） | 制限事項と未検証の動作 |
| [文書一覧](docs/README.md)（英語） | 仕様と検証記録 |

## ライセンス

[Apache License 2.0](LICENSE)。ただし`bringup/omr-multipath-mqvpn`のみGPL-2.0-onlyです。無保証です。

OpenMPTCProuter・Zenoh・MQVPNは、セットアップ時にそれぞれのライセンスのもとで取得されます。構築済みのOMRイメージを再配布する場合は、OpenMPTCProuterのGPLに基づく義務を負います。詳しくは[NOTICE](NOTICE)と[依存関係](docs/DEPENDENCIES.txt)をご覧ください。
