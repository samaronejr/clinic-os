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
import signal
import socket
import socketserver
import ssl
import subprocess
import sys
import time
import traceback
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPSConnection
from itertools import product
from pathlib import Path
from threading import Event, Thread
from typing import TYPE_CHECKING, Any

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
_R8_ARTIFACT = "renewal-browser-1"
_R8_BROWSER = (
    "Renewal browser suites scribe-capture,amendments,end-to-end,"
    "video-recovery,agenda-slice,realtime,journey-first-day,"
    "journey-network-governance"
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
def test_producer_selector_rejects_exact_lower_attempt_copy_in_either_order(
    *, newest_first: bool
) -> None:
    first, fresh, artifacts = _r8_rows()
    rows = [fresh, first] if newest_first else [first, fresh]
    with pytest.raises(IsolationError, match="invalid execution attempt"):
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
        ("wrong-attempt", "invalid execution attempt"),
        ("changed-older-copy", "invalid execution attempt"),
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


@pytest.mark.parametrize("job_id", [True, 1.0, "1", 0, -1])
def test_selection_kills_loosening_positive_integer_job_ids(job_id: object) -> None:
    first, fresh, artifacts = _r8_rows()
    expected = {_R8_ARTIFACT: _R8_BROWSER}
    with pytest.raises(IsolationError, match="invalid Actions job ID"):
        select_producers(
            expected,
            [[first], [{**fresh, "id": job_id}]],
            artifacts,
            run_id=_R8_RUN,
            head=_R8_HEAD,
        )
    with pytest.raises(IsolationError, match="invalid execution attempt"):
        select_producers(
            expected,
            [[first], [fresh, {**first, "id": job_id}]],
            artifacts,
            run_id=_R8_RUN,
            head=_R8_HEAD,
        )


_LIST_ENDPOINT = "repos/samaronejr/clinic-os/actions/runs/47832897529/attempts/2/jobs"
_ENDPOINT = _LIST_ENDPOINT + "?per_page=100&page=1"
_SYNTHETIC_AUTH = "synthetic-wire-credential"
_BAD_HEADER = b"local-review-malformed-header-canary\r\n"


def _http(
    status: int = 200,
    body: bytes = b"{}",
    *,
    fields: bytes | None = None,
    version: bytes = b"HTTP/1.1",
) -> bytes:
    if fields is None:
        fields = f"Content-Length: {len(body)}\r\n".encode()
    return version + f" {status} Fixture\r\n".encode() + fields + b"\r\n" + body


def _chunked(body: bytes) -> bytes:
    return f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n"


@contextmanager
def _peer(
    frames: list[bytes],
    *,
    tls: ssl.SSLContext | None = None,
    stalled: Event | None = None,
) -> Iterator[tuple[int, list[bytes], list[int]]]:
    requests: list[bytes] = []
    connections: list[int] = []
    release = Event()

    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            connections.append(1)
            self.request.settimeout(5)
            try:
                peer = (
                    tls.wrap_socket(self.request, server_side=True)
                    if tls
                    else self.request
                )
            except ssl.SSLError:
                return
            with peer, peer.makefile("rb") as stream:
                request = bytearray()
                while (line := stream.readline()) and line != b"\r\n":
                    request.extend(line)
                if not request:
                    return
                requests.append(bytes(request))
                if len(requests) <= len(frames):
                    peer.sendall(frames[len(requests) - 1])
                if stalled is not None:
                    stalled.set()
                    release.wait(5)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server.server_address[1], requests, connections
        finally:
            release.set()
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


@contextmanager
def _http_fixture(
    monkeypatch: pytest.MonkeyPatch,
    frames: list[bytes],
    *,
    stalled: Event | None = None,
) -> Iterator[tuple[list[bytes], list[int]]]:
    with _peer(frames, stalled=stalled) as (port, requests, connections):

        def connect(host: str, *, context: ssl.SSLContext) -> HTTPConnection:
            assert host == "api.github.com"
            assert context.check_hostname
            assert context.verify_mode == ssl.CERT_REQUIRED
            return HTTPConnection("127.0.0.1", port, timeout=2)

        monkeypatch.setenv("GH_TOKEN", _SYNTHETIC_AUTH)
        with monkeypatch.context() as local:
            local.setattr(ci_pidfd_producers, "HTTPSConnection", connect)
            yield requests, connections


@pytest.mark.parametrize("chunked", [False, True], ids=["length", "chunked"])
def test_https_accepts_complete_object_kills_length_only(
    monkeypatch: pytest.MonkeyPatch, *, chunked: bool
) -> None:
    body = b'{"ok":true}'
    frame = (
        _http(body=_chunked(body), fields=b"Transfer-Encoding: chunked\r\n")
        if chunked
        else _http(body=body)
    )
    monkeypatch.setattr(ci_pidfd_producers, "_MAX_BODY", len(body))
    with _http_fixture(monkeypatch, [frame]) as (requests, connections):
        assert ci_pidfd_producers._api(_ENDPOINT) == ({"ok": True}, [])
    assert len(requests) == len(connections) == 1
    assert requests[0].startswith(f"GET /{_ENDPOINT} HTTP/1.1\r\n".encode())
    assert b"Authorization: Bearer " + _SYNTHETIC_AUTH.encode() + b"\r\n" in requests[0]
    assert requests[0].count(_SYNTHETIC_AUTH.encode()) == 1


@pytest.mark.parametrize(
    "status", [201, 204, 206, 302, 401, 403, 404, 408, 429, 500, 502, 503, 504]
)
def test_https_terminal_status_kills_retry_and_status_widening(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    fields = (
        b"Location: https://foreign.invalid/redirect\r\nContent-Length: 99999999\r\n"
    )
    with (
        _http_fixture(monkeypatch, [_http(status, b"", fields=fields), _http()]) as (
            requests,
            connections,
        ),
        pytest.raises(IsolationError, match=f"HTTP status {status}"),
    ):
        ci_pidfd_producers._api(_ENDPOINT)
    assert len(requests) == len(connections) == 1


def test_https_stalled_502_kills_reading_error_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stalled = Event()
    with (
        _http_fixture(
            monkeypatch,
            [_http(502, b"", fields=b"Content-Length: 1234\r\n"), _http()],
            stalled=stalled,
        ) as (requests, connections),
        pytest.raises(IsolationError, match="HTTP status 502"),
    ):
        ci_pidfd_producers._api(_ENDPOINT)
    assert stalled.is_set()
    assert len(requests) == len(connections) == 1


@pytest.mark.parametrize(
    "frame",
    [
        _http(
            body=_chunked(b"{}"),
            fields=b"Transfer-Encoding: chunked\r\n",
            version=b"HTTP/1.0",
        ),
        _http(fields=b"Content-Length: 2\r\n" + _BAD_HEADER),
        _http(fields=b"Content-Length: 3\r\n"),
        _http(fields=b"Content-Length: 1\r\n"),
        _http(body=b"2\r\n{}\r\n", fields=b"Transfer-Encoding: chunked\r\n"),
        _http(
            body=_chunked(b"{}"),
            fields=b"Content-Length: 2\r\nTransfer-Encoding: chunked\r\n",
        ),
        _http(fields=b"Content-Length: 2\r\nContent-Length: 2\r\n"),
        _http(fields=b"Content-Length: 2\r\nContent-Encoding: gzip\r\n"),
        _http(fields=b""),
        b"not HTTP",
        b"",
    ],
    ids=[
        "version",
        "defects",
        "short-valid-json",
        "overlong-truncated-frame",
        "no-zero-chunk",
        "mixed",
        "duplicate",
        "encoding",
        "no-framing",
        "invalid-status",
        "empty-close",
    ],
)
def test_https_unsound_200_kills_version_defect_and_length_bypasses(
    monkeypatch: pytest.MonkeyPatch, frame: bytes
) -> None:
    with (
        _http_fixture(monkeypatch, [frame, _http()]) as (requests, connections),
        pytest.raises(IsolationError),
    ):
        ci_pidfd_producers._api(_ENDPOINT)
    assert len(requests) == len(connections) == 1


def test_https_length_boundary_is_first_framed_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _http_fixture(
        monkeypatch, [_http(body=b"{} ", fields=b"Content-Length: 2\r\n")]
    ) as (requests, connections):
        assert ci_pidfd_producers._api(_ENDPOINT) == ({}, [])
    assert len(requests) == len(connections) == 1


@pytest.mark.parametrize("chunked", [False, True], ids=["length", "chunked"])
def test_https_body_cap_kills_unbounded_read(
    monkeypatch: pytest.MonkeyPatch, *, chunked: bool
) -> None:
    body = b"{} "
    frame = (
        _http(body=_chunked(body), fields=b"Transfer-Encoding: chunked\r\n")
        if chunked
        else _http(body=body)
    )
    monkeypatch.setattr(ci_pidfd_producers, "_MAX_BODY", len(body) - 1)
    with (
        _http_fixture(monkeypatch, [frame, _http()]) as (requests, connections),
        pytest.raises(IsolationError, match="malformed response"),
    ):
        ci_pidfd_producers._api(_ENDPOINT)
    assert len(requests) == len(connections) == 1


@pytest.mark.parametrize(
    "body", [b"[]", b'{"n":{"k":1,"k":2}}', b'{"n":NaN}', b"\xff", b"{}{}", b"{"]
)
def test_https_strict_object_kills_json_hook_removal(
    monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    with (
        _http_fixture(monkeypatch, [_http(body=body), _http()]) as (
            requests,
            connections,
        ),
        pytest.raises(IsolationError, match="malformed response"),
    ):
        ci_pidfd_producers._api(_ENDPOINT)
    assert len(requests) == len(connections) == 1


@pytest.mark.parametrize(
    "error_type",
    [
        TimeoutError,
        ConnectionRefusedError,
        ConnectionResetError,
        socket.gaierror,
        ssl.SSLCertVerificationError,
    ],
)
def test_https_typed_failure_kills_exception_retry_and_chaining(
    monkeypatch: pytest.MonkeyPatch, error_type: type[OSError]
) -> None:
    calls: list[str] = []

    def connect(host: str, **_kwargs: object) -> HTTPSConnection:
        calls.append(host)
        raise error_type(_SYNTHETIC_AUTH)

    monkeypatch.setenv("GH_TOKEN", _SYNTHETIC_AUTH)
    monkeypatch.setattr(ci_pidfd_producers, "HTTPSConnection", connect)
    with pytest.raises(IsolationError, match=error_type.__name__) as caught:
        ci_pidfd_producers._api(_ENDPOINT)
    assert calls == ["api.github.com"]
    assert _SYNTHETIC_AUTH not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize(
    "canary",
    [
        "gho_" + "fakeboundaryfixture" * 2,
        "synth-opaque-repro-fake-credential",
        "fakeOpaqueKey987",
        "synthetic-opaque-72-canary",
        f"synthetic-opaque-{len(_ENDPOINT)}-canary",
    ],
    ids=["github-shape", "separator", "short", "72", "87"],
)
@pytest.mark.parametrize("placement", ["reason", "header", "body"])
def test_https_secrecy_kills_rendering_response_or_token(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    canary: str,
    placement: str,
) -> None:
    opaque = canary.encode()
    frame = {
        "reason": b"HTTP/1.1 403 " + opaque + b"\r\nContent-Length: 0\r\n\r\n",
        "header": _http(
            502, b"", fields=b"X-Private: " + opaque + b"\r\nContent-Length: 0\r\n"
        ),
        "body": _http(body=opaque),
    }[placement]
    with _http_fixture(monkeypatch, [frame, _http()]) as (requests, connections):
        monkeypatch.setenv("GH_TOKEN", canary)
        with pytest.raises(IsolationError) as caught:
            ci_pidfd_producers._api(_ENDPOINT)
    assert len(requests) == len(connections) == 1
    assert requests[0].count(opaque) == 1
    assert b"Authorization: Bearer " + opaque + b"\r\n" in requests[0]
    assert canary not in "".join(traceback.format_exception(caught.value))
    assert all(canary not in stream for stream in capsys.readouterr())


@pytest.mark.parametrize(
    ("endpoint", "credential"),
    [
        (_ENDPOINT, ""),
        (_ENDPOINT, "invalid\r\nInserted: x"),
        ("https://foreign.invalid/", _SYNTHETIC_AUTH),
        ("repos/../x/actions/runs/1", _SYNTHETIC_AUTH),
    ],
)
def test_https_request_guards_kill_unsafe_destination_or_credential(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, credential: str
) -> None:
    with _http_fixture(monkeypatch, [_http()]) as (requests, connections):
        monkeypatch.setenv("GH_TOKEN", credential)
        with pytest.raises(IsolationError):
            ci_pidfd_producers._api(endpoint)
    assert not requests
    assert not connections


@pytest.fixture
def loopback_tls(
    tmp_path: Path, request: pytest.FixtureRequest
) -> tuple[ssl.SSLContext, Path, str]:
    key, certificate = (tmp_path / name for name in ("fixture.key", "fixture.crt"))
    mode = str(request.param)
    san = "foreign.invalid" if mode == "wrong-san" else "api.github.com"
    subprocess.run(  # noqa: S603 - fixed OpenSSL and isolated synthetic files
        (
            "/usr/bin/openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-days",
            "1",
            "-subj",
            f"/CN={san}",
            "-addext",
            f"subjectAltName=DNS:{san}",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
        ),
        capture_output=True,
        check=True,
        timeout=10,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    return context, certificate, mode


@pytest.mark.parametrize(
    "loopback_tls", ["trusted", "untrusted", "wrong-san"], indirect=True
)
def test_https_real_tls_kills_disabled_peer_verification(
    monkeypatch: pytest.MonkeyPatch,
    loopback_tls: tuple[ssl.SSLContext, Path, str],
) -> None:
    context, certificate, mode = loopback_tls
    connect = socket.create_connection
    verified_context = ssl.create_default_context
    with _peer([_http()], tls=context) as (port, requests, connections):
        addresses: list[tuple[str, int]] = []
        server_names: list[str | None] = []
        context.set_servername_callback(
            lambda _socket, name, _context: server_names.append(name)
        )

        def route(
            address: tuple[str, int],
            timeout: float | None,
            source: tuple[str, int] | None,
        ) -> socket.socket:
            addresses.append(address)
            return connect(("127.0.0.1", port), timeout, source)

        monkeypatch.setattr(socket, "create_connection", route)
        if mode != "untrusted":
            monkeypatch.setattr(
                ssl,
                "create_default_context",
                lambda: verified_context(cafile=str(certificate)),
            )
        monkeypatch.setenv("GH_TOKEN", _SYNTHETIC_AUTH)
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        if mode == "trusted":
            assert ci_pidfd_producers._api(_ENDPOINT) == ({}, [])
        else:
            with pytest.raises(IsolationError, match="SSLCertVerificationError"):
                ci_pidfd_producers._api(_ENDPOINT)
        assert addresses == [("api.github.com", 443)]
        assert server_names == ["api.github.com"]
        assert len(connections) == 1
        assert len(requests) == int(mode == "trusted")


_LISTING = f"https://api.github.com/repositories/1339065586/actions/runs/{_R8_RUN}/attempts/2/jobs"
_NEXT_LINK = f'<{_LISTING}?per_page=100&page=2>; rel="next"'


def _page(count: object, rows: list[object], *links: str) -> bytes:
    body = json.dumps({"total_count": count, "jobs": rows}).encode()
    fields = f"Content-Length: {len(body)}\r\n" + "".join(
        f"Link: {link}\r\n" for link in links
    )
    return _http(body=body, fields=fields.encode())


@pytest.mark.parametrize(
    ("frames", "count", "requests_expected"),
    [
        ([_page(0, [])], 0, 1),
        ([_page(1, [{}])], 1, 1),
        ([_page(1, [{}], "<https://foreign.invalid/next>; rel=prev")], 1, 1),
        (
            [
                _page(2, [{}], _NEXT_LINK),
                _page(2, [{}], f'<{_LISTING}>; rel="prev first"'),
            ],
            2,
            2,
        ),
        ([_page(1, [{}], _NEXT_LINK)], None, 1),
        ([_page(1, [{}], _NEXT_LINK.replace('"next"', "next"))], None, 1),
        ([_page(1, [{}], _NEXT_LINK.replace('"next"', '"prev next"'))], None, 1),
        ([_page(2, [{}])], None, 1),
        ([_page(2, [{}], _NEXT_LINK, _NEXT_LINK)], None, 1),
        ([_page(2, [{}], _NEXT_LINK), _page(3, [{}], _NEXT_LINK)], None, 2),
        ([_page(2, [], _NEXT_LINK)], None, 1),
        ([_page(1, [{}], "rel=prev")], None, 1),
        ([_page(count=True, rows=[{}])], None, 1),
        ([_page(-1, [])], None, 1),
        ([_page(1, [{}, {}])], None, 1),
        ([_page(1, [True])], None, 1),
    ],
)
def test_actions_pagination_kills_count_only_or_link_only_completion(
    monkeypatch: pytest.MonkeyPatch,
    frames: list[bytes],
    count: int | None,
    requests_expected: int,
) -> None:
    with _http_fixture(monkeypatch, [*frames, _page(2, [{}])]) as (
        requests,
        connections,
    ):
        if count is None:
            with pytest.raises(IsolationError):
                ci_pidfd_producers._items(_LIST_ENDPOINT, "jobs")
        else:
            assert ci_pidfd_producers._items(_LIST_ENDPOINT, "jobs") == [{}] * count
    assert len(requests) == len(connections) == requests_expected
    for number, request in enumerate(requests, 1):
        assert request.startswith(
            f"GET /{_LIST_ENDPOINT}?per_page=100&page={number} HTTP/1.1".encode()
        )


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
            "rerun-only": [fresh, next_acceptance],
            "bool-job-id": [*projected, {**fresh, "id": True}, next_acceptance],
            "float-job-id": [*projected, {**fresh, "id": 1.0}, next_acceptance],
            "lower-attempt-job": [*projected, fresh, old, next_acceptance],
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


def _publisher_inputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, attempt: int
) -> tuple[Path, Path]:
    monkeypatch.setattr(ci_pidfd_producers, "require_pidfd_at_startup", lambda: None)
    monkeypatch.setenv("GITHUB_RUN_ID", str(_R8_RUN))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(attempt))
    monkeypatch.setenv("GITHUB_REPOSITORY", "samaronejr/clinic-os")
    monkeypatch.setenv("GITHUB_SHA", "b" * 40)
    metadata = tmp_path / "producers.json"
    output = tmp_path / "github-output"
    output.touch()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "producer",
            str(REPOSITORY / ".github/workflows/ci.yml"),
            str(metadata),
            str(output),
        ],
    )
    return metadata, output


