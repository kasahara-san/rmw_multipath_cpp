#!/usr/bin/env python3
"""Create CSV/JSON/PNG deliverables from the physical performance matrix."""
import csv
import json
import math
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np

ROOT=Path(__file__).resolve().parents[1]
BASE=ROOT/'evidence/performance-evaluation-20261207'
RAW=BASE/'raw';FIG=BASE/'figures';FIG.mkdir(parents=True,exist_ok=True)
MODES=['tcp_direct','quic_single','mptcp','mpquic']
LABELS={'tcp_direct':'Direct TCP (Wi-Fi 1)','quic_single':'Single QUIC (Wi-Fi 1)',
        'mptcp':'MPTCP (3 paths)','mpquic':'MPQUIC (3 paths)'}
CONDITIONS=['normal','congestion','degraded','outage']


def load(mode,condition): return json.loads((RAW/mode/condition/'report.json').read_text())


def ratio(a,b): return None if not b else (a/b-1)*100


def effective_gap(client):
    nonzero=[row['second'] for row in client['windows'] if row['bytes']]
    tail=max(0,(client['elapsed_seconds']-(max(nonzero)+1))*1000) if nonzero else client['elapsed_seconds']*1000
    return max(client.get('max_communication_gap_ms') or 0,tail),tail


rows=[];nic=[];path_metrics=[];series=[]
for mode in MODES:
    for condition in CONDITIONS:
        report=load(mode,condition);client=report['client'];server=report['server'];gap,tail=effective_gap(client)
        expected=max(1,round(50*client['elapsed_seconds']));delivery=min(1,client['received_messages']/expected)
        action=client['action_success_rate'];service=client['service_success_rate']
        if action==1 and service==1 and delivery>=.95: status='PASS'
        elif client['received_messages']<=1 and action==0 and service==0: status='FAIL'
        else: status='PARTIAL'
        rows.append(dict(mode=mode,label=LABELS[mode],condition=condition,status=status,
            configured_path_count=(3 if mode in ('mptcp','mpquic') else 1),
            offered_target_mbps=20,server_actual_offered_mbps=server['offered_mbps'],
            ros_goodput_mbps=client['goodput_mbps'],received_messages=client['received_messages'],
            expected_messages_at_50hz=expected,delivery_rate_vs_target=delivery,
            missing_vs_target=max(0,expected-client['received_messages']),
            observed_sequence_missing=client['missing_messages'],max_gap_ms=gap,tail_gap_lower_bound_ms=tail,
            service_success_rate=service,service_successes=client['service_successes'],service_timeouts=client['service_timeouts'],
            interarrival_mean_ms=client['interarrival_ms']['mean'],interarrival_median_ms=client['interarrival_ms']['median'],interarrival_p95_ms=client['interarrival_ms']['p95'],interarrival_max_ms=client['interarrival_ms']['max'],
            service_mean_ms=client['service_latency_ms']['mean'],service_median_ms=client['service_latency_ms']['median'],service_p95_ms=client['service_latency_ms']['p95'],service_max_ms=client['service_latency_ms']['max'],
            action_success_rate=action,goals_issued=client['goals_issued'],goals_succeeded=client['goals_succeeded'],
            goal_timeouts=client['goal_timeouts'],goal_failures=client['goals_failed'],
            goal_accept_mean_ms=client['goal_accept_latency_ms']['mean'],goal_accept_median_ms=client['goal_accept_latency_ms']['median'],goal_accept_p95_ms=client['goal_accept_latency_ms']['p95'],goal_accept_max_ms=client['goal_accept_latency_ms']['max'],
            action_total_mean_ms=client['action_total_latency_ms']['mean'],action_total_median_ms=client['action_total_latency_ms']['median'],action_total_p95_ms=client['action_total_latency_ms']['p95'],action_total_max_ms=client['action_total_latency_ms']['max'],
            feedback_interval_mean_ms=client['feedback_interval_ms']['mean'],feedback_interval_median_ms=client['feedback_interval_ms']['median'],feedback_interval_p95_ms=client['feedback_interval_ms']['p95'],feedback_interval_max_ms=client['feedback_interval_ms']['max'],
            cancel_mean_ms=client['cancel_latency_ms']['mean'],cancel_median_ms=client['cancel_latency_ms']['median'],cancel_p95_ms=client['cancel_latency_ms']['p95'],cancel_max_ms=client['cancel_latency_ms']['max'],
            client_cpu_percent_one_core=client['resources']['cpu_percent_one_core'],server_cpu_percent_one_core=server['resources']['cpu_percent_one_core'],
            combined_cpu_percent_one_core=client['resources']['cpu_percent_one_core']+server['resources']['cpu_percent_one_core'],
            combined_max_rss_mib=(client['resources']['max_rss_bytes']+server['resources']['max_rss_bytes'])/1048576,
            client_elapsed_seconds=client['elapsed_seconds']))
        # The harness appends a terminal partial bucket at exactly floor(elapsed)
        # on short runs. It has zero observation duration and is not a measured
        # one-second throughput sample.
        for sample in client['windows']:
            if sample['second'] < math.floor(client['elapsed_seconds']):
                series.append(dict(mode=mode,condition=condition,second=sample['second'],goodput_mbps=sample['goodput_mbps']))
        for site,values in report['nic_bytes'].items():
            for path,value in values.items():
                nic.append(dict(mode=mode,condition=condition,site=site,path=path,
                    interface=value['interface'],rx_bytes=value['rx_bytes'],tx_bytes=value['tx_bytes']))
                rtt=report['rtt_before'][path]
                path_metrics.append(dict(mode=mode,condition=condition,site=site,path=path,
                    interface=value['interface'],configured_selected=(not (mode=='quic_single' and path!='wifi1') and
                        not (mode=='tcp_direct' and path!='wifi1')),
                    rtt_ms_before=rtt['rtt_ms'],icmp_loss_percent_before=rtt['loss_percent'],
                    rx_bytes=value['rx_bytes'],tx_bytes=value['tx_bytes'],
                    rx_throughput_mbps=value['rx_bytes']*8/client['elapsed_seconds']/1e6,
                    tx_throughput_mbps=value['tx_bytes']*8/client['elapsed_seconds']/1e6))


