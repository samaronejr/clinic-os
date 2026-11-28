from __future__ import annotations

import os
from contextlib import ExitStack
from dataclasses import dataclass, field
from threading import Event, Thread, get_ident
from typing import TYPE_CHECKING

import pytest
from ops.testing import kill_domain_client as client

from infra.lifeline_evidence import Family, descriptors, open_null
from infra.owned_family_witness import (
    foreign_children,
    no_longer_waitable,
    require_hangup,
)

if TYPE_CHECKING:
    from pathlib import Path
    from typing import BinaryIO

CUTS = (
    "pre-birth",
    "lost-return",
    "stream-close",
    "publication",
    "late-cancellation",
    "interrupted-wait",
    "success",
)


def _fault() -> None:
    msg = "injected birth cut"
    raise OSError(msg)


@dataclass
class BirthWitness:
    cut: str
    stack: ExitStack
    rd: int
    null: int
    child: list[tuple[int, int]] = field(default_factory=list)
    waited: list[tuple[int, int]] = field(default_factory=list)
    interrupted: bool = False

    def spawn(self, _args: list[str], _fds: tuple[int, ...]) -> int:
        if self.cut == "pre-birth":
            _fault()
        pid = os.posix_spawn(
            "/usr/bin/cat",
            ("/usr/bin/cat",),
            {},
            file_actions=[
                (os.POSIX_SPAWN_DUP2, self.rd, 0),
                (os.POSIX_SPAWN_DUP2, self.null, 1),
            ],
        )
        handle = os.pidfd_open(pid)
        self.stack.callback(os.close, handle)
        self.child.append((pid, handle))
        if self.cut == "lost-return":
            _fault()
        return pid

    def instrument(self, proc: client.Process, patch: pytest.MonkeyPatch) -> None:
        ordinary_wait, publish = os.waitpid, proc._spawned.set_result

        def wait(pid: int, flags: int) -> tuple[int, int]:
            if self.cut == "interrupted-wait" and not self.interrupted:
                self.interrupted = True
                raise InterruptedError
            result = ordinary_wait(pid, flags)
            self.waited.append((pid, get_ident()))
            return result

        def published(value: None) -> None:
            if self.cut == "publication":
                _fault()
            publish(value)
            if self.cut == "late-cancellation":
                raise KeyboardInterrupt

        patch.setattr(client, "_spawn", self.spawn)
        patch.setattr(os, "waitpid", wait)
        patch.setattr(proc._spawned, "set_result", published)


@pytest.mark.parametrize("cut", CUTS)
def test_wait_obligation_precedes_birth(
    cut: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = descriptors()
    with foreign_children() as foreign, ExitStack() as owned:
        proc = client.Process()
        rd, release = Family.pipe(owned)
        null = owned.enter_context(open_null())
        ends = ExitStack()
        witness = BirthWitness(cut, owned, rd.fileno(), null.fileno())
        witness.instrument(proc, monkeypatch)

        if cut == "stream-close":
            ends.callback(_fault)
        proc._permit.set_result(None)
        worker = Thread(target=proc._run_launcher, args=([], (), ends), daemon=True)
        worker.start()
        try:
            assert proc._reported.wait(5), "birth outcome withheld until consuming wait"
            assert (proc._birth_error is None) == (
                cut in {"interrupted-wait", "success"}
            )
            if cut not in {"success", "interrupted-wait", "late-cancellation"}:
                assert proc._spawned.exception(timeout=0) is proc._birth_error
            if witness.child:
                assert (
                    os.waitid(
                        os.P_PIDFD,
                        witness.child[0][1],
                        os.WEXITED | os.WNOWAIT | os.WNOHANG,
                    )
                    is None
                )
                assert not proc._reaped.done(), "wait completed while child was live"
            foreign.unchanged()
        finally:
            release.close()
            worker.join(5)
        assert not worker.is_alive()
        if cut == "pre-birth":
            assert proc._reaped.result(timeout=0) is None
            assert witness.waited == []
        else:
            assert proc._reaped.result(timeout=0) == 0, (
                "successful birth had no consuming wait"
            )
            assert witness.waited == [(witness.child[0][0], worker.ident)], (
                "spawning thread did not reap exactly once"
            )
            require_hangup(witness.child[0][1])
            no_longer_waitable(witness.child[0][1])
        assert witness.interrupted == (cut == "interrupted-wait")
    assert descriptors() == before


def test_start_joins_wait_despite_stream_close_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = descriptors()
    with foreign_children() as foreign, ExitStack() as scope:
        family = Family(scope, mode="leaf")
        allow = Event()
        seen: list[int] = []
        real_file, real_spawn, real_wait = (
            client.anonymous_file,
            client._spawn,
            client._wait_birth,
        )
        join = family.process._join_reap

        def bad_close(directory: Path, name: str, stack: ExitStack) -> BinaryIO:
            stream = real_file(directory, name, stack)
            if name == "request":
                stack.callback(_fault)
            return stream

        def pin(args: list[str], inherited: tuple[int, ...]) -> int:
            pid = real_spawn(args, inherited)
            fd = os.pidfd_open(pid)
            scope.callback(os.close, fd)
            seen.append(fd)
            return pid

        def held_wait(pid: int | None) -> int | None:
            assert allow.wait(5), "owner omitted the reap join"
            return real_wait(pid)

        def release_on_join(until: float) -> None:
            allow.set()
            join(until)

        monkeypatch.setattr(client, "anonymous_file", bad_close)
        monkeypatch.setattr(client, "_spawn", pin)
        monkeypatch.setattr(client, "_wait_birth", held_wait)
        monkeypatch.setattr(family.process, "_join_reap", release_on_join)
        try:
            with pytest.raises(OSError, match="injected birth cut"):
                family.start()
            assert allow.is_set(), "owner omitted the reap join"
            assert family.process._reaped.done(), "close returned before actual wait"
            require_hangup(seen[0])
            no_longer_waitable(seen[0])
            foreign.unchanged()
            family.process.close()
        finally:
            allow.set()
    assert descriptors() == before


def test_cancelled_thread_start_never_authorizes_birth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = Event()
    before = descriptors()
    with ExitStack() as scope:
        job = Family(scope)
        ordinary = Thread.start

        def late_cancel(thread: Thread) -> None:
            ordinary(thread)
            raise KeyboardInterrupt

        def forbidden(_args: list[str], _inherited: tuple[int, ...]) -> int:
            created.set()
            raise AssertionError

        monkeypatch.setattr(Thread, "start", late_cancel)
        monkeypatch.setattr(client, "_spawn", forbidden)
        with pytest.raises(KeyboardInterrupt):
            job.start()
        assert not created.is_set()
        assert job.process._reaped.done()
        assert job.process._reaped.result(timeout=0) is None
    assert descriptors() == before
