"""Negative tests for the aggregate renewal acceptance verdict.

The gate must reject failed/cancelled/skipped required jobs, shrunken or
duplicated suite binding, unknown or malformed ``suite@engine`` shard legs,
missing or malformed runner reports/JUnit files, reports naming another
engine, zero-test evidence, skipped required tests and diverging source
revisions.
"""

from __future__ import annotations

import json
import re
import socket
import socketserver
import ssl
import sys
import time
import traceback
from contextlib import contextmanager
from itertools import product
from pathlib import Path
from threading import Event, Thread
from typing import TYPE_CHECKING

import pytest
from ops.testing import ci_hosted_gate, ci_pidfd_producers
from ops.testing.ci_pidfd_producers import Producer, artifact_jobs, select_producers
from ops.testing.ci_pytest_partition import PYTHONS, SHARDS
from ops.testing.isolation_common import IsolationError
from ops.testing.pidfd_preflight import CAPABILITIES, RECORD_NAME
from ops.testing.renewal_acceptance import (
    PREFLIGHT_STEP,
    REQUIRED_JOBS,
    _binding_failures,
    artifact_label,
    validate,
)
from ops.testing.renewal_runner import SUITES
from ops.testing.validate_action_pins import SNAPSHOT

from infra.ci_shard_support import write_python_artifacts

if TYPE_CHECKING:
    from collections.abc import Iterator

pytest_plugins = ("gate_environment_support",)
pytestmark = pytest.mark.usefixtures("unchanged_process_environment")

REPOSITORY = Path(__file__).resolve().parents[2]

FIRST_SUITE = sorted(SUITES)[0]


def _workflow(suites: list[str] | None = None) -> str:
    shard = "\n".join(f'          - "{suite}"' for suite in (suites or sorted(SUITES)))
    workflow = (REPOSITORY / ".github/workflows/ci.yml").read_text()
    return re.sub(r'(?m)(?:^          - "[^"]*"\n)+', shard + "\n", workflow, count=1)


def _needs(**overrides: object) -> dict[str, object]:
    needs: dict[str, object] = {job: {"result": "success"} for job in REQUIRED_JOBS}
    needs.update(overrides)
    return needs


def _report(  # noqa: PLR0913 - fixture builder needs its switches
    suite: str,
    *,
    engine: str = "chromium",
    digest: str = "d" * 64,
    tests: int = 3,
    revision: str = "a" * 40,
    tree: str = "b" * 40,
) -> dict[str, object]:
    return {
        "artifact_root": "/tmp/evidence",  # noqa: S108 - fixture-only label
        "base_url": "http://127.0.0.1:54321",
        "browser": "/usr/bin/chromium",
        "engine": engine,
        "pytest_exit": 0,
        "revision_sha": revision,
        "runtime_role": "clinic_app",
        "schema_version": 1,
        "source_entry_count": 1000,
        "source_manifest_sha256": digest,
        "suite": suite,
        "tests": tests,
        "tree_sha": tree,
        "verified_record": None,
    }


