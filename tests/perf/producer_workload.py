"""Exercise the real perf producer against two controlled pipe responses."""

from __future__ import annotations

import json
import multiprocessing
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from apps.core import fairness
from ops.perf import ai_load


class _ProducerAdmissionError(AssertionError):
    """A real producer tried to call business admission in the wrong process."""


def observe() -> dict[str, object]:
    roles: list[str] = []
    admission: list[bool] = []
    requests: list[int] = []

    def forbidden(**_kwargs: object) -> bool:
        admission.append(True)
        message = "the external producer executed business admission"
        raise _ProducerAdmissionError(message)

    spawn = multiprocessing.get_context("spawn")
    client, server = spawn.Pipe()
    stop, warm, failed = spawn.Event(), spawn.Event(), spawn.Event()
    counts = spawn.Array("q", [0, 0])
    with (
        patch.object(ai_load, "attach", roles.append),
        patch.object(fairness, "fair_acquire", forbidden),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        future = pool.submit(ai_load._producer, client, stop, warm, counts, failed)
        try:
            for reply in (b"1", b"0"):
                if not server.poll(5):
                    future.result(timeout=0)
                    message = "producer issued no request"
                    raise AssertionError(message)
                frame = server.recv_bytes(0)
                assert frame == b""
                requests.append(len(frame))
                if reply == b"0":
                    stop.set()
                server.send_bytes(reply)
            future.result(timeout=5)
        except (EOFError, BrokenPipeError):
            try:
                future.result(timeout=5)
            except _ProducerAdmissionError:
                assert admission
            else:
                raise
        except _ProducerAdmissionError:
            assert admission
        finally:
            stop.set()
            server.close()
    return {
        "requests": requests,
        "roles": roles,
        "counts": counts[:],
        "warm": warm.is_set(),
        "failed": failed.is_set(),
        "admission_calls": len(admission),
    }


if __name__ == "__main__":
    json.dump(observe(), sys.stdout, allow_nan=False, separators=(",", ":"))
