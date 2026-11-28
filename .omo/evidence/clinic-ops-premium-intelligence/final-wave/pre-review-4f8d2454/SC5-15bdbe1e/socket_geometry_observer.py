"""Observe actual pytest tmp_paths for the 11 socket calls. Never change a test or a path."""
import json
import os
import stat
from pathlib import Path

from sc5_report import public_id

MODULE = "tests/browser/test_browser_settings.py"
SUBJECTS = {
    "test_browser_environment_is_closed_synthetic_and_claim_bound",
    "test_browser_rpc_receives_one_canonical_reserved_attestation",
    "test_browser_settings_import_uses_only_attested_app_runtime",
}
observed = {}


def pytest_runtest_teardown(item):
    module, _, test = item.nodeid.partition("::")
    if module != MODULE or test.partition("[")[0] not in SUBJECTS:
        return
    d = Path(os.environ["SC5_PHASES"]).parent
    pre = json.loads((d / "socket-base.json").read_bytes())
    base = Path(pre["base"])
    tmp = item.funcargs["tmp_path"]
    address = tmp / "ledger-rpc.sock"
    assert tmp.parent == base == Path(item.config.option.basetemp).resolve()
    assert tmp.resolve() == tmp and base.stat().st_uid == os.geteuid()
    assert stat.S_IMODE(base.stat().st_mode) == 0o700
    # Check the real path even if a payload call failed before binding. Its
    # outcome stays the test's own; no synthesized success or assertion retry.
    size = len(os.fsencode(address))
    assert size <= pre["browser_bytes"] <= pre["longest_bytes"] < pre["refuse_at"] == 104
    node = public_id(item.nodeid)
    assert node not in observed
    observed[node] = {"bytes": size, "socket_at_teardown": address.is_socket()}


def pytest_sessionfinish(session, exitstatus):
    dest = Path(os.environ["SC5_PHASES"]).parent / "socket-paths.json"
    with dest.open("x") as f:
        json.dump(dict(sha=os.environ["R4I_SHA"], run_id=os.environ["INVOCATION_ID"],
                       pytest_exit=int(exitstatus), cases=observed), f, sort_keys=True)
        f.write("\n")
