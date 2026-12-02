"""Answer Landlock's version query as a kernel of a given ABI would.

Only the version query is changed; every other call goes to the real libc, so a
ruleset built for the emulated ABI is enforced by the real kernel. A ceiling of 0
answers ``ENOSYS``, as a kernel without Landlock does. The answer is never above
the real kernel's: an emulation can lower the ABI but cannot enforce rights the
kernel lacks, so a ceiling above it behaves as the kernel's own ABI.

This file holds no native code and is imported only by throwaway subprocesses (the
probe helper and the sandbox launcher's emulated-kernel helper), never by pytest:
the policy module's own ``Libc`` is wrapped, not replaced globally.
"""

import errno
from types import ModuleType
from typing import Any

SYS_CREATE_RULESET = 444
CREATE_RULESET_VERSION = 1


class _EmulatedKernel:
    """The policy module's real kernel, with a lower answer to the version query."""

    def __init__(self, real: Any, ceiling: int) -> None:  # noqa: ANN401 - the module's Libc
        self._real = real
        self._ceiling = ceiling
        self._forced = 0

    def syscall(self, number: int, *arguments: int | bytes | None) -> int:
        self._forced = 0
        asks = (
            number == SYS_CREATE_RULESET
            and len(arguments) == 3
            and arguments[2] == CREATE_RULESET_VERSION
        )
        if not asks:
            return int(self._real.syscall(number, *arguments))
        if self._ceiling == 0:
            self._forced = errno.ENOSYS
            return -1
        answer = int(self._real.syscall(number, *arguments))
        return min(self._ceiling, answer) if answer > 0 else answer

    def prctl(self, option: int, *arguments: int) -> int:
        return int(self._real.prctl(option, *arguments))

    def seccomp_filter(self, program: bytes) -> int:
        return int(self._real.seccomp_filter(program))

    def errno(self) -> int:
        return self._forced or int(self._real.errno())


def install(landlock: ModuleType, ceiling: int) -> None:
    """Make the policy module's kernel answer the version query as ``ceiling``."""
    vars(landlock)["_libc"] = lambda: _EmulatedKernel(landlock.Libc(), ceiling)
