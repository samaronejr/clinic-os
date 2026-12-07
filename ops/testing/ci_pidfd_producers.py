"""Select immutable artifact IDs from the effective GitHub job executions."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Never, TypedDict

import yaml

from ops.testing.ci_process import close_gate_environment
from ops.testing.ci_pytest_partition import PYTHONS, SHARDS
from ops.testing.isolation_common import IsolationError
from ops.testing.pidfd_preflight import require_pidfd_at_startup

if TYPE_CHECKING:
    from collections.abc import Sequence


class Producer(TypedDict):
    """Authenticated Actions identity for one uploaded artifact."""

    attempt: int
    job_id: int
    artifact_id: int


SINGLETONS = ("contracts", "worker-integration", "migration-upgrade", "actionlint")


def _fail(message: str) -> Never:
    raise IsolationError(message) from None


def artifact_jobs(workflow: str) -> dict[str, str]:
    """Map the existing artifact names to the concrete Actions job names."""
    jobs = yaml.safe_load(workflow)["jobs"]
    names: dict[str, str] = {f"renewal-{job}": jobs[job]["name"] for job in SINGLETONS}
    coverage_name = jobs["python-coverage"]["name"]
    for version in PYTHONS:
        names[f"renewal-coverage-py{version}"] = coverage_name.replace(
            "${{ matrix.python-version }}", version
        )
        for shard in SHARDS:
            names[f"renewal-python-py{version}-shard-{shard}"] = (
                jobs["test"]["name"]
                .replace("${{ matrix.python-version }}", version)
                .replace("${{ matrix.shard }}", str(shard))
            )
    browser = jobs["renewal-browser"]
    for index, shard_set in enumerate(browser["strategy"]["matrix"]["shard"]):
        names[f"renewal-browser-{index}"] = browser["name"].replace(
            "${{ matrix.shard }}", shard_set
        )
    return names


def _job_histories(
    attempts: Sequence[list[dict[str, object]]], *, run_id: int, head: str
) -> dict[str, dict[int, dict[str, object]]]:
    histories: dict[str, dict[int, dict[str, object]]] = {}
    for listing, jobs in enumerate(attempts, 1):
        seen: set[tuple[str, int]] = set()
        for row in jobs:
            if (
                type(row.get("run_id")) is not int
                or row.get("run_id") != run_id
                or row.get("head_sha") != head
            ):
                _fail("Actions job inventory does not match the executing run")
            name, number = row.get("name"), row.get("run_attempt")
            if not isinstance(name, str) or not name:
                _fail("missing job name in the Actions inventory")
            if type(number) is not int:
                _fail("missing execution attempt in the Actions inventory")
            if not 1 <= number <= listing:
                _fail("invalid execution attempt in the Actions inventory")
            if (name, number) in seen:
                _fail("ambiguous effective Actions job in the inventory")
            seen.add((name, number))
            history = histories.setdefault(name, {})
            if number == listing:
                history[number] = row
            elif history.get(number) != row:
                # A lower-attempt row is redundant only if it is the same
                # evidence its own endpoint already supplied.
                _fail("Actions job contradicts its original attempt inventory")
    return histories


def _execution(
    history: dict[int, dict[str, object]], *, current: int, artifact: str
) -> tuple[int, int, str, str]:
    latest = max(history, default=0)
    # A missing current row doesn't prove a carry, and a missing historical
    # row could hide the true origin of the apparent execution window.
    if latest != current or len(history) != current:
        kind = "historical" if latest == current else "effective"
        _fail(f"missing {kind} Actions job for {artifact}")
    job = history[latest]
    if job.get("conclusion") != "success":
        _fail(f"effective Actions job for {artifact} did not succeed")
    started, finished = job.get("started_at"), job.get("completed_at")
    if (
        not isinstance(started, str)
        or not started
        or not isinstance(finished, str)
        or started > finished
    ):
        _fail(f"missing Actions execution window for {artifact}")

    # A carry has a new job ID but the original window. Keep the first
    # execution, not the newest claim, as the authority for that window.
    origin = latest
    for number, row in history.items():
        if number == latest:
            continue
        previous_start, previous_end = row.get("started_at"), row.get("completed_at")
        if previous_start == started:
            if row.get("conclusion") != "success" or previous_end != finished:
                _fail(f"conflicting Actions execution history for {artifact}")
            origin = min(origin, number)
        elif any(
            isinstance(point, str) and point >= started
            for point in (previous_start, previous_end)
        ):
            _fail(f"conflicting Actions execution history for {artifact}")
    job_id = history[origin].get("id")
    if type(job_id) is not int or job_id < 1:
        _fail(f"invalid Actions identity for {artifact}")
    return origin, job_id, started, finished


def _artifacts_by_id(
    artifacts: list[dict[str, object]],
) -> dict[int, dict[str, object]]:
    # Download uses the immutable ID. Validate it across the entire inventory,
    # before a window filter could hide a second claim on the same ID.
    indexed: dict[int, dict[str, object]] = {}
    for item in artifacts:
        artifact_id = item.get("id")
        if type(artifact_id) is not int or artifact_id < 1:
            _fail("invalid Actions artifact ID in the inventory")
        if artifact_id in indexed:
            _fail("duplicate Actions artifact ID in the inventory")
        indexed[artifact_id] = item
    return indexed


def select_producers(
    names: dict[str, str],
    attempts: Sequence[list[dict[str, object]]],
    artifacts: list[dict[str, object]],
    *,
    run_id: int,
    head: str,
) -> dict[str, Producer]:
    """Bind each effective job's artifact to its real execution window."""
    if not attempts:
        _fail("missing Actions attempt inventory")
    histories = _job_histories(attempts, run_id=run_id, head=head)
    indexed = _artifacts_by_id(artifacts)
    selected: dict[str, Producer] = {}
    for artifact, name in names.items():
        attempt, job_id, started, finished = _execution(
            histories.get(name, {}), current=len(attempts), artifact=artifact
        )
        # Actions supplies UTC timestamps in a common, sortable format.
        matches = [
            (artifact_id, item)
            for artifact_id, item in indexed.items()
            if item.get("name") == artifact
            and item.get("expired") is False
            and isinstance(created := item.get("created_at"), str)
            and started <= created <= finished
        ]
        if len(matches) != 1:
            _fail(f"expected one Actions artifact for {artifact}")
        artifact_id, item = matches[0]
        source = item.get("workflow_run")
        if (
            not isinstance(source, dict)
            or type(source.get("id")) is not int
            or source.get("id") != run_id
            or source.get("head_sha") != head
        ):
            _fail(
                f"expected one Actions artifact for {artifact} from the executing run"
            )
        selected[artifact] = {
            "attempt": attempt,
            "job_id": job_id,
            "artifact_id": artifact_id,
        }
    return selected


