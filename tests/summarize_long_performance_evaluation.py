#!/usr/bin/env python3
"""Mechanically summarize the unattended matrix and render paper artifacts."""
import csv
import hashlib
import json
import math
from pathlib import Path
import statistics

import matplotlib.pyplot as plt
import numpy as np


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "evidence/long-performance-evaluation-20261207"
FIG = OUT / "figures"


def load(path, default=None):
    try: return json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError): return default


def stat(values):
    values = [float(x) for x in values if x is not None and math.isfinite(float(x))]
    if not values:
        return {"n": 0, "mean": None, "median": None, "stdev": None, "min": None, "max": None,
                "ci95_low": None, "ci95_high": None}
    mean = statistics.fmean(values); stdev = statistics.stdev(values) if len(values)>1 else 0.0
    critical = {2: 12.706, 3: 4.303, 4: 3.182, 5: 2.776}.get(len(values), 1.96)
    half = critical * stdev / math.sqrt(len(values)) if len(values)>1 else 0.0
    return {"n": len(values), "mean": mean, "median": statistics.median(values), "stdev": stdev,
            "min": min(values), "max": max(values), "ci95_low": mean-half, "ci95_high": mean+half}


def write_csv(path, rows, fields=None):
    if not rows:
        path.write_text(""); return
    fields = fields or list(rows[0])
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore"); writer.writeheader(); writer.writerows(rows)


def path_share(report, name):
    values = report.get("nic_bytes", {}).get("robot", {})
    amounts = {path: max(0, item.get("tx_bytes", 0)) for path,item in values.items()}
    total = sum(amounts.values())
    return amounts.get(name, 0) / total if total else None


def flatten(plan):
    rows=[]; topics=[]; missing=[]
    for trial in plan:
        directory=OUT/"raw"/trial["id"]; report=load(directory/"report.json")
        if not report or not (directory/"DONE").exists():
            missing.append(trial["id"]); continue
        client=report.get("client",{});server=report.get("server",{});rpc=client.get("rpc",{})
        topic_values=list(report.get("topics",{}).values())
        goodput=sum(x.get("goodput_mbps",0) for x in topic_values)
        offered=sum(x.get("offered_bytes",0) for x in topic_values)*8/report["phases"]["measure_seconds"]/1e6
        delivery=(sum(x.get("unique_sequences",0) for x in topic_values)/sum(x.get("offered_messages",0) for x in topic_values)
                  if sum(x.get("offered_messages",0) for x in topic_values) else 0)
        base={"trial_id":trial["id"],"experiment":trial["experiment"],"transport":trial["transport"],
              "direct_path":trial.get("direct_path"),"priority":"on" if trial.get("priority") else ("off" if trial["experiment"]==2 else "n/a"),
              "load_mbps":trial.get("load_mbps"),"per_path_cap_mbps":trial["rate_mbit"],"repeat":trial["repeat"],
              "execution_status":report.get("status"),"offered_mbps":offered,"goodput_mbps":goodput,"delivery_rate":delivery,
              "service_success_rate":rpc.get("service",{}).get("success_rate"),
              "service_mean_ms":(rpc.get("service",{}).get("latency_summary_ms") or {}).get("mean"),
              "action_success_rate":rpc.get("action",{}).get("success_rate"),
              "goal_accept_mean_ms":(rpc.get("action",{}).get("goal_accept_summary_ms") or {}).get("mean"),
              "action_total_mean_ms":(rpc.get("action",{}).get("total_summary_ms") or {}).get("mean"),
              "cancel_success_rate":rpc.get("cancel",{}).get("success_rate"),
              "cancel_mean_ms":(rpc.get("cancel",{}).get("latency_summary_ms") or {}).get("mean"),
              "client_cpu_percent":client.get("resources",{}).get("cpu_percent_one_core"),
              "server_cpu_percent":server.get("resources",{}).get("cpu_percent_one_core"),
              "combined_max_rss_mib":(client.get("resources",{}).get("max_rss_bytes",0)+server.get("resources",{}).get("max_rss_bytes",0))/1048576}
        for name in ("wifi1","wifi2","rajant"): base[f"{name}_tx_share"]=path_share(report,name)
        rows.append(base)
        for name,value in report.get("topics",{}).items():
            latency=value.get("latency_ms") or {}; inter=value.get("interarrival_ms") or {}
            topics.append({**{key:base[key] for key in ("trial_id","experiment","transport","direct_path","priority","load_mbps","per_path_cap_mbps","repeat")},
                "topic":name,"class":name.rsplit("class",1)[-1] if "/class" in name else "bag",
                "offered_messages":value.get("offered_messages"),"received_messages":value.get("unique_sequences"),
                "offered_bytes":value.get("offered_bytes"),"received_bytes":value.get("received_bytes"),
                "goodput_mbps":value.get("goodput_mbps"),"delivery_rate":value.get("delivery_rate"),
                "latency_mean_ms":latency.get("mean"),"latency_median_ms":latency.get("median"),
                "latency_p95_ms":latency.get("p95"),"latency_p99_ms":latency.get("p99"),"latency_max_ms":latency.get("max"),
                "interarrival_mean_ms":inter.get("mean"),"max_receive_gap_ms":value.get("max_receive_gap_ms")})
    return rows,topics,missing


