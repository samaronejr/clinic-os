"""Staged as a test only inside each disposable unsupported-capability arm."""

from __future__ import annotations

import json
import os
from hashlib import sha256
from pathlib import Path

import pytest
from ops.testing.browser_server_supervisor import start_master
from ops.testing.kill_domain_protocol import NO_GROUP_SIGNAL


def test_no_payload_before_refusal(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    flag = tmp_path / "unexpected-payload"
    with pytest.raises(RuntimeError) as caught:
        start_master(["/usr/bin/touch", str(flag)], {}, tmp_path / "log", owner=[])
    reason = str(caught.value)
    absent = not os.path.lexists(flag)
    assert reason == NO_GROUP_SIGNAL
    assert absent, "workload admitted despite missing process-group capability"
    # The test which observed the refusal writes this primary, not the driver
    # guessing it from a green pytest exit. No test parameters or log payloads.
    receipt = {
        "schema": 1,
        "sha": os.environ["R4I_SHA"],
        "tree": os.environ["R4J_TREE"],
        "run_id": os.environ["INVOCATION_ID"],
        "arm": os.environ["R4J_ARM"],
        "node": request.node.nodeid,
        "fixture_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "refusal": reason,
        "payload_absent": absent,
    }
    with Path(os.environ["R4J_CAPABILITY_RECEIPT"]).open("x", encoding="ascii") as out:
        json.dump(receipt, out, sort_keys=True)
