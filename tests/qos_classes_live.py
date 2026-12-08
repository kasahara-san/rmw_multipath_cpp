#!/usr/bin/env python3
"""Kernel CAKE eight tins + independent port policing for same-DSCP classes."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'control'))


def child():
    from multipath.qos import apply_plan
    state=Path(tempfile.mkdtemp(prefix='qos-classes-',dir='/run'))/'qos.json'
    plan=dict(schema_version=1,role='control',interfaces=['qos_a'],
              cake_interfaces=['qos_a'],priority_control=True,diffserv='diffserv8',
              bandwidth_mbps=50,classes=[
        dict(id='one',port=28001,dscp=46,bandwidth_limit_mbps=1),
        dict(id='two',port=28002,dscp=46,bandwidth_limit_mbps=2)])
    apply_plan(plan,state,[])
    # Real shared actions are bound to TCP/UDP, both address families and
    # source/destination selectors. The same port has one aggregate cap.
    rows=json.loads(subprocess.check_output(['tc','-j','-s','filter','show',
                                            'dev','qos_a','egress']))
    actions=[a for r in rows for a in r.get('options',{}).get('actions',[])]
    assert {a['index'] for a in actions}=={63000,63001},rows
    qdiscs=json.loads(subprocess.check_output(['tc','-j','-s','qdisc','show','dev','qos_a']))
    cake=next(q for q in qdiscs if q['kind']=='cake')
    assert cake['options']['diffserv']=='diffserv8',cake
    assert len(cake['tins'])==8,cake
    # Exercise both classes in the real kernel, then inspect actual drops.
    import socket,time
    s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
    s.setsockopt(socket.IPPROTO_IP,socket.IP_TOS,46<<2)
    payload=b'kernel-qos-'*100
    started=time.monotonic()
    sent={28001:0,28002:0}
    while time.monotonic()-started<2:
        for port in sent:
            s.sendto(payload,('192.0.2.2',port));sent[port]+=len(payload)
    for dscp in (46,16,18,34,0,10,1):
        s.setsockopt(socket.IPPROTO_IP,socket.IP_TOS,dscp<<2)
        for _ in range(10):s.sendto(payload,('192.0.2.2',29000))
        time.sleep(.03)
    time.sleep(.2)
    qdiscs=json.loads(subprocess.check_output(['tc','-j','-s','qdisc','show','dev','qos_a']))
    cake=next(q for q in qdiscs if q['kind']=='cake')
    assert all(t['sent_bytes']>0 for t in cake['tins'][:7]),cake
    rows=json.loads(subprocess.check_output(['tc','-j','-s','actions','ls','action','police']))
    actions=[a for r in rows for a in r.get('actions',[])]
    assert all(a.get('stats',{}).get('drops',0)>0 for a in actions),actions
    result=dict(status='PASS',scope='Real Linux CAKE and tc police actions in an '
                'isolated namespace. Same DSCP with distinct TCP/UDP class ports; '
                'actual drops, not a WAN latency benchmark.',tins=cake['tins'],
                actions=actions,offered_bytes=sent)
    print(json.dumps(result))


def main():
    if '--child' in sys.argv:return child()
    if os.geteuid():raise RuntimeError('network-only root test')
    out=ROOT/'evidence/qos-eight-tins-class-ports';out.mkdir(parents=True,exist_ok=True)
    namespace='mpqos'+str(os.getpid());other=namespace+'b';result={'status':'FAIL'}
    def run(argv):return subprocess.run(argv,check=True,capture_output=True,text=True,timeout=15)
    try:
        run(['ip','netns','add',namespace])
        run(['ip','netns','add',other])
        def ns(argv):return ['ip','netns','exec',namespace,*argv]
        run(ns(['ip','link','add','qos_a','type','veth','peer','name','qos_b']))
        run(ns(['ip','link','set','qos_b','netns',other]))
        for dev,address in [('qos_a','192.0.2.1/24'),('qos_b','192.0.2.2/24')]:
            endpoint=namespace if dev=='qos_a' else other
            run(['ip','netns','exec',endpoint,'ip','address','add',address,'dev',dev])
            run(['ip','netns','exec',endpoint,'ip','link','set',dev,'up'])
        result=json.loads(run(ns([sys.executable,str(Path(__file__).resolve()),'--child'])).stdout)
    except subprocess.CalledProcessError as e:
        result['error']=e.stderr or e.stdout or str(e)
    finally:
        for name in (namespace,other):subprocess.run(['ip','netns','del',name],capture_output=True)
    (out/'report.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result))
    return result['status']!='PASS'


if __name__=='__main__':raise SystemExit(main())
