"""Compare the actual wrapper receipts to the independent collection and original negatives."""
import collections
import hashlib
import json
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import selection,verify

PRODUCERS = {
    "test_browser_environment_is_closed_synthetic_and_claim_bound",
    "test_browser_rpc_receives_one_canonical_reserved_attestation",
    "test_browser_settings_import_uses_only_attested_app_runtime",
}
PS = "tests/browser/test_browser_settings.py::"
TMP = "/tmp/cpi-kek-r4i-roles-01a20d6b"
LONG = TMP + "/pytest-of-samarone/pytest-50"
FT = ("ops/testing/kek_pytest_basetemp.py","ops/testing/kek_release_pytest.py",
      "tests/infra/test_kek_pytest_basetemp.py")


def load(p):
    return json.loads(p.read_bytes(), object_pairs_hook=verify.unique_keys)


def put(p, obj):
    with p.open("x") as f:
        json.dump(obj, f, sort_keys=True)
        f.write("\n")


def independent_lengths(base, ids):
    prefix_counts = collections.Counter()
    stems = set()
    cases = set()
    for ident in ids:
        item = ident.rsplit("::", 1)[-1]
        stem = re.sub(r"\W", "_", item)[:30]
        prefix_counts[stem.lower()] += 1
        if ident.startswith(PS) and item.partition("[")[0] in PRODUCERS:
            stems.add(stem)
            cases.add(ident)
    assert len(stems) == 3 and len(cases) == 11
    lengths = [len(os.fsencode(f"{base}/{s}{prefix_counts[s.lower()]-1}/ledger-rpc.sock")) for s in stems]
    redis_size = len(os.fsencode(f"{TMP}/redis-ready-{'a'*32}/r"))
    return max(lengths), redis_size, cases


def polarity(sha, rid):
    return dict(sha=sha,run_id=rid,old_basetemp=LONG,old_bytes=108,refuse_at=104,boundary_103=103,
                refused_104=True,refused_108=True,full_started=False,pytest_started=False)


def negative(d):
    from ops.testing.isolation_common import IsolationError
    from ops.testing.kek_pytest_basetemp import socket_budget
    from ops.testing.kek_release_pytest import Gate
    sha, rid = os.environ["R4I_SHA"], os.environ["INVOCATION_ID"]
    assert d.name == "gate-decision" and not (d.parent / "full.started").exists()
    ref = d.parent / "gate-reference/reference.txt"
    ids = ref.read_text().splitlines()
    root = d / "socket-negative"
    root.mkdir(mode=0o700)
    data = root / "gate-sc5"
    data.mkdir(mode=0o700)
    gate = Gate(data, ref, sha, rid, True)
    short = Path("/") / ("é" + "x"*50) / "b"
    assert socket_budget(short, ids, Path(TMP)).longest == 103
    try:
        for base, length in ((Path(LONG),108),(short.parent.with_name(short.parent.name+"x")/"b",104)):
            try:
                gate.admit(base, Path(TMP))
            except IsolationError as err:
                assert str(err) == f"UNIX socket path is {length} bytes; refusing at 104"
            else:
                raise AssertionError("oversize preflight was admitted")
            assert not (root/"full.started").exists() and not list(data.iterdir())
    finally:
        data.rmdir()
        root.rmdir()
    put(d / "long-negative.json", polarity(sha,rid))


def check_one(base, retired, paths, ids, expected, sha, rid, exitcode):
    assert (base["sha"],base["run_id"],retired["sha"],retired["run_id"])==(sha,rid,sha,rid)
    assert re.fullmatch(r"/tmp/k"+rid[:8]+r"/p-[0-9a-f]{32}/b",base["base"])
    b,redis,cases=independent_lengths(base["base"],ids)
    assert (base["browser_bytes"],base["redis_bytes"],base["longest_bytes"])==(b,redis,max(b,redis))
    assert base["real_bind"] and max(b,redis)<base["refuse_at"]==104 and base["socket_cases"]==11
    assert retired["removed"] and retired["pytest_exit"]==exitcode
    if paths is not None:
        assert (paths["sha"],paths["run_id"],paths["pytest_exit"])==(sha,rid,0)
        assert set(paths["cases"])==cases==expected
        assert all(x["socket_at_teardown"] and 0<x["bytes"]<=b for x in paths["cases"].values())
        assert max(x["bytes"] for x in paths["cases"].values())==b
    return {"browser_bytes":b,"redis_bytes":redis,"longest_bytes":max(b,redis),"socket_cases":len(cases)}


def executed(d):
    r=d.parent; rid=(d/"run-id").read_text().strip(); sha=load(r/"freeze.json")["sha"]
    base,retired=load(d/"socket-base.json"),load(d/"socket-retired.json")
    ids=(r/"gate-reference/reference.txt").read_text().splitlines()
    expected=selection.parent_sets(r)[1]
    watched=d.name in ("gate-sc5","gate-positive")
    paths=load(d/"socket-paths.json") if watched else None
    check_one(base,retired,paths,ids,expected,sha,rid,int((d/"pytest.exit").read_text()))
    assert not os.path.lexists(Path(base["base"]).parent.parent)
    if d.name=="gate-sc5":
        assert (r/"full.started").read_text().strip()==rid
        assert (d/"host.json").stat().st_mtime_ns <= (d/"socket-base.json").stat().st_mtime_ns <= (r/"full.started").stat().st_mtime_ns <= (d/"interpreter.json").stat().st_mtime_ns


def equality(d):
    """Do not permit a PASS seal if native results differ from independent collection."""
    ids=(d.parent/"gate-reference/reference.txt").read_text().splitlines()
    phases=load(d/"phases.json")
    xml=(d/"junit.xml").read_bytes()
    suite,=ET.fromstring(xml)
    sha=load(d/"host.json")["sha"];rid=(d/"run-id").read_text().strip()
    assert ids==sorted(set(ids)) and len(ids)==16764 and set(phases)==set(ids)
    assert (suite.get("tests"),suite.get("failures"),suite.get("errors"),suite.get("skipped"))==("16764","0","0","0")
    assert suite.get("name")==f"sc5:{sha}:{rid}" and len(suite)==len(ids)
    assert collections.Counter(c.get("name") for c in suite)==collections.Counter(ids)
    for c in suite:
        n=c.get("name"); assert verify.ID.fullmatch(n) and not len(c)
        pp=phases[n]
        assert [z[:2] for z in pp]==[["setup","passed"],["call","passed"],["teardown","passed"]]
        duration=0.0
        for z in pp:
            assert len(z)==3 and type(z[2]) in (int,float) and math.isfinite(z[2]) and z[2]>=0
            duration+=z[2]
        assert f"{duration:.3f}"==c.get("time")
    put(d/"id-equality.json",dict(sha=sha,run_id=rid,ids=len(ids),missing=0,extra=0,duplicates=0,
         setup=16764,call=16764,teardown=16764,junit_sha256=hashlib.sha256(xml).hexdigest(),
         phases_sha256=hashlib.sha256((d/"phases.json").read_bytes()).hexdigest(),
         reference_sha256=hashlib.sha256((d.parent/"gate-reference/reference.txt").read_bytes()).hexdigest()))


if __name__=="__main__":
    {"old-long":negative,"executed":executed,"equality":equality}[sys.argv[1]](Path(sys.argv[2]))