def write_csv(path,data):
    with path.open('w',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=list(data[0]));writer.writeheader();writer.writerows(data)


write_csv(BASE/'summary.csv',rows);write_csv(BASE/'goodput-timeseries.csv',series);write_csv(BASE/'nic-bytes.csv',nic);write_csv(BASE/'path-metrics.csv',path_metrics)
lookup={(r['mode'],r['condition']):r for r in rows}
normal={m:lookup[m,'normal'] for m in MODES};outage={m:lookup[m,'outage'] for m in MODES}
improvements={
 'mptcp_vs_direct_normal_goodput_percent':ratio(normal['mptcp']['ros_goodput_mbps'],normal['tcp_direct']['ros_goodput_mbps']),
 'mpquic_vs_single_quic_normal_goodput_percent':ratio(normal['mpquic']['ros_goodput_mbps'],normal['quic_single']['ros_goodput_mbps']),
 'mptcp_vs_direct_outage_goodput_percent':ratio(outage['mptcp']['ros_goodput_mbps'],outage['tcp_direct']['ros_goodput_mbps']),
 'mpquic_vs_single_quic_outage_goodput_percent':ratio(outage['mpquic']['ros_goodput_mbps'],outage['quic_single']['ros_goodput_mbps']),
 'mptcp_vs_direct_outage_max_gap_reduction_percent':(1-outage['mptcp']['max_gap_ms']/outage['tcp_direct']['max_gap_ms'])*100,
 'mpquic_vs_single_quic_outage_max_gap_reduction_percent':(1-outage['mpquic']['max_gap_ms']/outage['quic_single']['max_gap_ms'])*100,
 'mptcp_vs_direct_normal_action_success_percentage_points':(normal['mptcp']['action_success_rate']-normal['tcp_direct']['action_success_rate'])*100,
 'mpquic_vs_single_quic_normal_action_success_percentage_points':(normal['mpquic']['action_success_rate']-normal['quic_single']['action_success_rate'])*100,
}
prior_paths=[
 {'protocol':'MPTCP','path':'wifi1','bytes':1411080,'metric':'DSS payload bytes','source':'prior same-day verified 16 MiB transfer'},
 {'protocol':'MPTCP','path':'wifi2','bytes':1733332,'metric':'DSS payload bytes','source':'prior same-day verified 16 MiB transfer'},
 {'protocol':'MPTCP','path':'rajant','bytes':38935080,'metric':'DSS payload bytes','source':'prior same-day verified 16 MiB transfer'},
 {'protocol':'MPQUIC','path':'wifi1','bytes':723230,'metric':'outer UDP bytes','source':'prior same-day 100 KiB/30 Hz capture'},
 {'protocol':'MPQUIC','path':'wifi2','bytes':923958,'metric':'outer UDP bytes','source':'prior same-day 100 KiB/30 Hz capture'},
 {'protocol':'MPQUIC','path':'rajant','bytes':4586903,'metric':'outer UDP bytes','source':'prior same-day 100 KiB/30 Hz capture'}]
