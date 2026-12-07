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
    else:
        second_attempt = []
    artifact = {
        "name": "renewal-first",
        "id": 10,
        "expired": False,
        # The failed rerun's own artifact exists for the failure case, so
        # only the conclusion guard can refuse it.
        "created_at": (
            "2026-11-28T11:04:00Z" if latest == "failure" else "2026-11-28T10:04:00Z"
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
    foreign_row = {**row, foreign: 42 if foreign == "run_id" else "b" * 40}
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


def test_producer_selector_refuses_conflicting_latest_executions() -> None:
    # The reviewer replay of the real incident rows: a contradictory same-run
    # row carrying the failed attempt-1 window must never bind artifact
    # 16074027862 over the fresh artifact 16079498245, whichever order the
    # inventory returns the rows in.
    run_id = 47832897529
    head = "4ab4080b4bc26eb3bb700b8680a22dd0a4f30a86"
    artifact = "renewal-browser-31"
    name = (
        "Renewal browser suites acceptance-scenarios,acceptance-scenarios@firefox"
        ",acceptance-scenarios@webkit"
    )
    base = {"name": name, "run_id": run_id, "head_sha": head, "status": "completed"}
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
    conflict = {**first, "run_attempt": 2, "conclusion": "success", "id": 906}
    meta = {
        "name": artifact,
        "expired": False,
        "workflow_run": {"id": run_id, "head_sha": head},
    }
    artifacts = [
        {**meta, "id": 16074027862, "created_at": "2026-12-07T15:24:44Z"},
        {**meta, "id": 16079498245, "created_at": "2026-12-07T16:26:27Z"},
    ]

    assert select_producers(
        {artifact: name}, [[first], [fresh]], artifacts, run_id=run_id, head=head
    ) == {artifact: {"attempt": 2, "job_id": 146763205043, "artifact_id": 16079498245}}
    for rows in ([conflict, fresh], [fresh, conflict]):
        with pytest.raises(IsolationError, match="ambiguous effective Actions job"):
            select_producers(
                {artifact: name}, [[first], rows], artifacts, run_id=run_id, head=head
            )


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
        return outcome

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    return calls, sleeps


def test_actions_api_recovers_from_a_transient_server_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            subprocess.CompletedProcess(
                ("gh",),
                1,
                stdout=b'{   "message": "Server Error" }\n',
                stderr=b"gh: Server Error (HTTP 502)\n",
            ),
            subprocess.CompletedProcess(("gh",), 0, stdout=b'{"ok": true}', stderr=b""),
        ],
    )

    assert ci_pidfd_producers._api("repos/example/actions/runs/1") == {"ok": True}
    assert len(calls) == 2
    assert sleeps == [1]
    assert all(call[:2] == ("/usr/bin/gh", "api") and len(call) == 3 for call in calls)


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
    ],
)
def test_actions_api_refuses_a_client_error_without_retrying(
    monkeypatch: pytest.MonkeyPatch, stderr: bytes, status: int
) -> None:
    endpoint = "repos/example/actions/runs/1/attempts/2/jobs"
    failure = subprocess.CompletedProcess(("gh",), 1, stdout=b"", stderr=stderr)
    success = subprocess.CompletedProcess(
        ("gh",), 0, stdout=b'{"ok": true}', stderr=b""
    )
    calls, sleeps = _fake_gh(monkeypatch, [failure, success])

    with pytest.raises(IsolationError) as caught:
        ci_pidfd_producers._api(endpoint)
    assert str(status) in str(caught.value)
    assert endpoint in str(caught.value)
    assert len(calls) == 1
    assert sleeps == []


