from pathlib import Path
import pytest
from multipath.policy import PolicyError,load,validate

ROOT=Path(__file__).resolve().parents[1]


def policy():return load(ROOT/'tests/fixtures/generic-loopback.yaml')


def test_mptcp_rejects_implicit_best_effort_relabeling():
    data=policy();data['mode']='mptcp'
    with pytest.raises(PolicyError,match='does not implement'):validate(data)
    data['allow_reliable_wan_for_best_effort']=True;validate(data)


@pytest.mark.parametrize('mutation',[lambda d:d['classes']['bulk'].update(port=27447),
    lambda d:d['rules'][0].update(name='/bad/**'),lambda d:d['rules'][2].update(**{'class':'bulk'}),
    lambda d:d['classes']['bulk'].update(maximum_frequency_hz=float('nan')),
    lambda d:d['rules'][0].update(timeout_ms='tomorrow'),lambda d:d['classes']['bulk'].update(queue_size=0)])

def test_invalid_or_unimplemented_settings_are_rejected(mutation):
    data=policy();mutation(data)
    with pytest.raises(PolicyError):validate(data)


@pytest.mark.parametrize('value',[0,99,60001,True,1.5])
def test_history_query_timeout_is_separate_and_bounded(value):
    data=policy();data['rmw']={'history_query_timeout_ms':value}
    with pytest.raises(PolicyError,match='history query timeout'):validate(data)


@pytest.mark.parametrize('value',[0,17,64,1024,True])
def test_queue_size_matches_actual_zenoh_sdk_bounds(value):
    data=policy();data['classes']['bulk']['queue_size']=value
    with pytest.raises(PolicyError,match='queue_size'):validate(data)


@pytest.mark.parametrize('settings',[{'default_query_priority':0},{'default_query_priority':8},{'service_timeout_ms':True},{'action_result_timeout_ms':3600001}])
def test_default_rpc_policy_rejects_invalid_values(settings):
    data=policy();data['rmw']=settings
    with pytest.raises(PolicyError):validate(data)

