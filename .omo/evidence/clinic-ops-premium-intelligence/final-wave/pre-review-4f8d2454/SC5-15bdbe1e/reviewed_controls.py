"""Evaluate four r8 contracts on an exact checkout; no foreign targets or native call."""
import ast, importlib, json, os, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

repo=Path(sys.argv[1]).resolve(); family=sys.argv[2];path=Path(sys.argv[3])
sys.path[:0]=[str(repo/'tests'),str(repo)]
assert family in ('reviewed','successor')
def ast_source(n):return ast.parse((repo/n).read_bytes())
def boundary():
    name='ops.testing.pidfd_spawn' if family=='reviewed' else 'ops.testing.kill_domain_launcher'
    observed=[]
    def monitor(event,values):
        if event in ('ctypes.dlopen','ctypes.dlsym','ctypes.cdata'):observed.append(event)
    sys.addaudithook(monitor)
    # Model a regular test import; never read an address, load a requested
    # library, resolve a symbol, or inspect the refusal observer.
    try:mod=importlib.import_module(name)
    except ImportError:unavailable=True
    else:unavailable=not any(n in vars(mod) for n in ('c','_libc','PidfdSlot'))
    return {'guarded':unavailable}
def receipt():
    file=ast_source('tests/infra/posture_child_lifetime.py')
    if family=='reviewed':
        fn=next(s for s in file.body if isinstance(s,ast.FunctionDef) and s.name=='_receive')
        published=any(isinstance(x,ast.Return) and ast.unparse(x.value)=='fd' for x in ast.walk(fn) if isinstance(x,ast.Return) and x.value)
        getters=any(isinstance(x,ast.Call) and ast.unparse(x.func)=='socket.recv_fds' for x in ast.walk(fn))
        return {'owner_has_no_received_fd':not (getters and published)}
    cli=ast_source('ops/testing/kill_domain_client.py'); argv=ast_source('ops/testing/kill_domain_protocol.py')
    return {'owner_has_no_received_fd':not any(isinstance(x,ast.Attribute) and x.attr in ('recv_fds','recvmsg','SCM_RIGHTS') for t in (file,cli,argv) for x in ast.walk(t))}
def driver():
    # Group-only cleanup cannot contain this known separate session. Compare
    # the selected exact implementation; the independent r4i process test
    # additionally observes the live member, a real deadline and witness EOF.
    if family=='reviewed':
        mod=ast_source('ops/testing/pidfd_command.py'); other=ast_source('tests/infra/test_posture_group_identity.py')
        group=any(isinstance(x,ast.Call) and ast.unparse(x.func)=='signal.pidfd_send_signal' and any('GROUP' in ast.unparse(a) for a in x.args) for x in ast.walk(mod))
        separate=any(isinstance(x,ast.keyword) and x.arg=='start_new_session' and ast.unparse(x.value)=='True' for x in ast.walk(other))
        return {'cleanup_extends_beyond_session':not(group and separate)}
    launch=ast_source('ops/testing/kill_domain_launcher.py'); source=ast_source('ops/testing/kill_domain_cgroup.py')
    return {'cleanup_extends_beyond_session':all(any(isinstance(n,ast.Name) and n.id==k for n in ast.walk(launch)) for k in ('_INTO_CGROUP','_drain')) and any(isinstance(n,ast.Constant) and n.value=='cgroup.kill' for n in ast.walk(source))}
def pin():
    # No process is created on the rejected side: keep "live" as an inert
    # observation of the exact old post-Popen failure path. Pin always fails.
    if family=='reviewed':
        module=importlib.import_module('ops.testing.browser_server_supervisor')
        class Inert:
            pid=4242
            returncode=None
        proc=Inert();owner=[]
        calls=[]
        def failed(*a):calls.append(1);raise OSError('persistent pin failure')
        with patch.object(module,'_require_subreaper',lambda:None),patch.object(module.subprocess,'Popen',lambda *a,**k:proc),patch.object(module,'_pin_group',failed):
            try:module.start_master(['/usr/bin/true'],{},path.parent/'reviewed-inert.log',owner=owner)
            except OSError:pass
            else:raise AssertionError('exact reviewed pin path did not refuse')
        assert calls==[1,1] and owner==[]
        return {'no_post_spawn_pin_gap':proc.returncode is not None,'persistent_pin_attempts':len(calls)}
    source=ast_source('ops/testing/browser_server_supervisor.py')
    fn=next(n for n in source.body if isinstance(n,ast.FunctionDef) and n.name=='start_master')
    calls=[ast.unparse(n.func) for n in ast.walk(fn) if isinstance(n,ast.Call)]
    return {'no_post_spawn_pin_gap':'process.start' in calls and 'process.close' in calls and not any('pin_group' in c or 'pidfd_open' in c for c in calls),'persistent_pin_attempts':0}
results={'fd':receipt(),'outer':driver(),'browser':pin(),'ffi':boundary()}
keys={'fd':'owner_has_no_received_fd','outer':'cleanup_extends_beyond_session','browser':'no_post_spawn_pin_gap','ffi':'guarded'}
assert all(results[n][k] is (family=='successor') for n,k in keys.items()),results
with path.open('x') as out:json.dump(dict(target=family,observations=results,mode='source-and-inert-control; no real adverse operations on r4h'),out,sort_keys=True)
print('R4I REVIEW COMPARISON '+family+' '+('4 intended refusals' if family=='reviewed' else '4 contracts present'))