def test_actions_api_surfaces_a_persistent_server_error_after_bounded_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = "repos/example/actions/runs/1/attempts/2/jobs"
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            subprocess.CompletedProcess(
                ("gh",),
                1,
                stdout=b'{"message": "Server Error"}\n',
                stderr=b"gh: Server Error (HTTP 502)\n",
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
        "gho_fakeboundaryfixturefakeboundaryfixture",
        "synth-opaque-repro-fake-credential",
        "fakeOpaqueKey987",
        "synthetic-opaque-72-canary",
    ],
)
def test_actions_api_never_surfaces_token_material(
    monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    # Every secret shape the reviewer probes use, in the exact positions they
    # place it: inside the CLI diagnostic, inside the response body, and in
    # stderr for a failure that yields no parseable status at all.
    endpoint = "repos/example/actions/runs/1"
    responses = [
        subprocess.CompletedProcess(
            ("gh",),
            1,
            stdout=b'{"message": "' + secret.encode() + b'"}\n',
            stderr=f"gh: diagnostic {secret} (HTTP 403)\n".encode(),
        ),
        subprocess.CompletedProcess(
            ("gh",),
            1,
            stdout=b'{"message": "' + secret.encode() + b'"}\n',
            stderr=f"gh: diagnostic {secret}\n".encode(),
        ),
    ]
    for response in responses:
        _calls, _sleeps = _fake_gh(monkeypatch, [response])
        with pytest.raises(IsolationError) as caught:
            ci_pidfd_producers._api(endpoint)
        error = caught.value
        assert secret not in str(error)
        assert "documentation_url" not in str(error)
        # The refusal must not chain: the raw failure must not survive in any
        # rendered context or cause either.
        assert error.__context__ is None
        assert error.__cause__ is None
        assert error.__suppress_context__


def test_actions_api_never_surfaces_a_body_only_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # stderr carries nothing parseable and nothing secret; the response body
    # alone holds the secret. Any restoration of the stdout fallback fails
    # this test.
    secret = "synth-opaque-repro-fake-credential"  # noqa: S105 - synthetic fixture value
    endpoint = "repos/example/actions/runs/1"
    calls, _sleeps = _fake_gh(
        monkeypatch,
        [
            subprocess.CompletedProcess(
                ("gh",),
                1,
                stdout=(
                    '{"message": "endpoint missing", "documentation_url": '
                    f'"https://docs.github.com", "echo": "{secret}"}}\n'
                ).encode(),
                stderr=b"",
            )
        ],
    )

    with pytest.raises(IsolationError) as caught:
        ci_pidfd_producers._api(endpoint)
    assert secret not in str(caught.value)
    assert "documentation_url" not in str(caught.value)
    assert len(calls) == 1


def test_actions_api_retries_a_connection_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            subprocess.CompletedProcess(
                ("gh",), 1, stdout=b"", stderr=b"error connecting to api.github.com\n"
            ),
            subprocess.CompletedProcess(("gh",), 0, stdout=b'{"ok": true}', stderr=b""),
        ],
    )

    assert ci_pidfd_producers._api("repos/example/actions/runs/1") == {"ok": True}
    assert len(calls) == 2
    assert sleeps == [1]


def test_actions_api_refuses_an_unclassifiable_failure_without_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An unknown exit without a parseable status and without the connection
    # error shape is never assumed transient.
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            subprocess.CompletedProcess(("gh",), 1, stdout=b"", stderr=b""),
            subprocess.CompletedProcess(("gh",), 0, stdout=b'{"ok": true}', stderr=b""),
        ],
    )

    with pytest.raises(IsolationError) as caught:
        ci_pidfd_producers._api("repos/example/actions/runs/1")
    assert "without an HTTP status" in str(caught.value)
    assert len(calls) == 1
    assert sleeps == []


