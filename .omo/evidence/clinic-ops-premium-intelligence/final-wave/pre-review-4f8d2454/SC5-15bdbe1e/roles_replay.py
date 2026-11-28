"""Offline replay of the new, local-synthetic r4i certificate; never run a test."""
from __future__ import annotations
import gzip,hashlib,json,math,re,subprocess,sys,xml.etree.ElementTree as ET
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
import verify,selection,validate_aux,validate_controls,validate_handoff,validate_origins,decision_faults,socket_checks
SHA='15bdbe1eb9b87dfe777da4080e6e14848c04245b'
BASE='50143e92343ea31f19e6577ed38ba2a5a7716d64'
TREE='0ab4742694749b05bc131fc8c08dae684a6ae993'
R4H='ee79bbe27c48c16b48d267272b73bd81aefe3369'
PREV='1911ce40e80f2212259be360c04de5e8c1831a2c'
REL='.omo/evidence/clinic-ops-premium-intelligence/final-wave/pre-review-4f8d2454/'
DESIGN='e267bca219e0bf5365cbd94571d1d9bce2e36c0c1b0cc117af43a98e9e753e3b'
REDIS='acf84fdf1c977253714617a7470b0acf5237c4b0bc1b36c3842b332c8dce491b'
GATES=('reference','positive','listener','parent','decision','mutations','recorder','canary-first','canary-last','static','isolation','origin','sc5')
NATIVE=('tests/conftest.py','tests/core/test_workspace_guard_static.py','tests/core/test_workspace_guard_integrity.py','tests/workspace_refusal_observer.py','tests/workspace_refusal_support.py','tests/workspace_refusal_branches.py','ops/db/posture.py','ops/db/routine-exceptions.tsv')
def git(*args):return subprocess.check_output(['git',*args])
def j(p):return json.loads(Path(p).read_bytes(),object_pairs_hook=verify.unique_keys)
def digest(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def old(name):return git('cat-file','blob',PREV+':'+REL+'SC5-ee79bbe2/'+name)
def phaseproof(d,stem,name,nodes,failures,run):
    raw=gzip.decompress((d/(stem+'.xml.gz')).read_bytes()) if (d/(stem+'.xml.gz')).exists() else (d/(stem+'.xml')).read_bytes()
    assert b'<!' not in raw
    suite,=ET.fromstring(raw)
    phases=json.loads(gzip.decompress((d/(stem+'-phases.json.gz')).read_bytes()),object_pairs_hook=verify.unique_keys)
    assert suite.get('name')==name+':'+SHA+':'+run and int(suite.get('tests'))==len(suite)==len(phases)
    assert suite.get('errors')==suite.get('skipped')=='0' and int(suite.get('failures'))==len(failures)
    assert {c.get('name') for c in suite}==set(phases)==set(nodes) and len(nodes)==len(set(nodes))
    for c in suite:
        k=c.get('name');assert verify.ID.fullmatch(k) and c.tag=='testcase' and set(c.attrib)=={'name','time'}
        assert not any((m.text or '').strip() or (m.tail or '').strip() for m in c.iter())
        assert [m.tag for m in c]==(['failure'] if k in failures else []) and all(not m.attrib for m in c)
        rows=phases[k];assert [m[:2] for m in rows]==[['setup','passed'],['call','failed' if k in failures else 'passed'],['teardown','passed']]
        elapsed=0.0
        for _,_,v in rows:assert math.isfinite(v) and v>=0;elapsed+=v
        assert f'{elapsed:.3f}'==c.get('time')
    return [c.get('name') for c in suite]
def source_scope(d):
    sig=j(d/'sources.json');c=j(d/'census.json');r4h=json.loads(old('signal-audit.json'))
    assert sig['revision']==SHA and sig['base']==r4h['base'] and sig['findings']==[]
    touched=set(git('log','--format=','--name-only','--no-renames',sig['base']+'..'+SHA).decode().splitlines())
    tree=set(git('ls-tree','-r','--name-only',SHA).decode().splitlines());actual=set()
    for n in touched&tree:
        p=Path(n);b=git('cat-file','blob',SHA+':'+n);line=b.partition(b'\n')[0]
        commands={Path(a.decode()).name for a in (line[2:].split() if line.startswith(b'#!') else [])}
        if p.suffix in {'.py','.sh','.bash','.mk'} or p.name in {'Makefile','GNUmakefile'} or p.name.startswith('Makefile.') or commands&{'sh','bash','dash','ksh'} or any(re.fullmatch(r'python(?:\d+(?:\.\d+)*)?',a) for a in commands):
            actual.add(n);assert hashlib.sha256(b).hexdigest()==sig['files'][n]
    assert actual==set(sig['files']) and len(actual)==c['present']>=46 and c['inherited_scope']==len(r4h['files'])==46 and c['findings']==0
    assert set(c['removed'])==set(r4h['files'])-actual and not set(c['removed'])&tree
    assert set(c['protected'])==set(NATIVE)
    for p in NATIVE:assert git('rev-parse',SHA+':'+p)==git('rev-parse',BASE+':'+p)==git('rev-parse',R4H+':'+p)
    for p in ('ops/testing/kill_domain_launcher.py','ops/testing/kill_domain_cgroup.py','ops/testing/kill_domain_client.py','ops/testing/kill_domain_protocol.py'):
        assert git('rev-parse',SHA+':'+p)==git('rev-parse',BASE+':'+p)
    return len(actual)
def verify_custody(d,target,run):
    v=j(d/'custody.json');assert v['sha']==SHA and v['run_id']==run and len(v['cases'])==7
    partial=[];dispositions=[]
    for n,z in v['cases'].items():
        assert n in target and z['foreign_signals']==0
        if 'variant' in z:
            assert z['already_reaped'] and z['delegated'] and not z['payload_admitted'];partial.append(z['variant'])
        else:
            assert z['default_at_spawn'] and z['restored'] and z['owned_kill_receipts']==1 and z['partial_child_reaped']==z['partial_spawn']
            dispositions.append((z['inherited'],z['partial_spawn']))
    assert sorted(partial)==['eof','malformed','silent-live','unreadable'] and sorted(dispositions)==[('default',False),('ignored',False),('ignored',True)]
def check(directory):
    d=Path(directory);g=j(d/'gate-exits.json');c=j(d/'run.json');full,prior,red,target,canaries=selection.populations(d)
    rejected=j(d/'rejected-static-host.json')
    assert (rejected['sha'],rejected['tree'],rejected['run_id'])==('a7b224b3499f3f1a6f9810cf9285ee7127283a1b','7f75058ea0c473f884b4635b364f18f51b7913ca','e3555df4c990431e8298742c3483ede6')
    assert digest(d/'rejected-static.log')=='7fb2fc5ae565beb5a0ead6bb24f8d70c960f2ead6b1964a3d1360396047ef8cc'
    assert all(v['run_id']!=rejected['run_id'] for v in g.values())
    assert git('rev-parse',SHA,SHA+'^',SHA+'^^',SHA+'^^^',SHA+'^{tree}').decode().splitlines()==[SHA,BASE,'a8b64f3e91168e18387fb2fb45e9065cda729516',R4H,TREE]
    assert set(git('diff','--name-only',BASE,SHA).decode().splitlines())==set(socket_checks.FT)
    assert all(git('cat-file','-t',SHA+':'+p).strip()==b'blob' for p in socket_checks.FT)
    assert c['sha']==SHA and c['parent']==BASE and c['tree']==TREE and c['full_invocations']==1 and c['full_exit']==0 and c['rejected_full_rows']==0
    assert digest(d/'decision-r4i.md')==DESIGN and j(d/'freeze.json')['decision_sha256']==DESIGN
    ret=verify.replay(d);assert ret['sha']==SHA and ret['count']==16764 and ret['run_id']==c['run_id']
    parent,failed=selection.parent_sets(d)
    assert j(d/'counts.json')==dict(previous=16741,parent=16760,added=23,harness_added=4,total=16764,missing=0,duplicate=0)
    assert len(prior)==16741 and len(red)==44 and len(failed)==11 and failed<=target and len(parent)==16760 and len(full-parent)==4
    assert set(g)==set(GATES) and len({z['run_id'] for z in g.values()})==len(g)
    assert j(d/'chain-PASS.json')=={'schema':1,'sha':SHA,'tree':TREE,'verdict':'PASS',
                                     'receipts':{k:g[k]['run_id'] for k in GATES}}
    last=0
    for k in GATES:
        v=g[k];assert (v['sha'],v['tree'],v['exit'],v['delegated'],v['nice'],v['version'],v['interpreter'])==(SHA,TREE,0,True,10,'3.12.3','/usr/bin/python3.12')
        assert re.fullmatch(r'[0-9a-f]{32}',v['run_id']) and v['unit']==f'cpi-kek-r4i-roles-{k}-{SHA[:8]}.service'
        assert last<=v['admitted_ns']<=v['finished_ns'];last=v['finished_ns']
        b=v['broker'];assert b['sha256']==REDIS and 'v=7.4.11 ' in b['version'] and b['private_startup_and_ping'] and b['worker_endpoint_ping'] and b['psp_override_absent']
        assert b['path']=='/tmp/cpi-kek-r4i-roles-01a20d6b/bin/redis-server'
    mgr=c['manager'];assert mgr['unit']==g['sc5']['unit'] and mgr['run_id']==ret['run_id']==g['sc5']['run_id'] and mgr['status']==0 and mgr['state']=='inactive' and mgr['code']==1 and mgr['result']=='success' and mgr['start_us']<mgr['exit_us']
    assert g['sc5']['admitted_ns']<=c['sc5_preflight_ns']<=c['full_marker_ns']<=g['sc5']['finished_ns'] and c['guards']==[126,126]
    assert j(d/'interpreter.json')==dict(sha=SHA,run_id=ret['run_id'],native_executable='/usr/bin/python3.12',implementation='CPython',version='3.12.3',phase='pytest_sessionstart',descriptor_closed=True,kernel_fd_target='anon_inode:[pidfd]')
    assert float(c['coverage'].removesuffix('%'))>=90 and c['coverage']==g['sc5']['coverage']
    sourcecount=source_scope(d);aux=validate_aux.check(d,SHA);handoff=validate_handoff.check(d,SHA);prov=validate_origins.check(d/'catalog-origins.json',SHA)
    assert aux['focused']['run_id']==handoff['run_id']==g['positive']['run_id'] and aux['recorder']['run_id']==g['recorder']['run_id'] and prov['run_id']==g['origin']['run_id']
    assert j(d/'deadline.json')==dict(sha=SHA,run_id=handoff['run_id'],elapsed_ns=[14999999999,15000000000,15000000001],verdicts={'warm':[True,False,False],'fresh':[True,False,False]})
    phaseproof(d,'focused','r4i-positive',target,set(),g['positive']['run_id'])
    phaseproof(d,'recorder','r4i-recorder',validate_aux.RTESTS,validate_aux.RTESTS,g['recorder']['run_id'])
    isos={n for n in full if n.startswith('tests/isolation/')};assert len(isos)==3308 and len([n for n in isos if n.startswith('tests/isolation/test_backup_restore_guard.py::')])==6
    phaseproof(d,'isolation','isolation',isos,set(),g['isolation']['run_id'])
    old_controls=json.loads(old('mutations.json'))['cases'];controls=j(d/'mutations.json')['cases']
    assert {n:z['control'] for n,z in controls.items()}=={n:z['control'] for n,z in old_controls.items()}
    vc=validate_controls.validate(d/'mutations.json',d/'mutation.xml',SHA);assert vc['run_id']==g['mutations']['run_id'] and vc['killed']==58 and vc['equivalent']==['r.rolsuper']
    phaseproof(d,'mutation','r4i-mutation',{validate_controls.public(n) for n in controls},{validate_controls.public(n) for n,z in controls.items() if z['outcome']=='failed'},g['mutations']['run_id'])
    orders={}
    for k in ('canary-first','canary-last'):
        order=j(d/(k+'.json'));seq=phaseproof(d,k,'r4i-'+k,canaries,set(),g[k]['run_id'])
        assert order['sha']==SHA and order['run_id']==g[k]['run_id'] and order['nodes']==seq and order['single_interpreter'] and order['sentinels_verified_both'] and order['exit']==0
        assert order['order']==('proof-first' if k=='canary-first' else 'lane-first');orders[k]=seq
    assert orders['canary-first']==list(reversed(orders['canary-last'])) and orders['canary-first'][:2]==list(selection.PROOFS)
    count=decision_faults.check(d,SHA,g['decision']['run_id']);assert count==14
    for arm,z in j(d/'decision-mutations.json')['arms'].items():
        xb=gzip.decompress((d/(arm+'-junit.xml.gz')).read_bytes());pb=gzip.decompress((d/(arm+'-phases.json.gz')).read_bytes())
        assert hashlib.sha256(xb).hexdigest()==z['junit_sha256'] and hashlib.sha256(pb).hexdigest()==z['phases_sha256']
        suite,=ET.fromstring(xb);case,=suite;failure,=case;assert suite.get('name')=='r4i-decision:'+SHA+':'+g['decision']['run_id'] and (suite.get('failures'),suite.get('errors'),suite.get('skipped'))==('1','0','0')
        assert case.get('name')==z['node'] and failure.tag=='failure' and not failure.attrib and not (failure.text or '').strip()
        assert [p[:2] for p in json.loads(pb)[z['node']]]==[['setup','passed'],['call','failed'],['teardown','passed']]
    assert j(d/'hidden-redis.json')==dict(sha=SHA,run_id=g['decision']['run_id'],endpoint_healthy=True,binary_hidden=True,pytest_started=False,full_marker_present=False,required_refusal=True,real_host_step=True)
    assert j(d/'long-negative.json')==socket_checks.polarity(SHA,g['decision']['run_id'])
    fixes={}
    for gate in ('positive','sc5'):
        fixes[gate]=socket_checks.check_one(j(d/(gate+'-socket-base.json')),j(d/(gate+'-socket-retired.json')),j(d/(gate+'-socket-paths.json')),full,failed,SHA,g[gate]['run_id'],0)
    assert c['sc5_preflight_ns']<=c['socket_preflight_ns']<=c['full_marker_ns']<=c['socket_pytest_start_ns']<=g['sc5']['finished_ns']
    assert j(d/'id-equality.json')==dict(sha=SHA,run_id=ret['run_id'],ids=16764,missing=0,extra=0,duplicates=0,setup=16764,call=16764,teardown=16764,junit_sha256=ret['junit_sha256'],phases_sha256=hashlib.sha256(gzip.decompress((d/'phases.json.gz').read_bytes())).hexdigest(),reference_sha256=ret['reference_sha256'])
    assert digest(d/'socket-instruction.md')==j(d/'freeze.json')['socket_instruction_sha256']
    assert digest(d/'parent-socket-diagnosis.md')=='485103a1435762e5020d6f1eeb288751767a0e8bf3dd2f8e3f24682a31a836ae'
    listener='tests/browser/test_browser_server_controller.py::test_controller_keeps_port_bound_through_gunicorn_handoff'
    phaseproof(d,'listener','r4i-listener',{listener},{listener},g['listener']['run_id'])
    assert j(d/'listener.json')==dict(sha=SHA,run_id=g['listener']['run_id'],exit=1,omitted_listener_only=True,competing_bind_succeeded=True,outcome='failed')
    keys={'fd':'owner_has_no_received_fd','outer':'cleanup_extends_beyond_session','browser':'no_post_spawn_pin_gap','ffi':'guarded'}
    for role,val in [('reviewed',False),('successor',True)]:
        obs=j(d/('parent-'+role+'.json'));assert obs['target']==role and all(obs['observations'][k][v] is val for k,v in keys.items())
    verify_custody(d,target,handoff['run_id'])
    return dict(sha=SHA,parent=BASE,tree=TREE,sc5=ret,coverage=c['coverage'],prior_ids=len(prior),parent_ids=len(parent),added=len(full-parent),prior_negative_ids_in_target=len(red),parent_negative_ids_in_target=len(failed),focused=len(target),canary_each=len(canaries),decision_mutants=count+1,inherited_mutants=vc['killed'],equivalent=vc['equivalent'],recorder_controls=2,isolation=len(isos),restore_guards=6,sources=sourcecount,origins=prov['routines'],migrations=prov['migrations'],handoff=handoff,sockets=fixes)
if __name__=='__main__':print(json.dumps(check(Path(sys.argv[1]) if len(sys.argv)>1 else Path(__file__).resolve().parent),sort_keys=True))
