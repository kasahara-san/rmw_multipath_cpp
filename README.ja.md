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
  CFG -->|"sudo ./multipath omr"| ROOT["root の設定<br/>/etc/rmw-multipath"]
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

rmw_zenoh と同じ使い方です。1台だけなら設定ファイルは不要です。PCどうしをOpenMPTCProuter（OMR）経由でつなぐ場合は、①〜⑤を上から順に実行します。利用者が編集するのは `config/node.json5` だけです。OMR本体、証明書、鍵、パスワードは `sudo ./multipath omr` が作ります。

| 役割 | このリポジトリでの呼び名 | OMR上の役割 |
|---|---|---|
| 管制側のPC | 管制PC（`node.role: server`） | OMR Server（nspawnコンテナ。ロボットごとにMQVPNサーバ） |
| ロボット側のPC | ロボットPC（`node.role: router`） | OMR Router（公式のOpenMPTCProuterイメージをQEMUのVMで動かす） |

**① 事前準備（初回のみ）**

ROS 2 Humble（`/opt/ros/humble`）を入れておきます。それ以外は下のコマンドが入れます。

- `./multipath setup` と `./multipath pair add` が、足りないUbuntuパッケージを `sudo apt-get install` で入れます（パスワードを聞かれます）。`omr` と `omr-router` も役割に応じてもう一度確かめます。満たせない要件があれば、その名前を示した `ERROR` で止まります。
- 参考までにパッケージは次のとおりです。全PC `ros-humble-zenoh-cpp-vendor python3-colcon-common-extensions python3-json5 patchelf build-essential cmake git openssh-client`、管制PC `libevent-dev debootstrap systemd-container avahi-autoipd`、ロボットPC `qemu-system-x86 qemu-utils netcat-openbsd avahi-autoipd openssh-server`。

