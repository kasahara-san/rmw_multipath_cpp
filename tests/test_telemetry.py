import json
import os
import socket
import subprocess
import time
from pathlib import Path
import pytest
from multipath.telemetry import Telemetry


def event(**kw):
    return dict(v=1,instance='test:1',sequence=1,send_failures=0,monotonic=10.,
                kind='topic',name='/example',event='payload',direction='tx',bytes=100,messages=1,**kw)


def policy():
    return dict(rules=[dict(kind='action',name='/drive',**{'from':'a','to':'b','class':'P1'})])


def test_cumulative_recovers_loss_and_freshness(tmp_path):
    collector=Telemetry(tmp_path,tmp_path/'socket')
    collector.ingest(event(),100)
    update=event();update.update(sequence=3,bytes=300,messages=3)
    collector.ingest(update,101)
    first=collector.snapshot(dict(rules=[]),102)
    assert first['delivery_statistics']['communications'][0]['tx_bytes']==300
    assert first['delivery_statistics']['sources'][0]['sequence_gaps']==1
    assert collector.snapshot(dict(rules=[]),112)['status']=='STALE'
    rows=first['delivery_statistics']['communications'];assert rows[0]['tx_status']=='FRESH' and rows[0]['rx_status']=='UNKNOWN'
    collector.close()


def test_rpc_latency_timeout_late_and_persistent(tmp_path):
    collector=Telemetry(tmp_path,tmp_path/'socket')
    base=event();base.update(kind='service',name='/drive/_action/send_goal',client='c',request=1,timeout_ms=1000)
    base.update(event='request',sequence=1,monotonic=10)
    collector.ingest(base,100)
    base.update(event='response',sequence=2,monotonic=10.012)
    collector.ingest(base,100.012)
    base.update(event='request',sequence=3,request=2,monotonic=11)
    collector.ingest(base,101)
    value=collector.snapshot(policy(),103)['action_statistics']['actions'][0]['operations']['send_goal']
    assert value['requests']==2 and value['responses']==1 and value['timeouts']==1
    assert value['response_success_rate']==.5
    assert value['latency_ms']['mean']==pytest.approx(12)
    base.update(event='response',sequence=4,monotonic=13)
    collector.ingest(base,103)
    value=collector.snapshot(policy(),103)['action_statistics']['actions'][0]['operations']['send_goal']
    assert value['late_responses']==1 and value['timeouts']==0
    collector.close()
    reopened=Telemetry(tmp_path,tmp_path/'socket')
    assert len(reopened.snapshot(policy(),104)['action_statistics']['actions'])==1
    assert reopened.snapshot(policy(),114)['action_statistics']['actions'][0]['status']=='STALE'
    reopened.close()


def test_socket_credentials_and_native_code(tmp_path):
    # Compile and execute the real native instrumentation, not a synthetic packet sender.
    root=Path(__file__).resolve().parents[1]
    source=root/'ros2_ws/src/rmw_multipath_cpp'
    main=tmp_path/'main.cpp'
    main.write_text('''#include "native_telemetry.hpp"
namespace rmw_multipath_cpp::multipath {unsigned query_timeout(const std::string &) {return 1000;}}
int main() {using namespace rmw_multipath_cpp::multipath;
payload("topic","/actual","tx",64);payload("topic","/actual","tx",64);
rpc("/drive/_action/send_goal","client",1,"request",20);
rpc("/drive/_action/send_goal","client",1,"response",8);}
''')
    subprocess.run(['g++','-std=c++17','-I'+str(source),str(main),str(source/'native_telemetry.cpp'),str(source/'default_runtime.cpp'),'-o',str(tmp_path/'probe'),'-pthread'],check=True)
    collector=Telemetry(tmp_path,tmp_path/'socket');collector.start()
    subprocess.run([str(tmp_path/'probe')],env=dict(os.environ,RMW_MULTIPATH_TELEMETRY_SOCKET=str(collector.path)),check=True)
    deadline=time.monotonic()+3
    while time.monotonic()<deadline:
        result=collector.snapshot(policy())
        actions=result['action_statistics']['actions']
        if actions and actions[0]['operations']['send_goal']['responses']==1:break
        time.sleep(.02)
    assert result['delivery_statistics']['communications'][0]['tx_bytes']==128
    assert result['action_statistics']['actions'][0]['operations']['send_goal']['responses']==1
    collector.close()
