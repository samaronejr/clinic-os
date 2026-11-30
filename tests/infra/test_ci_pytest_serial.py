"""Exercise the opt-in census with actual pytest collection and phase reports."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from typing import TYPE_CHECKING, cast

import pytest
from apps.intake.demographics import CNS_LENGTH, CPF_LENGTH, normalize_identifier
from ops.testing import ci_pytest
from ops.testing import ci_pytest_serial as serial
from ops.testing.ci_census_privacy import (
    IDENTIFIER_LENGTHS,
    PHASE_LINE,
    UNION_LINE,
    inspect_artifacts,
    inspect_census,
    rewrite_junit,
    verify_transcript,
)
from ops.testing.isolation_common import IsolationError, JsonValue, canonical_bytes

if TYPE_CHECKING:
    from pathlib import Path

SOURCE = """\
import pytest

@pytest.fixture
def real_redis():
    return object()

def test_memory():
    pass

@pytest.mark.release_real_broker
@pytest.mark.parametrize("value", [1, 2])
def test_marked(value):
    assert value

@pytest.mark.usefixtures("real_redis")
def test_fixture():
    pass
"""

# Same registered synthetic CPF as the R9f review and the patients create test.
REGISTERED_CPF = "52998224725"
CNS_CONTROL = "1" + "0" * (CNS_LENGTH - 1)


@pytest.fixture
def cases(tmp_path: Path) -> Path:
    tests = tmp_path / "tests"
    tests.mkdir()
    source = tests / "test_population.py"
    source.write_text(SOURCE, encoding="utf-8")
    return source


def _phase(cases: Path, phase: serial.Phase) -> serial.Census:
    observer = serial.Census(
        phase,
        None if phase == "reference" else _phase(cases, "reference").items,
    )
    args = ["-c", "/dev/null", "--rootdir", str(cases.parents[1])]
    args.extend(["-o", "markers=release_real_broker"])
    with serial._junit_memory() as raw:
        if phase == "reference":
            args.append("--collect-only")
        else:
            args.extend(("-o", "junit_family=xunit1", f"--junitxml={raw}"))
        result = pytest.main([*args, str(cases)], plugins=[observer])
        assert result == pytest.ExitCode.OK
        if phase != "reference":
            safe = rewrite_junit(raw, observer.raw_selected, observer.items[phase])
            (cases.parents[1] / f"{phase}.xml").write_bytes(safe)
    return observer


def _write(root: Path, observation: serial.Census, *, reports: object) -> None:
    (root / f"{observation.phase}.json").write_bytes(
        canonical_bytes(
            {
                "phase": observation.phase,
                "selectors_sha256": "test-selectors",
                "items": cast("JsonValue", observation.items),
                "reports": cast("JsonValue", reports),
                "pid": 123,
                "exit": 0,
                "source": {
                    "commit": "a" * 40,
                    "tree": "b" * 40,
                    "ignored_status_bytes": 0,
                },
            }
        )
    )


def test_real_collection_and_reports_cover_disjoint_populations(
    cases: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The synthetic child suite has neither Django fixtures nor browser tests.
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    reference = _phase(cases, "reference")
    memory = _phase(cases, "memory")
    broker = _phase(cases, "broker")
    assert not (memory.reports.keys() & broker.reports.keys())
    assert (memory.reports.keys() | broker.reports.keys()) == (
        set(reference.items["memory"]) | set(reference.items["broker"])
    )
    for phase in (reference, memory, broker):
        _write(cases.parents[1], phase, reports=phase.reports)
    evidence = cases.parents[1] / "evidence"
    evidence.mkdir()
    for name in (
        "reference.json",
        "memory.json",
        "memory.xml",
        "broker.json",
        "broker.xml",
    ):
        (cases.parents[1] / name).rename(evidence / name)
    assert serial.verify(evidence, "test-selectors") == {
        "memory": 1,
        "broker": 3,
    }
    # Exercise the real verify command on the same collected populations.
    monkeypatch.chdir(serial.REPOSITORY)
    source = {"commit": "a" * 40, "tree": "b" * 40, "ignored_status_bytes": 0}
    monkeypatch.setattr(serial, "_source", lambda: source)
    monkeypatch.setattr(serial, "_selectors", lambda _: ([], "test-selectors"))
    argv = [
        "--phase",
        "verify",
        "--artifact-root",
        str(evidence),
        "--selectors",
        str(cases),
    ]
    assert serial.main(argv) == 0
    assert capsys.readouterr().out.endswith(UNION_LINE.format(memory=1, broker=3))
    for value in (
        "0" * 15,
        "000 0000 0000 0000",
        "\\x" + (b"0" * 15).hex(),
        "free text",
    ):
        planted = evidence / "unexpected.log"
        planted.write_text(value)
        assert serial.main(argv) == 2
        captured = capsys.readouterr()
        assert not captured.out
        assert "refused" in captured.err
        planted.unlink()


@pytest.mark.parametrize("phase", serial.POPULATIONS)
@pytest.mark.parametrize(
    "violation", ["skip", "duplicate", "missing", "other-population"]
)
def test_union_rejects_non_passing_or_misassigned_ids(
    tmp_path: Path, phase: serial.Population, violation: str
) -> None:
    root = tmp_path / "evidence"
    root.mkdir()
    expected: serial.Partition = {
        "memory": ["tests/test_memory.py::sha256-" + "a" * 64],
        "broker": ["tests/test_broker.py::sha256-" + "b" * 64],
    }
    reference = serial.Census("reference", None)
    reference.items = expected
    _write(root, reference, reports={})
    for population in serial.POPULATIONS:
        selected = serial.Census(population, expected)
        selected.items = expected
        (node,) = expected[population]
        reports = {node: list(serial.REPORTS)}
        if population == phase:
            match violation:
                case "skip":
                    reports[node][1] = "call:skipped"
                case "duplicate":
                    reports[node].append("call:passed")
                case "missing":
                    reports.clear()
                case "other-population":
                    other: serial.Population = (
                        "broker" if phase == "memory" else "memory"
                    )
                    reports[expected[other][0]] = list(serial.REPORTS)
        _write(root, selected, reports=reports)
        junit = ET.Element(
            "testsuite", tests="1", errors="0", failures="0", skipped="0", time="0"
        )
        ET.SubElement(junit, "testcase", name=node.rsplit("::", 1)[-1], time="0")
        ET.ElementTree(junit).write(root / f"{population}.xml", encoding="utf-8")
    with pytest.raises(IsolationError, match=r"exact partition|did not pass"):
        serial.verify(root, "test-selectors")


def test_opt_in_does_not_call_legacy_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def native(args: list[str]) -> int:
        seen.extend(args)
        return 7

    monkeypatch.setattr(serial, "main", native)
    assert ci_pytest.main(["--serial-census", "--phase", "memory"]) == 7
    assert seen == ["--phase", "memory"]


@pytest.mark.parametrize(
    "sink", ["junit", "log", "receipt", "unknown", "report-attribute", "raw-name"]
)
def test_artifact_gate_rejects_a_planted_identifier(tmp_path: Path, sink: str) -> None:
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    identity = "sha256-" + "a" * 64
    suspect = "019.298.574-06"  # A format-shaped synthetic value, not a registry entry.
    root = ET.Element(
        "testsuite", tests="1", errors="0", failures="0", skipped="0", time="0"
    )
    ET.SubElement(root, "testcase", name=identity, time="0")
    ET.ElementTree(root).write(evidence / "memory.xml", encoding="utf-8")
    (evidence / "run.log").write_text("ci-pytest census memory: exit=0\n")
    (evidence / "verify.json").write_text('{"status":"pass"}\n')
    inspect_artifacts(evidence)
    match sink:
        case "junit":
            root[0].set("name", suspect)
            ET.ElementTree(root).write(evidence / "memory.xml", encoding="utf-8")
        case "log":
            (evidence / "run.log").write_text("test_portability%5B" + suspect + "%5D\n")
        case "receipt":
            (evidence / "verify.json").write_text(
                '{"status":"\\u0030' + suspect[1:] + '"}\n'
            )
        case "unknown":
            (evidence / "opaque.zip").write_bytes(b"not inspectable")
        case "report-attribute":
            ET.SubElement(root[0], "failure", message="clinical free text")
            ET.ElementTree(root).write(evidence / "memory.xml", encoding="utf-8")
        case "raw-name":
            (evidence / "run.log").write_text(
                "test_portability[unclassified chart input]\n"
            )
    with pytest.raises(IsolationError, match="unsafe artifact") as rejected:
        inspect_artifacts(evidence)
    assert suspect not in str(rejected.value)


@pytest.mark.parametrize("length", [11, 15], ids=("cpf-shape", "cns-shape"))
@pytest.mark.parametrize("form", ["bare", "typed", "bytea"])
@pytest.mark.parametrize("sink", ["json-value", "json-key", "filename", "junit"])
def test_stored_identifier_shapes_are_refused(
    tmp_path: Path, length: int, form: str, sink: str
) -> None:
    assert {CPF_LENGTH, CNS_LENGTH} == IDENTIFIER_LENGTHS
    # Construct a checksum-valid synthetic CPF without storing an identifier literal.
    base = "".join(str(i) for i in range(1, 10))
    for weight in (10, 11):
        remainder = sum(int(n) * (weight - i) for i, n in enumerate(base)) % 11
        base += str(0 if remainder < 2 else 11 - remainder)
    kind, stored = ("cpf", base) if length == CPF_LENGTH else ("cns", "0" * length)
    value = stored
    if form == "typed":
        value = " ".join((value[:3], value[3:7], value[7:]))
        assert normalize_identifier(kind, value) == stored
    elif form == "bytea":
        value = "\\x" + value.encode().hex()
    assert normalize_identifier(kind, stored) == stored
    match sink:
        case "json-value":
            (tmp_path / "reference.json").write_text(json.dumps({"value": value}))
        case "json-key":
            (tmp_path / "reference.json").write_text(json.dumps({value: 1}))
        case "filename":
            (tmp_path / f"{value}.json").write_text("{}")
        case "junit":
            suite = ET.Element(
                "testsuite", tests="1", errors="0", failures="0", skipped="0", time="0"
            )
            ET.SubElement(suite, "testcase", name="sha256-" + "a" * 64, time=value)
            ET.ElementTree(suite).write(tmp_path / "memory.xml", encoding="utf-8")
    with pytest.raises(IsolationError, match="unsafe artifact"):
        inspect_artifacts(tmp_path)


def test_allowed_evidence_fields_are_scanned(tmp_path: Path) -> None:
    evidence = tmp_path / "evidence"
    cohort = evidence / "query-before"
    cohort.mkdir(parents=True)
    render = evidence / "render.json"
    render.write_text('{"arm":"clean","renders":27724}\n')
    case = "sha256-" + "a" * 64
    reference = serial.Census("reference", None)
    reference.items["memory"] = [f"tests/test_memory.py::{case}"]
    memory = serial.Census("memory", reference.items)
    memory.items = reference.items
    _write(cohort, reference, reports={})
    _write(cohort, memory, reports={reference.items["memory"][0]: serial.REPORTS})
    suite = ET.Element(
        "testsuite", tests="1", errors="0", failures="0", skipped="0", time="1.23"
    )
    testcase = ET.SubElement(suite, "testcase", name=case, time="0.01")
    properties = ET.SubElement(testcase, "properties")
    route = ET.SubElement(
        properties,
        "property",
        name="resolved_requests",
        value='{"config.urls:view":200}',
    )
    junit = cohort / "memory.xml"
    junit.write_bytes(ET.tostring(suite))
    assert serial.verify(cohort, "test-selectors") == {"memory": 1, "broker": 0}
    inspect_artifacts(evidence)

    for kind, stored, typed in (
        ("cpf", REGISTERED_CPF, "529  982  247  25"),
        ("cns", CNS_CONTROL, "100  0000  0000  0000"),
    ):
        assert normalize_identifier(kind, typed) == stored
        bytea = "\\x" + stored.encode().hex()
        for field in ("arm", "renders"):
            for plant in (stored, typed, bytea):
                before = render.read_bytes()
                fields = json.loads(before)
                fields[field] = (
                    int(plant)
                    if field == "renders" and plant.isdecimal()
                    else f"{plant} 7"
                )
                render.write_text(json.dumps(fields))
                with pytest.raises(IsolationError, match="unsafe artifact"):
                    inspect_artifacts(evidence)
                render.write_bytes(before)
        for node, key, plant in (
            (suite, "time", f"1.{stored}"),
            (testcase, "time", f"0.{stored}"),
            (testcase, "time", typed),
            (testcase, "time", bytea),
            (route, "value", json.dumps({f"config.urls:view/{stored}": 200})),
        ):
            old = node.attrib[key]
            node.set(key, plant)
            junit.write_bytes(ET.tostring(suite))
            with pytest.raises(IsolationError, match="unsafe artifact"):
                serial.verify(cohort, "test-selectors")
            with pytest.raises(IsolationError, match="unsafe artifact"):
                inspect_artifacts(evidence)
            node.set(key, old)
            junit.write_bytes(ET.tostring(suite))


@pytest.mark.parametrize("form", ["bare", "typed", "bytea", "shapeless"])
@pytest.mark.parametrize("layer", ["verify-root", "cli-log", "seal-log", "seal-union"])
def test_closed_layers_refuse_record_content(
    tmp_path: Path, form: str, layer: str
) -> None:
    value = {
        "bare": "0" * 15,
        "typed": "000 0000 0000 0000",
        "bytea": "\\x" + (b"0" * 15).hex(),
        "shapeless": "not a number",
    }[form]
    with pytest.raises(IsolationError, match="unsafe artifact"):
        _plant_closed_layer(tmp_path, layer, value)


def _plant_closed_layer(tmp_path: Path, layer: str, value: str) -> None:
    if layer == "verify-root":
        (tmp_path / "unrecognized.log").write_text(value)
        inspect_census(tmp_path)
    elif layer == "cli-log":
        (tmp_path / "cohort-memory.log").write_text(
            PHASE_LINE.format(phase="memory", status=0) + value
        )
        inspect_artifacts(tmp_path)
    else:
        for phase in ("reference", "memory"):
            (tmp_path / f"cohort-{phase}.log").write_text(
                PHASE_LINE.format(phase=phase, status=0)
                + (value if layer == "seal-log" and phase == "memory" else "")
            )
        (tmp_path / "cohort-union.txt").write_text(
            UNION_LINE.format(memory=1, broker=0)
            + (value if layer == "seal-union" else "")
        )
        verify_transcript(tmp_path, "cohort", {"memory": 1, "broker": 0})


def test_junit_rewrite_refuses_same_count_wrong_case(tmp_path: Path) -> None:
    raw = tmp_path / "memory.xml"
    raw.write_text(
        '<testsuite tests="1" failures="0" errors="0" skipped="0" time="0">'
        '<testcase classname="tests.f" name="test_replaced" time="0"/></testsuite>'
    )
    with pytest.raises(IsolationError, match="unsafe artifact"):
        rewrite_junit(
            raw, ["tests/f.py::test_expected"], ["tests/f.py::sha256-" + "a" * 64]
        )


def test_reporter_keeps_red_without_identity_or_capture(tmp_path: Path) -> None:
    raw = tmp_path / "raw.xml"
    raw.write_text(
        '<testsuite tests="1" failures="1" errors="0" skipped="0" time="0">'
        '<testcase classname="tests.f" name="test_example[SINTETICO-931]" time="0">'
        '<failure message="SINTETICO-931">SINTETICO-931</failure>'
        "<system-out>SINTETICO-931</system-out></testcase></testsuite>"
    )
    wire = rewrite_junit(
        raw,
        ["tests/f.py::test_example[SINTETICO-931]"],
        ["tests/f.py::sha256-" + "a" * 64],
    )
    assert b"SINTETICO-931" not in wire
    assert b'tests="1" failures="1"' in wire
    assert b"<failure" in wire