_RETRYABLE_STATUS = {
    HTTPStatus.INTERNAL_SERVER_ERROR,
    HTTPStatus.BAD_GATEWAY,
    HTTPStatus.SERVICE_UNAVAILABLE,
    HTTPStatus.GATEWAY_TIMEOUT,
}
_HTTP_STATUS = re.compile(rb"HTTP/[0-9]+(?:\.[0-9]+)? ([1-5][0-9]{2})(?: [^\r\n]*)?\r?")
_HEADER_END = re.compile(rb"\r?\n\r?\n")


def _response_json(stdout: bytes, endpoint: str) -> dict[str, object]:
    _, *body = _HEADER_END.split(stdout, maxsplit=1)
    if body:
        try:
            payload = json.loads(body[0])
        except (ValueError, RecursionError):
            _fail(f"Actions metadata is malformed for {endpoint}")
        if isinstance(payload, dict):
            return payload
    _fail(f"Actions metadata is malformed for {endpoint}")


def _gh_capture(gh: str, endpoint: str) -> tuple[bytes, bytes, int | None]:
    try:
        process = subprocess.run(  # noqa: S603 - fixed CLI and same-repository endpoint.
            (gh, "api", "--include", endpoint),
            check=False,
            capture_output=True,
            timeout=45,
        )
    except subprocess.TimeoutExpired as error:
        return error.output or b"", b"", None
    except OSError:
        _fail(
            f"Actions metadata is unavailable for {endpoint}: "
            "the Actions CLI could not be executed"
        )
    return process.stdout, process.stderr, process.returncode


