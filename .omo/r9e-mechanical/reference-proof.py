"""Check the approved collection delta without printing old case labels."""

import hashlib
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

run, scope = Path(sys.argv[1]), sys.argv[2]
base = run.parent.parent
prior = base / "r9d-ci-native-d" / "retained-private" / scope
live = run / "evidence" / scope / "reference.json"
reviewed = "6f2c186d06c37e35d80e529d47cb4c414c98bc4a"
reviewed_tree = "231139665bec2724f7fcf03f509ce18e62c5f3b3"
frozen_hash = {
    "ai": "e91646666ed1e9085944d209cad1e57a0d4cfe2cccdcef9549cb46a3aeff7856",
    "native": "fa5065706cd56e391a51084ca80e0ff85b38e91c643ac2433e54bddea658f41d",
}[scope]
order_file = "tests/orders/test_identity_matrix.py"
render_file = "tests/ai/security/test_rendering.py"
report_file = "tests/infra/test_ci_pytest_serial.py"
org_file = "tests/interop/test_org_export.py"
finalizer_file = "tests/interop/test_export_finalizer.py"
render_labels = ["script", "img-onerror", "svg-onload", "javascript-href", "corpus-portal-message-pt"]
renames = [
    (render_file, "test_safe_filter_negative_control_is_rejected_by_the_response_oracle", render_labels),
    (render_file, "test_xss_in_authorized_source_is_escaped_on_the_actual_http_surface",
     [f"{ui}-{case}" for ui in ("native", "htmx") for case in render_labels]),
]
added = []
retired = set()
if scope == "native":
    renames.append(
        (order_file, "test_dob_and_identifier_never_override_an_explicit_conflicting_factor",
         ["registered-id-and-dob", "exact-name-registered-id", "exact-name-other-id", "wrong-name", "no-dob"])
    )
    added.extend([
        f"{report_file}::test_artifact_gate_rejects_a_planted_identifier[{case}]"
        for case in ("junit", "log", "receipt", "unknown", "report-attribute", "raw-name")
    ])
    added.extend(f"{report_file}::{case}" for case in (
        "test_junit_rewrite_refuses_same_count_wrong_case",
        "test_reporter_keeps_red_without_identity_or_capture",
    ))
    added.extend(f"{finalizer_file}::{case}" for case in (
        "test_portable_trigger_partitions_every_protected_relation",
        "test_decision_predicates_keep_only_human_keys_across_all_seven_arms",
        "test_stale_pending_bytes_stay_denied_after_the_same_key_is_decided",
        "test_guard_migration_reverses_and_refuses_an_inflight_build",
    ))
    added.extend(f"{org_file}::{case}" for case in (
        "test_export_never_commits_ready_when_stored_part_bytes_drift",
        "test_legacy_nonempty_origin_refusal_matches_unknown_without_audit",
    ))
    rollback = "tests/interop/test_portable_export_rollback.py"
    added.extend(
        f"{rollback}::test_populated_portable_rollback_refuses_before_any_change[{case}]"
        for case in ("identity-direct", "identity-deeper", "export-direct", "export-deeper")
    )
    added.append(f"{rollback}::test_unused_portable_rollback_restores_only_the_previous_guard")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def public(raw):
    return f"{raw.split('::', 1)[0]}::sha256-{digest(raw.encode())}"


before_wire = (prior / "reference.json").read_bytes()
after_wire = live.read_bytes()
assert digest(before_wire) == frozen_hash
before, after = map(json.loads, (before_wire, after_wire))
assert before["source"] == dict(commit=reviewed, tree=reviewed_tree, ignored_status_bytes=0)
assert after["source"] == dict(
    commit=(run / "candidate.sha").read_text().strip(),
    tree=(run / "candidate.tree").read_text().strip(),
    ignored_status_bytes=0,
)
assert after["selectors_sha256"] == before["selectors_sha256"]
assert before["reports"] == after["reports"] == {}
assert before["exit"] == after["exit"] == 0
assert before["phase"] == after["phase"] == "reference"
assert after["items"]["broker"] == before["items"]["broker"]
memory = before["items"]["memory"]
if scope == "native":
    retired = {public('tests/scheduling/test_consent_clock_pins.py::test_removing_one_consent_clock_pin_is_detected[pg_catalog.split_part(text, text, integer)]')}
assert retired <= set(memory) and not retired & set(after["items"]["memory"])
want = after["items"]["memory"]
assert len(set(want)) == len(want)
suite, = ET.parse(prior / "memory.xml").iter("testsuite")
rows = list(suite.iter("testcase"))
assert len(memory) == len(rows) == int(suite.attrib["tests"])
mapping = {}
for file, function, labels in renames:
    selected = []
    for identity, row in zip(memory, rows, strict=True):
        if row.attrib.get("classname") != file.removesuffix(".py").replace("/", "."):
            continue
        name = row.attrib["name"]
        if name.partition("[")[0] == function:
            assert identity.startswith(file + "::sha256-")
            selected.append(identity)
    for old, label in zip(selected, labels, strict=True):
        new = public(f"{file}::{function}[{label}]")
        assert old != new and old not in mapping
        mapping[old] = new
assert len(mapping) == (15 if scope == "ai" else 20)
assert len(set(mapping.values())) == len(mapping)
assert not set(mapping.values()) & set(memory)
extra = set(map(public, added))
assert len(extra) == len(added) and not extra & set(memory)
assert [node for node in want if node not in extra] == [
    mapping.get(node, node) for node in memory if node not in retired
]
assert set(want) - set(memory) == extra | set(mapping.values())
assert len(want) == len(memory) - len(retired) + len(extra)
counts = {phase: len(nodes) for phase, nodes in after["items"].items()}
if scope == "native":
    assert sum(counts.values()) == 15544
print(json.dumps({
    "scope": scope,
    "old_reference_sha256": frozen_hash,
    "new_reference_sha256": digest(after_wire),
    "selector_sha256": after["selectors_sha256"],
    "relabeled": mapping,
    "added": sorted(extra),
    "retired": sorted(retired),
    **counts,
}, sort_keys=True))
