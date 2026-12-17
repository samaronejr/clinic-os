"""A failed bounded child must not escape into the next test's event loop."""

import asyncio
import sys

import pytest
from ops.testing import process_helpers

CHILD = (
    sys.executable,
    "-c",
    "import os, signal; os.write(1, b'out'); os.write(2, b'err'); signal.pause()",
)


async def _interrupt(*, cancel: bool) -> None:
    child = await asyncio.create_subprocess_exec(
        *CHILD, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        assert child.stdout is not None
        assert child.stderr is not None
        async with asyncio.timeout(10):
            # Synchronize on actual writes, leaving unread bytes on both pipes.
            assert await child.stdout.readexactly(1) == b"o"
            assert await child.stderr.readexactly(1) == b"e"
            started = asyncio.Event()

            async def launch(
                *args: object, **kwargs: object
            ) -> asyncio.subprocess.Process:
                started.set()
                return child

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(asyncio, "create_subprocess_exec", launch)
                work = asyncio.create_task(
                    process_helpers._run_process(CHILD, 10 if cancel else 0)
                )
                await started.wait()
                if cancel:
                    work.cancel()
                with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
                    await work
            assert child.returncode is not None, "bounded child is still running"
            assert child.stdout.at_eof()
            assert child.stderr.at_eof()
    finally:
        # The negative control must not itself leak a process on the old code.
        if child.returncode is None:
            child.kill()
            await child.communicate()


@pytest.mark.parametrize("cancel", [False, True], ids=["deadline", "cancel"])
def test_interrupted_process_reaps_child_and_drains_pipes(*, cancel: bool) -> None:
    asyncio.run(_interrupt(cancel=cancel))
    result = process_helpers.run_process(
        (
            sys.executable,
            "-c",
            "import sys; print('out'); print('err', file=sys.stderr)",
        )
    )
    assert result == process_helpers.ProcessResult(0, "out\n", "err\n")
