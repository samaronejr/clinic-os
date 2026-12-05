"""Deny-only placeholder for the locked binary driver's unused system-libpq finder."""

from __future__ import annotations

import hashlib
import sys
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Final, Never

if TYPE_CHECKING:
    from types import FrameType

_SHA256: Final = "429e8247e5b9400b203373b926052b6580cd82fa596c5ca582e94d4a58a365e9"


class _NoNativeLibrary(ModuleType):
    """An empty local namespace, never the stdlib module or a cached native object."""

    def __getattr__(self, name: str) -> Never:
        message = "the binary PostgreSQL driver has no system-library finder"
        raise ImportError(message)


@cache
def _locked_file() -> Path | None:
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    packages = Path(sys.prefix) / "lib" / version / "site-packages"
    source = packages / "psycopg/pq/misc.py"
    if not source.is_file() or not (packages / "psycopg_binary").is_dir():
        return None
    if hashlib.sha256(source.read_bytes()).hexdigest() != _SHA256:
        return None
    return source.resolve()


def absent_finder(frame: FrameType | None) -> ModuleType | None:
    """Return no native capability for precisely the unused, digest-pinned import.

    psycopg 3.3.4 imports ctypes.util at module scope even in binary mode. Only
    its optional system-libpq branch ever dereferences that name. Preserve
    binary operation without an allowed dlopen, a warm cache, a sys.modules
    replacement, or an FFI object. If the dependency changes, fail closed.
    """
    if frame is None or frame.f_globals.get("__name__") != "psycopg.pq.misc":
        return None
    if Path(frame.f_code.co_filename).resolve() != _locked_file():
        return None
    return _NoNativeLibrary("unavailable_system_libpq_finder")
