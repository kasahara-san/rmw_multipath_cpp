import pytest
from native_observation import active_client,same_client


def client(endpoint,age):
    return dict(endpoint=endpoint,connected_sec=age,paths=[dict(state_label='active')]*2)


def test_old_server_records_are_not_counted_as_one_live_client():
    old=client('old',1000);current=client('new',20)
    assert active_client(dict(clients=[old,current])) is current
    after=client('new',31)
    assert same_client(dict(clients=[old,after]),current,10) is after


def test_connection_age_reset_and_ambiguous_records_are_rejected():
    before=client('same',20)
    with pytest.raises(AssertionError):same_client(dict(clients=[client('same',3)]),before,10)
    with pytest.raises(AssertionError):same_client(dict(clients=[client('same',30),client('same',30)]),before,10)


def test_measurement_does_not_start_during_initial_connection_churn():
    with pytest.raises(AssertionError):active_client(dict(clients=[client('new',1)]))