def aggregate(rows, keys, metrics):
    groups={}
    for row in rows: groups.setdefault(tuple(row.get(key) for key in keys),[]).append(row)
    output=[]
    for identity,values in sorted(groups.items(),key=lambda x:str(x[0])):
        item=dict(zip(keys,identity));item["trials"] = len(values)
        for metric in metrics:
            for name,value in stat(row.get(metric) for row in values).items(): item[f"{metric}_{name}"]=value
        output.append(item)
    return output


def save_figure(fig,name):
    fig.tight_layout()
    for suffix in ("png","svg","pdf"): fig.savefig(FIG/f"{name}.{suffix}",dpi=200 if suffix=="png" else None)
    plt.close(fig)


def plot_exp1(rows):
    values=[r for r in rows if r["experiment"]==1]; labels=[]
    for r in values:
        r["method"] = "Direct "+r["direct_path"] if r["transport"]=="direct" else r["transport"].upper()
        if r["method"] not in labels: labels.append(r["method"])
    colors=plt.cm.tab10(np.linspace(0,1,len(labels)))
    for metric,ylabel,name in (("goodput_mbps","ROS goodput (Mbps)","01_exp1_goodput"),
                                ("delivery_rate","Message delivery rate","02_exp1_delivery")):
        fig,ax=plt.subplots(figsize=(8,5))
        for color,label in zip(colors,labels):
            x=[];y=[];low=[];high=[]
            for load in (8,15,25,35):
                s=stat(r[metric] for r in values if r["method"]==label and r["load_mbps"]==load)
                x.append(load);y.append(s["mean"]);low.append((s["mean"]-s["ci95_low"]) if s["mean"] is not None else 0);high.append((s["ci95_high"]-s["mean"]) if s["mean"] is not None else 0)
            ax.errorbar(x,y,yerr=[low,high],marker="o",capsize=3,label=label,color=color)
        ax.set(xlabel="Offered ROS load (Mbps)",ylabel=ylabel);ax.grid(alpha=.25);ax.legend(ncol=2);save_figure(fig,name)
    fig,ax=plt.subplots(figsize=(8,5))
    for color,label in zip(colors,labels):
        x=[];y=[]
        for load in (8,15,25,35):
            topic=[t for t in TOPIC_ROWS if t["experiment"]==1 and
                   ("Direct "+t["direct_path"] if t["transport"]=="direct" else t["transport"].upper())==label and t["load_mbps"]==load]
            x.append(load);y.append(stat(t["latency_p95_ms"] for t in topic)["mean"])
        ax.plot(x,y,marker="o",label=label,color=color)
    ax.set(xlabel="Offered ROS load (Mbps)",ylabel="One-way latency P95 (ms)");ax.set_yscale("log");ax.grid(alpha=.25);ax.legend(ncol=2);save_figure(fig,"03_exp1_latency")
    fig,axes=plt.subplots(1,2,figsize=(11,5),sharey=True)
    for ax,transport in zip(axes,("mptcp","mpquic")):
        subset=[r for r in values if r["transport"]==transport]
        x=np.arange(4);bottom=np.zeros(4)
        for path in ("wifi1","wifi2","rajant"):
            y=[stat(r[f"{path}_tx_share"] for r in subset if r["load_mbps"]==load)["mean"] or 0 for load in (8,15,25,35)]
            ax.bar(x,y,bottom=bottom,label=path);bottom+=np.array(y)
        ax.set_xticks(x,[8,15,25,35]);ax.set_title(transport.upper());ax.set_xlabel("Offered load (Mbps)");ax.grid(axis="y",alpha=.25)
    axes[0].set_ylabel("Robot egress byte share");axes[1].legend();save_figure(fig,"04_exp1_path_share")


