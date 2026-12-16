"""The command owner must see a pre-prompt failure after reaping the PTY."""

import os
import pty
import threading
from unittest.mock import Mock

import pytest

from infra import management_command_support as commands
from infra import test_owner_command_context as owner


def test_prompt_failure_reaps_the_child_and_joins_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workers: list[threading.Thread] = []
    children: list[int] = []
    fork = pty.fork

    def track_child() -> tuple[int, int]:
        pid, fd = fork()
        if pid:
            children.append(pid)
            workers.append(threading.current_thread())
        return pid, fd

    failure = RuntimeError("before the first prompt")
    monkeypatch.setattr(pty, "fork", track_child)
    monkeypatch.setattr(commands, "_read_pty", Mock(side_effect=failure))
    with (
        pytest.raises(RuntimeError, match="before the first prompt"),
        owner._command_at_lock(
            ("provision_staff",), "", (), threading.Event(), (1, "test")
        ),
    ):
        pytest.fail("a failed command cannot reach the lock")
    assert len(workers) == len(children) == 1
    assert not workers[0].is_alive()
    with pytest.raises(ChildProcessError):
        os.waitpid(children[0], os.WNOHANG)
