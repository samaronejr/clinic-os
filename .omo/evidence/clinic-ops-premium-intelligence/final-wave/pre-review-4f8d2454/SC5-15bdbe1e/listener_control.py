"""Remove the inherited workload listener only; all ordinary teardown remains real."""
import ast,json,os
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
import pytest
from ops.testing.kill_domain_client import Process
NODE='tests/browser/test_browser_server_controller.py::test_controller_keeps_port_bound_through_gunicorn_handoff'
state={}
def pytest_collection_finish(session):
    assert [i.nodeid for i in session.items]==[NODE]
@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    original=Process.start
    def drop_only_listener(self,plan):
        assert tuple(plan.argv)[:1]==('/usr/bin/cat',) and len(plan.pass_fds)==2
        # The original fixture already verified the fd:// binding. Keep its
        # real blocked workload and pipe; omit only the inherited listener.
        _,barrier=plan.pass_fds;state['omitted_listener_only']=True
        return original(self,replace(plan,pass_fds=(barrier,)))
    with patch.object(Process,'start',drop_only_listener):yield
@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item,call):
    rep=yield
    if rep.when=='call':
        frames=[(str(tb.path),tb.name) for tb in call.excinfo.traceback] if call.excinfo else []
        state['competing_bind_succeeded']=bool((str(item.path),'ready') in frames and call.excinfo.type.__name__=='Failed' and 'DID NOT RAISE' in str(call.excinfo.value))
        state['outcome']=rep.outcome
    return rep
def pytest_sessionfinish(session,exitstatus):
    with Path(os.environ['SC5_PHASES']).with_name('listener.json').open('x') as out:
        json.dump(dict(sha=os.environ['R4I_SHA'],run_id=os.environ['INVOCATION_ID'],exit=int(exitstatus),**state),out,sort_keys=True)
