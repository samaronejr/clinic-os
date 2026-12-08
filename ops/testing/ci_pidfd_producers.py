"""Select immutable artifact IDs from the effective GitHub job executions."""

from __future__ import annotations

import json
import os
import re
import signal
import ssl
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from http.client import HTTPException, HTTPResponse, HTTPSConnection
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


def _remember_job_id(
    identities: dict[int, tuple[str, object, object]],
    name: str,
    row: dict[str, object],
) -> None:
    job_id = row.get("id")
    if type(job_id) is not int or job_id < 1:
        _fail("invalid Actions job ID in the inventory")
    identity = (name, row.get("started_at"), row.get("completed_at"))
    if identities.setdefault(job_id, identity) != identity:
        _fail("Actions job ID names different executions")


def _job_histories(
    attempts: Sequence[list[dict[str, object]]], *, run_id: int, head: str
) -> dict[str, dict[int, dict[str, object]]]:
    histories: dict[str, dict[int, dict[str, object]]] = {}
    identities: dict[int, tuple[str, object, object]] = {}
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
            if number != listing:
                _fail("invalid execution attempt in the Actions inventory")
            if (name, number) in seen:
                _fail("ambiguous effective Actions job in the inventory")
            seen.add((name, number))
            _remember_job_id(identities, name, row)
            histories.setdefault(name, {})[number] = row
    return histories


_UTC_INSTANT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z"
)


def _instant(value: object) -> datetime | None:
    if isinstance(value, str) and _UTC_INSTANT.fullmatch(value):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return None


@dataclass(frozen=True)
class _Execution:
    attempt: int
    job_id: int
    start: datetime
    end: datetime
    conclusion: str


def _execution_row(row: dict[str, object], number: int, artifact: str) -> _Execution:
    start = _instant(row.get("started_at"))
    end = _instant(row.get("completed_at"))
    conclusion, job_id = row.get("conclusion"), row.get("id")
    if start is None or end is None or start > end:
        _fail(f"invalid Actions execution window for {artifact}")
    if (
        row.get("status") != "completed"
        or not isinstance(conclusion, str)
        or not conclusion
    ):
        _fail(f"uncompleted Actions execution for {artifact}")
    if type(job_id) is not int:
        _fail(f"invalid Actions identity for {artifact}")
    return _Execution(number, job_id, start, end, conclusion)


def _executions(
    history: dict[int, dict[str, object]], *, current: int, artifact: str
) -> list[_Execution]:
    # A missing current row doesn't prove a carry, and a missing historical
    # row could hide the true origin of the apparent execution window.
    if current not in history or len(history) != current:
        kind = "historical" if current in history else "effective"
        _fail(f"missing {kind} Actions job for {artifact}")
    if history[current].get("conclusion") != "success":
        _fail(f"effective Actions job for {artifact} did not succeed")
    executions: list[_Execution] = []
    for number in range(1, current + 1):
        candidate = _execution_row(history[number], number, artifact)
        if executions:
            previous = executions[-1]
            if candidate.start == previous.start:
                if (
                    candidate.end != previous.end
                    or candidate.conclusion != previous.conclusion
                ):
                    _fail(f"conflicting Actions execution history for {artifact}")
                continue
            if candidate.start <= previous.end:
                _fail(f"conflicting Actions execution history for {artifact}")
        executions.append(candidate)
    return executions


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


def _artifact_for(
    artifact: str,
    indexed: dict[int, dict[str, object]],
    executions: Sequence[_Execution],
    *,
    run_id: int,
    head: str,
) -> int:
    chosen = executions[-1]
    matches: list[int] = []
    for artifact_id, item in indexed.items():
        if item.get("name") != artifact:
            continue
        created = _instant(item.get("created_at"))
        expired = item.get("expired")
        source = item.get("workflow_run")
        if created is None or type(expired) is not bool:
            _fail(f"invalid Actions artifact observation for {artifact}")
        if (
            not isinstance(source, dict)
            or type(source.get("id")) is not int
            or source.get("id") != run_id
            or source.get("head_sha") != head
        ):
            _fail(
                f"expected one Actions artifact for {artifact} from the executing run"
            )
        if not any(window.start <= created <= window.end for window in executions):
            _fail(f"Actions artifact for {artifact} has no attested execution window")
        if not expired and chosen.start <= created <= chosen.end:
            matches.append(artifact_id)
    if len(matches) != 1:
        _fail(f"expected one Actions artifact for {artifact}")
    return matches[0]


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
    bound: set[int] = set()
    for artifact, name in names.items():
        executions = _executions(
            histories.get(name, {}), current=len(attempts), artifact=artifact
        )
        chosen = executions[-1]
        if chosen.job_id in bound:
            _fail("Actions job ID is bound to multiple artifact producers")
        bound.add(chosen.job_id)
        selected[artifact] = {
            "attempt": chosen.attempt,
            "job_id": chosen.job_id,
            "artifact_id": _artifact_for(
                artifact, indexed, executions, run_id=run_id, head=head
            ),
        }
    return selected


_HOST = "api.github.com"
_HTTP_1_1 = 11
_DEADLINE_SECONDS = 120.0
_MAX_BODY = 8 * 1024 * 1024
_PAGE_SIZE = 100
_ENDPOINT = re.compile(
    r"repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[1-9][0-9]*"
    r"(?:(?:/attempts/[1-9][0-9]*/jobs|/artifacts)\?per_page=100&page=[1-9][0-9]*)?"
)
_TOKEN = re.compile(r"[A-Za-z0-9_.~+/-]+=*")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _reject_constant(_value: str) -> Never:
    raise ValueError