def plot_exp2(rows):
    topics=[t for t in TOPIC_ROWS if t["experiment"]==2]
    for metric,ylabel,name,log in (("delivery_rate","Message delivery rate","05_priority_delivery",False),
                                    ("latency_p95_ms","One-way latency P95 (ms)","06_priority_latency",True)):
        fig,axes=plt.subplots(2,3,figsize=(14,8),sharex=True)
        for column,transport in enumerate(("mptcp","mpquic","mixed")):
            for row_index,state in enumerate(("off","on")):
                ax=axes[row_index,column]
                for cls in ("1","2","3","4"):
                    x=[];y=[]
                    for rate in (1.5,2.5,4,6,10):
                        subset=[t for t in topics if t["transport"]==transport and t["priority"]==state and t["class"]==cls and t["per_path_cap_mbps"]==rate]
                        x.append(rate*3);y.append(stat(t[metric] for t in subset)["mean"])
                    ax.plot(x,y,marker="o",label=f"Class {cls}")
                ax.set_title(f"{transport.upper()} priority {state.upper()}");ax.grid(alpha=.25)
                if log: ax.set_yscale("log")
        for ax in axes[-1]: ax.set_xlabel("Aggregate configured capacity (Mbps)")
        for ax in axes[:,0]: ax.set_ylabel(ylabel)
        axes[0,-1].legend();save_figure(fig,name)
    for metric,ylabel,name in (("service_success_rate","Success rate","07_rpc_success"),
                                ("service_mean_ms","Response time (ms)","08_rpc_latency")):
        fig,axes=plt.subplots(1,3,figsize=(14,4),sharey=True)
        for ax,transport in zip(axes,("mptcp","mpquic","mixed")):
            for state,style in (("off","--"),("on","-")):
                for key,label in ((metric,"Service"),
                                  ("action_success_rate" if metric.endswith("success_rate") else "goal_accept_mean_ms","Action"),
                                  ("cancel_success_rate" if metric.endswith("success_rate") else "cancel_mean_ms","Cancel")):
                    x=[];y=[]
                    for rate in (1.5,2.5,4,6,10):
                        subset=[r for r in rows if r["experiment"]==2 and r["transport"]==transport and r["priority"]==state and r["per_path_cap_mbps"]==rate]
                        x.append(rate*3);y.append(stat(r[key] for r in subset)["mean"])
                    ax.plot(x,y,linestyle=style,marker="o",label=f"{label} {state}")
            ax.set_title(transport.upper());ax.set_xlabel("Aggregate configured capacity (Mbps)");ax.grid(alpha=.25)
        axes[0].set_ylabel(ylabel);axes[-1].legend(fontsize=8);save_figure(fig,name)
    fig,axes=plt.subplots(1,2,figsize=(11,4))
    methods=[]
    for r in rows:
        label=("Direct "+r["direct_path"] if r["transport"]=="direct" else r["transport"].upper()+(" "+r["priority"] if r["experiment"]==2 else ""))
        if label not in methods: methods.append(label)
    cpu=[stat((r.get("client_cpu_percent") or 0)+(r.get("server_cpu_percent") or 0) for r in rows if
              ("Direct "+r["direct_path"] if r["transport"]=="direct" else r["transport"].upper()+(" "+r["priority"] if r["experiment"]==2 else ""))==label)["mean"] for label in methods]
    rss=[stat(r["combined_max_rss_mib"] for r in rows if
              ("Direct "+r["direct_path"] if r["transport"]=="direct" else r["transport"].upper()+(" "+r["priority"] if r["experiment"]==2 else ""))==label)["mean"] for label in methods]
    axes[0].bar(np.arange(len(methods)),cpu);axes[0].set_ylabel("CPU (% of one core, both PCs)")
    axes[1].bar(np.arange(len(methods)),rss);axes[1].set_ylabel("Peak RSS (MiB, both PCs)")
    for ax in axes: ax.set_xticks(np.arange(len(methods)),methods,rotation=35,ha="right");ax.grid(axis="y",alpha=.25)
    save_figure(fig,"09_resources")


