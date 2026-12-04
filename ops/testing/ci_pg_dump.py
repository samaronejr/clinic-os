"""Install the approved schema dump client into the hosted job's uv venv."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from contextlib import closing
from hashlib import sha256
from http import HTTPStatus
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from typing import Final, Never

from ops.testing.pidfd_preflight import require_pidfd_at_startup
from ops.testing.runtime_paths import runtime_directory

# Keep the exact client version used by the approved migration plan capture.
# The PGDG archive retains older package builds after the active pool rotates.
_HOST: Final = "apt-archive.postgresql.org"
_PACKAGE: Final = (
    "/pub/repos/apt/pool/main/p/postgresql-16/"
    "postgresql-client-16_16.14-1.pgdg26.04+1_amd64.deb"
)
_SIZE: Final = 1938284
_SHA256: Final = "e0405933371ef8c7f752cf78f31e88952fb1109dfb8f7da10b9bc895fc2e2ee8"
_VERSION: Final = b"pg_dump (PostgreSQL) 16.14 (Ubuntu 16.14-1.pgdg26.04+1)\n"


def _fail(reason: str) -> Never:
    message = f"ci-pg-dump: {reason}"
    raise SystemExit(message)


def _download() -> bytes:
    with closing(HTTPSConnection(_HOST, timeout=30)) as connection:
        connection.request("GET", _PACKAGE)
        with connection.getresponse() as response:
            if response.status != HTTPStatus.OK:
                _fail("pinned client package unavailable")
            return response.read(_SIZE + 1)


def _install(work: Path, destination: Path) -> None:
    payload = _download()
    if len(payload) != _SIZE or sha256(payload).hexdigest() != _SHA256:
        _fail("pinned client package digest mismatch")
    archive = work / "client.deb"
    archive.write_bytes(payload)
    extracted = work / "extracted"
    subprocess.run(  # noqa: S603 - fixed command, digest-verified package
        ["/usr/bin/dpkg-deb", "--extract", str(archive), str(extracted)],
        capture_output=True,
        check=True,
        timeout=30,
    )
    executable = extracted / "usr/lib/postgresql/16/bin/pg_dump"
    # Only the archive-verified binary is run. The hosted image supplies libpq.
    version = subprocess.run(  # noqa: S603 - hash-verified package
        [str(executable), "--version"],
        capture_output=True,
        check=True,
        timeout=5,
    ).stdout
    if version != _VERSION:
        _fail("pinned client reports an unexpected version")
    binary = executable.read_bytes()
    with destination.open("xb") as stream:
        stream.write(binary)
        os.fchmod(stream.fileno(), 0o755)
    print(version.decode("ascii").rstrip())  # noqa: T201 - CI provenance


def main() -> None:
    """Stage privately and install only the verified executable on CI's PATH."""
    require_pidfd_at_startup()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runner_temp", type=Path)
    args = parser.parse_args()
    destination = Path(sys.executable).parent / "pg_dump"
    if sys.prefix == sys.base_prefix or not args.runner_temp.is_absolute():
        _fail("a uv virtualenv and an absolute runner temp directory are required")
    root = args.runner_temp / "clinic-pg-client"
    try:
        root.mkdir(mode=0o700)
        try:
            with runtime_directory(root, purpose="pg-client") as work:
                _install(work, destination)
        finally:
            root.rmdir()
    except (OSError, HTTPException, subprocess.SubprocessError):
        _fail("could not install the pinned PostgreSQL 16.14 client")


if __name__ == "__main__":
    main()
