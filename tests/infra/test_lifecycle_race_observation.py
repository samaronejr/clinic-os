"""Failure at the catalog observation still releases and verifies both workers."""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from infra import test_lifecycle_lock_races as race

if TYPE_CHECKING:
    import psycopg


class ObserverFaultError(RuntimeError):
    pass


@pytest.mark.django_db(transaction=True)
def test_observer_fault_still_verifies_every_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    joined: list[threading.Thread] = []
    checked: set[threading.Thread] = set()
    armed = False
    wait = race._wait_for_both_commands

    class TrackedThread(threading.Thread):
        def join(self, timeout: float | None = None) -> None:
            super().join(timeout)
            joined.append(self)

        def is_alive(self) -> bool:
            if self in joined:
                checked.add(self)
            return super().is_alive()

    def after_wait(
        observer: psycopg.Connection[tuple[object, ...]],
        holder: int,
        labels: tuple[str, str],
    ) -> None:
        nonlocal armed
        wait(observer, holder, labels)
        armed = True
        raise ObserverFaultError

    monkeypatch.setattr(threading, "Thread", TrackedThread)
    monkeypatch.setattr(race, "_wait_for_both_commands", after_wait)
    with pytest.raises((ObserverFaultError, AssertionError)) as fault:
        race.test_cross_clinic_equal_canonical_email_waits_on_one_global_gate()
    if isinstance(fault.value, AssertionError):
        assert isinstance(fault.value.__cause__, ObserverFaultError)
        assert "not observed before release" in str(fault.value)
    assert armed
    assert len(set(joined)) == 2
    assert checked == set(joined)
    assert not any(t.is_alive() for t in joined)


def test_clock_cannot_extend_the_observation_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No sleeping, real database or favorable scheduling can make this pass.
    clock = Mock(side_effect=[11.0, 11.01 + race.HANG_CAP_SECONDS])
    probes = Mock(return_value=set())
    monkeypatch.setattr(time, "monotonic", clock)
    monkeypatch.setattr(race, "_gate_waiters", probes)
    with pytest.raises(AssertionError, match="held advisory lock"):
        race._wait_for_both_commands(Mock(), 123, ("a", "b"))
    assert probes.call_count == 1


def test_wait_requires_two_distinct_backends_in_the_same_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = {("a", 41), ("b", 42)}
    probes = Mock(side_effect=[set(), {("a", 41), ("b", 41)}, {("b", 42)}, expected])
    monkeypatch.setattr(race, "_gate_waiters", probes)
    monkeypatch.setattr(time, "monotonic", Mock(return_value=0.0))
    assert race._wait_for_both_commands(Mock(), 123, ("a", "b")) == expected
    assert probes.call_count == 4
