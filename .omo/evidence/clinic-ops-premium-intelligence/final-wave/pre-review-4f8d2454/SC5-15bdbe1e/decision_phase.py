"""Attribute the intended mutation to the actual call-phase traceback in memory."""
import json,os
from pathlib import Path
import pytest
from decision_faults import CASES
@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item,call):
    report=yield
    if call.when=='call':
        arm=os.environ['R4I_DECISION_PROBE'];file,old,new,node,frame,token=CASES[arm]
        assert item.nodeid==node
        trace=[] if call.excinfo is None else [(t.name,str(t.path)) for t in call.excinfo.traceback]
        detail='' if call.excinfo is None else str(report.longrepr)
        expected=bool(report.failed and call.excinfo and any(name==frame for name,path in trace) and token in detail)
        with (Path(os.environ['R4I_DECISION_DIR'])/'attribution.json').open('x') as f:
            json.dump(dict(expected_failure=expected,frame=frame,assertion_token=token),f,sort_keys=True)
    return report
