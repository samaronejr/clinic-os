"""Prove the exact release artifact inventory, native outcomes and final privacy seal."""

import hashlib
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from seal_counts import impacted_total

run, mode = Path(sys.argv[1]), sys.argv[2]
assert mode in ("create", "check")
base = run.parent.parent
g = run / "evidence"
release = run / "release"
sys.path.insert(0, str(release))
from ops.testing.ci_census_privacy import inspect_artifacts
from ops.testing.ci_pytest_serial import verify


def read(path):
    return json.loads(path.read_bytes())


def digest(data):
    return hashlib.sha256(data).hexdigest()


def public(raw):
    return "sha256-" + digest(raw.encode())


def file_hash(path):
    return digest(path.read_bytes())


def dependencies(paths):
    return {name: file_hash(run.parent / name) for name in paths}


sha = (g / "candidate.sha").read_text().strip()
tree = (g / "candidate.tree").read_text().strip()
invocation = (g / "qualify.invocation").read_text().strip()
assert invocation == (g / "native-started.invocation").read_text().strip()
if mode == "create":
    assert invocation == os.environ["INVOCATION_ID"]
assert subprocess.check_output(["git", "-C", release, "rev-parse", "HEAD", "HEAD^{tree}"]).decode().splitlines() == [sha, tree]
assert not subprocess.check_output(["git", "-C", release, "status", "--porcelain=v1", "--ignored", "--untracked-files=all", "--", ".", ":(exclude).venv"])

manifest = g / "pre-push.sha256"
verdict = g / "qualification-done.json"
inspect_artifacts(g)
expected = {
    "candidate.sha", "candidate.tree", "upgrade-base.sha", "qualify.invocation",
    "native-started.invocation", "host-admission.json",
    "static.exit", "migration.exit", "medium-entry.json", "medium-seal.json",
    "budget-before.json", "budget-after.json", "ai-reference-proof.json",
    "native-reference-proof.json",
}
for stage in ("before", "after"):
    expected.update(f"{stage}/{name}" for name in (
        "render.json", "posture.exit", "clinic.acl.txt", "clinic.guards.txt", "clinic.deployed.txt",
        "test_clinic.acl.txt", "test_clinic.guards.txt", "test_clinic.deployed.txt",
    ))
    assert (g / stage / "posture.exit").read_text().strip() == "0"
historic = g / "historical"
expected.update(f"historical/{name}" for name in (
    "catalog-mutations.json", "sql-audience.json", "sql-upgrade.json", "pin-mutant.json", "historical.exit"
))
assert (historic / "historical.exit").read_text().strip() == "0"
mutation = read(historic / "catalog-mutations.json")
upgrade = read(historic / "sql-upgrade.json")
audience = read(historic / "sql-audience.json")
pin = read(historic / "pin-mutant.json")
assert all(row["sha"] == sha for row in (mutation, upgrade, audience, pin))
ledger = read(base / "r8" / "wave-base" / "provenance" / "object-ledger.json")
assert set(mutation["removed_graph_keys"]) == {row["identity"] for row in ledger["clock_entries"]}
assert len(mutation["removed_graph_keys"]) == 126
assert set(mutation["opaque_removals"]) == set(
    read(base / "r8" / "wave-final" / "bootstrap" / "exact-schema.json")["opaque_pins"]
)
assert len(mutation["opaque_removals"]) == 4
assert mutation["dynamic_sql_executed"] is False
assert mutation["one_digit_principal_pin_line"] > 0 and mutation["source_boundary_line"] > 0
assert upgrade["preserved_authority_and_oid"] and upgrade["rolled_back"]
assert audience["original_accepted"] and audience["restored_accepted"] and pin["expected_red"]
assert upgrade["unknown_preimage_refused"] == audience["narrowed_policy_refused"] == "55000"
assert (g / "static.exit").read_text().strip() == (g / "migration.exit").read_text().strip() == "0"

