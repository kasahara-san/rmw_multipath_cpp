# OpenMPTCProuter 実機検証記録（2026-12-08）

2台のPCを2本のWi-Fiで結び、OpenMPTCProuter（OMR）を経由してROS 2通信を流した記録。
論文（ISARC2027）で示している次の3点を維持したまま確認した。

- ROS 2の通信ごとに優先度を指定できること
- PC外への不要な通信を遮断すること
- RMWとして動くこと（ROS 2アプリは `RMW_IMPLEMENTATION=rmw_multipath_cpp` だけで動作）

## 1. 結論

| 項目 | 結果 |
|---|---|
| OMR経由のTopic / Transient Local / Best Effort / Service / Action（目標の受理・フィードバック・結果・キャンセル） | PASS |
| 許可していない通信の遮断（非公開Topic・Service・パラメータService。グラフとペイロードの両方） | PASS（受信0件） |
| MPQUIC（MQVPN/XQUIC、WLB + BBRv2、リオーダ 500 ms / 8192パケット）が2本のWi-Fiの両方を使う | PASS |
| MPTCP（Shadowsocks、既定スケジューラ + CUBIC）がWi-Fi上でデータを運ぶ | PASS（2本目のサブフローは不安定。5章を参照） |
| 通信クラスごとのDSCP（command/history = EF 46、state = AF31 26） | PASS（無線上の実測値） |
| 片方のWi-Fiが20秒間途絶しても通信を継続 | PASS（history 531/531件、欠番なし） |
| 3回続けての総合検証 | 1回は完全PASS。残り2回はhistory（MPTCP）レーンの再接続中に失敗 |

ボトルネックはOMRではなく無線区間だった。OMRを通さない素のTCPでも、
Wi-Fi1は0.4 Mbit/s、Wi-Fi2は0.2 Mbit/sしか出ていない。
管制PC側のUSBドングルは2.4 GHz帯のMCS 0〜1で接続している（6.5〜13 Mbit/s）。
このため負荷試験は低めの条件（10 Hz・500 B・3クラス）で行った。

## 2. 構成と、OMRを常駐させる理由

```
管制PC（letnote-control, OMR Server）           建機PC（letnote-robot, OMR Router）
 ROS 2 app ─ rmw_multipath_cpp                   ROS 2 app ─ rmw_multipath_cpp
   └ Zenoh Router（ユーザサービス）                  └ Zenoh Router（ユーザサービス）
       10.249.0.1:28000-28002 で待ち受け                 10.249.0.1 へ接続（経路表 24720）
   br-rmw-omrs ─ nspawnコンテナ rmw-omr-server      br-rmw-omrr ─ QEMU OMR v0.65
       MQVPNサーバ  UDP 57005（TUN mpq47ffd850）         MQVPNクライアント
       ssserver   TCP 65281（MPTCP）                    sslocal（history クラス, MPTCP）
       IPVLAN子IF ×2（Wi-Fi1/2, リンクローカル）         macvtap ×2（Wi-Fi1/2）
 wlx020000000a01 / wlx020000000a02  ═══ Wi-Fi ═══  enx020000000b01 / enx020000000b02
```

OMRを各ROSプロセスに組み込まず、常駐サービスにしているのは次の理由による。

- MQVPNのトンネル、MPTCPの経路状態、物理NICに付けたアドレスは、ROSノードの起動・終了より長く保持する必要がある。ノードごとに作り直すと、経路の再確立のたびに通信が途切れる。
- 経路表・nftables・NICの操作にはroot権限が必要になる。ROSノードを一般ユーザのまま動かすため、権限を持つ部分を分離した。

ROS 2アプリから見ると、通常のRMWと変わらない。

## 3. 実施したこと（どのPCで行ったか）

### 管制PC（このPC, 192.168.11.50）

1. Wi-Fiの2つの接続（TP-Link_3A50 / TP-Link_3938）を設定した。
   - `ipv4.never-default yes` にして、ROSの通信がWi-Fiから外へ出ないようにした。
   - 192.168.50.20 / 192.168.51.20 を追加した。建機PCが既に持っている接続先設定に合わせるため。
2. ピア認証用（mTLS）のCAと証明書を発行し直した。
   - 旧管制PCのCA鍵が残っていなかったため。
   - PeerIDは旧来の値をそのまま使った（管制 `d2a0a2b1-…`、建機 `19ff0a0d-…`）。
3. OMR Serverを構築した。現在は `sudo ./multipath omr-server` の1コマンドで同じ状態を再現できる。
   - アドレス付与サービス、nspawnコンテナ、IPVLAN子IF
   - MQVPNサーバ、Shadowsocksサーバ
   - 認証済みピア探索、OMR委任ファイル
4. `rmw_multipath_cpp` を `/opt/ros/humble` に登録した（rootサービスがスカウトに使う）。
5. `~/.config/rmw_multipath/node.json5` を作成した（現在の既定の配置は `~/rmw_multipath_cpp/config/node.json5`）。
   - ノードID `letnote-control`、`ros_domain_id: 10`（~/.bashrc の値に合わせた）、`logical_domain: 0`
   - 論文の3クラスと、Table 1相当の許可ルールを記述した。
6. `sudo ./multipath enroll` を実行し、ユーザサービスのRouterを再起動した。

### 建機PC（192.168.11.41）

