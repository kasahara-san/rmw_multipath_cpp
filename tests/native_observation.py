"""Match one native connection across observations without counting old entries.

The MQVPN server may retain older connection records after reconnecting. A
fresh API read does not make every listed record the current data path.
Actual application/per-path byte assertions remain the caller's responsibility.
"""


def active_client(value, minimum_paths=2):
    candidates=[c for c in value['clients'] if sum(
        p['state_label']=='active' for p in c['paths'])>=minimum_paths]
    assert candidates,'no native connection has the required active paths'
    current=min(candidates,key=lambda c:c['connected_sec'])
    assert current['connected_sec']>=5,'wait for a stable connection before measuring its lifetime'
    return current


def same_client(value, before, elapsed):
    candidates=[c for c in value['clients'] if c['endpoint']==before['endpoint'] and
                abs((c['connected_sec']-before['connected_sec'])-elapsed)<=3]
    assert len(candidates)==1,'native connection identity/age changed or is ambiguous'
    return candidates[0]
