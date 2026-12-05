"""A late reader must see the real pre-kill cut, not a periodic or post-reap read."""

import json
import time
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import pytest
from ops.testing.kill_domain_observation import DeadlineCut, private_sink

from infra.lifeline_evidence import Family, descriptors


def test_observer_gets_actual_deadline_census_after_the_family_is_gone() -> None:
    before = descriptors()
    with ExitStack() as owned:
        family = Family(owned, timeout=2)
        family.plan = replace(family.plan, observe=True)
        family.start()
        # Deliberately wait for the last live descendant's witness to close
        # before the reader runs. This job has no periodic sampler at all.
        family.empty()
        assert family.process.wait(time.monotonic() + 5) != 0
        assert family.process.timed_out
        assert not Path(f"/proc/{family.process.pid}").exists()
        cut = family.process.deadline_observation(family.until)
        assert cut.cutoff_ns == round(family.until * 1e9)
        assert cut.cutoff_ns <= cut.started_ns <= cut.finished_ns <= time.monotonic_ns()
        assert any(row["state"] != "Z" for row in cut.processes)
        assert family.process.deadline_observation(family.until) == cut
    assert descriptors() == before


def test_empty_stale_or_unclosed_deadline_record_is_never_evidence(
    tmp_path: Path,
) -> None:
    file = tmp_path / "cut"
    until = time.monotonic()
    cutoff = round(until * 1e9)
    row = {
        "process": "make",
        "state": "S",
        "wchan": "pipe_read",
        "major_faults": 0,
        "cpu_ticks": 0,
    }
    with file.open("x+b", buffering=0) as stream:
        assert not private_sink(stream.fileno())
        file.unlink()
        assert private_sink(stream.fileno())
        for wrong in (
            [cutoff, cutoff, cutoff, []],
            [cutoff - 1, cutoff, cutoff, [row]],
            [cutoff, cutoff - 1, cutoff, [row]],
            [cutoff, cutoff + 1, cutoff, [row]],
            [cutoff, cutoff, cutoff, [{**row, "argv": "forbidden-field"}]],
        ):
            stream.seek(0)
            stream.truncate()
            stream.write(json.dumps(wrong).encode())
            with pytest.raises(ValueError, match="invalid pre-kill"):
                DeadlineCut.read(stream, until)
