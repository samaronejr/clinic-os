"""Exercise the opt-in census with actual pytest collection and phase reports."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from ops.testing import ci_pytest
from ops.testing import ci_pytest_serial as serial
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
    if phase == "reference":
        args.append("--collect-only")
    result = pytest.main([*args, str(cases)], plugins=[observer])
    assert result == pytest.ExitCode.OK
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
    cases: Path, monkeypatch: pytest.MonkeyPatch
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
    assert serial.verify(cases.parents[1], "test-selectors") == {
        "memory": 1,
        "broker": 3,
    }


@pytest.mark.parametrize("phase", serial.POPULATIONS)
@pytest.mark.parametrize(
    "violation", ["skip", "duplicate", "missing", "other-population"]
)
def test_union_rejects_non_passing_or_misassigned_ids(
    tmp_path: Path, phase: serial.Population, violation: str
) -> None:
    expected: serial.Partition = {
        "memory": ["tests/test_memory.py::sha256-" + "a" * 64],
        "broker": ["tests/test_broker.py::sha256-" + "b" * 64],
    }
    reference = serial.Census("reference", None)
    reference.items = expected
    _write(tmp_path, reference, reports={})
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
        _write(tmp_path, selected, reports=reports)
    with pytest.raises(IsolationError, match=r"exact partition|did not pass"):
        serial.verify(tmp_path, "test-selectors")


def test_opt_in_does_not_call_legacy_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def native(args: list[str]) -> int:
        seen.extend(args)
        return 7

    monkeypatch.setattr(serial, "main", native)
    assert ci_pytest.main(["--serial-census", "--phase", "memory"]) == 7
    assert seen == ["--phase", "memory"]
