"""Readiness in the actual gate environment; an endpoint cannot replace the binary."""
import json,os,socket,sys
from pathlib import Path
from urllib.parse import urlsplit
from ops.testing.kek_redis_preflight import attest

def check():
    endpoint=urlsplit(os.environ["CLINIC_WORKER_GATE_BROKER_URL"])
    assert endpoint.scheme=="redis" and endpoint.hostname=="127.0.0.1" and endpoint.port not in (None,6379) and endpoint.path=="/0" and not endpoint.username and not endpoint.password
    with socket.create_connection((endpoint.hostname,endpoint.port),3) as s:
        s.sendall(b"*1\r\n$4\r\nPING\r\n")
        with s.makefile("rb") as f:assert f.readline(16)==b"+PONG\r\n"
    result=attest(Path(os.environ["TMPDIR"]))
    assert "CLINIC_PSP_GATE_BROKER_URL" not in os.environ and result["private_startup_and_ping"] is True
    return dict(**result,worker_endpoint_ping=True,psp_override_absent=True)
if __name__=="__main__":print(json.dumps(check(),sort_keys=True))