def _write_preflight(
    directory: Path, job: str, slot: str, minor: str, revision: str
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    _ = (directory / RECORD_NAME).write_text(
        json.dumps(
            {
                "schema_version": 2,
                "result": "PASS",
                "job": job,
                "slot": slot,
                "revision_sha": revision,
                "run_id": "1234",
                "run_attempt": 1,
                "artifact": (
                    directory.parent.name
                    if job == "renewal-browser"
                    else directory.name
                ),
                "interpreter": "/usr/bin/python",
                "version": {"3.12": "3.12.13", "3.13": "3.13.14"}[minor],
                "build_sha256": "a" * 64,
                "capabilities": dict.fromkeys(CAPABILITIES, True),
            },
        ),
    )


def _write_suite(  # noqa: PLR0913 - fixture builder needs its switches
    root: Path,
    suite: str,
    *,
    report: dict[str, object] | None = None,
    junit: str | None = None,
    raw_report: str | None = None,
    engine: str = "chromium",
    digest: str = "d" * 64,
    revision: str = "a" * 40,
    tree: str = "b" * 40,
) -> None:
    suite_dir = root / "shard" / artifact_label(suite, engine)
    (suite_dir / "browser").mkdir(parents=True, exist_ok=True)
    _write_preflight(
        suite_dir, "renewal-browser", artifact_label(suite, engine), "3.12", revision
    )
    report = (
        report
        if report is not None
        else _report(suite, engine=engine, digest=digest, revision=revision, tree=tree)
    )
    if raw_report is not None:
        (suite_dir / "report.json").write_text(raw_report)
    else:
        (suite_dir / "report.json").write_text(json.dumps(report))
    if junit is None:
        raw_tests = report.get("tests", 3) if isinstance(report, dict) else 3
        tests = raw_tests if isinstance(raw_tests, int) else 3
        cases = "".join(
            f'<testcase name="t{i}" classname="{suite}"/>' for i in range(tests)
        )
        junit = (
            f'<testsuite name="{suite}" tests="{tests}" failures="0" '
            f'errors="0" skipped="0">{cases}</testsuite>'
        )
    (suite_dir / "browser" / f"junit-{suite}.xml").write_text(junit)


def _populate(
    root: Path,
    *,
    digest: str = "d" * 64,
    revision: str = "a" * 40,
    tree: str = "b" * 40,
) -> Path:
    for suite in sorted(SUITES):
        _write_suite(root, suite, digest=digest, revision=revision, tree=tree)
    write_python_artifacts(root, revision=revision, tree=tree)
    for job in ("contracts", "worker-integration", "migration-upgrade", "actionlint"):
        _write_preflight(root / f"renewal-{job}", job, job, "3.12", revision)
    for version in ("3.12", "3.13"):
        _write_preflight(
            root / f"renewal-coverage-py{version}",
            "python-coverage",
            version,
            version,
            revision,
        )
        for shard in SHARDS:
            _write_preflight(
                root / f"renewal-python-py{version}-shard-{shard}",
                "test",
                str(shard),
                version,
                revision,
            )
    return root


def test_complete_evidence_is_accepted(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    assert validate(_workflow(), _needs(), artifacts) == []


@pytest.mark.parametrize("mutation", ["attempt-swap", "cross-job", "wrong-sha"])
def test_acceptance_binds_effective_actions_producer(
    tmp_path: Path, mutation: str
) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    target = artifacts / "shard" / FIRST_SUITE / RECORD_NAME
    producers: dict[str, Producer] = {
        directory.name: {"attempt": 1, "job_id": index, "artifact_id": index}
        for index, directory in enumerate(sorted(artifacts.iterdir()), 1)
    }
    producers["shard"]["attempt"] = 2
    stale = target.read_bytes()
    for path in (artifacts / "shard").glob(f"*/{RECORD_NAME}"):
        record = json.loads(path.read_bytes())
        record["run_attempt"] = 2
        path.write_text(json.dumps(record))
    source = ("a" * 40, "1234")
    assert (
        validate(
            _workflow(), _needs(), artifacts, hosted_source=source, producers=producers
        )
        == []
    )
    if mutation == "attempt-swap":
        target.write_bytes(stale)
    elif mutation == "cross-job":
        target.write_bytes((artifacts / "renewal-contracts" / RECORD_NAME).read_bytes())
    else:
        record = json.loads(target.read_bytes())
        record["revision_sha"] = "f" * 40
        target.write_text(json.dumps(record))
    assert (
        f"pidfd preflight renewal-browser/{FIRST_SUITE}: missing or invalid PASS"
        in validate(
            _workflow(), _needs(), artifacts, hosted_source=source, producers=producers
        )
    )


def test_producer_selector_uses_original_artifact_for_carried_jobs() -> None:
    head = "a" * 40
    first = {
        "name": "first",
        "id": 1,
        "run_id": 1234,
        "run_attempt": 1,
        "head_sha": head,
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-11-28T10:00:00Z",
        "completed_at": "2026-11-28T10:05:00Z",
    }
    second = {**first, "name": "second", "id": 2}
    retried = {
        **second,
        "id": 4,
        "run_attempt": 2,
        "started_at": "2026-11-28T11:00:00Z",
        "completed_at": "2026-11-28T11:05:00Z",
    }
    artifact = {
        "expired": False,
        "created_at": "2026-11-28T10:04:00Z",
        "workflow_run": {"id": 1234, "head_sha": head},
    }
    selected = select_producers(
        {"renewal-first": "first", "renewal-second": "second"},
        [[first, second], [{**first, "id": 3, "run_attempt": 2}, retried]],
        [
            {**artifact, "name": "renewal-first", "id": 10},
            {**artifact, "name": "renewal-second", "id": 11},
            {
                **artifact,
                "name": "renewal-second",
                "created_at": "2026-11-28T11:04:00Z",
                "id": 12,
            },
        ],
        run_id=1234,
        head=head,
    )
    assert selected == {
        "renewal-first": {"attempt": 1, "job_id": 1, "artifact_id": 10},
        "renewal-second": {"attempt": 2, "job_id": 4, "artifact_id": 12},
    }


@pytest.mark.parametrize(
    ("latest", "diagnostic"),
    [
        ("absent", "missing effective Actions job"),
        ("failure", "did not succeed"),
        ("in-progress", "did not succeed"),
        ("in-progress-uploaded", "did not succeed"),
    ],
)
def test_producer_selector_refuses_a_missing_or_unsuccessful_latest_execution(
    latest: str, diagnostic: str
) -> None:
    # A stale attempt-1 execution and its artifact exist for the taking, so
    # only an explicit refusal keeps the gate from binding them.
    head = "a" * 40
    first = {
        "name": "first",
        "id": 1,
        "run_id": 1234,
        "run_attempt": 1,
        "head_sha": head,
        "status": "completed",
        "conclusion": "failure",
        "started_at": "2026-11-28T10:00:00Z",
        "completed_at": "2026-11-28T10:05:00Z",
    }
    rerun: dict[str, object] = {
        **first,
        "id": 3,
        "run_attempt": 2,
        "started_at": "2026-11-28T11:00:00Z",
        "completed_at": "2026-11-28T11:05:00Z",
    }
    if latest == "failure":
        second_attempt = [{**rerun, "conclusion": "failure"}]
    elif latest == "in-progress":
        second_attempt = [{**rerun, "conclusion": None, "completed_at": None}]
    elif latest == "in-progress-uploaded":
        second_attempt = [{**rerun, "conclusion": None}]
    else:
        second_attempt = []
    artifact = {
        "name": "renewal-first",
        "id": 10,
        "expired": False,
        # The failed rerun's own artifact exists for the failure case, so
        # only the conclusion guard can refuse it.
        "created_at": (
            "2026-11-28T11:04:00Z"
            if latest in {"failure", "in-progress-uploaded"}
            else "2026-11-28T10:04:00Z"
        ),
        "workflow_run": {"id": 1234, "head_sha": head},
    }
    with pytest.raises(IsolationError, match=diagnostic):
        select_producers(
            {"renewal-first": "first"},
            [[first], second_attempt],
            [artifact],
            run_id=1234,
            head=head,
        )


@pytest.mark.parametrize("foreign", ["run_id", "head_sha"])
def test_producer_selector_refuses_a_foreign_inventory_row(foreign: str) -> None:
    # The carried job's projection shares its original timestamps, so its
    # origin resolution could inherit the id of a historical row that does
    # not belong to this run unless every row is validated.
    head = "a" * 40
    row: dict[str, object] = {
        "name": "first",
        "id": 1,
        "run_id": 1234,
        "run_attempt": 1,
        "head_sha": head,
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-11-28T10:00:00Z",
        "completed_at": "2026-11-28T10:05:00Z",
    }
    foreign_row = {
        **row,
        foreign: 999 if foreign == "run_id" else "f" * 40,
        "id": 904 if foreign == "run_id" else 905,
    }
    artifact = {
        "name": "renewal-first",
        "id": 10,
        "expired": False,
        "created_at": "2026-11-28T10:04:00Z",
        "workflow_run": {"id": 1234, "head_sha": head},
    }
    with pytest.raises(IsolationError, match="does not match the executing run"):
        select_producers(
            {"renewal-first": "first"},
            [[foreign_row], [{**row, "id": 3, "run_attempt": 2}]],
            [artifact],
            run_id=1234,
            head=head,
        )


_R8_RUN = 47832897529
_R8_HEAD = "4ab4080b4bc26eb3bb700b8680a22dd0a4f30a86"
_R8_ARTIFACT = "renewal-browser-31"
_R8_BROWSER = (
    "Renewal browser suites acceptance-scenarios,acceptance-scenarios@firefox"
    ",acceptance-scenarios@webkit"
)


def _r8_rows() -> tuple[dict[str, object], dict[str, object], list[dict[str, object]]]:
    """Exact incident job and artifact inputs retained in the reviewer probes."""
    base = {
        "name": _R8_BROWSER,
        "run_id": _R8_RUN,
        "head_sha": _R8_HEAD,
        "status": "completed",
    }
    first = {
        **base,
        "run_attempt": 1,
        "conclusion": "failure",
        "id": 146676140113,
        "started_at": "2026-12-07T14:50:22Z",
        "completed_at": "2026-12-07T15:24:47Z",
    }
    fresh = {
        **base,
        "run_attempt": 2,
        "conclusion": "success",
        "id": 146763205043,
        "started_at": "2026-12-07T15:44:28Z",
        "completed_at": "2026-12-07T16:26:30Z",
    }
    meta = {
        "name": _R8_ARTIFACT,
        "expired": False,
        "workflow_run": {"id": _R8_RUN, "head_sha": _R8_HEAD},
    }
    artifacts = [
        {**meta, "id": 16074027862, "created_at": "2026-12-07T15:24:44Z"},
        {**meta, "id": 16079498245, "created_at": "2026-12-07T16:26:27Z"},
    ]

    return first, fresh, artifacts


@pytest.mark.parametrize("newest_first", [False, True], ids=["ascending", "descending"])
def test_producer_selector_prefers_the_highest_attempt_in_either_order(
    *, newest_first: bool
) -> None:
    first, fresh, artifacts = _r8_rows()
    rows = [fresh, first] if newest_first else [first, fresh]
    assert select_producers(
        {_R8_ARTIFACT: _R8_BROWSER},
        [[first], rows],
        artifacts,
        run_id=_R8_RUN,
        head=_R8_HEAD,
    ) == {
        _R8_ARTIFACT: {"attempt": 2, "job_id": 146763205043, "artifact_id": 16079498245}
    }


@pytest.mark.parametrize(
    ("problem", "diagnostic"),
    [
        ("conflict-before", "ambiguous effective Actions job"),
        ("conflict-after", "ambiguous effective Actions job"),
        ("future", "invalid execution attempt"),
        ("missing-attempt", "missing execution attempt"),
        ("missing-rerun", "missing effective Actions job"),
    ],
)
def test_producer_selector_refuses_conflicting_latest_executions(
    problem: str, diagnostic: str
) -> None:
    first, fresh, artifacts = _r8_rows()
    conflict = {**first, "run_attempt": 2, "conclusion": "success", "id": 906}
    without_attempt = {k: value for k, value in fresh.items() if k != "run_attempt"}
    rows = {
        "conflict-before": [conflict, fresh],
        "conflict-after": [fresh, conflict],
        "future": [fresh, {**conflict, "run_attempt": 3}],
        "missing-attempt": [without_attempt],
        "missing-rerun": [],
    }[problem]
    with pytest.raises(IsolationError, match=diagnostic):
        select_producers(
            {_R8_ARTIFACT: _R8_BROWSER},
            [[first], rows],
            artifacts,
            run_id=_R8_RUN,
            head=_R8_HEAD,
        )


@pytest.mark.parametrize(
    ("problem", "diagnostic"),
    [
        ("valid", ""),
        ("carried-twice", ""),
        ("missing-origin", "missing historical Actions job"),
        ("failed-origin", "conflicting Actions execution history"),
        ("two-latest", "ambiguous effective Actions job"),
        ("wrong-attempt", "contradicts its original attempt"),
        ("changed-older-copy", "contradicts its original attempt"),
        ("older-rows-ascending", "ambiguous effective Actions job"),
        ("older-rows-descending", "ambiguous effective Actions job"),
        ("contradictory-completion", "conflicting Actions execution history"),
        ("intervening-execution", "conflicting Actions execution history"),
    ],
)
def test_producer_selector_requires_an_unambiguous_successful_carry(
    problem: str, diagnostic: str
) -> None:
    head = "a" * 40
    names = {"renewal-one": "one"}
    old: dict[str, object] = {
        "name": "one",
        "id": 5,
        "run_id": 33,
        "run_attempt": 1,
        "head_sha": head,
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-12-07T10:00:00Z",
        "completed_at": "2026-12-07T10:01:00Z",
    }
    carry = {**old, "id": 7, "run_attempt": 2}
    artifact = {
        "name": "renewal-one",
        "id": 10,
        "expired": False,
        "created_at": "2026-12-07T10:00:30Z",
        "workflow_run": {"id": 33, "head_sha": head},
    }
    attempts = {
        "valid": [[old], [carry]],
        "carried-twice": [[old], [carry], [{**carry, "id": 8, "run_attempt": 3}]],
        "missing-origin": [[], [carry]],
        "failed-origin": [[{**old, "conclusion": "failure"}], [carry]],
        "two-latest": [[old], [carry, {**carry, "id": 9}]],
        "wrong-attempt": [[old], [{**carry, "run_attempt": 1}]],
        "changed-older-copy": [[old], [{**old, "id": 11}, carry]],
        "older-rows-ascending": [[old, {**old, "id": 11}], [carry]],
        "older-rows-descending": [[{**old, "id": 11}, old], [carry]],
        "contradictory-completion": [
            [old],
            [{**carry, "completed_at": "2026-12-07T10:02:00Z"}],
        ],
        "intervening-execution": [
            [old],
            [
                {
                    **carry,
                    "started_at": "2026-12-07T11:00:00Z",
                    "completed_at": "2026-12-07T11:01:00Z",
                }
            ],
            [{**carry, "id": 8, "run_attempt": 3}],
        ],
    }[problem]
    if diagnostic:
        with pytest.raises(IsolationError, match=diagnostic):
            select_producers(names, attempts, [artifact], run_id=33, head=head)
    else:
        assert select_producers(names, attempts, [artifact], run_id=33, head=head) == {
            "renewal-one": {"attempt": 1, "job_id": 5, "artifact_id": 10}
        }


@pytest.mark.parametrize(
    ("probe", "diagnostic"),
    [
        ("fresh", ""),
        ("stale-only", "expected one Actions artifact"),
        ("unrelated-latest", "missing effective Actions job"),
        ("missing-projection-of-success", "missing effective Actions job"),
        ("producer-never-listed", "missing effective Actions job"),
        ("another-job-run", "does not match the executing run"),
        ("another-job-sha", "does not match the executing run"),
        ("another-origin-run", "does not match the executing run"),
        ("another-origin-sha", "does not match the executing run"),
        ("another-artifact-run", "expected one Actions artifact"),
        ("another-artifact-sha", "expected one Actions artifact"),
        ("two-in-window", "expected one Actions artifact"),
    ],
)
def test_producer_selector_replays_the_original_provenance_probes(
    probe: str, diagnostic: str
) -> None:
    head = "a" * 40
    names = {"renewal-shard": "shard"}
    old: dict[str, object] = {
        "name": "shard",
        "id": 1,
        "run_id": 1234,
        "head_sha": head,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "failure",
        "started_at": "2026-12-07T10:00:00Z",
        "completed_at": "2026-12-07T10:10:00Z",
    }
    projected = {**old, "id": 2, "run_attempt": 2, "conclusion": "success"}
    fresh = {
        **projected,
        "id": 3,
        "started_at": "2026-12-07T11:00:00Z",
        "completed_at": "2026-12-07T11:10:00Z",
    }
    artifact: dict[str, object] = {
        "name": "renewal-shard",
        "id": 101,
        "workflow_run": {"id": 1234, "head_sha": head},
        "expired": False,
        "created_at": "2026-12-07T10:09:00Z",
    }
    new = {**artifact, "id": 102, "created_at": "2026-12-07T11:09:00Z"}
    cases: dict[str, tuple[list[list[dict[str, object]]], list[dict[str, object]]]] = {
        "fresh": ([[old], [fresh]], [artifact, new]),
        "stale-only": ([[old], [fresh]], [artifact]),
        "unrelated-latest": (
            [[old], [{**fresh, "name": "unrelated"}]],
            [artifact, new],
        ),
        "missing-projection-of-success": (
            [[{**old, "conclusion": "success"}], []],
            [artifact],
        ),
        "producer-never-listed": ([[{**old, "name": "unrelated"}]], [artifact]),
        "another-job-run": (
            [[old], [{**fresh, "run_id": 999, "id": 902}]],
            [artifact, new],
        ),
        "another-job-sha": (
            [[old], [{**fresh, "head_sha": "f" * 40, "id": 903}]],
            [artifact, new],
        ),
        "another-origin-run": (
            [[{**old, "run_id": 999, "id": 904}], [projected]],
            [artifact],
        ),
        "another-origin-sha": (
            [[{**old, "head_sha": "f" * 40, "id": 905}], [projected]],
            [artifact],
        ),
        "another-artifact-run": (
            [[old], [fresh]],
            [artifact, {**new, "workflow_run": {"id": 999, "head_sha": head}}],
        ),
        "another-artifact-sha": (
            [[old], [fresh]],
            [artifact, {**new, "workflow_run": {"id": 1234, "head_sha": "f" * 40}}],
        ),
        "two-in-window": ([[old], [fresh]], [artifact, new, {**new, "id": 103}]),
    }
    jobs, items = cases[probe]
    if diagnostic:
        with pytest.raises(IsolationError, match=diagnostic):
            select_producers(names, jobs, items, run_id=1234, head=head)
    else:
        assert select_producers(names, jobs, items, run_id=1234, head=head) == {
            "renewal-shard": {"attempt": 2, "job_id": 3, "artifact_id": 102}
        }


@pytest.mark.parametrize(
    ("mutation", "diagnostic"),
    [
        ("job-sha", "does not match the executing run"),
        ("job-run", "does not match the executing run"),
        ("artifact-sha", "expected one Actions artifact"),
        ("artifact-run", "expected one Actions artifact"),
    ],
)
def test_producer_selector_refuses_foreign_execution_identity(
    mutation: str, diagnostic: str
) -> None:
    head = "a" * 40
    job: dict[str, object] = {
        "name": "first",
        "id": 1,
        "run_id": 1234,
        "run_attempt": 1,
        "head_sha": head,
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-11-28T10:00:00Z",
        "completed_at": "2026-11-28T10:05:00Z",
    }
    artifact: dict[str, object] = {
        "name": "renewal-first",
        "id": 10,
        "expired": False,
        "created_at": "2026-11-28T10:04:00Z",
        "workflow_run": {"id": 1234, "head_sha": head},
    }
    if mutation == "job-sha":
        job["head_sha"] = "b" * 40
    elif mutation == "job-run":
        job["run_id"] = 42
    elif mutation == "artifact-sha":
        artifact["workflow_run"] = {"id": 1234, "head_sha": "b" * 40}
    else:
        artifact["workflow_run"] = {"id": 42, "head_sha": head}
    with pytest.raises(IsolationError, match=diagnostic):
        select_producers(
            {"renewal-first": "first"},
            [[job]],
            [artifact],
            run_id=1234,
            head=head,
        )


def _model_inventory(
    schedules: tuple[tuple[int, ...], ...],
) -> tuple[
    list[list[dict[str, object]]],
    list[dict[str, object]],
    dict[str, str],
    dict[str, Producer],
]:
    """Project histories from ground-truth execution labels, not timestamps."""
    jobs: list[list[dict[str, object]]] = [[] for _ in schedules[0]]
    artifacts: list[dict[str, object]] = []
    names: dict[str, str] = {}
    receipts: dict[str, Producer] = {}
    for index, schedule in enumerate(schedules, 1):
        job, artifact = f"job-{index}", f"artifact-{index}"
        names[artifact] = job
        final = schedule[-1]
        for attempt, event in enumerate(schedule, 1):
            jobs[attempt - 1].append(
                {
                    "name": job,
                    "id": 100 * index + attempt,
                    "run_id": 33,
                    "run_attempt": attempt,
                    "head_sha": "a" * 40,
                    "status": "completed",
                    "conclusion": "success" if event == final else "failure",
                    "started_at": f"2026-12-07T{event:02d}:00:00Z",
                    "completed_at": f"2026-12-07T{event:02d}:10:00Z",
                }
            )
        artifacts.extend(
            {
                "name": artifact,
                "id": 1000 * index + event,
                "expired": False,
                "created_at": f"2026-12-07T{event:02d}:05:00Z",
                "workflow_run": {"id": 33, "head_sha": "a" * 40},
            }
            for event in sorted(set(schedule))
        )
        first = schedule.index(final) + 1
        receipts[artifact] = {
            "attempt": first,
            "job_id": 100 * index + first,
            "artifact_id": 1000 * index + final,
        }
    return jobs, artifacts, names, receipts


def test_producer_reference_model_permuted_carries() -> None:
    """2,048 independent positive histories with different listing orders."""
    schedules = []
    for transitions in product(range(2), repeat=5):
        schedule = [1]
        for fresh in transitions:
            schedule.append(schedule[-1] + fresh)
        schedules.append(tuple(schedule))
    for left, right in product(schedules, repeat=2):
        jobs, artifacts, names, receipts = _model_inventory((left, right))
        for reverse in (False, True):
            listings = [
                rows[::-1] if bool(index % 2) == reverse else rows
                for index, rows in enumerate(jobs)
            ]
            assert (
                select_producers(
                    names,
                    listings,
                    artifacts[::-1] if reverse else artifacts,
                    run_id=33,
                    head="a" * 40,
                )
                == receipts
            )


@pytest.mark.parametrize("schedule", [(2, 1, 2), (1, 2, 1), (1, 3, 2), (2, 2, 1)])
def test_producer_reference_model_refuses_nonconsecutive_windows(
    schedule: tuple[int, ...],
) -> None:
    jobs, artifacts, names, _ = _model_inventory((schedule,))
    # All rows claim success: only chronology can reject the exact A,B,A probe.
    for (row,) in jobs:
        row["conclusion"] = "success"
    with pytest.raises(IsolationError, match="conflicting Actions execution history"):
        select_producers(names, jobs, artifacts, run_id=33, head="a" * 40)


@pytest.mark.parametrize(
    "corruption",
    [
        "omit",
        "tie",
        "foreign-run",
        "foreign-sha",
        "shared-origin",
        "reused-for-new-window",
        "duplicate-artifact",
        "in-progress-success",
        "invalid-date",
        "overlap",
        "unexpected-upload",
        "invalid-expired",
        "expired-only",
    ],
)
def test_producer_reference_model_rejects_single_field_corruption(
    corruption: str,
) -> None:
    for carry, reverse in product((False, True), repeat=2):
        jobs, artifacts, names, _ = _model_inventory(((1, 1 if carry else 2), (1, 3)))
        last = jobs[-1][0]
        chosen_artifact = artifacts[int(not carry)]
        edits: dict[str, tuple[dict[str, object], str, object]] = {
            "foreign-run": (last, "run_id", 34),
            "foreign-sha": (last, "head_sha", "b" * 40),
            "in-progress-success": (last, "status", "in_progress"),
            "invalid-date": (last, "completed_at", "2026-02-31T10:00:00Z"),
            "shared-origin": (jobs[0][1], "id", jobs[0][0]["id"]),
            "reused-for-new-window": (jobs[-1][1], "id", jobs[0][1]["id"]),
            "duplicate-artifact": (artifacts[-1], "id", artifacts[0]["id"]),
            "overlap": (jobs[-1][1], "started_at", jobs[0][1]["completed_at"]),
            "invalid-expired": (chosen_artifact, "expired", 0),
            "expired-only": (chosen_artifact, "expired", True),
        }
        match corruption:
            case "omit":
                jobs[-1].remove(last)
            case "tie":
                jobs[-1].append({**last, "id": 12345})
            case "unexpected-upload":
                artifacts.append(
                    {
                        **chosen_artifact,
                        "id": 9999,
                        "created_at": "2026-12-07T09:00:00Z",
                    }
                )
            case _:
                row, field, value = edits[corruption]
                row[field] = value
        if reverse:
            for rows in jobs:
                rows.reverse()
            artifacts.reverse()
        with pytest.raises(IsolationError):
            select_producers(names, jobs, artifacts, run_id=33, head="a" * 40)


def test_distinct_artifacts_cannot_bind_one_origin_job_id() -> None:
    jobs, artifacts, names, _ = _model_inventory(((1,),))
    names["other-artifact"] = names["artifact-1"]
    artifacts.append({**artifacts[0], "name": "other-artifact", "id": 9999})
    with pytest.raises(IsolationError, match="job ID is bound to multiple"):
        select_producers(names, jobs, artifacts, run_id=33, head="a" * 40)


_End = ci_pidfd_producers._End
_Verdict = ci_pidfd_producers._Verdict
_REAL_EXCHANGE = ci_pidfd_producers._exchange
_PROBE_ENDPOINT = (
    "repos/example/project/actions/runs/1234/attempts/2/jobs?per_page=100&page=1"
)
_ARCHIVED_ENDPOINT = (
    "repos/samaronejr/clinic-os/actions/runs/47832897529"
    "/attempts/2/jobs?per_page=100&page=1"
)
_BAD_403 = (
    b"HTTP/1.1 403 Forbidden\r\nlocal-review-ill-formed-header-line\r\n"
    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
)
_RETRY_STATUSES = {500, 502, 503, 504}


def _http(status: int, body: bytes = b'{"ok":true}') -> bytes:
    head = f"HTTP/1.1 {status} Result\r\nContent-Length: {len(body)}\r\n\r\n"
    return head.encode() + body


def _target(request: bytes) -> str:
    return request.split(b" ", 2)[1].decode().removeprefix("/")


def _wire_replies(
    monkeypatch: pytest.MonkeyPatch, responses: list[tuple[bytes, _End]]
) -> tuple[list[bytes], list[float]]:
    calls: list[bytes] = []
    delays: list[float] = []

    def exchange(request: bytes) -> tuple[bytes, _End]:
        calls.append(request)
        return responses[min(len(calls) - 1, len(responses) - 1)]

    monkeypatch.setattr(ci_pidfd_producers, "_exchange", exchange)
    monkeypatch.setattr(time, "sleep", delays.append)
    monkeypatch.setenv("GH_TOKEN", "synthetic-wire-credential")
    return calls, delays


def _model_status(status: int, *, valid_head: bool, complete: bool) -> _Verdict:
    if valid_head and status in _RETRY_STATUSES:
        return _Verdict.RETRY
    if valid_head and complete and status == 200:
        return _Verdict.ACCEPT
    return _Verdict.REFUSE


def test_actions_wire_status_reference_model() -> None:
    """8,000 cells: 500 statuses x 4 head shapes x 4 typed ends."""
    for status, shape, end in product(range(100, 600), range(4), _End):
        lead = f"HTTP/1.1 {status} Result\r\n".encode()
        data = (  # Last two shapes are unterminated and unframed.
            _http(status),
            lead + b"not-a-field\r\n\r\n",
            lead + b"Content-Length: 11\r\n",
            lead.replace(b"\r\n", b"\n") + b"\n",
        )[shape]
        complete = end is _End.CLOSED
        verdict = (
            _Verdict.REFUSE
            if end is _End.UNKNOWN
            else _model_status(status, valid_head=shape == 0, complete=complete)
        )
        expected_status = status if shape != 3 else None
        payload = {"ok": True} if verdict is _Verdict.ACCEPT else None
        assert ci_pidfd_producers._decide(data, end) == (
            verdict,
            expected_status,
            payload,
        ), (status, shape, end)


def test_actions_wire_every_byte_prefix() -> None:
    for status, end in product((200, 403, 502), _End):
        frame = _http(status)
        head_end = frame.index(b"\r\n\r\n") + 4
        for cut in range(len(frame) + 1):
            verdict = _Verdict.REFUSE
            if end is not _End.UNKNOWN:
                verdict = (
                    _Verdict.RETRY
                    if cut == 0
                    else _model_status(
                        status,
                        valid_head=cut >= head_end,
                        complete=cut == len(frame) and end is _End.CLOSED,
                    )
                )
            assert ci_pidfd_producers._decide(frame[:cut], end)[0] is verdict, (
                status,
                end,
                cut,
            )


_LENGTH = b"Content-Length: 2\r\n"
_CHUNKED = b"Transfer-Encoding: chunked\r\n"


@pytest.mark.parametrize(
    ("fields", "body", "payload"),
    [
        (_LENGTH, b"{}", {}),
        (_CHUNKED, b"1\r\n{\r\n1\r\n}\r\n0\r\n\r\n", {}),
        (_CHUNKED, b"2\r\n{}\r\n0\r\n", None),
        (_CHUNKED, b"2\r\n{}\r\n0\r\n\r\nx", None),
        (_CHUNKED, b"+2\r\n{}\r\n0\r\n\r\n", None),
        (_CHUNKED, b"2;x=y\r\n{}\r\n0\r\n\r\n", None),
        (_CHUNKED, b"2\r\n{}\r\n0\r\nTrailer: x\r\n\r\n", None),
        (_LENGTH, b"{", None),
        (_LENGTH, b"{}HTTP/1.1 200 OK\r\n\r\n", None),
        (_LENGTH * 2, b"{}", None),
        (_LENGTH + _CHUNKED, b"{}", None),
        (_LENGTH + b"Content-Encoding: gzip\r\n", b"{}", None),
        (_LENGTH + b"\tFolded: x\r\n", b"{}", None),
        (b"Content-Length : 2\r\n", b"{}", None),
        (b"Content-Length: +2\r\n", b"{}", None),
        (b"Transfer-Encoding: gzip, chunked\r\n", b"{}", None),
        (b"", b"{}", None),
        (_LENGTH, b"[]", None),
        (_LENGTH, b"\xff\xff", None),
        (b"Content-Length: 19\r\n", b'{"a":{"x":1,"x":2}}', None),
        (b"Content-Length: 11\r\n", b'{"x":[NaN]}', None),
    ],
)
def test_actions_http_framing(
    fields: bytes, body: bytes, payload: dict[str, object] | None
) -> None:
    frame = b"HTTP/1.1 200 OK\r\n" + fields + b"\r\n" + body
    verdict = _Verdict.ACCEPT if payload is not None else _Verdict.REFUSE
    assert ci_pidfd_producers._decide(frame, _End.CLOSED) == (verdict, 200, payload)


def test_actions_retry_sequence_reference_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All 729 six-event sequences; refusal and success are absorbing."""
    events = {
        "T": (b"", _End.DROPPED),
        "P": (_BAD_403, _End.CLOSED),
        "S": (_http(200), _End.CLOSED),
    }
    for seq in product(events, repeat=6):
        terminal = next((i for i, v in enumerate(seq[:5]) if v != "T"), 4)
        calls, delays = _wire_replies(monkeypatch, [events[v] for v in seq])
        if seq[terminal] == "S":
            assert ci_pidfd_producers._api(_PROBE_ENDPOINT) == {"ok": True}
        else:
            with pytest.raises(IsolationError):
                ci_pidfd_producers._api(_PROBE_ENDPOINT)
        assert len(calls) == terminal + 1
        assert delays == [1, 2, 4, 8][:terminal]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 408, 429, 501, 302, 206])
@pytest.mark.parametrize("staged_success", [False, True])
def test_actions_wire_known_refusal_is_final(
    monkeypatch: pytest.MonkeyPatch, status: int, *, staged_success: bool
) -> None:
    refusal = (_http(status, b""), _End.CLOSED)
    tail = [(_http(200), _End.CLOSED)] if staged_success else []
    calls, delays = _wire_replies(monkeypatch, [refusal, *tail])
    with pytest.raises(IsolationError, match=f"HTTP status {status}") as caught:
        ci_pidfd_producers._api(_PROBE_ENDPOINT)
    assert _PROBE_ENDPOINT in str(caught.value)
    assert len(calls) == 1
    assert not delays


@pytest.mark.parametrize(
    ("wire", "retry"),
    [
        (_http(502, b"HTTP/1.1 404 Not Found"), True),
        (_http(503, b""), True),
        (_http(403, b'{"message":"upstream (HTTP 502)\\nforbidden"}'), False),
        (_BAD_403, False),
        (_BAD_403.replace(b"403 Forbidden", b"502 Bad Gateway"), False),
        (b"HTTP/1.1 502 Bad Gateway\r\n", False),
        (b"HTTP/1.1 403 Forbidden\r\nX-Spoof: HTTP/1.1 200 OK\r\n\r\n", False),
        (b"HTTP/1.1 403 upstream (HTTP 502)\r\n\r\n", False),
    ],
)
def test_actions_wire_spoofs_and_bad_heads(
    monkeypatch: pytest.MonkeyPatch, wire: bytes, *, retry: bool
) -> None:
    calls, delays = _wire_replies(
        monkeypatch, [(wire, _End.CLOSED), (_http(200), _End.CLOSED)]
    )
    if retry:
        assert ci_pidfd_producers._api(_PROBE_ENDPOINT) == {"ok": True}
    else:
        with pytest.raises(IsolationError):
            ci_pidfd_producers._api(_PROBE_ENDPOINT)
    assert len(calls) == (2 if retry else 1)
    assert delays == ([1] if retry else [])


@pytest.mark.parametrize(
    "canary",
    [
        "gho_" + "fakeboundaryfixture" * 2,
        "synth-opaque-repro-fake-credential",
        "fakeOpaqueKey987",
        "synthetic-opaque-72-canary",
        f"synthetic-opaque-{len(_ARCHIVED_ENDPOINT)}-canary",
    ],
    ids=["github", "separator", "short", "72", "87"],
)
@pytest.mark.parametrize("placement", ["reason", "header", "body", "malformed"])
def test_actions_wire_never_discloses_credentials(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    canary: str,
    placement: str,
) -> None:
    opaque = canary.encode()
    wire = {
        "reason": b"HTTP/1.1 403 " + opaque + b"\r\n\r\n",
        "header": b"HTTP/1.1 502 Bad Gateway\r\nX-Private: " + opaque + b"\r\n\r\n",
        "body": _http(200, opaque),
        "malformed": b"HTTP/1.1 403 Forbidden\r\n" + opaque + b"\r\n\r\n",
    }[placement]
    calls, delays = _wire_replies(monkeypatch, [(wire, _End.CLOSED)])
    monkeypatch.setenv("GH_TOKEN", canary)
    try:
        _ = int(canary)
    except ValueError:
        with pytest.raises(IsolationError) as caught:
            ci_pidfd_producers._api(_PROBE_ENDPOINT)
        assert canary not in "".join(traceback.format_exception(caught.value))
    else:
        pytest.fail("Expected a non-numeric synthetic canary")
    assert all(canary not in stream for stream in capsys.readouterr())
    assert len(calls) == (5 if placement == "header" else 1)
    assert delays == ([1, 2, 4, 8] if placement == "header" else [])


@contextmanager
def _loopback(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[tuple[tuple[bytes, ...], bool]],
) -> Iterator[tuple[list[bytes], list[float]]]:
    received: list[bytes] = []
    delays: list[float] = []
    release = Event()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            request = bytearray()
            while line := self.rfile.readline():
                request.extend(line)
                if line == b"\r\n":
                    break
            chunks, stall = responses[len(received)]
            received.append(bytes(request))
            for chunk in chunks:
                self.request.sendall(chunk)
            if stall:
                release.wait(5)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            monkeypatch.setattr(
                ci_pidfd_producers,
                "_connect",
                lambda deadline: socket.create_connection(
                    ("127.0.0.1", server.server_address[1]), 1
                ),
            )
            monkeypatch.setattr(ci_pidfd_producers, "_TIMEOUT", 1.0)
            monkeypatch.setattr(time, "sleep", delays.append)
            monkeypatch.setenv("GH_TOKEN", "synthetic-wire-credential")
            yield received, delays
        finally:
            release.set()
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


@pytest.mark.parametrize("status", [200, 403, 404, 502])
@pytest.mark.parametrize("full_head", [True, False])
def test_actions_loopback_stalled_response(
    monkeypatch: pytest.MonkeyPatch, status: int, *, full_head: bool
) -> None:
    line = f"HTTP/1.1 {status} Result\r\n".encode()
    chunks = (line, b"Content-Length: 1000\r\n\r\npartial") if full_head else (line,)
    with _loopback(monkeypatch, [(chunks, True), ((_http(200),), False)]) as (
        received,
        delays,
    ):
        if status == 502 and full_head:
            assert ci_pidfd_producers._api(_PROBE_ENDPOINT) == {"ok": True}
            assert len(received) == 2
            assert delays == [1]
        else:
            with pytest.raises(IsolationError, match=f"HTTP status {status}"):
                ci_pidfd_producers._api(_PROBE_ENDPOINT)
            assert len(received) == 1
            assert not delays


def test_actions_loopback_empty_close_then_chunked_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chunks = (
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n",
        b"b\r\n",
        b'{"ok":true}\r\n0\r\n\r\n',
    )
    with _loopback(monkeypatch, [((), False), (chunks, False)]) as (requests, delays):
        assert ci_pidfd_producers._api(_PROBE_ENDPOINT) == {"ok": True}
    assert len(requests) == 2
    assert delays == [1]
    assert requests[0] == requests[1]
    assert requests[0] == (
        f"GET /{_PROBE_ENDPOINT} HTTP/1.1\r\n".encode()
        + b"Host: api.github.com\r\nAuthorization: Bearer synthetic-wire-credential\r\n"
        + b"User-Agent: clinic-os-renewal-acceptance\r\n"
        + b"Accept: application/vnd.github+json\r\nX-GitHub-Api-Version: 2022-11-28\r\n"
        + b"Accept-Encoding: identity\r\nConnection: close\r\n\r\n"
    )


def test_actions_loopback_first_connect_refused_then_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (
        socket.socket() as unlistened,
        _loopback(monkeypatch, [((_http(200),), False)]) as (requests, delays),
    ):
        unlistened.bind(("127.0.0.1", 0))
        ready = ci_pidfd_producers._connect
        dials = 0

        def connect(deadline: float) -> socket.socket:
            nonlocal dials
            dials += 1
            if dials == 1:
                return socket.create_connection(
                    ("127.0.0.1", unlistened.getsockname()[1]), 1
                )
            return ready(deadline)

        monkeypatch.setattr(ci_pidfd_producers, "_connect", connect)
        assert ci_pidfd_producers._api(_PROBE_ENDPOINT) == {"ok": True}
        assert dials == 2
        assert len(requests) == 1
        assert delays == [1]


def test_actions_loopback_silent_timeout_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _loopback(monkeypatch, [((), True), ((_http(200),), False)]) as (
        requests,
        delays,
    ):
        assert ci_pidfd_producers._api(_PROBE_ENDPOINT) == {"ok": True}
        assert len(requests) == 2
        assert delays == [1]


@pytest.mark.parametrize(
    ("error", "end"),
    [
        (ConnectionRefusedError(), _End.DROPPED),
        (ConnectionResetError(), _End.DROPPED),
        (ConnectionAbortedError(), _End.DROPPED),
        (BrokenPipeError(), _End.DROPPED),
        (socket.gaierror(socket.EAI_AGAIN, "temporary"), _End.DROPPED),
        (socket.gaierror(socket.EAI_NONAME, "permanent"), _End.UNKNOWN),
        (TimeoutError(), _End.TIMEOUT),
        (ssl.SSLCertVerificationError("synthetic verifier detail"), _End.UNKNOWN),
        (ssl.SSLError(), _End.UNKNOWN),
        (OSError(), _End.UNKNOWN),
    ],
)
def test_actions_transport_end_is_typed(
    monkeypatch: pytest.MonkeyPatch, error: OSError, end: _End
) -> None:
    def connect(_deadline: float) -> socket.socket:
        raise error

    monkeypatch.setattr(ci_pidfd_producers, "_connect", connect)
    assert ci_pidfd_producers._exchange(b"request") == (b"", end)
    assert ci_pidfd_producers._decide(b"", end)[0] is (
        _Verdict.REFUSE if end is _End.UNKNOWN else _Verdict.RETRY
    )


def test_actions_tls_pins_host_and_verifies_certificates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = []

    def dial(address: tuple[str, int], _timeout: float) -> socket.socket:
        observed.append(address)
        return socket.socket()

    def wrap(
        context: ssl.SSLContext,
        sock: socket.socket,
        *,
        server_hostname: str,
        suppress_ragged_eofs: bool,
    ) -> socket.socket:
        assert context.check_hostname
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert server_hostname == "api.github.com"
        assert not suppress_ragged_eofs
        return sock.dup()

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setattr(socket, "create_connection", dial)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap)
    with ci_pidfd_producers._connect(time.monotonic() + 5):
        assert observed == [("api.github.com", 443)]


@pytest.mark.parametrize(
    ("endpoint", "credential"),
    [
        (_PROBE_ENDPOINT, ""),
        (_PROBE_ENDPOINT, "line\r\nInjection: x"),
        ("https://elsewhere.invalid/", "synthetic"),
        ("repos/../x/actions/runs/1", "synthetic"),
    ],
)
def test_actions_rejects_bad_request_before_connecting(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, credential: str
) -> None:
    calls, delays = _wire_replies(monkeypatch, [(_http(200), _End.CLOSED)])
    monkeypatch.setenv("GH_TOKEN", credential)
    with pytest.raises(IsolationError):
        ci_pidfd_producers._api(endpoint)
    assert not calls
    assert not delays


def test_actions_wire_size_limit_is_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    with _loopback(monkeypatch, [((_http(502) + b"x" * 512,), False)]) as (
        requests,
        delays,
    ):
        monkeypatch.setattr(ci_pidfd_producers, "_MAX_RESPONSE", 256)
        with pytest.raises(IsolationError, match="HTTP status 502"):
            ci_pidfd_producers._api(_PROBE_ENDPOINT)
        assert len(requests) == 1
        assert not delays


@pytest.mark.parametrize(
    ("second", "diagnostic"),
    [
        (b'{"total_count": 2, "jobs": [{"id": 2}]}', ""),
        (b'{"total_count": 3, "jobs": [{"id": 2}]}', "invalid"),
        (b'{"total_count": 2, "jobs": []}', "incomplete"),
    ],
    ids=["complete", "contradictory-count", "incomplete"],
)
def test_actions_inventory_requires_consistent_pages(
    monkeypatch: pytest.MonkeyPatch, second: bytes, diagnostic: str
) -> None:
    endpoint = "repos/example/project/actions/runs/1/attempts/2/jobs"
    calls, sleeps = _wire_replies(
        monkeypatch,
        [
            (_http(200, b'{"total_count": 2, "jobs": [{"id": 1}]}'), _End.CLOSED),
            (_http(200, second), _End.CLOSED),
        ],
    )
    if diagnostic:
        with pytest.raises(
            IsolationError, match=f"{diagnostic} Actions jobs inventory"
        ):
            ci_pidfd_producers._items(endpoint, "jobs")
    else:
        assert ci_pidfd_producers._items(endpoint, "jobs") == [{"id": 1}, {"id": 2}]
    assert [_target(call) for call in calls] == [
        f"{endpoint}?per_page=100&page={page}" for page in (1, 2)
    ]
    assert sleeps == []


_SECOND_JOBS = "/attempts/2/jobs?per_page=100&page=1"
_ARTIFACTS = "/artifacts?per_page=100&page=1"


def _r8_inventory(
    attempt: int, problem: str
) -> tuple[dict[str, Producer], dict[str, dict[str, object]]]:
    """Replay the exact r8 shard and broker against a full workflow inventory."""
    names = artifact_jobs(
        (REPOSITORY / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )
    window = ("2026-11-28T10:00:00Z", "2026-11-28T10:05:00Z")

    def row(name: str, job_id: int, span: tuple[str, str]) -> dict[str, object]:
        return {
            "name": name,
            "id": job_id,
            "run_id": _R8_RUN,
            "head_sha": _R8_HEAD,
            "status": "completed",
            "conclusion": "success",
            "started_at": span[0],
            "completed_at": span[1],
        }

    old, fresh, incident_artifacts = _r8_rows()
    if problem == "duplicate-artifact-id":
        # Change only the fresh row's ID; retain the old and new windows.
        incident_artifacts[1]["id"] = incident_artifacts[0]["id"]
    ids = {name: 1000 + index for index, name in enumerate(sorted(set(names.values())))}
    original = {
        name: {**row(name, ids[name], window), "run_attempt": 1} for name in ids
    }
    broker = names["renewal-worker-integration"]
    ids[broker] = 146676139343
    broker_window = ("2026-12-07T13:48:56Z", "2026-12-07T13:59:44Z")
    original[broker] = {**row(broker, ids[broker], broker_window), "run_attempt": 1}
    original[_R8_BROWSER] = (
        {**old, "conclusion": "success"} if attempt == 1 and not problem else old
    )
    if problem == "shared-job-id":
        original[broker]["id"] = fresh["id"]
    acceptance = {
        **row(
            "Renewal RC acceptance",
            146758865603,
            ("2026-12-07T15:38:25Z", "2026-12-07T15:39:11Z"),
        ),
        "run_attempt": 1,
        "conclusion": "failure",
    }
    next_acceptance = {
        **row(
            "Renewal RC acceptance",
            146794000046,
            ("2026-12-07T16:26:33Z", "2026-12-07T16:27:06Z"),
        ),
        "run_attempt": 2,
        "conclusion": "failure",
    }
    if problem in {"foreign-history-run", "foreign-history-sha"}:
        field, value, foreign_id = (
            ("run_id", _R8_RUN + 1, 904)
            if problem == "foreign-history-run"
            else ("head_sha", "b" * 40, 905)
        )
        original[broker] = {**original[broker], field: value, "id": foreign_id}
    first_attempt = [*original.values(), acceptance]
    if problem == "legacy-fields-missing":
        first_attempt = [
            {
                key: value
                for key, value in execution.items()
                if key not in {"run_attempt", "conclusion"}
            }
            for execution in first_attempt
        ]
    projected = [
        {
            **execution,
            "id": 146763200167 if name == broker else ids[name] + 5000,
            "head_sha": _R8_HEAD,
            "run_id": _R8_RUN,
            "run_attempt": 2,
        }
        for name, execution in original.items()
        if name != _R8_BROWSER
    ]
    artifacts: list[dict[str, object]] = []
    expected: dict[str, Producer] = {}
    for index, (artifact, name) in enumerate(sorted(names.items())):
        if artifact == _R8_ARTIFACT:
            artifacts.extend(
                incident_artifacts[:1]
                if attempt == 1 or problem == "missing-artifact"
                else incident_artifacts
            )
            expected[artifact] = {
                "attempt": attempt,
                "job_id": 146763205043 if attempt == 2 else 146676140113,
                "artifact_id": 16079498245 if attempt == 2 else 16074027862,
            }
            continue
        artifact_id = 16066867109 if name == broker else 2000 + index
        artifacts.append(
            {
                "name": artifact,
                "id": artifact_id,
                "expired": False,
                "created_at": "2026-12-07T13:59:41Z"
                if name == broker
                else "2026-11-28T10:04:00Z",
                "workflow_run": {"id": _R8_RUN, "head_sha": _R8_HEAD},
            }
        )
        expected[artifact] = {
            "attempt": 1,
            "job_id": ids[name],
            "artifact_id": artifact_id,
        }
    expected = {artifact: expected[artifact] for artifact in names}
    if problem == "unexplained-carry-upload":
        broker_artifact = next(
            row for row in artifacts if row["name"] == "renewal-worker-integration"
        )
        artifacts.append(
            {**broker_artifact, "id": 999999, "created_at": "2026-12-07T16:26:27Z"}
        )

    payload: dict[str, dict[str, object]] = {
        "": {
            "id": _R8_RUN,
            "run_attempt": attempt,
            "head_sha": "not-a-commit" if problem == "invalid-head" else _R8_HEAD,
        },
        "/attempts/1/jobs?per_page=100&page=1": {
            "total_count": len(first_attempt),
            "jobs": first_attempt,
        },
        _ARTIFACTS: {"total_count": len(artifacts), "artifacts": artifacts},
    }
    if attempt == 2:
        second_attempt = {
            "dropped-rerun": [*projected, next_acceptance],
            "rerun-only-after-502": [fresh, next_acceptance],
            "stale-projection": [
                *projected,
                {
                    **fresh,
                    "started_at": old["started_at"],
                    "completed_at": old["completed_at"],
                },
                next_acceptance,
            ],
        }.get(problem, [*projected, fresh, next_acceptance])
        payload[_SECOND_JOBS] = {
            "total_count": len(second_attempt),
            "jobs": second_attempt,
        }
    return expected, payload


def _collector_fixture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    attempt: int,
    problem: str = "",
) -> tuple[dict[str, Producer], Path, Path, list[str], list[float]]:
    expected, payload = _r8_inventory(attempt, problem)
    base = f"repos/samaronejr/clinic-os/actions/runs/{_R8_RUN}"
    reads: list[str] = []
    sleeps: list[float] = []

    def exchange(request: bytes) -> tuple[bytes, _End]:
        endpoint = _target(request)
        assert endpoint.startswith(base)
        suffix = endpoint[len(base) :]
        reads.append(suffix)
        if suffix == _SECOND_JOBS:
            if problem == "permanent-403":
                return _http(403, b""), _End.CLOSED
            if (
                problem in {"", "rerun-only-after-502"}
                and reads.count(_SECOND_JOBS) == 1
            ):
                return _http(502, b""), _End.CLOSED
        body = json.dumps(payload[suffix]).encode()
        return _http(200, body), _End.CLOSED

    monkeypatch.setattr(ci_pidfd_producers, "_exchange", exchange)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(ci_pidfd_producers, "require_pidfd_at_startup", lambda: None)
    monkeypatch.setenv("GITHUB_RUN_ID", str(_R8_RUN))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(attempt))
    monkeypatch.setenv("GITHUB_REPOSITORY", "samaronejr/clinic-os")
    monkeypatch.setenv("GITHUB_SHA", "b" * 40)
    monkeypatch.setenv("GH_TOKEN", "synthetic-wire-credential")
    metadata = tmp_path / "producers.json"
    outputs = tmp_path / "github-output"
    outputs.write_text("")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ci_pidfd_producers",
            str(REPOSITORY / ".github/workflows/ci.yml"),
            str(metadata),
            str(outputs),
        ],
    )
    return expected, metadata, outputs, reads, sleeps


@pytest.mark.parametrize("attempt", [1, 2])
def test_main_collects_every_producer_for_the_executing_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, attempt: int
) -> None:
    expected, metadata, outputs, reads, sleeps = _collector_fixture(
        monkeypatch, tmp_path, attempt=attempt
    )

    ci_pidfd_producers.main()

    written = json.loads(metadata.read_text(encoding="utf-8"))
    assert len(written["artifacts"]) == 56
    assert len({producer["artifact_id"] for producer in expected.values()}) == 56
    assert written == {
        "run_id": str(_R8_RUN),
        "attempt": attempt,
        "revision": "b" * 40,
        "artifacts": expected,
    }
    expected_line = "artifact-ids=" + ",".join(
        str(producer["artifact_id"]) for producer in expected.values()
    )
    assert outputs.read_text(encoding="utf-8") == expected_line + "\n"
    assert reads.count(_SECOND_JOBS) == (2 if attempt == 2 else 0)
    assert sleeps == ([1] if attempt == 2 else [])


@pytest.mark.parametrize(
    ("attempt", "problem", "diagnostic"),
    [
        (1, "failed-attempt-one", "did not succeed"),
        (1, "legacy-fields-missing", "missing execution attempt"),
        (2, "stale-projection", "conflicting Actions execution history"),
        (2, "dropped-rerun", "missing effective Actions job"),
        (2, "rerun-only-after-502", "missing effective Actions job"),
        (2, "missing-artifact", "expected one Actions artifact"),
        (2, "duplicate-artifact-id", "duplicate Actions artifact ID in the inventory"),
        (2, "shared-job-id", "job ID names different executions"),
        (2, "unexplained-carry-upload", "no attested execution window"),
        (2, "invalid-head", "run does not match the executing attempt"),
        (2, "foreign-history-run", "does not match the executing run"),
        (2, "foreign-history-sha", "does not match the executing run"),
        (2, "permanent-403", "HTTP status 403"),
    ],
)
def test_main_never_publishes_unproved_producer_evidence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    attempt: int,
    problem: str,
    diagnostic: str,
) -> None:
    _expected, metadata, outputs, reads, sleeps = _collector_fixture(
        monkeypatch, tmp_path, attempt=attempt, problem=problem
    )

    with pytest.raises(IsolationError, match=diagnostic):
        ci_pidfd_producers.main()

    assert not metadata.exists()
    assert outputs.read_text(encoding="utf-8") == ""
    if problem == "permanent-403":
        assert reads[-1] == _SECOND_JOBS
        assert _ARTIFACTS not in reads
    assert sleeps == ([1] if problem == "rerun-only-after-502" else [])


@pytest.mark.parametrize(
    ("failures", "status", "backoff"),
    [
        ((_BAD_403,), 403, []),
        ((_BAD_403.replace(b"403 Forbidden", b"502 Bad Gateway"),), 502, []),
        ((_http(502), _http(404)), 404, [1]),
        ((_http(502),) * 5, 502, [1, 2, 4, 8]),
    ],
    ids=["malformed-403", "malformed-502", "retry-then-404", "exhausted"],
)
def test_main_wire_refusal_never_opens_outputs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failures: tuple[bytes, ...],
    status: int,
    backoff: list[int],
) -> None:
    _expected, metadata, output, _reads, _sleeps = _collector_fixture(
        monkeypatch, tmp_path, attempt=2
    )
    _unused, pages = _r8_inventory(2, "")
    frames = [
        _http(200, json.dumps(pages[suffix]).encode())
        for suffix in ("", "/attempts/1/jobs?per_page=100&page=1")
    ]
    staged_success = _http(200, json.dumps(pages[_SECOND_JOBS]).encode())
    monkeypatch.setattr(ci_pidfd_producers, "_exchange", _REAL_EXCHANGE)
    with (
        _loopback(
            monkeypatch,
            [((frame,), False) for frame in (*frames, *failures, staged_success)],
        ) as (requests, delays),
        pytest.raises(IsolationError, match=f"HTTP status {status}"),
    ):
        ci_pidfd_producers.main()
    assert len(requests) == len(frames) + len(failures)
    assert delays == backoff
    assert not metadata.exists()
    assert output.read_bytes() == b""


@pytest.mark.parametrize("mutation", ["missing", "FAIL", "wrong-slot", "wrong-run"])
def test_acceptance_requires_matching_pidfd_evidence(
    tmp_path: Path, mutation: str
) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    record = artifacts / "renewal-python-py3.13-shard-2" / RECORD_NAME
    if mutation == "missing":
        record.unlink()
    else:
        payload = json.loads(record.read_text())
        match mutation:
            case "FAIL":
                payload["result"] = "FAIL"
            case "wrong-slot":
                payload["slot"] = "3"
            case "wrong-run":
                payload["run_id"] = "42"
        _ = record.write_text(json.dumps(payload))
    assert any(
        failure.startswith("pidfd preflight")
        for failure in validate(_workflow(), _needs(), artifacts)
    )


def test_successful_driver_that_skips_preflight_is_not_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    destination = artifacts / "renewal-actionlint"
    (destination / RECORD_NAME).unlink()
    for key, value in {
        "GITHUB_ACTIONS": "true",
        "GITHUB_JOB": "actionlint",
        "GITHUB_SHA": "a" * 40,
        "GITHUB_RUN_ID": "1234",
        "GITHUB_RUN_ATTEMPT": "1",
        "CLINIC_CI_ARTIFACT": "renewal-actionlint",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "argv", ["ci_hosted_gate", "actionlint", str(destination)])
    monkeypatch.setattr(ci_hosted_gate, "require_pidfd_at_startup", dict)

    assert ci_hosted_gate.main() == 0
    assert "pidfd preflight actionlint/actionlint: missing or invalid PASS" in validate(
        _workflow(), _needs(), artifacts
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("if", "${{ false }}"),
        ("continue-on-error", "true"),
        ("shell", "bash"),
        ("env", "{}"),
    ],
)
def test_verdict_rejects_modified_preflight_step(
    tmp_path: Path, key: str, value: str
) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    guard = "\n".join(PREFLIGHT_STEP)
    workflow = _workflow().replace(guard, guard + f"\n        {key}: {value}", 1)
    assert "workflow test: missing unconditional pidfd preflight" in validate(
        workflow, _needs(), artifacts
    )


@pytest.mark.parametrize(
    ("mutation", "diagnostic"),
    [
        ("delete", "missing unconditional pidfd preflight"),
        ("before", "missing unconditional pidfd preflight"),
        ("after", "missing unconditional pidfd preflight"),
        ("new-job", "workflow jobs do not match"),
        ("always()", "step can run after failure"),
        ("failure()", "step can run after failure"),
        ("cancelled()", "step can run after failure"),
        ("step-ignore", "run step ignores errors"),
        ("job-ignore", "overrides job execution defaults"),
        ("job-defaults", "overrides job execution defaults"),
        ("workflow-defaults", "workflow sets defaults"),
    ],
)
def test_verdict_rejects_workflow_guard_mutations(
    tmp_path: Path, mutation: str, diagnostic: str
) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    workflow = _workflow()
    guard = "\n".join(PREFLIGHT_STEP) + "\n"
    workload = "      - name: Install PDF inspection prerequisites\n"
    match mutation:
        case "delete":
            workflow = workflow.replace(guard, "", 1)
        case "before":
            workflow = workflow.replace(guard, "", 1).replace(
                "      - name: Authenticate repository snapshot\n",
                guard + "      - name: Authenticate repository snapshot\n",
                1,
            )
        case "after":
            workflow = workflow.replace(guard, "", 1).replace(
                workload, "      - run: pytest\n" + guard + workload, 1
            )
        case "new-job":
            workflow += (
                f"\n  added:\n    steps:\n      - run: {SNAPSHOT}\n"
                "      - run: pytest\n"
            )
        case "always()" | "failure()" | "cancelled()":
            workflow = workflow.replace(
                workload, workload + f"        if: ${{{{ {mutation} }}}}\n", 1
            )
        case "step-ignore":
            workflow = workflow.replace(
                workload, workload + "        continue-on-error: true\n", 1
            )
        case "job-ignore":
            workflow = workflow.replace(
                "  test:\n", "  test:\n    continue-on-error: true\n", 1
            )
        case "job-defaults":
            workflow = workflow.replace(
                "  test:\n", "  test:\n    defaults: {run: {shell: bash}}\n", 1
            )
        case "workflow-defaults":
            workflow = "defaults: {run: {shell: bash}}\n" + workflow
    assert any(
        diagnostic in failure for failure in validate(workflow, _needs(), artifacts)
    )


@pytest.mark.parametrize(
    ("step", "diagnostic"),
    [
        ("      - if: failure()\n        run: pytest\n", "step can run after failure"),
        (
            "      - name: Work\n        run: pytest\n"
            "        if: >-\n          failure()\n",
            "step can run after failure",
        ),
        ('      - run: pytest\n        "if": always()\n', "step can run after failure"),
        (
            '      - run: pytest\n        "continue-on-error": true\n',
            "run step ignores errors",
        ),
        (
            '      - {run: pytest, "if": "${{ always() }}"}\n',
            "step can run after failure",
        ),
        (
            '      - {run: pytest, "continue-on-error": true}\n',
            "run step ignores errors",
        ),
        (
            "      - name: &after failure()\n        run: echo setup\n"
            "      - {run: pytest, if: *after}\n",
            "step can run after failure",
        ),
        (
            "      - uses: actions/upload-artifact@fixture\n"
            "        continue-on-error: &ignore true\n"
            "      - {run: pytest, continue-on-error: *ignore}\n",
            "run step ignores errors",
        ),
    ],
)
def test_verdict_refuses_unsupported_step_syntax(
    tmp_path: Path, step: str, diagnostic: str
) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    workload = "      - name: Install PDF inspection prerequisites\n"
    workflow = _workflow().replace(workload, step + workload, 1)
    assert f"workflow test: {diagnostic}" in validate(workflow, _needs(), artifacts)


@pytest.mark.parametrize(
    ("job", "result"),
    [("test", "failure"), ("contracts", "cancelled"), ("renewal-browser", "skipped")],
)
def test_unsuccessful_required_job_is_rejected(
    tmp_path: Path, job: str, result: str
) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    failures = validate(_workflow(), _needs(**{job: {"result": result}}), artifacts)
    assert any(job in failure for failure in failures)


def test_missing_required_job_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    needs = _needs()
    del needs["worker-integration"]
    failures = validate(_workflow(), needs, artifacts)
    assert any("worker-integration" in failure for failure in failures)


def test_undeclared_need_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    workflow = _workflow().replace("migration-upgrade, ", "")
    failures = validate(workflow, _needs(), artifacts)
    assert any("migration-upgrade" in failure for failure in failures)


def test_dropped_suite_is_rejected(tmp_path: Path) -> None:
    suites = sorted(SUITES)
    suites.remove(FIRST_SUITE)
    artifacts = _populate(tmp_path / "artifacts")
    failures = validate(_workflow(suites), _needs(), artifacts)
    assert any(FIRST_SUITE in failure for failure in failures)


def test_unregistered_suite_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    failures = validate(
        _workflow([*sorted(SUITES), "phantom-suite"]), _needs(), artifacts
    )
    assert any("phantom-suite" in failure for failure in failures)


def test_duplicate_suite_binding_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    failures = validate(_workflow([FIRST_SUITE, *sorted(SUITES)]), _needs(), artifacts)
    assert any("more than once" in failure for failure in failures)


def test_missing_report_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    (artifacts / "shard" / FIRST_SUITE / "report.json").unlink()
    failures = validate(_workflow(), _needs(), artifacts)
    assert any(FIRST_SUITE in failure for failure in failures)


def test_malformed_report_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    _write_suite(artifacts, FIRST_SUITE, raw_report="{ not json")
    failures = validate(_workflow(), _needs(), artifacts)
    assert any("malformed" in failure for failure in failures)


def test_zero_test_report_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    _write_suite(
        artifacts,
        FIRST_SUITE,
        report=_report(FIRST_SUITE, tests=0),
        junit=(
            f'<testsuite name="{FIRST_SUITE}" tests="0" failures="0" '
            'errors="0" skipped="0"/>'
        ),
    )
    failures = validate(_workflow(), _needs(), artifacts)
    assert any("zero executed tests" in failure for failure in failures)


def test_failed_pytest_exit_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    report = _report(FIRST_SUITE)
    report["pytest_exit"] = 1
    _write_suite(artifacts, FIRST_SUITE, report=report)
    failures = validate(_workflow(), _needs(), artifacts)
    assert any("pytest exit" in failure for failure in failures)


def test_wrong_runtime_role_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    report = _report(FIRST_SUITE)
    report["runtime_role"] = "clinic_owner"
    _write_suite(artifacts, FIRST_SUITE, report=report)
    failures = validate(_workflow(), _needs(), artifacts)
    assert any("runtime role" in failure for failure in failures)


def test_missing_digest_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    report = _report(FIRST_SUITE)
    report["source_manifest_sha256"] = ""
    _write_suite(artifacts, FIRST_SUITE, report=report)
    failures = validate(_workflow(), _needs(), artifacts)
    assert any("digest" in failure for failure in failures)


def test_missing_revision_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    report = _report(FIRST_SUITE)
    report["revision_sha"] = ""
    _write_suite(artifacts, FIRST_SUITE, report=report)
    failures = validate(_workflow(), _needs(), artifacts)
    assert any("revision_sha" in failure for failure in failures)


def test_skipped_junit_case_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    junit = (
        f'<testsuite name="{FIRST_SUITE}" tests="3" failures="0" errors="0" '
        'skipped="1"><testcase name="t0"/><testcase name="t1"/>'
        '<testcase name="t2"><skipped/></testcase></testsuite>'
    )
    _write_suite(artifacts, FIRST_SUITE, junit=junit)
    failures = validate(_workflow(), _needs(), artifacts)
    assert any("skipped" in failure for failure in failures)


def test_junit_report_mismatch_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    junit = (
        f'<testsuite name="{FIRST_SUITE}" tests="9" failures="0" errors="0" '
        'skipped="0"><testcase name="t0"/></testsuite>'
    )
    _write_suite(artifacts, FIRST_SUITE, junit=junit)
    failures = validate(_workflow(), _needs(), artifacts)
    assert any("count" in failure for failure in failures)


def test_malformed_junit_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    _write_suite(artifacts, FIRST_SUITE, junit="<testsuite")
    failures = validate(_workflow(), _needs(), artifacts)
    assert any("malformed" in failure for failure in failures)


def test_diverging_source_revisions_are_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts", revision="c" * 40)
    second = sorted(SUITES)[1]
    _write_suite(artifacts, second, revision="e" * 40)
    failures = validate(_workflow(), _needs(), artifacts)
    assert any("revision" in failure for failure in failures)


def test_diverging_manifest_digests_are_accepted(tmp_path: Path) -> None:
    # The manifest digest binds per-job ledger state; only revision and
    # tree identity must agree across shards.
    artifacts = _populate(tmp_path / "artifacts", digest="a" * 64)
    second = sorted(SUITES)[1]
    _write_suite(artifacts, second, digest="b" * 64)
    assert validate(_workflow(), _needs(), artifacts) == []


def test_missing_workflow_matrix_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    workflow = "jobs:\n  renewal-acceptance:\n    needs: [test]\n"
    failures = validate(workflow, _needs(), artifacts)
    assert any("matrix" in failure for failure in failures)


ENGINE_LEGS = ["smoke@firefox", "smoke@webkit"]


def _populate_legs(root: Path) -> Path:
    _populate(root)
    for engine in ("firefox", "webkit"):
        _write_suite(root, "smoke", engine=engine)
    return root


def test_engine_legs_with_their_own_reports_are_accepted(tmp_path: Path) -> None:
    artifacts = _populate_legs(tmp_path / "artifacts")
    workflow = _workflow([*sorted(SUITES), *ENGINE_LEGS])
    assert validate(workflow, _needs(), artifacts) == []


def test_explicit_chromium_leg_is_the_bare_suite(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    suites = [s if s != "smoke" else "smoke@chromium" for s in sorted(SUITES)]
    assert validate(_workflow(suites), _needs(), artifacts) == []
    failures = validate(
        _workflow([*sorted(SUITES), "smoke@chromium"]), _needs(), artifacts
    )
    assert any("smoke is bound more than once" in failure for failure in failures)


@pytest.mark.parametrize("engine", ["netscape", "Firefox", "chrome", "safari"])
def test_unknown_engine_leg_is_rejected(tmp_path: Path, engine: str) -> None:
    artifacts = _populate_legs(tmp_path / "artifacts")
    workflow = _workflow([*sorted(SUITES), f"smoke@{engine}"])
    failures = validate(workflow, _needs(), artifacts)
    assert f"shard entry smoke@{engine} names unknown engine {engine}" in failures


@pytest.mark.parametrize("entry", ["smoke@", "@firefox", "smoke@firefox@webkit"])
def test_malformed_engine_leg_is_rejected(tmp_path: Path, entry: str) -> None:
    artifacts = _populate_legs(tmp_path / "artifacts")
    failures = validate(_workflow([*sorted(SUITES), entry]), _needs(), artifacts)
    assert f"shard entry {entry} is malformed" in failures


def test_duplicate_engine_leg_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate_legs(tmp_path / "artifacts")
    workflow = _workflow([*sorted(SUITES), *ENGINE_LEGS, "smoke@firefox"])
    failures = validate(workflow, _needs(), artifacts)
    assert "suite smoke@firefox is bound more than once" in failures


def test_engine_leg_of_unregistered_suite_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate_legs(tmp_path / "artifacts")
    workflow = _workflow([*sorted(SUITES), "phantom-suite@webkit"])
    failures = validate(workflow, _needs(), artifacts)
    assert "shard binds unregistered suite phantom-suite" in failures


@pytest.mark.parametrize("engine", ["firefox", "webkit"])
def test_formerly_chromium_only_suites_bind_engine_legs(
    tmp_path: Path, engine: str
) -> None:
    ported = ["consent", "patient-video", "clinical-history"]
    artifacts = _populate(tmp_path / "artifacts")
    for suite in ported:
        _write_suite(artifacts, suite, engine=engine)
    workflow = _workflow([*sorted(SUITES), *(f"{s}@{engine}" for s in ported)])
    assert validate(workflow, _needs(), artifacts) == []


def test_engine_leg_never_replaces_the_chromium_binding(tmp_path: Path) -> None:
    artifacts = _populate_legs(tmp_path / "artifacts")
    suites = [s for s in sorted(SUITES) if s != "smoke"]
    failures = validate(_workflow([*suites, *ENGINE_LEGS]), _needs(), artifacts)
    assert "registered suite smoke is not executed in CI" in failures


def test_missing_engine_leg_report_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    _write_suite(artifacts, "smoke", engine="firefox")
    workflow = _workflow([*sorted(SUITES), *ENGINE_LEGS])
    failures = validate(workflow, _needs(), artifacts)
    assert "suite smoke@webkit: expected exactly one report, found 0" in failures


def test_engine_leg_report_naming_another_engine_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate_legs(tmp_path / "artifacts")
    _write_suite(
        artifacts, "smoke", engine="webkit", report=_report("smoke", engine="chromium")
    )
    workflow = _workflow([*sorted(SUITES), *ENGINE_LEGS])
    failures = validate(workflow, _needs(), artifacts)
    assert "suite smoke@webkit: report names a different engine" in failures


def test_report_without_engine_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    report = _report(FIRST_SUITE)
    del report["engine"]
    _write_suite(artifacts, FIRST_SUITE, report=report)
    failures = validate(_workflow(), _needs(), artifacts)
    assert f"suite {FIRST_SUITE}: report names a different engine" in failures


def test_failing_engine_leg_is_rejected(tmp_path: Path) -> None:
    artifacts = _populate_legs(tmp_path / "artifacts")
    report = _report("smoke", engine="firefox")
    report["pytest_exit"] = 1
    _write_suite(artifacts, "smoke", engine="firefox", report=report)
    workflow = _workflow([*sorted(SUITES), *ENGINE_LEGS])
    failures = validate(workflow, _needs(), artifacts)
    assert "suite smoke@firefox: pytest exit is not zero" in failures


def test_tracked_workflow_binds_every_suite_plus_firefox_and_webkit_legs() -> None:
    workflow = (REPOSITORY / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8"
    )
    failures, legs = _binding_failures(workflow, set(SUITES))
    assert failures == []
    # Every registered suite runs on every engine (plan item 14).
    assert legs == {
        (suite, engine)
        for suite in SUITES
        for engine in ("chromium", "firefox", "webkit")
    }


@pytest.mark.parametrize("job", ["test", "python-coverage"])
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped"])
def test_python_shard_and_merge_jobs_are_required(
    tmp_path: Path,
    job: str,
    result: str,
) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    failures = validate(_workflow(), _needs(**{job: {"result": result}}), artifacts)
    assert any(f"required job {job} did not succeed" in failure for failure in failures)


@pytest.mark.parametrize("change", ["missing", "duplicate", "extra", "excluded"])
def test_rc_rejects_a_different_python_matrix(change: str) -> None:
    shards = list(SHARDS)
    valid = f"shard: {shards}"
    replacement = {
        "missing": f"shard: {shards[:-1]}",
        "duplicate": f"shard: {[*shards[:-1], shards[-2]]}",
        "extra": f"shard: {[*shards, shards[-1] + 1]}",
        "excluded": f"{valid}\n        exclude: [{{shard: {shards[-1]}}}]",
    }[change]
    workflow = _workflow()
    assert valid in workflow
    workflow = workflow.replace(valid, replacement)
    failures, _ = _binding_failures(workflow, set(SUITES))
    assert any("every Python shard exactly once" in failure for failure in failures)


def test_python_producers_bind_every_version_and_slot_to_an_actions_job() -> None:
    workflow = _workflow()
    actual = {
        artifact: job
        for artifact, job in artifact_jobs(workflow).items()
        if artifact.startswith("renewal-python-")
    }
    assert actual == {
        f"renewal-python-py{version}-shard-{shard}": (
            f"Python {version} shard {shard}/{len(SHARDS)}"
        )
        for version in PYTHONS
        for shard in SHARDS
    }


def test_rc_rejects_a_stale_python_job_name_denominator() -> None:
    valid = f"matrix.shard }}}}/{len(SHARDS)}"
    workflow = _workflow()
    assert valid in workflow
    failures, _ = _binding_failures(
        workflow.replace(valid, f"matrix.shard }}}}/{len(SHARDS) - 1}"), set(SUITES)
    )
    assert "workflow test Python job name is not machine-parseable" in failures


@pytest.mark.parametrize("version", ["3.12", "3.13"])
@pytest.mark.parametrize("number", SHARDS)
def test_rc_requires_every_python_shard_artifact(
    tmp_path: Path,
    version: str,
    number: int,
) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    shard = artifacts / f"renewal-python-py{version}-shard-{number}"
    shard.rename(shard.with_name("absent"))
    failures = validate(_workflow(), _needs(), artifacts)
    assert any(
        f"Python {version}" in failure and "artifact" in failure for failure in failures
    )


def test_rc_requires_combined_coverage_evidence(tmp_path: Path) -> None:
    artifacts = _populate(tmp_path / "artifacts")
    (artifacts / "renewal-coverage-py3.13/report.json").unlink()
    failures = validate(_workflow(), _needs(), artifacts)
    assert any("Python 3.13" in failure for failure in failures)
