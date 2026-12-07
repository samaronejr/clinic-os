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
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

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


def _fake_gh(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[subprocess.CompletedProcess[bytes] | BaseException],
) -> tuple[list[tuple[str, ...]], list[float]]:
    """Install a deterministic gh CLI double; return (calls, sleep) records."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/gh")
    calls: list[tuple[str, ...]] = []
    sleeps: list[float] = []

    def run(
        argv: tuple[str, ...], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        outcome = responses[min(len(calls) - 1, len(responses) - 1)]
        if isinstance(outcome, BaseException):
            raise outcome
        if kwargs.get("check"):
            outcome.check_returncode()
        return outcome

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    return calls, sleeps


def _gh_response(
    status: int, *, body: bytes = b"", stderr: bytes = b""
) -> subprocess.CompletedProcess[bytes]:
    # gh writes LF after the status line and CRLF after each header.
    headers = f"HTTP/2.0 {status} Status\nContent-Type: application/json\r\n\r\n"
    return subprocess.CompletedProcess(
        ("gh",), int(status != 200), headers.encode() + body, stderr
    )


_TRUE_403 = (
    b"Policy check saw an upstream error (HTTP 502)\nAccess to this run is forbidden."
)
_TRUE_502 = b"Prior check gave a status (HTTP 404)\nGateway failure."


@pytest.mark.parametrize(
    ("status", "stderr"),
    [
        (502, b"gh: Server Error (HTTP 502)\n"),
        (503, b"gh: HTTP 503\n"),
        (502, b"gh: " + _TRUE_502 + b" (HTTP 502)\n"),
    ],
    ids=["502", "bare-503", "502-with-404-message"],
)
def test_actions_api_recovers_from_a_transient_server_error(
    monkeypatch: pytest.MonkeyPatch, status: int, stderr: bytes
) -> None:
    endpoint = "repos/example/project/actions/runs/1234/attempts/2/jobs"
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            _gh_response(
                status,
                body=json.dumps({"message": stderr.decode()}).encode(),
                stderr=stderr,
            ),
            _gh_response(200, body=b'{"ok": true}'),
        ],
    )

    assert ci_pidfd_producers._api(endpoint) == {"ok": True}
    assert calls == [("/usr/bin/gh", "api", "--include", endpoint)] * 2
    assert sleeps == [1]


@pytest.mark.parametrize(
    "staged_success", [True, False], ids=["then-200", "persistent"]
)
@pytest.mark.parametrize(
    ("stderr", "status"),
    [
        (b"gh: Forbidden (HTTP 403)\n", 403),
        (b"gh: Not Found (HTTP 404)\n", 404),
        (b"gh: permanent failure (HTTP 400)\n", 400),
        # The exact reviewer probe strings: the CLI renders the bare fallback
        # when the response body has no message, and the response message can
        # itself contain newlines ahead of the status.
        (b"gh: HTTP 403\n", 403),
        (b"gh: HTTP 404\n", 404),
        (
            b"gh: Organization policy requires additional authorization.\n"
            b"Consult the owner. (HTTP 403)\n",
            403,
        ),
        (b"gh: " + _TRUE_403 + b" (HTTP 403)\n", 403),
    ],
    ids=[
        "403",
        "404",
        "400",
        "bare-403",
        "bare-404",
        "multiline-403",
        "403-with-502-message",
    ],
)
def test_actions_api_refuses_a_client_error_without_retrying(
    monkeypatch: pytest.MonkeyPatch, stderr: bytes, status: int, *, staged_success: bool
) -> None:
    endpoint = "repos/example/project/actions/runs/1234/attempts/2/jobs"
    message = stderr.removeprefix(b"gh: ").removesuffix(f" (HTTP {status})\n".encode())
    failure = _gh_response(
        status, body=json.dumps({"message": message.decode()}).encode(), stderr=stderr
    )
    replies: list[subprocess.CompletedProcess[bytes] | BaseException] = [failure]
    if staged_success:
        replies.append(_gh_response(200, body=b'{"ok": true}'))
    calls, sleeps = _fake_gh(monkeypatch, replies)

    with pytest.raises(IsolationError) as caught:
        ci_pidfd_producers._api(endpoint)
    assert f"HTTP status {status}" in str(caught.value)
    assert endpoint in str(caught.value)
    assert len(calls) == 1
    assert sleeps == []


def test_actions_api_stops_at_a_client_error_after_a_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            _gh_response(502, stderr=b"gh: HTTP 502\n"),
            _gh_response(404, stderr=b"gh: HTTP 404\n"),
            _gh_response(200, body=b'{"ok": true}'),
        ],
    )
    with pytest.raises(IsolationError, match="HTTP status 404"):
        ci_pidfd_producers._api(
            "repos/example/project/actions/runs/1234/attempts/2/jobs"
        )
    assert len(calls) == 2
    assert sleeps == [1]


def test_actions_api_refuses_a_nontransient_server_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            _gh_response(501, stderr=b"gh: HTTP 501\n"),
            _gh_response(200, body=b'{"ok": true}'),
        ],
    )
    with pytest.raises(IsolationError, match="HTTP status 501"):
        ci_pidfd_producers._api("repos/example/actions/runs/1")
    assert len(calls) == 1
    assert sleeps == []


@pytest.mark.parametrize(
    "spoofed", [False, True], ids=["plain", "502-with-404-message"]
)
def test_actions_api_surfaces_a_persistent_server_error_after_bounded_retries(
    monkeypatch: pytest.MonkeyPatch, *, spoofed: bool
) -> None:
    endpoint = "repos/example/actions/runs/1/attempts/2/jobs"
    message = _TRUE_502 if spoofed else b"Server Error"
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            _gh_response(
                502,
                body=json.dumps({"message": message.decode()}).encode(),
                stderr=b"gh: " + message + b" (HTTP 502)\n",
            )
        ],
    )

    with pytest.raises(IsolationError) as caught:
        ci_pidfd_producers._api(endpoint)
    assert "HTTP status 502" in str(caught.value)
    assert endpoint in str(caught.value)
    assert len(calls) == 5
    assert sleeps == [1, 2, 4, 8]


@pytest.mark.parametrize(
    "secret",
    [
        "gho_" + "fakeboundaryfixture" * 2,
        "synth-opaque-repro-fake-credential",
        "fakeOpaqueKey987",
        "synthetic-opaque-72-canary",
    ],
    ids=["github-shaped", "separator-rich", "short", "opaque"],
)
def test_actions_api_never_surfaces_token_material(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], secret: str
) -> None:
    endpoint = (
        "repos/samaronejr/clinic-os/actions/runs/47832897529"
        "/attempts/2/jobs?per_page=100&page=1"
    )
    monkeypatch.setenv("GH_TOKEN", secret)
    for response in (
        _gh_response(
            403,
            stderr=f"gh: diagnostic {secret} (HTTP 403)\n".encode(),
        ),
        _gh_response(
            502,
            stderr=f"gh: server diagnostic {secret} (HTTP 502)\n".encode(),
        ),
        subprocess.CompletedProcess(
            ("gh",),
            1,
            stdout=b'{"message": "' + secret.encode() + b'"}\n',
            stderr=f"gh: diagnostic {secret}\n".encode(),
        ),
    ):
        calls, _sleeps = _fake_gh(monkeypatch, [response])
        try:
            _ = int(secret)
        except ValueError:
            # Deliberately active context containing the canary.
            with pytest.raises(IsolationError) as caught:
                ci_pidfd_producers._api(endpoint)
            assert secret not in "".join(traceback.format_exception(caught.value))
        else:
            pytest.fail("Expected a non-numeric synthetic canary")
        assert all(secret not in str(argv) for argv in calls)
        assert all(secret not in output for output in capsys.readouterr())


@pytest.mark.parametrize("has_status", [False, True])
def test_actions_api_never_surfaces_a_body_only_secret(
    monkeypatch: pytest.MonkeyPatch, *, has_status: bool
) -> None:
    # stderr carries nothing parseable and nothing secret; the response body
    # alone holds the secret. Any restoration of the stdout fallback fails
    # this test.
    canary = "synthetic-opaque-72-canary"
    endpoint = "repos/example/actions/runs/1"
    body = json.dumps(
        {"message": canary, "documentation_url": "https://docs.github.com"}
    ).encode()
    monkeypatch.setenv("GH_TOKEN", canary)
    response = (
        _gh_response(403, body=body)
        if has_status
        else subprocess.CompletedProcess(("gh",), 1, stdout=body, stderr=b"")
    )
    calls, _sleeps = _fake_gh(monkeypatch, [response])

    with pytest.raises(IsolationError) as caught:
        ci_pidfd_producers._api(endpoint)
    rendered = "".join(traceback.format_exception(caught.value))
    assert canary not in rendered
    assert "documentation_url" not in rendered
    assert all(canary not in str(argv) for argv in calls)
    assert len(calls) == 1


@pytest.mark.parametrize("placement", ["stderr", "stdout"])
def test_actions_api_never_surfaces_the_original_r8_canary(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    placement: str,
) -> None:
    endpoint = (
        "repos/samaronejr/clinic-os/actions/runs/47832897529"
        "/attempts/2/jobs?per_page=100&page=1"
    )
    canary = f"synthetic-opaque-{len(endpoint)}-canary"
    monkeypatch.setenv("GH_TOKEN", canary)
    argv = ("/usr/bin/gh", "api", "--include", endpoint)
    if placement == "stderr":
        response = _gh_response(
            502, stderr=f"gh: server diagnostic {canary} (HTTP 502)\n".encode()
        )
        expected_sleeps = [1, 2, 4, 8]
        diagnostic = "HTTP status 502"
    else:
        response = subprocess.CompletedProcess(
            argv, 1, stdout=json.dumps({"message": canary}).encode(), stderr=b""
        )
        expected_sleeps = []
        diagnostic = "without an HTTP status"
    calls, sleeps = _fake_gh(monkeypatch, [response])

    with pytest.raises(IsolationError, match=diagnostic) as caught:
        ci_pidfd_producers._api(endpoint)
    assert canary not in "".join(traceback.format_exception(caught.value))
    assert all(canary not in str(call) for call in calls)
    assert all(canary not in output for output in capsys.readouterr())
    assert calls == [argv] * (len(expected_sleeps) + 1)
    assert sleeps == expected_sleeps


@pytest.mark.parametrize(
    "stderr",
    [
        b"error connecting to api.github.com\n",
        (
            b'Get "http://127.0.0.1:48295/local-ci-status-fixture": '
            b"dial tcp 127.0.0.1:48295: connect: connection refused\n"
        ),
        (
            b'Get "https://api.github.com/repos/example/project/actions/runs/1234'
            b'/attempts/2/jobs": proxyconnect tcp: dial tcp 127.0.0.1:48295: '
            b"connect: connection refused\n"
        ),
        b"read tcp 127.0.0.1:48295->127.0.0.1:443: read: connection reset by peer\n",
        b"",
    ],
    ids=["dns", "b1-direct-refusal", "b1-proxy-refusal", "reset", "no-diagnostic"],
)
def test_actions_api_retries_a_connection_failure(
    monkeypatch: pytest.MonkeyPatch, stderr: bytes
) -> None:
    endpoint = "repos/example/project/actions/runs/1234/attempts/2/jobs"
    argv = ("/usr/bin/gh", "api", "--include", endpoint)
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=stderr),
            subprocess.CompletedProcess(
                argv, 0, stdout=b'HTTP/2.0 200 OK\n\r\n{"ok":true}', stderr=b""
            ),
        ],
    )

    assert ci_pidfd_producers._api(endpoint) == {"ok": True}
    assert calls == [argv] * 2
    assert sleeps == [1]


@pytest.mark.parametrize(
    "stderr",
    [b"", b"invalid gh configuration\n", b"gh: Server Error (HTTP 502)\n"],
    ids=["silent", "configuration-diagnostic", "status-like-diagnostic"],
)
def test_actions_api_bounds_statusless_failures_without_trusting_stderr(
    monkeypatch: pytest.MonkeyPatch, stderr: bytes
) -> None:
    endpoint = "repos/example/actions/runs/1"
    calls, sleeps = _fake_gh(
        monkeypatch,
        [subprocess.CompletedProcess(("gh",), 1, stdout=b"", stderr=stderr)],
    )

    with pytest.raises(IsolationError, match="without an HTTP status") as caught:
        ci_pidfd_producers._api(endpoint)
    assert endpoint in str(caught.value)
    assert not stderr or stderr.decode().strip() not in str(caught.value)
    assert len(calls) == 5
    assert sleeps == [1, 2, 4, 8]


@pytest.mark.parametrize(
    ("returncode", "stdout"),
    [(4, b""), (0, b""), (1, b'{"message":"Server Error"}')],
    ids=["authentication-required", "missing-success-frame", "unframed-body"],
)
def test_actions_api_refuses_invalid_cli_results_without_retrying(
    monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: bytes
) -> None:
    # Status-less exit 1 can be retried only when no response bytes arrived.
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            subprocess.CompletedProcess(
                ("gh",),
                returncode,
                stdout=stdout,
                stderr=b"gh: Server Error (HTTP 502)\n",
            ),
            _gh_response(200, body=b'{"ok": true}'),
        ],
    )

    with pytest.raises(IsolationError) as caught:
        ci_pidfd_producers._api("repos/example/actions/runs/1")
    assert "without an HTTP status" in str(caught.value)
    assert len(calls) == 1
    assert sleeps == []


@pytest.mark.parametrize(
    "body", [b"not JSON", b"\xff", b"[]"], ids=["syntax", "encoding", "array"]
)
def test_actions_api_refuses_malformed_success_without_retrying(
    monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    calls, sleeps = _fake_gh(
        monkeypatch,
        [_gh_response(200, body=body), _gh_response(200, body=b'{"ok": true}')],
    )
    with pytest.raises(IsolationError, match="Actions metadata is malformed"):
        ci_pidfd_producers._api("repos/example/actions/runs/1")
    assert len(calls) == 1
    assert sleeps == []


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
    endpoint = "repos/example/actions/runs/1/attempts/2/jobs"
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            _gh_response(200, body=b'{"total_count": 2, "jobs": [{"id": 1}]}'),
            _gh_response(200, body=second),
        ],
    )
    if diagnostic:
        with pytest.raises(
            IsolationError, match=f"{diagnostic} Actions jobs inventory"
        ):
            ci_pidfd_producers._items(endpoint, "jobs")
    else:
        assert ci_pidfd_producers._items(endpoint, "jobs") == [{"id": 1}, {"id": 2}]
    assert [call[-1] for call in calls] == [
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
                incident_artifacts
                if problem != "missing-artifact"
                else incident_artifacts[:1]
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

    payload: dict[str, dict[str, object]] = {
        "": {"id": _R8_RUN, "run_attempt": attempt, "head_sha": _R8_HEAD},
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
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/gh")

    def run(
        argv: tuple[str, ...], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        endpoint = argv[-1]
        assert endpoint.startswith(base)
        suffix = endpoint[len(base) :]
        reads.append(suffix)
        if suffix == _SECOND_JOBS:
            if problem == "permanent-403":
                return _gh_response(403, stderr=b"gh: Forbidden (HTTP 403)\n")
            if (
                problem in {"", "rerun-only-after-502"}
                and reads.count(_SECOND_JOBS) == 1
            ):
                return _gh_response(502, stderr=b"gh: HTTP 502\n")
        body = json.dumps(payload[suffix]).encode()
        return _gh_response(200, body=body)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(ci_pidfd_producers, "require_pidfd_at_startup", lambda: None)
    monkeypatch.setenv("GITHUB_RUN_ID", str(_R8_RUN))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(attempt))
    monkeypatch.setenv("GITHUB_REPOSITORY", "samaronejr/clinic-os")
    monkeypatch.setenv("GITHUB_SHA", "b" * 40)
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


def test_actions_api_treats_a_cli_timeout_as_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            subprocess.TimeoutExpired(("gh",), 45),
            _gh_response(200, body=b'{"ok": true}'),
        ],
    )

    assert ci_pidfd_producers._api("repos/example/actions/runs/1") == {"ok": True}
    assert len(calls) == 2
    assert sleeps == [1]


@pytest.mark.parametrize("status", [403, 404, 502])
@pytest.mark.parametrize(
    "staged_success", [True, False], ids=["then-200", "persistent"]
)
def test_actions_api_keeps_known_status_when_body_times_out(
    monkeypatch: pytest.MonkeyPatch, status: int, *, staged_success: bool
) -> None:
    endpoint = "repos/example/project/actions/runs/1234/attempts/2/jobs"
    argv = ("/usr/bin/gh", "api", "--include", endpoint)
    canary = "test-only-transport-canary"
    partial = _gh_response(status, body=b"partial " + canary.encode())
    replies: list[subprocess.CompletedProcess[bytes] | BaseException] = [
        subprocess.TimeoutExpired(argv, 45, output=partial.stdout, stderr=b"")
    ]
    if staged_success:
        replies.append(_gh_response(200, body=b'{"total_count":0,"jobs":[]}'))
    calls, sleeps = _fake_gh(monkeypatch, replies)

    if status == 502 and staged_success:
        assert ci_pidfd_producers._api(endpoint) == {"total_count": 0, "jobs": []}
    else:
        with pytest.raises(IsolationError, match=f"HTTP status {status}") as caught:
            ci_pidfd_producers._api(endpoint)
        assert endpoint in str(caught.value)
        assert canary not in "".join(traceback.format_exception(caught.value))
    expected_sleeps = ([1] if staged_success else [1, 2, 4, 8]) if status == 502 else []
    assert sleeps == expected_sleeps
    assert calls == [argv] * (len(expected_sleeps) + 1)


def test_actions_api_bounds_timeouts_without_surfacing_their_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            subprocess.TimeoutExpired(
                ("gh",), 45, output=b"fakeoutputboundary", stderr=b"fakestderrboundary"
            )
        ],
    )
    with pytest.raises(IsolationError, match="timed out") as caught:
        ci_pidfd_producers._api(
            "repos/example/project/actions/runs/1234/attempts/2/jobs"
        )
    rendered = "".join(traceback.format_exception(caught.value))
    assert "fakeoutputboundary" not in rendered
    assert "fakestderrboundary" not in rendered
    assert len(calls) == 5
    assert sleeps == [1, 2, 4, 8]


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
