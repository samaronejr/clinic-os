"""Exact-commit environment, collection, scope, and PHI-free lifecycle checks."""
import argparse,collections,gzip,hashlib,json,os,re,subprocess,sys,xml.etree.ElementTree as ET
from pathlib import Path
R=Path(__file__).resolve().parent
BASE="50143e92343ea31f19e6577ed38ba2a5a7716d64"
R4H="ee79bbe27c48c16b48d267272b73bd81aefe3369"
SHA="15bdbe1eb9b87dfe777da4080e6e14848c04245b"
TREE="0ab4742694749b05bc131fc8c08dae684a6ae993"
OLD=Path('/home/samarone/Documents/clinic-ops-new-roadmap/clinic-os/.omo/evidence/clinic-ops-premium-intelligence/final-wave/pre-review-4f8d2454/SC5-ee79bbe2')
ID=re.compile(r'tests/(?:[A-Za-z0-9_]+/)*test_[A-Za-z0-9_]+\.py(?:::[A-Za-z0-9_]+)+(?:\[sha256-[a-f0-9]{64}\])?\Z')
def git(*a):return subprocess.check_output(['git',*a],text=True).strip()
def dump(p,obj):
    with p.open('x') as f:json.dump(obj,f,sort_keys=True,separators=(',',':'));f.write('\n')
def read(p):return json.loads(p.read_bytes())
def public(s):
    base,sep,_=s.partition('[');key=base if not sep else base+'[sha256-'+hashlib.sha256(s.encode()).hexdigest()+']'
    assert ID.fullmatch(key);return key
def host(d):
    assert __debug__ and git('rev-parse','HEAD','HEAD^','HEAD^{tree}').splitlines()==[SHA,BASE,TREE] and not git('status','--porcelain')
    inv=os.environ['INVOCATION_ID']; assert re.fullmatch('[0-9a-f]{32}',inv) and sys.version_info[:3]==(3,12,3)
    group=Path('/proc/self/cgroup').read_text().strip().removeprefix('0::')
    path=Path('/sys/fs/cgroup')/group.lstrip('/');assert path.name=='cpi-kek-r4i-roles-'+d.name.split('gate-',1)[1]+'-'+SHA[:8]+'.service'
    assert os.getpriority(os.PRIO_PROCESS,0)==10 and os.environ['CLINIC_KEK_REQUIRE_CGROUP']=='1'
    # No name derived from payload or caller; inspect only a newly-created child.
    q=path/('verify-'+inv);q.mkdir()
    try:assert os.access(q/'cgroup.kill',os.W_OK) and 'populated 0' in (q/'cgroup.events').read_text().splitlines()
    finally:q.rmdir()
    from redis_preflight import check
    broker=check()
    assert broker['sha256']=='acf84fdf1c977253714617a7470b0acf5237c4b0bc1b36c3842b332c8dce491b' and broker['private_startup_and_ping'] and broker['worker_endpoint_ping'] and broker['psp_override_absent']
    dump(d/'host.json',dict(sha=SHA,tree=TREE,run_id=inv,unit=path.name,delegated=True,interpreter=str(Path(sys.executable).resolve()),version=sys.version.split()[0],nice=10,broker=broker))
def reference(d):
    from selection import parent_sets,NEW_IDS
    old=(R/'held-reference.txt').read_bytes();assert hashlib.sha256(old).hexdigest()=='0838cf0ac2b0e4a49b9f6f4c2d4c1ccef7661e2615e56efe5fd7300d0c100b8c'
    before=old.decode('ascii').splitlines()
    lines=(d/'collection-private').read_text().splitlines()
    raw=[s for s in lines if s.startswith('tests/') and '::' in s];nodes=[public(s) for s in raw]
    parent,_=parent_sets(R)
    assert len(before)==len(set(before))==16741 and set(before)<parent<set(nodes) and len(nodes)==len(set(nodes))==16764
    assert set(nodes)-parent==NEW_IDS
    additions=parent-set(before)
    assert collections.Counter(n.partition('::')[0] for n in additions)=={'tests/infra/test_kek_native_roles.py':17,'tests/infra/test_owned_reap_controls.py':2}
    assert any(re.fullmatch(rf'{len(nodes)} tests collected in [0-9.]+s.*',s) for s in lines)
    with (d/'reference.txt').open('x') as f:f.write('\n'.join(sorted(nodes))+'\n')
    dump(d/'counts.json',dict(previous=len(before),parent=len(parent),added=len(set(nodes)-set(before)),harness_added=len(NEW_IDS),total=len(nodes),missing=0,duplicate=0))
