#!/usr/bin/env python3
"""Run real C++/Python/CLI/Action endpoints and assert native telemetry counts/RPCs."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile,sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'control'))
from multipath.telemetry import Telemetry

root=Path(__file__).resolve().parents[1];out=root/'evidence/telemetry-native';out.mkdir(parents=True,exist_ok=True)
with tempfile.TemporaryDirectory(prefix='multipath-stats-') as directory:
    collector=Telemetry(out,Path(directory)/'collector.sock');collector.start()
    os.environ['RMW_MULTIPATH_TELEMETRY_SOCKET']=str(collector.path)
    spec=importlib.util.spec_from_file_location('native_smoke',root/'tests/smoke_rmw.py')
    smoke=importlib.util.module_from_spec(spec);spec.loader.exec_module(smoke);smoke.OUT=out/'smoke'
    code=smoke.main()
    policy=dict(rules=[dict(kind='action',name='/multipath_test/fibonacci',**{'from':'a','to':'b','class':'commands'})])
    snapshot=collector.snapshot(policy)
    streams=snapshot['delivery_statistics']['communications']
    actions=snapshot['action_statistics']['actions']
    assert code==0, 'native smoke failed'
    chatter=next(s for s in streams if s['name']=='/chatter')
    assert chatter['rx_bytes']>0 and chatter['tx_bytes']>0
    action=next(a for a in actions if a['name']=='/multipath_test/fibonacci')
    for operation in ('send_goal','cancel_goal','get_result'):
        assert action['operations'][operation]['responses']>0,operation
        assert action['operations'][operation]['latency_ms']['mean']>=0
    assert not snapshot['action_statistics']['telemetry_incomplete']
    collector.event('test_complete',dict(status='PASS'))
    collector.close()
    reopened=Telemetry(out,Path(directory)/'collector.sock')
    persisted=reopened.snapshot(policy)
    assert any(row['event']=='test_complete' for row in persisted['history'])
    reopened.close()
    (out/'report.json').write_text(json.dumps(dict(status='PASS',scope='Actual native RMW serialized payload and client request-to-taken-response. Includes local traffic; not WAN bytes.',snapshot=snapshot,persistent_history=True),indent=2)+'\n')
print('Native telemetry, all three Action RPC counters/latencies, and SQLite persistence: PASS')