def _collector_fixture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    attempt: int,
) -> tuple[dict[str, str], Path, Path]:
    """Drive the real main() against a deterministic Actions API double.

    Every artifact-producing job of the committed workflow succeeds in the
    first attempt window; on a rerun the inventory projects them with new
    job ids under their original timestamps, and the re-executed job runs
    inside a fresh attempt-2 window.
    """
    head = "a" * 40
    names = artifact_jobs(
        (REPOSITORY / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )
    window = ("2026-11-28T10:00:00Z", "2026-11-28T10:05:00Z")
    rerun_window = ("2026-11-28T11:00:00Z", "2026-11-28T11:05:00Z")
    rerun_job = sorted(set(names.values()))[0]

    def row(name: str, job_id: int, span: tuple[str, str]) -> dict[str, object]:
        return {
            "name": name,
            "id": job_id,
            "run_id": 1234,
            "head_sha": head,
            "conclusion": "success",
            "started_at": span[0],
            "completed_at": span[1],
        }

    ids = {name: 1000 + index for index, name in enumerate(sorted(set(names.values())))}
    original = {
        name: {**row(name, ids[name], window), "run_attempt": 1} for name in ids
    }
    first_attempt = list(original.values())
    projected = [
        {**execution, "id": ids[name] + 5000, "run_attempt": 2}
        for name, execution in original.items()
        if name != rerun_job
    ]
    retried = {**row(rerun_job, 9000, rerun_window), "run_attempt": 2}
    artifacts = []
    for index, (artifact, name) in enumerate(sorted(names.items())):
        reran = name == rerun_job and attempt == 2
        artifacts.append(
            {
                "name": artifact,
                "id": 2000 + index,
                "expired": False,
                "created_at": (
                    "2026-11-28T11:04:00Z" if reran else "2026-11-28T10:04:00Z"
                ),
                "workflow_run": {"id": 1234, "head_sha": head},
            }
        )
    payload = {
        "": {
            "id": 1234,
            "run_attempt": attempt,
            "head_sha": head,
        },
        "/attempts/1/jobs": {"total_count": len(first_attempt), "jobs": first_attempt},
        "/artifacts": {"total_count": len(artifacts), "artifacts": artifacts},
    }
    if attempt == 2:
        second_attempt = [*projected, retried]
        payload["/attempts/2/jobs"] = {
            "total_count": len(second_attempt),
            "jobs": second_attempt,
        }
    base = "repos/example/project/actions/runs/1234"
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/gh")

    def run(
        argv: tuple[str, ...], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        endpoint = argv[2]
        assert endpoint.startswith(base)
        suffix = endpoint[len(base) :].split("?")[0]
        assert suffix in payload, endpoint
        body = json.dumps(payload[suffix]).encode()
        return subprocess.CompletedProcess(argv, 0, stdout=body, stderr=b"")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(ci_pidfd_producers, "require_pidfd_at_startup", lambda: None)
    monkeypatch.setenv("GITHUB_RUN_ID", "1234")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(attempt))
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")
    monkeypatch.setenv("GITHUB_SHA", head)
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
    return names, metadata, outputs


@pytest.mark.parametrize("attempt", [1, 2])
def test_main_collects_every_producer_for_the_executing_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, attempt: int
) -> None:
    names, metadata, outputs = _collector_fixture(
        monkeypatch, tmp_path, attempt=attempt
    )

    ci_pidfd_producers.main()

    # The oracle is computed from the fixture's own id allocation, so
    # swapping job ids and artifact ids, or rebinding producers to projected
    # execution rows, fails these assertions.
    rerun_job = sorted(set(names.values()))[0]
    job_ids = {
        name: 1000 + index for index, name in enumerate(sorted(set(names.values())))
    }
    artifact_ids = {
        artifact: 2000 + index
        for index, (artifact, _name) in enumerate(sorted(names.items()))
    }
    written = json.loads(metadata.read_text(encoding="utf-8"))
    assert written["run_id"] == "1234"
    assert written["attempt"] == attempt
    assert written["artifacts"] == {
        artifact: {
            "attempt": 2 if attempt == 2 and job == rerun_job else 1,
            "job_id": 9000 if attempt == 2 and job == rerun_job else job_ids[job],
            "artifact_id": artifact_ids[artifact],
        }
        for artifact, job in names.items()
    }
    expected_line = "artifact-ids=" + ",".join(
        str(artifact_ids[artifact]) for artifact in names
    )
    assert outputs.read_text(encoding="utf-8") == expected_line + "\n"


def test_actions_api_treats_a_cli_timeout_as_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, sleeps = _fake_gh(
        monkeypatch,
        [
            subprocess.TimeoutExpired(("gh",), 45),
            subprocess.CompletedProcess(("gh",), 0, stdout=b'{"ok": true}', stderr=b""),
        ],
    )

    assert ci_pidfd_producers._api("repos/example/actions/runs/1") == {"ok": True}
    assert len(calls) == 2
    assert sleeps == [1]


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