1. 新しいCAで発行した証明書に差し替えた。旧ファイルは `/var/lib/rmw-multipath-v3-pki/router.bak-20261208` に退避してある。
2. Wi-Fi1を、自動生成された「Profile 1」（DHCPでデフォルトルートあり）から、本来の固定IPプロファイル `multipath-wired1`（192.168.50.10、デフォルトルートなし）に戻した。
3. 建機PCではビルドできなかったため、管制PCでビルドした `install/` を同じパスへコピーし、`/opt/ros/humble` に登録した。
   - 理由：`.deps` 配下のZenohソースが不完全だった（`.git` がなく、ファイルも欠けていた）。
4. `node.json5` を作成し（`letnote-robot`、`ros_domain_id: 0`、管制PCと同じポリシー）、`./multipath setup` を実行した。
   - これまでユーザサービスが旧サンプル設定を指したままだったため、作り直した。
5. OMR VM内の `/etc/init.d/multipath-class-proxies` を修正版に差し替えた（DSCPの不具合。4章を参照）。旧版は `/root/multipath-class-proxies.bak-20261208`。
6. root側のbackendとOMRエージェントを再起動し、新しいCAを読み込ませた。

## 4. 検証中に見つけて直した不具合

| 不具合 | 修正 |
|---|---|
| MPTCPクラスのDSCPが46ではなく56になっていた。`sslocal --outbound-dscp` はDSCP値を受け取って内部でシフトするのに、TOSの値（46<<2）を渡していた | `bringup/omr-class-proxies` でDSCPをそのまま渡すよう修正。修正後、無線上で双方向ともEF(46)を確認 |
| サーバ側の復旧監視が、ロボットがレーンを1本張り直しただけでも「VPNクライアントが入れ替わった」と判断し、全レーンを切断していた。両端の監視が互いに再接続を誘発していた | `launcher.py`：以前の接続先の組が1つでも残っていれば、入れ替わりとは見なさないよう修正。テストを追加 |
| クラスレーンが1本欠けると、全エンドポイントへ再接続を試み、生きているレーンが重複していた（28002が4本など）。グラフの伝播が壊れていた | `launcher.py`：他のレーンが生きている場合は、ピアのトランスポートを1回だけ作り直すよう修正。テストを追加 |
| 証明書を入れ替えた後も、建機PCのbackendが古いCAを保持したままで、復旧監視が `WAITING_FOR_OMR` で止まっていた | 運用上の注意事項。証明書を入れ替えたらbackendを再起動する |
| コンテナ起動直後に `systemctl -M` が失敗した | `provision-omr-server-container.py` で、コンテナが起動するまで待つよう修正 |
| rootのPythonが `json5` を読み込めない。`patchelf` が無い | `install.sh` の事前チェックに `python3-json5`、`patchelf` を追加 |

テストは213件すべてPASS（`pytest`、追加した2件を含む）。

## 5. 残っている課題

1. **無線の品質**（ユーザ側の対応が必要）。管制PCのWi-Fiドングルが2.4 GHz帯のMCS 0〜1で、実効速度は0.2〜0.4 Mbit/s。
   - 論文の想定（1経路あたり10 Mbit/s制限、8〜35 Mbit/sの負荷）には届かない。
   - 対策の候補：5 GHz帯に切り替える、ドングルやAPの設置位置を見直す、別のドングルを使う。
2. **MPTCPの2本目のサブフロー**。建機側OMRのエンドポイントが `fullmesh` になっている。
   - そのため「Wi-Fi2のアドレス → 管制PCのWi-Fi1のアドレス」という、別ネットワーク間のSYNが残り続ける。
   - 本来の「Wi-Fi2 ↔ Wi-Fi2」のサブフローは、確立したりしなかったりする。
   - 経路が1本だけの状態でその経路が詰まると、historyレーン（28001）が切れ、Zenohのピアトランスポートごと作り直しになる。
   - 対策の候補：エンドポイントを経路の組ごとに `subflow` で張るようにする（`omr-mptcp-flows` と `mptcp_paths.py`）。
3. **実験B（4段階の優先度 1/2/4/6、優先制御ON/OFFの比較）は未実施**。
   - 今回の帯域では比較の条件を作れないため、無線を改善してから行う。
   - 今回は論文Table記載の3クラスで動作を確認した。負荷時の中央値は command 5 ms、state 59 ms、history 62 ms。
4. Rajant経路とpovo経路は、今回の管制PCに接続されていないため対象外。

## 6. 再実行の方法（管制PCで実行）

```bash
cd ~/rmw_multipath_cpp
./multipath status          # Router・OMR・経路の状態を確認する
./multipath verify          # 機能試験、遮断、負荷、Wi-Fi別バイト数、DSCPを自動で検証する
#   結果: evidence/omr-verify-<時刻>/report.json
```

`verify` は建機PCをSSH（`~/.ssh/multipath_verification`）で操作する。
tcpdumpとコンテナ内のカウンタを読むため、`sudo -n` を使う。

主な証跡（開発用リポジトリ com_env/rmw_multipath に保存。このリポジトリには含まれない）：

- 完全PASSの回：`evidence/omr-verify-20261208-124057/`
- Wi-Fi2を20秒遮断した回：`evidence/omr-verify-20261208-124559/`（遮断した時刻は `fault-window.txt`）
