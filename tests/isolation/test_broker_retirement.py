"""Exercise the actual broker EXIT trap without destructive Docker operations."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from ops.testing.process_helpers import run_process

_DOCKER = """#!/usr/bin/python3
import os,sys
from pathlib import Path
a=sys.argv[1:];root=Path(os.environ['FAKE_ROOT']);id='d'*64;inv=os.environ['INVOCATION_ID']
vol=root/'vol';running=root/'container';effects=root/'effects';label=inv
def effect(k):
    with effects.open('a') as f:f.write(k+'\\n')
if a[:2]==['image','inspect']:
    print('sha256:858f009f9709ce576febc734aa78b8f6d624b82571f9ddb6bda4377c833b3499')
elif a[:2]==['volume','create']:vol.write_text(a[-1]);print(a[-1])
elif a[:2]==['volume','ls']:pass
elif a[:2]==['volume','inspect']:
    if (root/'end').exists() and os.environ['DRIFT']=='missing':sys.exit(1)
    if (root/'end').exists() and os.environ['DRIFT']=='volume':label='unrelated'
    state='|'.join([vol.read_text(),'local','fixed','/data',label])
    print(state if '.CreatedAt' in a[3] else label)
elif a[0]=='ps':
    if (root/'end').exists() and os.environ['DRIFT']=='unknown-users':sys.exit(1)
    if running.exists() and any(x.startswith('volume=') for x in a):print(id)
elif a[0]=='run':running.touch();print(id)
elif a[0]=='port':print('127.0.0.1:39872')
elif a[0]=='exec':print('PONG')
elif a[0]=='inspect':
    if not running.exists():sys.exit(1)
    state=id+'|'+inv+'|volume:'+vol.read_text()+':/data'
    if os.environ['DRIFT']=='mount':state+=':other-mount'
    print(state if '.Mounts' in str(a) else inv)
elif a[0]=='rm':effect('container');running.unlink()
elif a[:2]==['volume','rm']:effect('volume');vol.unlink()
else:sys.exit(3)
"""


@pytest.mark.parametrize(
    "drift", ["volume", "missing", "unknown-users", "mount", "clean"]
)
def test_volume_receipt_precedes_first_container_effect(
    tmp_path: Path, drift: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "checkout"
    entry = root / ".omo/tmp/r9/broker.sh"
    entry.parent.mkdir(parents=True)
    selected = Path(
        os.environ.get(
            "R9B_BROKER_ENTRY",
            Path(__file__).resolve().parents[2] / "ops/testing/release_broker.sh",
        )
    )
    _ = entry.write_bytes(selected.read_bytes())
    bin_dir = root / ".venv/bin"
    bin_dir.mkdir(parents=True)
    for name, source in (("docker", _DOCKER), ("python", "#!/bin/sh\nexit 0\n")):
        file = bin_dir / name
        _ = file.write_text(source)
        file.chmod(0o700)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_ROOT": str(tmp_path),
        "DRIFT": drift,
        "INVOCATION_ID": "a" * 32,
    }
    for k, val in env.items():
        monkeypatch.setenv(k, val)
    run = run_process(
        ("/bin/bash", str(entry), "/usr/bin/touch", str(tmp_path / "end"))
    )
    assert (tmp_path / "end").exists()
    effects = tmp_path / "effects"
    if drift == "clean":
        assert run.returncode == 0
        assert effects.read_text().splitlines() == ["container", "volume"]
    else:
        assert run.returncode != 0
        assert not effects.exists()
        assert (tmp_path / "container").is_file()
        assert (tmp_path / "vol").is_file()