def static(d):
    from ops.testing.kek_native_boundary import checkout
    s=read(d/'sources.json');old=read(OLD/'signal-audit.json')
    assert len(old['files'])==46 and old['revision']==R4H and s['revision']==SHA and s['findings']==[] and len(s['files'])>=46
    removed=set(old['files'])-set(s['files'])
    assert removed=={'ops/testing/pidfd_spawn.py','tests/infra/posture_no_receipt_child.py','tests/infra/posture_spawn_gate.py'}
    for p in removed:assert subprocess.run(['git','cat-file','-e',SHA+':'+p],capture_output=True).returncode
    protect=('tests/conftest.py','tests/core/test_workspace_guard_static.py','tests/core/test_workspace_guard_integrity.py','tests/workspace_refusal_observer.py','tests/workspace_refusal_support.py','tests/workspace_refusal_branches.py','ops/db/posture.py','ops/db/routine-exceptions.tsv')
    for p in protect:assert git('rev-parse',SHA+':'+p)==git('rev-parse',BASE+':'+p)==git('rev-parse',R4H+':'+p)
    dump(d/'census.json',dict(inherited_scope=46,present=len(s['files']),removed=sorted(removed),findings=0,transport_modules=list(checkout(Path.cwd())),protected=list(protect)))
def guards():
    from urllib.parse import urlsplit,urlunsplit
    import django, psycopg
    django.setup();sys.path.insert(0,str(Path.cwd()/'tests'));import conftest as cf
    url=urlsplit(os.environ['TEST_SUPERUSER_DATABASE_URL']);assert url.hostname=='127.0.0.1' and url.port not in (None,5432) and url.username=='clinic_super'
    completed=[]
    with psycopg.connect(urlunsplit(url._replace(path='/test_clinic')),autocommit=True) as conn:
        for table,trigger in [*cf.TRUNCATE_GUARDS,('identity_passkey',cf.PASSKEY_TRUNCATE_TRIGGER),('audit_event',cf.AUDIT_ROW_TRIGGER),('audit_event',cf.AUDIT_TRUNCATE_TRIGGER)]:
            row=conn.execute("SELECT tgenabled FROM pg_catalog.pg_trigger WHERE tgrelid=to_regclass(%s) AND tgname=%s",('clinic_app.'+table,trigger)).fetchall()
            assert row==[('O',)],(table,trigger,row);completed.append((table,trigger))
    assert len(completed)==len(set(completed))==126;print('verified=126 repaired=0 disabled=0')
def lifecycle(d,node=None):
    suite,=ET.parse(d/'junit.xml').iter('testsuite');ph=read(d/'phases.json');head=read(d/'host.json');assert suite.get('name').endswith(':'+head['sha']+':'+head['run_id'])
    assert suite.get('errors')==suite.get('skipped')=='0' and len(suite)==int(suite.get('tests')) and len(suite)==len(ph)
    ids=[c.get('name') for c in suite];assert len(set(ids))==len(ids) and set(ph)==set(ids)
    for c in suite:
        n=c.get('name');assert ID.fullmatch(n) and set(c.attrib)=={'name','time'} and all(not (t.text or '').strip() and not (t.tail or '').strip() for t in c.iter())
        outcome='failed' if len(c) else 'passed'; assert [v[:2] for v in ph[n]]==[['setup','passed'],['call',outcome],['teardown','passed']]
        if len(c):assert len(c)==1 and c[0].tag=='failure' and not c[0].attrib
    return suite
if __name__=='__main__':
    cmd=sys.argv[1]
    if cmd=='guard':guards()
    else:{'host':host,'reference':reference,'static':static,'lifecycle':lifecycle}[cmd](Path(sys.argv[2]))