def _watch_publisher(
    monkeypatch: pytest.MonkeyPatch, sinks: tuple[Path, Path]
) -> list[Path]:
    opened: list[Path] = []
    real_open = Path.open

    def watch(path: Path, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - forward the pathlib call unchanged
        if path in sinks:
            opened.append(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", watch)
    return opened


def _stub_alarm(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    timers: list[float] = []

    def setitimer(which: int, value: float) -> None:
        assert which == signal.ITIMER_REAL
        timers.append(value)

    monkeypatch.setattr(signal, "setitimer", setitimer)
    monkeypatch.setattr(
        ci_pidfd_producers,
        "_arm_deadline",
        lambda: setitimer(signal.ITIMER_REAL, 120.0),
    )
    return timers


def _inventory_frames(pages: dict[str, dict[str, object]], attempt: int) -> list[bytes]:
    keys = ["", "/attempts/1/jobs?per_page=100&page=1"]
    if attempt == 2:
        keys.append(_SECOND_JOBS)
    keys.append(_ARTIFACTS)
    return [_http(body=json.dumps(pages[key]).encode()) for key in keys]


@pytest.mark.parametrize("attempt", [1, 2])
def test_main_collects_every_producer_for_the_executing_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, attempt: int
) -> None:
    expected, pages = _r8_inventory(attempt, "")
    sinks = _publisher_inputs(monkeypatch, tmp_path, attempt)
    opened = _watch_publisher(monkeypatch, sinks)
    timers = _stub_alarm(monkeypatch)
    with _http_fixture(monkeypatch, _inventory_frames(pages, attempt)) as (
        requests,
        connections,
    ):
        ci_pidfd_producers.main()

    assert opened == list(sinks)
    assert timers == [120.0, 0]
    written = json.loads(sinks[0].read_text(encoding="utf-8"))
    assert len(written["artifacts"]) == 25
    assert written == {
        "run_id": str(_R8_RUN),
        "attempt": attempt,
        "revision": "b" * 40,
        "artifacts": expected,
    }
    expected_line = "artifact-ids=" + ",".join(
        str(row["artifact_id"]) for row in expected.values()
    )
    assert sinks[1].read_text(encoding="utf-8") == expected_line + "\n"
    assert len(requests) == len(connections) == attempt + 2
    assert sum(_SECOND_JOBS.encode() in request for request in requests) == attempt - 1


@pytest.mark.parametrize(
    ("attempt", "problem", "diagnostic"),
    [
        (1, "failed-attempt-one", "did not succeed"),
        (1, "legacy-fields-missing", "missing execution attempt"),
        (2, "stale-projection", "conflicting Actions execution history"),
        (2, "dropped-rerun", "missing effective Actions job"),
        (2, "rerun-only", "missing effective Actions job"),
        (2, "missing-artifact", "expected one Actions artifact"),
        (2, "duplicate-artifact-id", "duplicate Actions artifact ID in the inventory"),
        (2, "shared-job-id", "job ID names different executions"),
        (2, "unexplained-carry-upload", "no attested execution window"),
        (2, "invalid-head", "run does not match the executing attempt"),
        (2, "foreign-history-run", "does not match the executing run"),
        (2, "foreign-history-sha", "does not match the executing run"),
        (2, "bool-job-id", "invalid Actions job ID"),
        (2, "float-job-id", "invalid Actions job ID"),
        (2, "lower-attempt-job", "invalid execution attempt"),
    ],
)
def test_main_never_publishes_unproved_producer_evidence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    attempt: int,
    problem: str,
    diagnostic: str,
) -> None:
    _expected, pages = _r8_inventory(attempt, problem)
    sinks = _publisher_inputs(monkeypatch, tmp_path, attempt)
    opened = _watch_publisher(monkeypatch, sinks)
    timers = _stub_alarm(monkeypatch)
    with (
        _http_fixture(monkeypatch, _inventory_frames(pages, attempt)),
        pytest.raises(IsolationError, match=diagnostic),
    ):
        ci_pidfd_producers.main()
    assert not opened
    assert timers == [120.0, 0]


@pytest.mark.parametrize(
    ("frame", "diagnostic"),
    [
        (_http(403, b"", fields=_BAD_HEADER), "HTTP status 403"),
        (_http(502, b"", fields=_BAD_HEADER), "HTTP status 502"),
        (_http(502, b"", fields=b"Content-Length: 0\r\n"), "HTTP status 502"),
        (_http(fields=b"Content-Length: 3\r\n"), "malformed response"),
    ],
    ids=["malformed-403", "malformed-502", "valid-502", "short-valid-json"],
)
def test_main_wire_refusal_kills_retry_and_early_sink_open(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    frame: bytes,
    diagnostic: str,
) -> None:
    _unused, pages = _r8_inventory(2, "")
    sinks = _publisher_inputs(monkeypatch, tmp_path, 2)
    opened = _watch_publisher(monkeypatch, sinks)
    timers = _stub_alarm(monkeypatch)
    frames = _inventory_frames(pages, 2)
    frames.insert(2, frame)
    with (
        _http_fixture(monkeypatch, frames) as (requests, connections),
        pytest.raises(IsolationError, match=diagnostic),
    ):
        ci_pidfd_producers.main()
    assert not opened
    assert timers == [120.0, 0]
    assert len(requests) == len(connections) == 3


def test_main_contradictory_artifact_page_kills_ignoring_next(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _unused, pages = _r8_inventory(2, "")
    sinks = _publisher_inputs(monkeypatch, tmp_path, 2)
    opened = _watch_publisher(monkeypatch, sinks)
    _stub_alarm(monkeypatch)
    frames = _inventory_frames(pages, 2)
    body = json.dumps(pages[_ARTIFACTS]).encode()
    frames[-1] = _http(
        body=body,
        fields=(
            (
                f"Content-Length: {len(body)}\r\n"
                "Link: <https://foreign.invalid/ignored>; rel=next\r\n"
            ).encode()
        ),
    )
    conflict = {**_r8_rows()[2][-1], "id": 300000}
    frames.append(
        _http(body=json.dumps({"total_count": 57, "artifacts": [conflict]}).encode())
    )
    with (
        _http_fixture(monkeypatch, frames) as (requests, connections),
        pytest.raises(
            IsolationError, match="contradictory Actions artifacts pagination"
        ),
    ):
        ci_pidfd_producers.main()
    assert not opened
    assert len(requests) == len(connections) == 4


@pytest.mark.parametrize("reject", [False, True])
def test_main_deadline_order_kills_late_arm_or_late_disarm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, reject: bool
) -> None:
    sinks = _publisher_inputs(monkeypatch, tmp_path, 1)
    events: list[str] = []
    active = False
    open_path = Path.open
    run = {"id": _R8_RUN, "run_attempt": 1, "head_sha": _R8_HEAD}

    def timer(which: int, seconds: float) -> None:
        nonlocal active
        assert which == signal.ITIMER_REAL
        assert seconds in (0, 120.0)
        active = bool(seconds)
        events.append("arm" if active else "disarm")

    def api(_endpoint: str) -> tuple[dict[str, object], list[str]]:
        assert active
        events.append("network")
        if reject:
            ci_pidfd_producers._fail("fixture failure")
        return run, []

    def watch(path: Path, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - forward pathname I/O
        if path in sinks:
            assert not active
            events.append(path.name)
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", watch)
    monkeypatch.setattr(signal, "setitimer", timer)
    monkeypatch.setattr(
        ci_pidfd_producers, "_arm_deadline", lambda: timer(signal.ITIMER_REAL, 120.0)
    )
    monkeypatch.setattr(ci_pidfd_producers, "_api", api)
    monkeypatch.setattr(ci_pidfd_producers, "_items", lambda *_: [])
    monkeypatch.setattr(ci_pidfd_producers, "select_producers", lambda *_a, **_kw: {})
    if reject:
        with pytest.raises(IsolationError, match="fixture failure"):
            ci_pidfd_producers.main()
    else:
        ci_pidfd_producers.main()
    assert events == [
        "arm",
        "network",
        "disarm",
        *([] if reject else [p.name for p in sinks]),
    ]


_ALARM_CHILD = """
import os, signal, socket, sys
from http.client import HTTPConnection
from pathlib import Path
from threading import Event
from ops.testing import ci_pidfd_producers as p

mode, port = sys.argv[1:3]
sys.argv = ["producer", *sys.argv[3:]]
metadata, output = map(Path, sys.argv[2:])
real_open = Path.open
def open_path(path, *args, **kwargs):
    if path in (metadata, output):
        print("UNSAFE OPEN", flush=True)
    return real_open(path, *args, **kwargs)
Path.open = open_path
signal.signal(signal.SIGALRM, signal.SIG_IGN)
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
p._DEADLINE_SECONDS = 0.45
p.require_pidfd_at_startup = lambda: None
if mode == "addresses":
    real_socket = socket.socket
    stop = Event()
    addresses = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", n))
        for n in (1, 2)
    ]
    socket.getaddrinfo = lambda *args, **kwargs: addresses
    class Dial(real_socket):
        def connect(self, address):
            print(f"address {address[1]}", flush=True)
            if address[1] == 1:
                raise ConnectionRefusedError
            stop.wait(4)
            raise TimeoutError
    socket.socket = Dial
else:
    p.HTTPSConnection = lambda host, *, context: HTTPConnection("127.0.0.1", int(port))
p.main()
"""


@pytest.mark.parametrize("mode", ["silent", "addresses"])
def test_process_alarm_kills_inherited_mask_handler_and_per_address_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    sinks = _publisher_inputs(monkeypatch, tmp_path, 1)
    monkeypatch.setenv("GH_TOKEN", _SYNTHETIC_AUTH)
    stalled = Event()
    with _peer([b""], stalled=stalled) as (port, requests, _connections):
        start = time.monotonic()
        result = subprocess.run(  # noqa: S603 - fixed interpreter and synthetic local probe
            (
                sys.executable,
                "-B",
                "-c",
                _ALARM_CHILD,
                mode,
                str(port),
                str(REPOSITORY / ".github/workflows/ci.yml"),
                *(str(path) for path in sinks),
            ),
            cwd=REPOSITORY,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        elapsed = time.monotonic() - start
    assert result.returncode == -signal.SIGALRM
    assert elapsed < 4
    assert "UNSAFE OPEN" not in result.stdout
    if mode == "addresses":
        assert result.stdout.splitlines() == ["address 1", "address 2"]
    else:
        assert stalled.is_set()
        assert len(requests) == 1
    assert not sinks[0].exists()
    assert sinks[1].read_bytes() == b""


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


_REPRESENTATIVE_ENGINE_SUITES = frozenset(
    {
        "smoke",
        "primitives",
        "workspace",
        "agenda-grid",
        "clinician-video",
        "patient-video",
        "video-recovery",
        "realtime",
        "device-capabilities",
        "portal",
    }
)


def test_tracked_workflow_binds_every_suite_plus_firefox_and_webkit_legs() -> None:
    workflow = (REPOSITORY / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8"
    )
    failures, legs = _binding_failures(workflow, set(SUITES))
    assert failures == []
    # Every registered suite runs on Chromium; cross-engine representative
    # suites run on Firefox and WebKit.
    assert legs == {(suite, "chromium") for suite in SUITES} | {
        (suite, engine)
        for suite in _REPRESENTATIVE_ENGINE_SUITES
        for engine in ("firefox", "webkit")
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
