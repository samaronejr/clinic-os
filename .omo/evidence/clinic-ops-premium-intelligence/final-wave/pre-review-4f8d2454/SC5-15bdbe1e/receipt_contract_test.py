"""Exercise the real receipt checker on an isolated, synthetic ledger; never run product tests."""
import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import receipt_chain as rc


def write(path, value):
    path.write_text(value if isinstance(value, str) else json.dumps(value))


def refused(op, needle):
    try:
        op()
    except rc.ReceiptError as error:
        assert needle in str(error), (needle, str(error))
    else:
        raise AssertionError("accepted incomplete evidence: " + needle)


def run(root):
    sha, tree = "a" * 40, "b" * 40
    order = "reference positive listener parent decision mutations recorder canary-first canary-last static isolation origin sc5".split()
    assert list(rc.GATES) == order
    write(root / "freeze.json", {"sha": sha, "tree": tree})
    ids = {}
    for i, g in enumerate(order, 1):
        rid = f"{i:032x}"
        ids[g] = rid
        d = root / ("gate-" + g)
        d.mkdir()
        write(d / "run-id", rid + "\n")
        write(d / "tree", tree + "\n")
        write(d / "host.json", {"sha": sha, "tree": tree, "run_id": rid, "delegated": True,
                                "unit": f"cpi-kek-r4i-roles-{g}-{sha[:8]}.service"})
        for n in rc.ARTIFACTS[g]:
            write(d / n, "{}\n")
        for n in rc.ROOT_ARTIFACTS.get(g, ()):
            write(root / n, "{}\n")
        if g in rc.PYTEST:
            write(d / "pytest.exit", str(rc.PYTEST[g]) + "\n")
            write(d / "phases.json", "{}\n")
            write(d / "junit.xml", "<testsuites/>\n")
        write(d / "log", f"R4I GATE {g} PASSED {sha}\n")
        write(d / "exit", "0\n")
    write(root / "full.started", ids["sc5"] + "\n")
    # Stale controller defaults must not have any bearing on the returned status.
    write(root / "chain.exit", "0\n")
    write(root / "manager.json", {"Result": "success", "ExecMainStatus": 0, "LoadState": "not-found"})
    cli = lambda *a: rc.main([a[0], str(root), *a[1:]])
    expected = {"sha": sha, "tree": tree, "schema": 1, "verdict": "PASS", "receipts": ids}
    assert cli("all") == expected
    refused(lambda: cli("sealed"), "chain-PASS.json")
    sc5 = root / "gate-sc5"
    (sc5 / "exit").rename(sc5 / "exit.pending")
    assert cli("finishing", "sc5") == expected
    refused(lambda: cli("all"), "gate-sc5/exit")
    (sc5 / "exit.pending").rename(sc5 / "exit")
    (root / "chain-pass.pending").rename(root / "chain-PASS.json")
    assert cli("sealed") == expected
    for g in order:
        d = root / ("gate-" + g)
        original = d / "exit"
        original.rename(d / "withheld")
        refused(lambda: cli("sealed"), str(original))
        (d / "withheld").rename(original)
        log = d / "log"
        log.rename(d / "original.log")
        write(log, "Result=success\nExecMainStatus=0\n")
        refused(lambda: cli("sealed"), g + " missing or duplicate PASS")
        (d / "original.log").replace(log)
    d = root / "gate-positive"
    host = d / "host.json"
    good = host.read_bytes()
    wrong = json.loads(good)
    wrong["sha"] = "0" * 40
    write(host, wrong)
    refused(lambda: cli("sealed"), "positive host identity")
    host.write_bytes(good)
    (d / "phases.json").rename(d / "withheld")
    refused(lambda: cli("before", "listener"), "gate-positive/phases.json")
    (d / "withheld").rename(d / "phases.json")
    p = root / "gate-recorder" / "pytest.exit"
    write(p, "0\n")
    refused(lambda: cli("all"), "recorder pytest exit")
    write(p, "1\n")
    rid = (d / "run-id")
    saved = rid.stat().st_mtime_ns
    prior = (root / "gate-reference" / "exit").stat().st_mtime_ns
    os.utime(rid, ns=(prior - 1, prior - 1))
    refused(lambda: cli("sealed"), "positive out-of-order")
    os.utime(rid, ns=(saved, saved))
    assert cli("sealed") == expected
    for gate, name in (("decision", "long-negative.json"), ("sc5", "socket-base.json"),
                       ("sc5", "socket-retired.json"), ("sc5", "id-equality.json")):
        evidence = root / ("gate-" + gate) / name
        hold = evidence.with_name(name + ".withheld")
        evidence.rename(hold)
        refused(lambda: cli("sealed"), str(evidence))
        hold.rename(evidence)
    assert cli("sealed") == expected
    return {"missing_gate_exits_refused": 13, "missing_pass_lines_refused": 13,
            "missing_socket_or_equality_receipts_refused": 4,
            "wrong_sha_refused": True, "missing_pytest_phases_refused": True,
            "wrong_recorder_polarity_refused": True, "out_of_order_refused": True,
            "manager_success_and_stale_seal_ignored": True, "complete_fixture_passed": True}


if __name__ == "__main__":
    if not __debug__:
        sys.exit("assertions required")
    scratch = Path(sys.argv[1])
    scratch.mkdir(mode=0o700)  # Exclusive: do not touch an existing fixture or release.
    try:
        result = run(scratch)
    finally:
        shutil.rmtree(scratch)
    print(json.dumps(result, sort_keys=True))