def _api(endpoint: str) -> dict[str, object]:
    """GET a same-repository Actions endpoint, retrying only transient failures."""
    gh = shutil.which("gh")
    if gh is None:
        _fail("Actions metadata requires gh")
    detail = "the Actions CLI produced no diagnostic"
    for delay in (0, 1, 2, 4, 8):
        if delay:
            time.sleep(delay)
        stdout, stderr, returncode = _gh_capture(gh, endpoint)
        # --include prints the status before the body, so it may be known
        # even after a timeout. Stderr can quote arbitrary response text.
        line = _HTTP_STATUS.fullmatch(stdout.partition(b"\n")[0])
        if line is not None:
            status = int(line[1])
            if status == HTTPStatus.OK and returncode == 0:
                return _response_json(stdout, endpoint)
            detail = f"the Actions read failed with HTTP status {status}"
            if status not in _RETRYABLE_STATUS:
                break
        elif returncode is None:
            detail = "the Actions CLI timed out"
        elif (
            returncode == 1
            and not stdout
            and stderr.startswith(b"error connecting to ")
        ):
            detail = "the Actions API connection failed"
        else:
            detail = "the Actions CLI failed without an HTTP status"
            break
    _fail(f"Actions metadata is unavailable for {endpoint}: {detail}")


def _items(endpoint: str, field: str) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    total = None
    number = 1
    while True:
        page = _api(f"{endpoint}?per_page=100&page={number}")
        new = page.get(field)
        count = page.get("total_count")
        if (
            type(count) is not int
            or (total is not None and count != total)
            or not isinstance(new, list)
            or not all(isinstance(row, dict) for row in new)
        ):
            _fail(f"invalid Actions {field} inventory")
        total = count
        items.extend(new)
        if total == len(items):
            return items
        if not new or len(items) > total:
            _fail(f"incomplete Actions {field} inventory")
        number += 1


def main() -> None:
    """Write the producer metadata and exact artifact IDs for hosted acceptance."""
    require_pidfd_at_startup()
    workflow, metadata, outputs = map(Path, sys.argv[1:])
    run_id = int(os.environ["GITHUB_RUN_ID"])
    attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    endpoint = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run_id}"
    run = _api(endpoint)
    head = run.get("head_sha")
    if (
        type(run.get("id")) is not int
        or run.get("id") != run_id
        or type(run.get("run_attempt")) is not int
        or run.get("run_attempt") != attempt
        or attempt < 1
        or not isinstance(head, str)
    ):
        _fail("Actions run does not match the executing attempt")
    attempts = [
        _items(f"{endpoint}/attempts/{number}/jobs", "jobs")
        for number in range(1, attempt + 1)
    ]
    producers = select_producers(
        artifact_jobs(workflow.read_text(encoding="utf-8")),
        attempts,
        _items(f"{endpoint}/artifacts", "artifacts"),
        run_id=run_id,
        head=head,
    )
    with metadata.open("x", encoding="utf-8") as stream:
        json.dump(
            {
                "run_id": str(run_id),
                "attempt": attempt,
                "revision": os.environ["GITHUB_SHA"],
                "artifacts": producers,
            },
            stream,
        )
    with outputs.open("a", encoding="utf-8") as stream:
        ids = ",".join(str(producer["artifact_id"]) for producer in producers.values())
        stream.write(f"artifact-ids={ids}\n")


if __name__ == "__main__":
    close_gate_environment(Path.cwd())
    main()
