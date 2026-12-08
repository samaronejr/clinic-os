"""Select immutable artifact IDs from the effective GitHub job executions."""

from __future__ import annotations

import json
import os
import re
import socket
import ssl
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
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
            if not 1 <= number <= listing:
                _fail("invalid execution attempt in the Actions inventory")
            if (name, number) in seen:
                _fail("ambiguous effective Actions job in the inventory")
            seen.add((name, number))
            history = histories.setdefault(name, {})
            if number == listing:
                _remember_job_id(identities, name, row)
                history[number] = row
            elif history.get(number) != row:
                # A lower-attempt row is redundant only if it is the same
                # evidence its own endpoint already supplied.
                _fail("Actions job contradicts its original attempt inventory")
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


_RETRYABLE_STATUS = {
    HTTPStatus.INTERNAL_SERVER_ERROR,
    HTTPStatus.BAD_GATEWAY,
    HTTPStatus.SERVICE_UNAVAILABLE,
    HTTPStatus.GATEWAY_TIMEOUT,
}
_HOST = "api.github.com"
_TIMEOUT = 45.0
_MAX_RESPONSE = 8 * 1024 * 1024
_RECV_SIZE = 64 * 1024
_STATUS_LINE = re.compile(rb"HTTP/1\.[01] ([1-5][0-9]{2}) [\t\x20-\x7e\x80-\xff]*\r\n")
_FIELD_LINE = re.compile(rb"([!#$%&'*+\-.^_`|~0-9A-Za-z]+):([\t\x20-\x7e\x80-\xff]*)")
_FRAMING_FIELDS = {b"content-length", b"transfer-encoding", b"content-encoding"}
_ENDPOINT = re.compile(
    r"repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[1-9][0-9]*"
    r"(?:(?:/attempts/[1-9][0-9]*/jobs|/artifacts)\?per_page=100&page=[1-9][0-9]*)?"
)
_TOKEN = re.compile(r"[A-Za-z0-9_.~+/-]+=*")


class _End(Enum):
    CLOSED = auto()
    TIMEOUT = auto()
    DROPPED = auto()
    UNKNOWN = auto()


class _Verdict(Enum):
    ACCEPT = auto()
    RETRY = auto()
    REFUSE = auto()


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _connect(deadline: float) -> socket.socket:
    context = ssl.create_default_context()
    with socket.create_connection((_HOST, 443), _remaining(deadline)) as tcp:
        tcp.settimeout(_remaining(deadline))
        return context.wrap_socket(
            tcp, server_hostname=_HOST, suppress_ragged_eofs=False
        )


def _exchange(request: bytes) -> tuple[bytes, _End]:
    deadline = time.monotonic() + _TIMEOUT
    received = bytearray()
    try:
        with _connect(deadline) as connection:
            connection.settimeout(_remaining(deadline))
            connection.sendall(request)
            while len(received) <= _MAX_RESPONSE:
                connection.settimeout(_remaining(deadline))
                chunk = connection.recv(
                    min(_RECV_SIZE, _MAX_RESPONSE + 1 - len(received))
                )
                if not chunk:
                    return bytes(received), _End.CLOSED
                received.extend(chunk)
    except TimeoutError:
        return bytes(received), _End.TIMEOUT
    except ConnectionError:
        return bytes(received), _End.DROPPED
    except socket.gaierror as error:
        if error.errno == socket.EAI_AGAIN:
            return bytes(received), _End.DROPPED
    except OSError:
        pass
    return bytes(received), _End.UNKNOWN


def _head_fields(lines: bytes) -> dict[bytes, bytes] | None:
    framing: dict[bytes, bytes] = {}
    for line in lines.split(b"\r\n") if lines else ():
        field = _FIELD_LINE.fullmatch(line)
        if field is None:
            return None
        name = field[1].lower()
        if name in _FRAMING_FIELDS:
            if name in framing:
                return None
            framing[name] = field[2].strip(b" \t").lower()
    length = framing.get(b"content-length")
    transfer = framing.get(b"transfer-encoding")
    if length is not None and (not length.isdigit() or transfer is not None):
        return None
    if (
        transfer not in (None, b"chunked")
        or framing.get(b"content-encoding", b"identity") != b"identity"
    ):
        return None
    return framing


def _unchunk(body: bytes) -> bytes | None:
    # The collector accepts plain chunked framing, not extensions or trailers.
    decoded = bytearray()
    offset = 0
    while (line_end := body.find(b"\r\n", offset)) != -1:
        size_field = body[offset:line_end]
        if not re.fullmatch(rb"[0-9a-fA-F]{1,8}", size_field):
            return None
        size = int(size_field, 16)
        start = line_end + 2
        stop = start + size
        if body[stop : stop + 2] != b"\r\n":
            return None
        if not size:
            return bytes(decoded) if stop + 2 == len(body) else None
        decoded.extend(body[start:stop])
        offset = stop + 2
    return None


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _reject_constant(_value: str) -> Never:
    raise ValueError


def _payload(body: bytes, framing: dict[bytes, bytes]) -> dict[str, object] | None:
    if b"transfer-encoding" in framing:
        decoded = _unchunk(body)
    else:
        length = framing.get(b"content-length")
        if length is None or (length.lstrip(b"0") or b"0") != str(len(body)).encode():
            return None
        decoded = body
    if decoded is None:
        return None
    try:
        value = json.loads(
            decoded.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _decide(
    received: bytes, end: _End
) -> tuple[_Verdict, int | None, dict[str, object] | None]:
    line = _STATUS_LINE.match(received)
    status = int(line[1]) if line else None
    if end is _End.UNKNOWN or len(received) > _MAX_RESPONSE:
        return _Verdict.REFUSE, status, None
    if not received:
        return _Verdict.RETRY, None, None
    head, separator, body = received.partition(b"\r\n\r\n")
    framing = _head_fields(head[line.end() :]) if line and separator else None
    if framing is None:
        return _Verdict.REFUSE, status, None
    if status in _RETRYABLE_STATUS:
        return _Verdict.RETRY, status, None
    if status == HTTPStatus.OK and end is _End.CLOSED:
        payload = _payload(body, framing)
        if payload is not None:
            return _Verdict.ACCEPT, status, payload
    return _Verdict.REFUSE, status, None


def _request(endpoint: str) -> bytes:
    token = os.environ.get("GH_TOKEN", "")
    if not _ENDPOINT.fullmatch(endpoint) or any(
        part in {".", ".."} for part in endpoint.split("/")
    ):
        _fail("invalid Actions metadata endpoint")
    if not _TOKEN.fullmatch(token):
        _fail("missing or invalid Actions API credential")
    return (
        f"GET /{endpoint} HTTP/1.1\r\n"
        f"Host: {_HOST}\r\n"
        f"Authorization: Bearer {token}\r\n"
        "User-Agent: clinic-os-renewal-acceptance\r\n"
        "Accept: application/vnd.github+json\r\n"
        "X-GitHub-Api-Version: 2022-11-28\r\n"
        "Accept-Encoding: identity\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")


def _api(endpoint: str) -> dict[str, object]:
    """Read one authenticated Actions page, retrying only proved transients."""
    request = _request(endpoint)
    status = None
    for delay in (0, 1, 2, 4, 8):
        if delay:
            time.sleep(delay)
        verdict, status, payload = _decide(*_exchange(request))
        if verdict is _Verdict.ACCEPT and payload is not None:
            return payload
        if verdict is _Verdict.REFUSE:
            break
    detail = f"HTTP status {status}" if status is not None else "no valid HTTP response"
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
        or not re.fullmatch(r"[0-9a-f]{40}", head)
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