def preflight_rows(preflight):
    output=[]
    for path in ("wifi1","wifi2","rajant"):
        runs=[x["server"] for x in preflight.get("capacities",[]) if x["path"]==path]
        ping=next((x for x in preflight.get("pings",[]) if x["path"]==path),{})
        throughput=stat(x.get("throughput_mbps") for x in runs)
        output.append({"path":path,"capacity_trials":throughput["n"],"capacity_mean_mbps":throughput["mean"],
                       "capacity_stdev_mbps":throughput["stdev"],"capacity_min_mbps":throughput["min"],"capacity_max_mbps":throughput["max"],
                       "rtt_mean_ms":ping.get("rtt_ms",{}).get("mean"),"rtt_stdev_ms":ping.get("rtt_ms",{}).get("stdev"),
                       "packet_loss_percent":ping.get("loss_percent")})
    return output


def improvements(rows,topics):
    result=[]
    for load in (8,15,25,35):
        for multi in ("mptcp","mpquic"):
            target=stat(r["goodput_mbps"] for r in rows if r["experiment"]==1 and r["transport"]==multi and r["load_mbps"]==load)["mean"]
            for path in ("wifi1","wifi2","rajant"):
                base=stat(r["goodput_mbps"] for r in rows if r["experiment"]==1 and r["transport"]=="direct" and r["direct_path"]==path and r["load_mbps"]==load)["mean"]
                result.append({"experiment":1,"transport":multi,"baseline":"direct_"+path,"load_or_cap_mbps":load,
                               "metric":"goodput_mbps","baseline_mean":base,"candidate_mean":target,
                               "improvement_percent":((target/base)-1)*100 if base else None})
    for transport in ("mptcp","mpquic","mixed"):
        for rate in (10,6,4,2.5,1.5):
            for cls in ("1","2","3","4"):
                off=stat(t["delivery_rate"] for t in topics if t["transport"]==transport and t["priority"]=="off" and t["class"]==cls and t["per_path_cap_mbps"]==rate)["mean"]
                on=stat(t["delivery_rate"] for t in topics if t["transport"]==transport and t["priority"]=="on" and t["class"]==cls and t["per_path_cap_mbps"]==rate)["mean"]
                result.append({"experiment":2,"transport":transport,"baseline":"priority_off_class"+cls,"load_or_cap_mbps":rate,
                               "metric":"delivery_rate","baseline_mean":off,"candidate_mean":on,
                               "improvement_percent":((on/off)-1)*100 if off else None})
    return result