write_csv(BASE/'verified-multipath-bytes.csv',prior_paths)
result={'schema_version':1,'status':'PARTIAL','classification_counts':{key:sum(r['status']==key for r in rows) for key in ('PASS','FAIL','PARTIAL')},
        'rows':rows,'improvements':improvements,
        'recovery':{'tcp_direct':'observed in first 1-second bucket after restore',
                    'quic_single':'not observed during at least 15 seconds after restore',
                    'mptcp':'continuous; no 1-second zero-goodput bucket',
                    'mpquic':'continuous; no 1-second zero-goodput bucket'},
        'resource_scope':'sum of sampled Router/OMR/MQVPN/test-process RSS and CPU on both PCs; Direct TCP includes its isolated evaluation Routers while the production stack remained active',
        'prior_path_byte_evidence':prior_paths}
if (BASE/'final-state.json').exists():
    final=json.loads((BASE/'final-state.json').read_text())
    result['final_restoration']={'status':final['status'],'netem_state_absent':final['netem_state_absent'],
        'evaluation_dropin_absent':final['evaluation_dropin_absent'],'router':final['router'],
        'backend':final['backend'],'post_restore_ros':final['post_restore_ros']}
(BASE/'summary.json').write_text(json.dumps(result,indent=2)+'\n')


def grouped(metric,title,ylabel,filename,percent=False,log=False):
    x=np.arange(len(MODES));width=.19;fig,ax=plt.subplots(figsize=(10,5))
    for index,condition in enumerate(CONDITIONS):
        values=[lookup[m,condition][metric] for m in MODES]
        values=[np.nan if v is None else v*(100 if percent else 1) for v in values]
        ax.bar(x+(index-1.5)*width,values,width,label=condition)
    ax.set_xticks(x, [LABELS[m] for m in MODES],rotation=12,ha='right');ax.set_ylabel(ylabel);ax.set_title(title);ax.legend();ax.grid(axis='y',alpha=.25)
    if log: ax.set_yscale('log')
    fig.tight_layout();fig.savefig(FIG/filename,dpi=160);plt.close(fig)


grouped('ros_goodput_mbps','ROS Reliable goodput (20 Mbps target)','Mbps','01-goodput.png')
grouped('action_success_rate','Action success rate','percent','02-action-success.png',percent=True)
grouped('goal_accept_median_ms','Goal acceptance latency (median)','ms','03-goal-accept.png',log=True)
grouped('cancel_median_ms','Cancel response latency (median)','ms','04-cancel.png',log=True)

fig,ax=plt.subplots(figsize=(10,5))
for mode in MODES:
    values=[s for s in series if s['mode']==mode and s['condition']=='outage']
    ax.plot([v['second'] for v in values],[v['goodput_mbps'] for v in values],marker='.',label=LABELS[mode])
ax.axvspan(8,20,color='red',alpha=.12,label='Wi-Fi 1 blocked');ax.set(xlabel='seconds',ylabel='Mbps',title='ROS goodput during Wi-Fi 1 outage');ax.legend();ax.grid(alpha=.25);fig.tight_layout();fig.savefig(FIG/'05-outage-timeseries.png',dpi=160);plt.close(fig)

fig,ax=plt.subplots(figsize=(9,5));values=[outage[m]['max_gap_ms'] for m in MODES]
ax.bar([LABELS[m] for m in MODES],values);ax.set_yscale('log');ax.set_ylabel('ms (includes conservative tail lower bound)');ax.set_title('Maximum communication gap during outage');ax.tick_params(axis='x',rotation=12);ax.grid(axis='y',alpha=.25);fig.tight_layout();fig.savefig(FIG/'06-max-gap.png',dpi=160);plt.close(fig)

fig,axes=plt.subplots(1,2,figsize=(11,5),sharey=False)
for ax,protocol in zip(axes,('MPTCP','MPQUIC')):
    values=[p for p in prior_paths if p['protocol']==protocol];ax.bar([p['path'] for p in values],[p['bytes'] for p in values]);ax.set_title(protocol+' verified path bytes');ax.set_ylabel(values[0]['metric']);ax.grid(axis='y',alpha=.25)
fig.suptitle('Prior same-day captures; backend totals are not directly comparable');fig.tight_layout();fig.savefig(FIG/'07-path-bytes.png',dpi=160);plt.close(fig)

fig,axes=plt.subplots(1,2,figsize=(11,5));x=np.arange(len(MODES))
axes[0].bar(x,[normal[m]['combined_cpu_percent_one_core'] for m in MODES]);axes[0].set_ylabel('% of one CPU core');axes[0].set_title('Normal-condition sampled CPU')
axes[1].bar(x,[normal[m]['combined_max_rss_mib'] for m in MODES]);axes[1].set_ylabel('MiB');axes[1].set_title('Normal-condition peak RSS')
for ax in axes: ax.set_xticks(x,[LABELS[m] for m in MODES],rotation=12,ha='right');ax.grid(axis='y',alpha=.25)
fig.tight_layout();fig.savefig(FIG/'08-resources.png',dpi=160);plt.close(fig)
print(json.dumps({'status':result['status'],'rows':len(rows),'figures':len(list(FIG.glob('*.png'))),'improvements':improvements},indent=2))
