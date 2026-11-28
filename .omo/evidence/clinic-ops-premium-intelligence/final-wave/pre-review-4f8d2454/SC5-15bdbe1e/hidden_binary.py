"""A healthy endpoint and no executable must fail the actual host preflight before SC-5."""
import json,os,shutil,socket,sys
from pathlib import Path
from urllib.parse import urlsplit
import exact
from ops.testing.kek_redis_preflight import RedisPreflightError
from redis_preflight import check
def main(d):
    root=d.parent;assert not (root/'full.started').exists() and not (root/'gate-sc5').exists()
    empty=d/'no-redis';empty.mkdir(mode=0o700)
    # The real host preflight also authenticates Git HEAD. Keep that executable
    # visible; only the required Redis executable must be missing.
    (empty/'git').symlink_to('/usr/bin/git')
    rootprobe=d/'negative-host';rootprobe.mkdir(mode=0o700)
    probe=rootprobe/'gate-decision';probe.mkdir(mode=0o700)
    url=urlsplit(os.environ['CLINIC_WORKER_GATE_BROKER_URL'])
    assert url.hostname=='127.0.0.1' and url.port not in (None,6379)
    with socket.create_connection((url.hostname,url.port),3) as sock:
        sock.sendall(b'*1\r\n$4\r\nPING\r\n')
        with sock.makefile('rb') as f:assert f.readline(16)==b'+PONG\r\n'
    old=os.environ['PATH']
    try:
        os.environ['PATH']=str(empty)
        assert shutil.which('redis-server') is None
        try:exact.host(probe)
        except RedisPreflightError as error:
            assert str(error)=='required staged redis-server is absent from the effective PATH'
        else:raise AssertionError('healthy endpoint masked missing executable')
        assert not (probe/'host.json').exists() and not (root/'full.started').exists() and not (root/'gate-sc5').exists()
    finally:
        os.environ['PATH']=old;(empty/'git').unlink();empty.rmdir();probe.rmdir();rootprobe.rmdir()
    exact.dump(d/'hidden-redis.json',dict(sha=exact.SHA,run_id=os.environ['INVOCATION_ID'],endpoint_healthy=True,binary_hidden=True,pytest_started=False,full_marker_present=False,required_refusal=True,real_host_step=True))
if __name__=='__main__':main(Path(sys.argv[1]))