def make_bundle(status,rows,topics,aggregates,preflight,missing,improvement):
    corpus=load(OUT/"corpus/mst110cr-livox.cdrpack.json",{}); restoration=load(OUT/"restoration.json",{})
    configuration=load(OUT/"configs/manifest.json",{}); plan=load(OUT/"plan.json",{})
    lines=["rmw_multipath_cpp 長時間自動性能評価 — ChatGPT読込用報告書", "生成方式: 計測結果からの機械生成（外部AI/API不使用）", f"総合状態: {status}", "",
      "1. 実験目的", "MPTCP/MPQUICの3経路利用による実機由来ROS 2データの伝送改善と、帯域逼迫時の4段階優先制御を定量評価する。", "",
      "2. 使用ソフトウェア及びバージョン", "Ubuntu 22.04 / ROS 2 Humble / rmw_multipath_cpp schema v3 / Zenoh Class Guard v25 / OpenMPTCProuter 0.65 / MQVPN 0.19.2 XQUIC。", "",
      "3. 実験環境及びネットワーク構成", "Ubuntu PC 2台。Wi-Fi 1、Wi-Fi 2、Rajant Cardinalの3系統。192.168.11/24は同一L2ではなく到達不能だった。制御SSHは認証済みデータ経路を使うが、ROS負荷は建機PC上のpublisherから生成しSSHへ流さない。povoはUNSUPPORTED。", "",
      "4. 使用rosbag及びTopic一覧", json.dumps(corpus,ensure_ascii=False,indent=2), "",
      "5. 全実験パラメータ", "実験1: Direct TCP各1経路、MPTCP 3経路、MPQUIC 3経路。負荷8/15/25/35 Mbps、建機側各経路egress 10 Mbps、各5反復。\n実験2: MPTCP/MPQUIC/混在、priority ON/OFF、建機側各経路egress 10/6/4/2.5/1.5 Mbps。個別5反復、混在3反復。管制側USB Wi-Fiは復元不能なnoqueueのため安全ガードに従い整形しない。\n各試行warmup 10秒、計測60秒、cooldown 10秒。乱数seed="+str(plan.get("seed"))+"。", json.dumps(configuration,ensure_ascii=False,indent=2), "",
      "6. 事前計測結果", json.dumps(preflight_rows(preflight),ensure_ascii=False,indent=2), "",
      "7. 全試行の結果", f"計画{len(plan.get('trials',[]))}、完了{len(rows)}、未完了{len(missing)}。全行は末尾CSV。", "",
      "8. 統計処理結果", "条件ごとに平均、中央値、標準偏差、最小、最大、Student-t 95%信頼区間を算出。", json.dumps(aggregates,ensure_ascii=False,indent=2), "",
      "9. 通信方式ごとの改善率", json.dumps([x for x in improvement if x['experiment']==1],ensure_ascii=False,indent=2), "",
      "10. 優先度ごとの通信品質の変化", json.dumps([x for x in improvement if x['experiment']==2],ensure_ascii=False,indent=2), "",
      "11. 各物理経路の使用状況", "all_trials.csvのwifi1/wifi2/rajant_tx_share及び04_exp1_path_shareを参照。値は物理NIC byte差分で、ROS payloadへの厳密な帰属ではない。", "",
      "12. 異常値及び失敗した実験", "未完了ID: "+json.dumps(missing,ensure_ascii=False), "実行FAIL行は末尾CSVのexecution_statusを参照。異常値を除外していない。", "",
      "13. 実験結果から直接主張できる内容", "5反復（混在3反復）の当該2台・当該3経路・当該設定におけるGoodput、受信率、片方向遅延、RPC成功率の差。一般的なプロトコル上限や他環境への外挿は行わない。", "",
      "14. 実験上の制約及び未検証事項", "NIC byteには同一データNICの背景通信を含む。片方向遅延は両PCのNTP同期/RMS offset 2 ms以下を条件とする。混在はClass 1/2=MPTCP、Class 3/4=MPQUIC。Actionの通常GoalはClass 2、独立Cancel probeはClass 1。", "",
      "15. 実験の再現方法", "sudo systemctl start rmw-long-evaluation.service。plan.jsonのseedとconfigs/を使用し、DONEのある試行は再利用する。", "",
      "16. 実験環境の復元結果", json.dumps(restoration,ensure_ascii=False,indent=2), "",
      "17. 全試行の機械可読CSV", (OUT/"all_trials.csv").read_text()]
    (OUT/"CHATGPT_EXPERIMENT_REVIEW_BUNDLE.txt").write_text("\n".join(lines)+"\n")


