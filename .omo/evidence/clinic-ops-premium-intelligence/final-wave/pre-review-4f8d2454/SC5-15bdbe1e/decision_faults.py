"""Source-bound, disposable omission controls. No mutant runs on the release tree."""
import gzip,hashlib,json,os,re,shutil,subprocess,sys
from pathlib import Path
import xml.etree.ElementTree as ET
from exact import public

PSP='tests/billing/test_psp_adapter.py::test_sigkill_after_remote_effect_recovers_without_a_second_create'
PERF='tests/perf/test_resource_rig.py::test_producer_only_transports_results_and_counts_them'
LEADER='tests/infra/test_posture_group_identity.py::test_successful_leader_with_surviving_owned_child_is_reaped'
ROUTE='tests/infra/test_posture_birth_custody.py::test_orphan_driver_timeout_uses_handle_runner'
HOLD='tests/infra/test_owned_reap_controls.py::test_owned_outer_exit_must_be_reaped_even_after_eof'
EARLY='tests/infra/test_owned_reap_controls.py::test_closed_writer_cannot_certify_a_live_owned_member'
NEUTRAL='tests/infra/test_kek_native_roles.py::test_neutral_import_supports_real_shared_state[ops.perf.ai_load]'
STRICT='tests/infra/test_kek_native_roles.py::test_protected_root_refuses_before_its_body[ops.testing.pidfd_command-cold]'
PS='tests/billing/psp_effect_workload.py';GR='tests/infra/test_posture_group_identity.py'
# Last two fields are an intended assertion frame and a discriminating exception/
# assertion-rewrite token, not just "pytest returned nonzero".
CASES={
 'ambient-install':('ops/testing/__init__.py','watch_protected_roots()\n','watch_protected_roots()\nfrom .kill_domain_native_policy import install\ninstall()\n',NEUTRAL,'test_neutral_import_supports_real_shared_state','neutral import or shared-memory operation failed'),
 'missing-pre-body-arm':('ops/testing/kill_domain_arming.py','if fullname in _PROTECTED:', 'if fullname in _PROTECTED and fullname != "ops.testing.pidfd_command":',STRICT,'test_protected_root_refuses_before_its_body','assert facts["before_body"]'),
 # The permitted tuple is a synthetic notification, not a real symbol lookup.
 'protected-loader-notification':('ops/testing/kill_domain_native_policy.py','if event in _LOADER:', 'if event in _LOADER and (event, arguments) != ("ctypes.dlsym", (None,)):',STRICT,'test_protected_root_refuses_before_its_body','assert facts["before_body"]'),
 'duplicate-effect':(PS,'    return {\n','    KillAfterRemoteEffect(effects, crash=False).create_charge(request=REQUEST)\n    return {\n',PSP,'test_sigkill_after_remote_effect_recovers_without_a_second_create','assert facts["after_recovery"] == 1'),
 'lost-effect-increment':(PS,'self.effects.value += 1','self.effects.value += 0',PSP,'test_sigkill_after_remote_effect_recovers_without_a_second_create','assert facts["before_recovery"] == 1'),
 'child-without-facts':(PS,'json.dump(observe(), sys.stdout, allow_nan=False, separators=(",", ":"))','observe()\n    raise SystemExit(0)',PSP,'_fixed','missing proof record (exit 0)'),
 'both-responses-one-slot':('ops/perf/ai_load.py','counts[0 if admitted else 1] += 1','counts[0] += 1',PERF,'test_producer_only_transports_results_and_counts_them','assert facts["counts"] == [1, 1]'),
 'producer-business-admission':('ops/perf/ai_load.py','        attach("producers")','        from apps.core.fairness import fair_acquire\n        fair_acquire(organization_id=UUID(int=0), queue="ai-batch")\n        attach("producers")',PERF,'test_producer_only_transports_results_and_counts_them','assert facts["admission_calls"] == 0'),
 # Precisely the process-wide subject predicate, but WNOWAIT: a genuine foreign
 # zombie makes the old ECHILD assertion red without stealing anyone's status.
 'global-wait-with-sentinels':('tests/infra/owned_family_witness.py','os.waitid(os.P_PIDFD, handle, _PEEK)','os.waitid(os.P_ALL, 0, _PEEK)',LEADER,'no_longer_waitable','DID NOT RAISE'),
 'withhold-targeted-reap':('tests/infra/test_owned_reap_controls.py','assert not mask(fd) & select.POLLHUP\n        _finish(fd)','assert not mask(fd) & select.POLLHUP\n        # Delayed until the owned fixture cleanup.',HOLD,'require_hangup','owned member still live or waitable: mask 1'),
 'trust-early-writer-eof':('tests/infra/test_owned_reap_controls.py','    require_hangup(fd)\n    no_longer_waitable(fd)','    return  # trust the observed writer EOF without checking the live member',EARLY,'test_closed_writer_cannot_certify_a_live_owned_member','DID NOT RAISE'),
 'second-gate-reader-first':('tests/infra/lifeline_family.py','            os.close(gate)','            assert os.read(gate, 1) == b"G"\n            os.close(gate)',LEADER,'_real_orphan','sole reader did not release the leader'),
 'legacy-orphan-routing':(GR,'    run_text(\n','    import subprocess\n    assert subprocess.run.__module__ == "infra.test_posture_birth_custody" and subprocess.run.__name__ == "legacy"\n    subprocess.run((sys.executable,), timeout=timeout)\n    return\n    run_text(\n',ROUTE,'test_orphan_driver_timeout_uses_handle_runner','assert numeric == []'),
 'changed-orphan-timeout':(GR,'timeout: float = 12','timeout: float = 13',ROUTE,'test_orphan_driver_timeout_uses_handle_runner','assert stable == [12]'),
}
def h(data):return hashlib.sha256(data).hexdigest()
def dump(path,obj):
    with path.open('x') as f:json.dump(obj,f,sort_keys=True)
