"""Root ownership survives a partial nft installation without adopting others."""
import json
from pathlib import Path
import subprocess
import sys
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'control'))
from multipath import flow_qos


def test_reflection_reconcile_and_restart_keep_existing_flow_state(tmp_path,monkeypatch):
    monkeypatch.setattr(flow_qos,'root_file',lambda p,*a:Path(p))
    calls=[];installed=False
    def nft(*args,**kwargs):
        nonlocal installed
        calls.append(args)
        if args[0]=='-j' and not installed:raise subprocess.CalledProcessError(1,args)
        if args==('-f','-'):installed=True
        return '{}'
    q=flow_qos.ServerFlowQoS(tmp_path,lambda:123,nft,25000)
    assert q.reconcile()['packet_verification']=='UNMEASURED'
    assert json.loads(q.owner.read_text())['namespace']==123
    before=len(calls)
    flow_qos.ServerFlowQoS(tmp_path,lambda:123,nft,25000).reconcile()
    assert len(calls)==before+1
    with pytest.raises(PermissionError):
        flow_qos.ServerFlowQoS(tmp_path,lambda:124,nft,25000).reconcile()


def test_reflection_never_adopts_unrecorded_table(tmp_path):
    q=flow_qos.ServerFlowQoS(tmp_path,lambda:123,lambda *a,**k:'{}',25000)
    with pytest.raises(PermissionError):q.reconcile()


def test_native_rules_bound_tuple_state_and_preserve_marks(tmp_path):
    q=flow_qos.ServerFlowQoS(tmp_path,lambda:123,lambda *a,**k:'{}',25000)
    batch=q.batch()
    assert batch.count('add set ')==64
    assert batch.count(' update @')==64
    assert batch.count(' ip dscp set ')==64
    assert batch.count(' reset_tuple delete @')==64
    assert batch.index('jump reset_tuple')<batch.index(' update @')
    assert 'mark set' not in batch and 'ct mark' not in batch
    assert 'timeout 60s; size 4096' in batch
    assert 'tcp sport 25000' in batch and 'tcp dport 25000' in batch