plan_doc=load(OUT/"plan.json",{"trials":[]});PLAN=plan_doc["trials"]
TRIAL_ROWS,TOPIC_ROWS,MISSING=flatten(PLAN)
write_csv(OUT/"all_trials.csv",TRIAL_ROWS);write_csv(OUT/"topic_trials.csv",TOPIC_ROWS)
trial_aggregate=aggregate(TRIAL_ROWS,["experiment","transport","direct_path","priority","load_mbps","per_path_cap_mbps"],
    ["offered_mbps","goodput_mbps","delivery_rate","service_success_rate","service_mean_ms","action_success_rate","goal_accept_mean_ms","cancel_success_rate","cancel_mean_ms","client_cpu_percent","server_cpu_percent","combined_max_rss_mib"])
topic_aggregate=aggregate(TOPIC_ROWS,["experiment","transport","direct_path","priority","load_mbps","per_path_cap_mbps","class","topic"],
    ["goodput_mbps","delivery_rate","latency_mean_ms","latency_p95_ms","latency_p99_ms","max_receive_gap_ms"])
write_csv(OUT/"aggregate_trials.csv",trial_aggregate);write_csv(OUT/"aggregate_topics.csv",topic_aggregate)
preflight=load(OUT/"preflight/report.json",{});write_csv(OUT/"preflight_paths.csv",preflight_rows(preflight))
improvement=improvements(TRIAL_ROWS,TOPIC_ROWS);write_csv(OUT/"improvements.csv",improvement)
status="PASS" if PLAN and not MISSING and all(x["execution_status"]=="PASS" for x in TRIAL_ROWS) else ("PARTIAL" if TRIAL_ROWS else "FAIL")
summary={"schema_version":1,"status":status,"planned_trials":len(PLAN),"completed_trials":len(TRIAL_ROWS),"missing_trials":MISSING,
         "execution_failures":[x["trial_id"] for x in TRIAL_ROWS if x["execution_status"]!="PASS"],
         "preflight":preflight_rows(preflight),"trial_aggregates":trial_aggregate,"topic_aggregates":topic_aggregate,"improvements":improvement,
         "restoration":load(OUT/"restoration.json",{})}
(OUT/"summary.json").write_text(json.dumps(summary,indent=2)+"\n")
FIG.mkdir(exist_ok=True)
if TRIAL_ROWS: plot_exp1(TRIAL_ROWS);plot_exp2(TRIAL_ROWS)
make_bundle(status,TRIAL_ROWS,TOPIC_ROWS,{"trial":trial_aggregate,"topic":topic_aggregate},preflight,MISSING,improvement)
with (OUT/"SHA256SUMS").open("w") as stream:
    for path in sorted(p for p in OUT.rglob("*") if p.is_file() and p.name!="SHA256SUMS"):
        digest=hashlib.sha256(path.read_bytes()).hexdigest();stream.write(f"{digest}  {path.relative_to(OUT)}\n")
print(json.dumps({"status":status,"planned":len(PLAN),"completed":len(TRIAL_ROWS),"missing":len(MISSING),"figures":len(list(FIG.glob('*')))},indent=2))