native_reference = read(g / "native-reference-proof.json")
native_counts = {p: native_reference[p] for p in ("memory", "broker")}
assert sum(native_counts.values()) == 15544
groups = {
    "query-before": 9, "ai": 1571, "native": sum(native_counts.values()), "clock": 304,
    "guard": 175, "query": 9, "repairs": 24, "finance": 16, "consent": 131, "principal_pin": 1,
}
old = base / "r9d-v5" / "final"
medium = read(g / "medium-entry.json")["identity"]
assert read(g / "medium-seal.json")["identity"] == medium
all_ids = {}
execution = {}
for name in (*groups, "impacted"):
    root = g / name
    source = dict(commit=sha, tree=tree, ignored_status_bytes=0)
    selector = (run.parent / "impacted.args" if name == "impacted" else
                old / (("query" if name == "query-before" else name) + ".args"))
    phase_counts = verify(root, file_hash(selector), source=source)
    if name == "impacted":
        groups[name] = impacted_total(g / "impacted-union.txt", phase_counts)
    elif name == "native":
        assert phase_counts == native_counts
    else:
        assert phase_counts == {"memory": groups[name], "broker": 0}
    assert (g / f"{name}.exit").read_text().strip() == "0"
    assert read(g / f"{name}-medium.json")["identity"] == medium
    expected.update(f"{name}-{stage}.{ext}" for stage, ext in (
        ("reference", "log"), ("memory", "log"), ("union", "txt"), ("medium", "json"),
    ))
    expected.add(f"{name}.exit")
    ref = read(root / "reference.json")
    all_ids[name] = set(ref["items"]["memory"] + ref["items"]["broker"])
    expected.update(f"{name}/{filename}" for filename in ("reference.json", "memory.json", "memory.xml"))
    if phase_counts["broker"]:
        expected.update(f"{name}/{filename}" for filename in ("broker.json", "broker.xml"))
    if name == "native":
        phase_rows = [read(root / (phase + ".json")) for phase in ("memory", "broker")]
        assert phase_rows[0]["pid"] != phase_rows[1]["pid"]
        execution[name] = {phase: {"pid": row["pid"], "passes": phase_counts[phase]}
                           for phase, row in zip(("memory", "broker"), phase_rows, strict=True)}

assert all(ids <= all_ids["native"] for ids in all_ids.values())
assert all_ids["query-before"] == all_ids["query"]
clock_ids = {node.rsplit("::sha256-", 1)[1] for node in all_ids["clock"]}
clock_reference = old / "prior-clock-nodes.json"
assert file_hash(clock_reference) == "c8f4065615296697632abc07dee1844eaaa1c3386fc4de79262e53c22bf63721"
prior_clock = set(read(clock_reference))
removed_clock = "836fa3877cc94fec2b8dc500abbd4e8e5015edebe20383fb7d4c403b8b20b505"
assert removed_clock in prior_clock
assert clock_ids == prior_clock - {removed_clock}
for name in ("ai", "native"):
    proof = subprocess.check_output([sys.executable, "-BI", run.parent / "reference-proof.py", run, name])
    assert proof == (g / f"{name}-reference-proof.json").read_bytes()


def sweep(group):
    raw = "tests/ai/test_pending_route_sweep.py::test_every_resolver_leaf_omits_unaccepted_artifact"
    suite, = ET.parse(g / group / "memory.xml").iter("testsuite")
    testcase, = (row for row in suite.iter("testcase") if row.attrib["name"] == public(raw))
    prop, = (row.attrib["value"] for row in testcase.findall("properties/property")
             if row.attrib["name"] == "resolved_requests")
    observed = json.loads(prop)
    assert len(observed) >= 185 and all(v < 500 for v in observed.values())
    assert any(route.startswith("config.urls_realtime:") for route in observed)
    return set(observed)


assert sweep("ai") == sweep("native")
assert (g / "budget-before.json").read_bytes() == (g / "budget-after.json").read_bytes()
for stage in ("before", "after"):
    proof = subprocess.check_output([sys.executable, "-BI", run.parent / "budget-proof.py", run, stage])
    assert proof == (g / f"budget-{stage}.json").read_bytes()

row = dict(
    sha=sha, tree=tree, invocation=invocation, cohort_counts=groups, native_execution=execution,
    renders=read(g / "budget-before.json")["renders"],
    all_passed_once=True, privacy_verified=True,
    skipped_preflights=["reader", "storage-medium panel", "pilot", "browser suites"],
    launcher_sha256=dependencies([
        "qualify.sh", "dev-db.sh", "reference-proof.py", "medium-proof.py", "budget-proof.py",
        "historical.sh", "historical-proof.py", "impacted.args", "seal.py", "seal_counts.py",
        "deliver.sh", "deliver-after.sh", "append-claim.py",
    ]),
)
if mode == "create":
    assert not verdict.exists() and not manifest.exists()
    with verdict.open("x") as stream:
        stream.write(json.dumps(row, sort_keys=True) + "\n")
else:
    assert read(verdict) == row
expected.add(verdict.name)
actual = {str(path.relative_to(g)) for path in g.rglob("*") if path.is_file()}
assert actual - {manifest.name} == expected
inspect_artifacts(g)
checksums = "".join(f"{file_hash(g / item)}  {item}\n" for item in sorted(expected))
if mode == "create":
    with manifest.open("x") as stream:
        stream.write(checksums)
else:
    assert manifest.read_text() == checksums
inspect_artifacts(g)
print(f"F5 R9E SEALED {sha} {groups['native']}")