def git(root,*args):return subprocess.check_output(['git',*args],cwd=root,text=True).strip()
def check(directory,sha,run_id):
    data=json.loads((directory/'decision-mutations.json').read_bytes())
    assert data['sha']==sha and data['run_id']==run_id and set(data['arms'])==set(CASES)
    for arm,(file,old,new,node,frame,token) in CASES.items():
        v=data['arms'][arm]
        assert v['path']==file and v['node']==public(node) and v['phase']=='call' and v['exit']==1
        assert v['frame']==frame and v['assertion_token']==token and v['expected_failure'] and v['test']=='one setup, one failing call, one teardown'
        raw=subprocess.check_output(['git','cat-file','blob',sha+':'+file])
        assert raw.count(old.encode())==1 and v['prior_sha256']==h(raw) and v['mutant_sha256']==h(raw.replace(old.encode(),new.encode()))
    return len(CASES)
def main():
    import subprocess as sp
    from ops.testing.kek_pytest_basetemp import private_base
    from ops.testing.kek_release_pytest import Gate
    work=Path.cwd();d=Path(sys.argv[1]);sha=os.environ['R4I_SHA'];inv=os.environ['INVOCATION_ID']
    assert git(work,'rev-parse','HEAD')==sha and not git(work,'status','--porcelain')
    sandbox=Path(os.environ['TMPDIR'])/'disposable-decision-mutants'
    assert not sandbox.exists()
    git(work,'worktree','add','--quiet','--detach',str(sandbox),sha)
    py=str(work/'.venv/bin/python')
    env=os.environ|{'PYTHONPATH':os.pathsep.join((str(Path(__file__).parent),str(sandbox),str(sandbox/'tests'))),'PYTHONDONTWRITEBYTECODE':'1','R4I_GATE':'decision'}
    arms={}
    try:
        for arm,(file,old,new,node,frame,token) in CASES.items():
            rel=sandbox/file;orig=rel.read_bytes();assert h(orig)==h((work/file).read_bytes()) and orig.count(old.encode())==1,(arm,file)
            blob=orig.replace(old.encode(),new.encode()); private=d/arm;private.mkdir(mode=0o700);phase=private/'phases.json';junit=private/'junit.xml'
            try:
                # Only the freshly created throwaway worktree is mutated.
                rel.write_bytes(blob)
                gate=Gate(private,d.parent/'gate-reference/reference.txt',sha,inv,False)
                # The *unmutated* gate parent owns the base. The deliberately
                # modified subprocess keeps the original cold python -m pytest entry.
                with private_base(Path(os.environ['TMPDIR']),inv) as base, (private/'private.log').open('xb') as f:
                    gate.admit(base,Path(os.environ['TMPDIR']))
                    proc=sp.run([py,'-B','-m','pytest','--basetemp='+str(base),'-q','--reuse-db','--tb=long','-p','sc5_report','-p','decision_phase','-o','junit_family=xunit1','-o','junit_suite_name=r4i-decision:'+sha+':'+inv,'--junitxml='+str(junit),node],cwd=sandbox,stdout=f,stderr=sp.STDOUT,env=env|{'SC5_PHASES':str(phase),'R4I_DECISION_PROBE':arm,'R4I_DECISION_DIR':str(private)})
                assert not os.path.lexists(base.parent.parent)
                gate.record('socket-retired.json',{'removed':True,'pytest_exit':proc.returncode})
                assert proc.returncode==1,(arm,proc.returncode)
                s,=ET.parse(junit).iter('testsuite');c,=s;failure,=c;assert failure.tag=='failure' and c.get('name')==public(node) and s.get('failures')=='1' and s.get('errors')==s.get('skipped')=='0'
                p=json.loads(phase.read_bytes());assert list(p)==[public(node)] and [row[:2] for row in p[public(node)]]==[['setup','passed'],['call','failed'],['teardown','passed']]
                fcts=json.loads((private/'attribution.json').read_bytes());assert fcts=={'expected_failure':True,'frame':frame,'assertion_token':token},(arm,fcts)
                arms[arm]=dict(path=file,node=public(node),frame=frame,assertion_token=token,expected_failure=True,
                    prior_sha256=h(orig),mutant_sha256=h(blob),junit_sha256=h(junit.read_bytes()),phases_sha256=h(phase.read_bytes()),phase='call',exit=1,test='one setup, one failing call, one teardown')
                print('R4I MUTANT CAUGHT '+arm,flush=True)
            finally:
                rel.write_bytes(orig)
                # Writing the original bytes changes mtime/ctime. Refresh the
                # stat cache only after checking both content and index blob;
                # diff-files alone can otherwise report the restored path.
                assert rel.read_bytes()==orig
                assert git(sandbox,'hash-object',file)==git(sandbox,'rev-parse',sha+':'+file)
                assert git(sandbox,'rev-parse',':'+file)==git(sandbox,'rev-parse',sha+':'+file)
                git(sandbox,'update-index','--really-refresh','--',file)
                assert not git(sandbox,'diff-files','--name-only') and not git(sandbox,'diff','--cached','--name-only',sha)
        dump(d/'decision-mutations.json',dict(sha=sha,run_id=inv,arms=arms));assert check(d,sha,inv)==len(arms)
    finally:
        assert not git(sandbox,'status','--porcelain')
        git(work,'worktree','remove',str(sandbox))
if __name__=='__main__':main()