- 初回のビルドでは、rmw_zenoh・Zenoh・Rustツールチェーンを `.deps/` に取得します（インターネット接続と約6GBの空きが必要）。初回の `omr` では、公式のOpenMPTCProuterイメージ（固定したSHA-256で検証）と、サーバ用コンテナのDebianも取得します。
- データ用の回線ごとにNICを1つ用意します。既定の `omr.interfaces: "auto"` がそれらをすべて使い、アドレスはIPv4 Link-Localで自動で付き、`ipv4.never-default` も `omr` が設定します。詳しくは「[データ用回線の準備](#データ用回線の準備)」を見てください。
- 各PCに管理用のNIC（SSH・インターネット用）を1つ残します。管制PCから、そのNIC経由で各ロボットPCのROSユーザに `ssh` できる必要があります。パスワード認証でも構いません（ロボットごとに1回だけ聞かれます）。ロボットPCのROSユーザには `sudo` 権限が必要です。
- リポジトリは各PCのどのパスに置いてもかまいません。ペアリングコードがその場所を伝えます（`peers[].ssh.repository`）。

**② ビルドとペアリング（すべてのPC、ROSを使うユーザで）**

```bash
./multipath setup            # ビルド、config/node.json5 の作成、Routerサービスの起動、端末の設定
./multipath pair code        # このPCのペアリング用コードを表示
./multipath pair add CODE    # 相手のPCのコードを貼る（順番はどちらが先でもよい）
```

管制PCでは各ロボットのコードを、各ロボットでは管制PCのコードを `pair add` します。`setup` は端末で実行すると、このPCが管制PCかどうかを聞きます。管制PCでは yes と答えます（または `--role server` を付けます）。ロボットが複数台のときに大事です（「[建設機械を複数台つなぐ](#建設機械を複数台つなぐ)」を参照）。

`setup` は `~/.bashrc` の末尾に管理用のブロックを1つ書きます。以後は新しく開いた端末がそのまま rmw_multipath_cpp と `node.json5` の `ros_domain_id` を使います（開いている端末では `source ~/.bashrc`）。

- 自分のワークスペース（ros_tcp_endpoint など）も読み込むには `--overlay` を付けます: `./multipath setup --overlay ~/ros2_ws`
- それより前に書かれた `RMW_IMPLEMENTATION=rmw_zenoh_cpp`、`ZENOH_CONFIG_OVERRIDE`、別の `ROS_DOMAIN_ID` などは、末尾のブロックが上書きします（該当行は表示されます）。
- 書き直すときは `./multipath shell [--overlay WS]...`、取り除くときは `./multipath shell --remove` です。元のファイルは `~/.bashrc.before-multipath-<時刻>` に残ります。
- `~/.bashrc` を変えたくない場合は `--no-shell` を付け、端末ごとに `source bringup/activate-rmw.sh` を実行します。

通信クラスや許可ルールを使う場合は、ここで全PCの `node.json5` に同じ `communication` を書き、`./multipath validate` で確認します（「[パラメータ](#パラメータ)」を参照）。

**③ OMRの構築（管制PCだけ、1回）**

```bash
sudo ./multipath omr
```

この1コマンドで、管制PCを構築したあと、`peers` にある各ロボットをSSH経由で構築します。

| 場所 | `omr` がすること |
|---|---|
| 管制PC | MQVPNのランタイムのビルド、CA・証明書・MQVPNのPSK・Shadowsocksのパスワードの生成（`/etc/rmw-multipath/credentials/`）、OMR Serverコンテナとロボットごとのmqvpnサーバ、認証付きの相手探索、ROSネットワークサービスの登録 |
| 各ロボットPC | 証明書と鍵をSSHで受け取り、公式イメージからOMR RouterのVMを作り、データ用NICをつなぎ、VM内でMQVPNクライアントとMPTCPプロキシを起動し、ROSネットワークサービスを登録する（`sudo ./multipath omr-router` を自動で実行） |

- 初回は15分ほどかかります（MQVPNのビルド、イメージの取得、VMの起動）。ロボットごとにSSHとsudoのパスワードを聞かれることがあります。
- 最後にJSONの要約が出ます。すべてのロボットが `"ready": true` になっていれば完了です。失敗したロボットがあっても他のロボットの構築は続きます。表示された問題を直して再実行します。
- 何度実行しても安全です。同じ設定で動いているものはそのままにします。
- **この初回の後は、`node.json5` を保存するだけで反映されます。** 保存したPCで、保存の数秒後に反映します（`omr` が入れる `rmw-multipath-apply.path`）。結果は `./multipath status` の `config_apply` に出ます。`applied`（反映済み）、`invalid`（エラー内容つき。何も変えていません）、`failed`（最後のメッセージつき）、`blocked` のいずれかです。`communication` のように全PCで共通の項目は、これまでどおり全PCで保存します。
- `sudo ./multipath omr` の再実行が要るのは次の場合だけです。ロボットを追加したとき（`config_apply` がそのロボットを示します）、`git pull` の後（リポジトリのコードをrootで動かすため、それまで `blocked` になります。ソースが変わっていれば `omr` が `install/` を作り直します）、SSHで届かなかったロボットがあるとき。
- SSHで届かないロボットの分は、管制PCの `~/rmw-multipath-bundles/<ロボット>.tar` に登録ファイルが残ります。これをロボットの `~/.cache/rmw_multipath/omr-bundle.tar`（モード0600）にコピーし、そこで `sudo ./multipath omr-router` を実行します。

**④ 確認**

```bash
./multipath status           # すべてのPC：Routerと回線の状態
./multipath verify           # 管制PC：全ロボットとのTopic・Service・Action（SSHで操作）
```

`verify` は各ロボットにSSHで試験用サーバを起動し、Reliable・Transient Local・Best EffortのTopic、Service、Actionを確かめます。試験用のトピックは `/multipath_test/*` なので、`rules` のない `communication`（リストにない通信を許可）で実行します。

**⑤ 使う**

```bash
# 新しい端末で、既存のROS 2ノードやコマンドをそのまま
ros2 run demo_nodes_cpp talker
ros2 topic echo /chatter
```

Routerはログイン時に自動で起動します。再起動は `systemctl --user restart rmw-multipath-router` です。

## データ用回線の準備

ROSの通信を流す回線（有線、Wi-Fi、Rajantなど）は、PCから見るとそれぞれ1つのNICです。回線の数だけNICが必要です。SSHやインターネットに使っている回線（`omr.management_interfaces`）は、データ用には使えません。NICが足りなければ、USB-Ethernetアダプタなどで足します。

### アドレス：IPv4 Link-Local が自動で付く

データ用のNICには、両方のPCで IPv4 Link-Local（RFC 3927、`169.254.x.x`）のアドレスが自動で付きます。付けるのは root の常駐サービスです。管制PCではホストの `multipath-addresses` とOMR Serverコンテナ内のIPVLAN、ロボットPCではOMR VM内のNICが担当します。アドレスの選択と衝突の検出は Avahi（`avahi-autoipd`）が行います。どちらも `sudo ./multipath omr` が導入します。

OMRのデータ経路（MPTCP・MPQUIC）は、このLink-Localアドレスで張ります。そのため、**回線にDHCPサーバがなくても、IPを手で付けなくても通信できます。** PC同士の直結の有線やRajantでも同じです。Link-Localのアドレスが両方のPCで重なっても、回線ごとに別の経路表を使うので区別できます。

DHCPや固定IPのアドレスがあっても、Link-Localのアドレスはそれと並んで付きます。DHCPや固定IPは、次の場合にだけ使います。

- `omr.discovery: static` で、`peers[].addresses` に相手のIPを書く場合。Link-Localのアドレスは起動ごとに変わることがあるので、ここには書けません。
- 回線ごとに `ping` で疎通を確かめたいなど、決まったアドレスがあると便利な場合。

### NICごとに必要なこと

1. **そのNICが `omr.interfaces` で選ばれていること**（両方のPC）。既定の `"auto"` は、`omr.management_interfaces` と携帯回線のモデムを除く、すべての物理的なEthernet系NIC（有線、USB-Ethernet、管制PCではWi-Fiも）を使います。ロボットは有線NICだけです（OMRのVMが有線NICをブリッジするため）。後から挿したNICは自動で加わり、抜いたNICは外れ、挿し直せば回線が戻ります。NIC名を並べた配列にすると、そのNICだけを使います。
2. **そのNICにデフォルトルートがないこと（`ipv4.never-default yes`）。** デフォルトルートを持つNICは管理用（SSH・インターネット）とみなされ、Link-Localも付かず、ROSの通信にも使われません。DHCPはふつうIPと一緒にデフォルトルートも配ります。NetworkManagerの接続には `omr` とアドレス用サービスが `never-default` を自動で設定します。NetworkManager以外で管理されていてデフォルトルートを持つデータ用NICがあると、`omr` は `ERROR` で止まります。

| 回線の種類 | Link-Local | DHCP・固定IP | `never-default yes` |
|---|---|---|---|
| DHCPサーバのあるネットワーク（ルータ配下のWi-Fi・有線） | 自動 | DHCPで自動で付く | 必要 |
| PC同士の直結の有線 | 自動 | 不要（付けてもよい） | DHCPの付かない回線にデフォルトルートは来ないが、念のため設定する |
| Rajantなどのメッシュ無線 | 自動 | 不要（機器にDHCPがあれば付く） | DHCPがあれば必要 |

DHCPのあるWi-Fiなどでは、既存のプロファイルにデフォルトルートを持たせない設定を加えます:

```bash
sudo nmcli connection modify "<プロファイル名>" ipv4.never-default yes
sudo nmcli connection up "<プロファイル名>"
```

NICを挿すと、NetworkManagerがDHCPのプロファイル（「有線接続 1」「Profile 1」など）を自動で作ることがあります。DHCPサーバのない回線では、このプロファイルはアドレスを得られずに終わるだけで、Link-Localの動作は妨げません。DHCPサーバのある回線では、デフォルトルートが付かないように上の設定を加えるか、`sudo nmcli connection delete "<名前>"` で削除します。

### 固定IPを付ける（任意）

`omr.discovery: static` を使う場合や、決まったアドレスで疎通を確かめたい場合だけ、固定IPを足します。回線ごとにサブネットを分けると、問題の切り分けが楽になります。例:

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

### 確認

```bash
ip -br addr              # データ用の各NICに 169.254.x.x が付いているか
ip route                 # default の行に、データ用のNICが出てこないこと
cat /run/multipath-addresses/status.json   # 管制PC: NICごとのアドレスとエラー
./multipath status       # 回線とトンネルの状態
```

回線ごとの疎通は、相手PCのそのNICのLink-Localアドレス（相手PCで `ip -br addr` を実行して確認する）へ、NICを指定して `ping` します: `ping -I <自分のNIC名> 169.254.x.x`。固定IPを付けた場合は、そのアドレスへの `ping` でも確かめられます。

### node.json5 への反映

- `omr.interfaces`：`"auto"` なら何もしません。配列で書いた場合は、データ用のNIC名をすべて書きます（両方のPC）。
- `peers[].addresses`：**相手PCの**DHCP・固定IPを書きます。`omr.discovery` が既定の `multicast` なら省略できます。`static` のときは必須で、Link-Localのアドレスは書けません。
- `application_address`：OMRトンネル内のアドレスです。回線を変えても書き換えません。

`node.json5` は保存すればそのPCで反映されます（「[起動手順](#起動手順)」の③）。`"auto"` なら、NICの追加・削除で書き換えるものはありません。

## 建設機械を複数台つなぐ

管制PC 1台に、建設機械（ロボットPC）を複数台つなげます。想定している構成は、管制PCと各建設機械が、Rajantメッシュ・Wi-Fiのアクセスポイント・スイッチなどの**共有ネットワーク**でつながる形です。管制PCの1つのNICの先に、複数台の建設機械がいて構いません。台数が増えても、管制PCのNICを増やす必要はありません。

### 仕組み

| 部分 | 1台のとき | 複数台のとき |
|---|---|---|
| MQVPNサーバ（MPQUIC） | 1つ（`multipath-mqvpn-auto-server`） | **建設機械ごとに1つ**（`multipath-mqvpn-auto-server-<ロボットのnode.id>`）。UDPポート・トンネル内サブネット・TUNは、管制PCと建設機械の組から計算で決まり、建設機械側も同じ値を計算するので、建設機械側の設定は1台のときと同じ |
| 回線の選択（スケジューラ） | 1つ | 建設機械ごとのMQVPNサーバが、その建設機械につながる回線だけを対象に、それぞれ独立に振り分ける |
| 回線の受け入れ | 1台分 | 1つのNICにつき、建設機械ごとに1本まで経路を受け入れる。同じNICを複数台で共有できる |
| Shadowsocks（MPTCP） | 1つ | 全台で共有（同じポートに各台がMPTCP接続を張る） |
| MPQUICのスケジューラ・輻輳制御 | 建設機械から変更できる | 建設機械ごとに、自分のMQVPNサーバの分だけ変更できる |
| MPTCPのスケジューラ・輻輳制御 | 建設機械から変更できる | 全台で共有のため、**管制PCの `omr.transports.mptcp` で決まる**。建設機械からは同じ値の要求だけが通り、違う値は拒否される。全PCで同じ値にそろえる |
| `application_address` | 管制PC 10.249.0.1、建設機械 10.200.0.1 | 同じ（全台が10.200.0.1のままでよい。管制PCは受け付けたソケットで返信し、建設機械のこのアドレスへの経路は使わない） |

管制PC側の回線（たとえばRajantのNIC）を複数台で共有するとき、台数の間の帯域配分は各MQVPNサーバが連携して決めるわけではありません。各トンネルの輻輳制御（既定はBBRv2）に任せます。

### 手順

1. 管制PCの役割を固定します。複数台とペアリングすると、PC名の順序で役割が自動に決まると困るためです。

   ```bash
   ./multipath setup --role server      # 管制PC
   ```

2. 管制PCで、建設機械ごとに `./multipath pair add <その建設機械のコード>` を実行します。`node.json5` の `peers` に台数分が並びます。各建設機械では、管制PCのコードを `pair add` します（建設機械側の `peers` は管制PCの1件だけ）。
3. 管制PCの `communication` は、全台に共通の内容にし、建設機械ごとの方向は `rules` の `from` / `to` で書き分けます。各建設機械には、自分に関係するルールを含む同じ `communication` を書きます。
4. 管制PCで `sudo ./multipath omr` を実行します。`peers` にある建設機械をすべて構築します。

建設機械を追加・削除したら、`peers` を直す（または `pair add` する）かして、`sudo ./multipath omr` を再実行します。1台構成から複数台構成に移ると、1台用のMQVPNサーバは止まり、建設機械ごとのサーバに置き換わります（その建設機械のトンネルが一度張り直されます）。

### 制限

- 1台の管制PCにつなげる建設機械は32台までです。MQVPNサーバ1つあたりの経路は8本までです。
- 経路のLink-Localアドレスが2台の建設機械で偶然重なると、その経路は受け入れません（同じネットワーク上ではAvahiが重複を防ぎます）。
- LTE・5Gなどの携帯網は、L2でつながらずキャリアのNATを越えるため、共有ネットワークとは扱いが違います。建設機械側のルーティングされた経路（`routed_dhcp`）と管制PC側の受け口（`routed_ingress`）の部品はありますが、`omr` はまだ自動で設定しません。管制室側に、建設機械から到達できるアドレス（固定IPなど）も必要です。
- `./multipath verify` は建設機械を1台ずつ順に検証します。
- 複数台の実機検証は、建設機械2台と有線のL2スイッチで行いました。

## パラメータ

### どこに書くか

利用者が編集するのは、PCごとの、このリポジトリ内の **`config/node.json5`** の1ファイルだけです。このファイルは `.gitignore` でgit管理外にしています。他の設定はすべてこのファイルから生成されるため、手で編集しません。

| 種類 | 置き場所 | 作成方法 |
|---|---|---|
| 利用者の設定 | `config/node.json5`（リポジトリ内） | `setup` / `pair` で生成し、必要な部分だけ手で編集する |
| 全項目の見本 | [examples/reference.json5](examples/reference.json5) | — |
| root用の生成物 | `/etc/multipath/*.json`、`/etc/rmw-multipath/` | `sudo ./multipath omr` が生成する |
| 秘密情報 | `/etc/rmw-multipath/credentials/`（MQVPNのPSKとTLS、Shadowsocks）、`/var/lib/multipath/pki`（CA） | 管制PCで `omr` が生成し、各ロボットへSSHで配る。gitには入れず、画面にも出さない |

設定ファイルは、`RMW_MULTIPATH_CONFIG_FILE` → `<リポジトリ>/config/node.json5` → `~/.config/rmw_multipath/node.json5`（旧配置） → `/etc/rmw-multipath/node.json5` の順に探し、最初に見つかったものを使います。リポジトリの場所はビルド時に埋め込まれ、`RMW_MULTIPATH_REPOSITORY` で上書きできます。

### node：このPC自身

| キー | 選択肢 | 効果 |
|---|---|---|
| `id` | 英小文字で始まる識別子（既定: ホスト名） | ルールの `from` / `to` で使う名前 |
| `role` | `server` / `router` | `server` は OMR Server（管制側）、`router` は OMR Router（ロボット側）。`pair` が自動で決める |
| `ros_domain_id` | 整数（既定: `ROS_DOMAIN_ID`） | このPCのROSドメイン |
| `logical_domain` | 整数（既定: `ros_domain_id`） | 2台の間で共有するドメイン。2台の `ROS_DOMAIN_ID` が異なっても、この値をそろえればつながる |
| `router_id` | 英小文字の16進数で32桁まで（既定: `id` から自動で決まる） | このPCのZenoh Routerの識別子。普段は書かない。書いた場合は相手の `peers[].zenoh_id` にも同じ値を書く |

### peers：相手のPC（`pair add` が自動で書く）

| キー | 選択肢 | 効果 |
|---|---|---|
| `id` | 相手の `node.id` | ルールで相手を指す名前 |
| `addresses` | IPアドレスの配列 | 相手を探す候補のアドレス（`omr.discovery: static` のときは必須） |
| `transports` | `mpquic` / `mptcp` の部分集合（既定: 両方） | この相手との通信に使えるトランスポート |
| `application_address` | IPv4アドレス | OMRトンネル内での相手のアドレス。`omr.application_address` と同時に指定する |
| `zenoh_id` | 英小文字の16進数（既定: 相手の `id` から自動で決まる） | 相手のZenoh Routerの識別子。相手が `node.router_id` を書いたときだけ合わせる |
| `interfaces` | `"auto"`（既定） / NIC名の配列 | この相手からのZenoh接続を受け付けるこのPCのNIC。`auto` はNICで絞らず、認証済みのZenoh識別子だけで判定する |
| `overlay_slot` | 0〜8191（既定: 2台の `id` から自動で決まる） | トンネル用の/29の番号。`validate` が衝突を報告したときだけ書く |
| `mpquic_udp_port` | 1024〜65535（既定: 2台の `id` から自動で決まる） | このロボット用のMQVPNサーバのUDPポート。`validate` が衝突を報告したときだけ書く |
| `ssh` | `{user, host, repository}` | 管制PCだけ：`omr` がこのロボットに入る方法（ロボットのユーザ名、管理用アドレス、そこでのリポジトリのパス）。ロボットのペアリング用コードから入る。別の経路で入る場合は書き換える |

### omr：回線とトランスポート

| キー | 選択肢 | 効果 |
|---|---|---|
| `interfaces` | `"auto"`（既定）/ NIC名の配列 | データを流す回線。`auto`：`management_interfaces` と携帯回線のモデムを除くすべての物理NIC（ロボットは有線だけ）。後から挿したNICも自動で加わる。配列なら書いたNICだけ |
| `management_interfaces` | NIC名の配列 | ROSの通信には絶対に使わない回線（SSH・インターネット用） |
| `discovery` | `multicast`（既定） / `static` | 相手の探し方。`static` は `peers[].addresses` だけを使う |
| `application_address` | IPv4アドレス（例: `10.249.0.1`） | OMRトンネル内での自分のアドレス |
| `transports.mpquic.scheduler` | `wlb`（既定） / `minrtt` / `wlb_udp_pin` / `backup_fec` | MPQUICでパケットをどの回線に送るか。`wlb`: 回線の状態に応じて重み付けして分散する。`minrtt`: 最も遅延が小さい回線を優先する。`wlb_udp_pin`: wlbを基本に、UDPのフローを同じ回線に固定する。`backup_fec`: 予備回線と前方誤り訂正で冗長化する |
| `transports.mpquic.congestion_control` | `bbr2`（既定） / `bbr` / `cubic` / `none` | MPQUICの輻輳制御。`bbr2`/`bbr` は帯域と遅延を推定し、遅延を抑える。`cubic` は損失を基準に調整する。`none` は制御しない（試験用） |
| `transports.mptcp.scheduler` | `default` | MPTCPのサブフロー選択。現在のOMR VMのカーネルで使えるのは `default` だけ |
| `transports.mptcp.congestion_control` | `cubic`（既定） / `reno` | MPTCPの輻輳制御。両方のPCで使えるものに限られる |
| `transports.*.enabled` | `true` / `false` | そのトランスポートを使うかどうか |
| `overlay_ipv4` | プライベートな/16以上のネットワーク（既定: `10.248.0.0/15`） | トンネルのアドレス帯。他の網と重なるときだけ変える |
| `transports.*.reliable_compatibility` | `true` / `false`（既定） | `true` にすると、`best_effort` / `inherit` のクラスもこのトランスポートで運べる（MPTCPは常に再送するので、実際には `reliable` として届く）。クラス側の `allow_reliable_compatibility` と両方で `true` にしたときだけ有効 |
| `role` | `server` / `router`（既定: `node.role`） | 書かない。書く場合は `node.role` と同じ値にする |
| `control_socket` | 絶対パス（既定: `/run/rmw-multipath/omr.sock`） | Routerがrootの管理サービスと話すためのソケット。普段は書かない |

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
| `timeout_ms` | 1〜3600000（既定: 300000） | ServiceとActionの応答待ちの上限 |
| `congestion_control` | `block` / `drop`（既定: `reliable` なら `block`、それ以外は `drop`） | 送信待ちのバッファがいっぱいのとき、空くまで待つ（`block`）か、新しいメッセージを捨てる（`drop`）か。`reliability` とは独立に選べる |
| `allow_reliable_compatibility` | `true` / `false`（既定） | `transport: "mptcp"` で `best_effort` / `inherit` を許す。`omr.transports.mptcp.reliable_compatibility` と両方で `true` にする |

**ルール**（`rules[]`）：どのROS通信をどのクラスで外に出すかを決めます。

| キー | 選択肢 | 効果 |
|---|---|---|
| `kind` | `topic` / `service` / `action` | `action` 1件で、SendGoal・Cancel・Result・Feedback・Statusをまとめて許可する |
| `name`, `type` | 完全一致のROS名と型（例: `std_msgs/msg/String`）。どちらも必須 | 対象の通信（ワイルドカード不可）。`type` の種類（`msg` / `srv` / `action`）は `kind` と合わせる |
| `class` | `classes` で定義した名前 | 適用する扱い |
| `from`, `to` | `node.id` / `peers[].id` | 方向。Topicは発行側→購読側、Service・Actionは呼び出し側→提供側 |
| `allow` | `true`（既定） / `false` | `false` で明示的に遮断する |
| `bidirectional` | 既定: Service・Actionは `true`、Topicは `false` | 逆方向も許可する |
| `timeout_ms` | 1〜3600000（既定: クラスの `timeout_ms`） | このServiceまたはActionだけ応答待ちの上限を変える |

**全体の設定**（`communication` の直下）

| キー | 選択肢 | 効果 |
|---|---|---|
| `unlisted` | `allow` / `deny`（既定: `rules` がなければ `allow`、あれば `deny`） | ルールに書いていない通信を外に出すか。`rules` と `allow` は今は併用できない |
| `defaults.class` | クラス名（既定: クラスが1つならそれ、なければ `default`） | `class` を省いたルールと、`unlisted: "allow"` の通信に使うクラス |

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

### ファイルの先頭

| キー | 選択肢 | 効果 |
|---|---|---|
| `schema_version` | `3`（既定） | ファイル形式の版。`setup` が書く |

### zenoh：Zenohの動作

| キー | 選択肢 | 効果 |
|---|---|---|
| `queries_default_timeout_ms` | 1000〜3600000（既定: 600000） | Zenohのクエリ（Serviceの下の仕組み）の既定のタイムアウト |
| `shared_memory` | `true` / `false`（既定） | 同じPC内の通信に共有メモリを使う（上流でも試験的な機能） |
| `local_socket` | `"auto"`（既定） / 絶対パス | ROSのノードとRouterの間のUNIXソケット。`auto` は `XDG_RUNTIME_DIR` の下に作る |

### 受け付けるが、現在は効果のない項目

次の項目は書いてもエラーにはなりませんが、今のバージョンでは動作に影響しません（将来のために予約しています）。書く必要はありません。

| キー | 現状 |
|---|---|
| `monitoring.enabled`、`monitoring.interval_seconds`、`monitoring.history_database` | 回線とVPNの観測は、rootのサービスがそれぞれ固定の周期で行っている |
| `security.ca_file`、`security.certificate_file`、`security.private_key_file`、`security.peer_state_directory` | 証明書と鍵は `sudo ./multipath omr` が作って配り、固定の場所に置く（「[どこに書くか](#どこに書くか)」を参照） |
| `zenoh.multicast_scouting` | 相手探しはOMR側の認証付きの探索が担い、Zenohのマルチキャスト探索は常に無効 |
| `omr.server`、`omr.state_directory` | rootのサービスが自分で管理する |
| `peers[].namespaces` | 記録用。ROS名の範囲の制限には使われない（通信の制限は `rules` で書く） |
| `peers[].certificate_common_name` | 記録用。相手の認証は `omr` が発行した証明書と識別子で行う |

全項目に注釈を付けた見本は [examples/reference.json5](examples/reference.json5) です。

`sudo ./multipath omr` を一度実行した後は、`node.json5` を保存すればRouterも含めてそのPCで反映されます（結果は `./multipath status` の `config_apply`）。`./multipath validate` は反映せずにファイルを確かめます。`peers` に新しいロボットを加えたときだけは、管制PCで `sudo ./multipath omr` が要ります。

## rootでの手動登録

`sudo ./multipath omr` は各PCで `sudo ./multipath enroll` を実行します。`enroll` だけを実行すると、そのPCのROSネットワークサービスを、`node.json5` と `omr` が書いた委任設定から登録し直します。`enroll` は次の手順を自動化したものです。独自の構成では、これらを個別に使うこともできます:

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
./multipath verify           # 管制PC: 全ロボットとのTopic・Service・Action
```

`tests/omr_two_pc_verify.py` は開発用の1台向け検証です（クラスごとの負荷、回線ごとのバイト数、DSCP）。検証用ポリシーの `/multipath_test/*` のルールを前提とし、キャプチャするNICを `--interfaces`、ロボットを `--robot` で指定し、両方のPCで `sudo -n` が必要です。

## 文書

[`docs/README.md`](docs/README.md) を参照してください。現在の通信経路の詳細は [`docs/COMMUNICATION_SPEC_FOR_AI_20261208.md`](docs/COMMUNICATION_SPEC_FOR_AI_20261208.md) にあります。

## ライセンス

Apache-2.0。ただし `bringup/omr-multipath-mqvpn` だけは GPL-2.0-only です（OMR の中で動き、OMR のスクリプトを拡張するため）。このリポジトリには OpenMPTCProuter・Zenoh・MQVPN は含まれず、ビルド時や構築時にそれぞれのライセンスのもとで取得します。組み上がった OMR のVMイメージを他の人に配る場合は、OpenMPTCProuter の GPL の義務を負います。[`LICENSE`](LICENSE)、[`NOTICE`](NOTICE)、[`docs/DEPENDENCIES.txt`](docs/DEPENDENCIES.txt) を参照してください。