def _headers(endpoint: str) -> dict[str, str]:
    token = os.environ.get("GH_TOKEN", "")
    if not _ENDPOINT.fullmatch(endpoint) or any(
        part in {".", ".."} for part in endpoint.split("/")
    ):
        _fail("invalid Actions metadata endpoint")
    if not _TOKEN.fullmatch(token):
        _fail("missing or invalid Actions API credential")
    return {
        "Authorization": f"Bearer {token}",
        "User-Agent": "clinic-os-renewal-acceptance",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Connection": "close",
    }


def _framing(response: HTTPResponse) -> int | None:
    lengths = response.headers.get_all("Content-Length", [])
    encodings = response.headers.get_all("Content-Encoding", [])
    transfers = response.headers.get_all("Transfer-Encoding", [])
    if encodings and [value.strip().lower() for value in encodings] != ["identity"]:
        raise ValueError
    if response.chunked and not lengths and len(transfers) == 1:
        return None
    if (
        len(lengths) != 1
        or transfers
        or not re.fullmatch(r"[0-9]+", lengths[0].strip())
    ):
        raise ValueError
    length = int(lengths[0])
    if length > _MAX_BODY:
        raise ValueError
    return length


def _read_body(response: HTTPResponse, length: int | None) -> bytes:
    # A sized stdlib read may return early on a short declared-length body.
    body = response.read(_MAX_BODY + 1)
    if len(body) > _MAX_BODY or (length is not None and len(body) != length):
        raise ValueError
    return body


def _api(endpoint: str) -> tuple[dict[str, object], list[str]]:
    """Read one same-repository Actions page, never following a server URL."""
    headers = _headers(endpoint)
    unavailable = f"Actions metadata is unavailable for {endpoint}"
    try:
        with closing(
            HTTPSConnection(_HOST, context=ssl.create_default_context())
        ) as connection:
            connection.request("GET", f"/{endpoint}", headers=headers)
            with connection.getresponse() as response:
                if response.status != HTTPStatus.OK:
                    _fail(f"{unavailable}: HTTP status {response.status}")
                if response.version != _HTTP_1_1 or response.msg.defects:
                    _fail(f"{unavailable}: malformed response")
                length = _framing(response)
                body = _read_body(response, length)
                links = response.headers.get_all("Link", [])
    except (OSError, HTTPException) as error:
        _fail(f"{unavailable}: {type(error).__name__}")
    except ValueError:
        _fail(f"{unavailable}: malformed response")
    try:
        value = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):
        _fail(f"{unavailable}: malformed response")
    if not isinstance(value, dict):
        _fail(f"{unavailable}: malformed response")
    return value, links


_LINK = re.compile(
    r"[ \t]*<[^<>\s]+>[ \t]*;[ \t]*rel[ \t]*=[ \t]*"
    r'(?:"([a-z]+(?:[ \t]+[a-z]+)*)"|([a-z]+))[ \t]*',
    re.IGNORECASE,
)
_RELATIONS = {"first", "prev", "next", "last"}


def _has_next(links: Sequence[str]) -> bool:
    seen: set[str] = set()
    for header in links:
        for link in re.split(r",(?=[ \t]*<)", header):
            match = _LINK.fullmatch(link)
            if not match:
                _fail("invalid Actions pagination Link")
            for rel in (match[1] or match[2]).lower().split():
                if rel not in _RELATIONS or rel in seen:
                    _fail("ambiguous Actions pagination Link")
                seen.add(rel)
    return "next" in seen


def _items(endpoint: str, field: str) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    total = None
    number = 1
    while True:
        page, links = _api(f"{endpoint}?per_page={_PAGE_SIZE}&page={number}")
        new = page.get(field)
        count = page.get("total_count")
        if (
            type(count) is not int
            or count < 0
            or (total is not None and count != total)
            or not isinstance(new, list)
            or len(new) > _PAGE_SIZE
            or not all(isinstance(row, dict) for row in new)
        ):
            _fail(f"invalid Actions {field} inventory")
        total = count
        items.extend(new)
        next_page = _has_next(links)
        if next_page == (total == len(items)):
            _fail(f"contradictory Actions {field} pagination")
        if total == len(items):
            return items
        if not new or len(items) > total:
            _fail(f"incomplete Actions {field} inventory")
        number += 1


def _collect(workflow: Path, run_id: int, attempt: int) -> dict[str, Producer]:
    endpoint = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run_id}"
    run, links = _api(endpoint)
    head = run.get("head_sha")
    if (
        type(run.get("id")) is not int
        or run.get("id") != run_id
        or type(run.get("run_attempt")) is not int
        or run.get("run_attempt") != attempt
        or attempt < 1
        or not isinstance(head, str)
        or not re.fullmatch(r"[0-9a-f]{40}", head)
        or _has_next(links)
    ):
        _fail("Actions run does not match the executing attempt")
    attempts = [
        _items(f"{endpoint}/attempts/{number}/jobs", "jobs")
        for number in range(1, attempt + 1)
    ]
    return select_producers(
        artifact_jobs(workflow.read_text(encoding="utf-8")),
        attempts,
        _items(f"{endpoint}/artifacts", "artifacts"),
        run_id=run_id,
        head=head,
    )


def _arm_deadline() -> None:
    # A kernel default action also ends a process blocked in native DNS or TLS.
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
    signal.setitimer(signal.ITIMER_REAL, _DEADLINE_SECONDS)


def main() -> None:
    """Write the producer metadata and exact artifact IDs for hosted acceptance."""
    require_pidfd_at_startup()
    workflow, metadata, outputs = map(Path, sys.argv[1:])
    run_id = int(os.environ["GITHUB_RUN_ID"])
    attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    _arm_deadline()
    try:
        producers = _collect(workflow, run_id, attempt)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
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
