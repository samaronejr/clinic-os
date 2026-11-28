"""Use a single guarded pytest interpreter with both sentinel statuses held."""
import hashlib,json,os,sys
from pathlib import Path
import pytest
from sc5_report import public_id
PURE=[
 'tests/billing/test_psp_adapter.py::test_sigkill_after_remote_effect_recovers_without_a_second_create',
 'tests/perf/test_resource_rig.py::test_producer_only_transports_results_and_counts_them',
]
_state={'visited':[]}
@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items):
    ids=[i.nodeid for i in items];assert len(ids)==len(set(ids)) and set(PURE)<=set(ids)
    order=os.environ['R4I_CANARY_ORDER'];assert order in ('proof-first','lane-first')
    others=sorted(set(ids)-set(PURE))
    assert others and all(n.startswith('tests/infra/') for n in others)
    wanted=PURE+others if order=='proof-first' else list(reversed(others))+list(reversed(PURE))
    indexed={i.nodeid:i for i in items};items[:]=[indexed[n] for n in wanted]
    _state.update(order=order,expected=list(map(public_id,wanted)))
@pytest.hookimpl(wrapper=True)
def pytest_runtestloop(session):
    # An unrelated live child and a held zombie exist for every case.
    from infra.owned_family_witness import foreign_children
    with foreign_children() as held:
        _state['process']=os.getpid();_state['live_and_zombie_before']=True
        try:result=yield
        finally:
            held.unchanged()
            _state['live_and_zombie_after']=True
    return result
def pytest_runtest_setup(item):
    assert os.getpid()==_state['process']
    _state['visited'].append(public_id(item.nodeid))
def pytest_sessionfinish(session,exitstatus):
    assert _state.get('expected')==_state['visited'] and _state.get('live_and_zombie_after')
    with Path(os.environ['R4I_CANARY_RECEIPT']).open('x') as out:
        json.dump(dict(order=_state['order'],nodes=_state['visited'],single_interpreter=True,
                       sentinels_verified_both=True,exit=int(exitstatus),sha=os.environ['R4I_SHA'],
                       run_id=os.environ['INVOCATION_ID']),out,sort_keys=True)
