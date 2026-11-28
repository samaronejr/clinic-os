"""Independent exact-head selections. Prior outcomes select tests, never release rows."""
import hashlib,os,sys,xml.etree.ElementTree as ET
from pathlib import Path

HELD_HASHES={
    'held-reference.txt':'0838cf0ac2b0e4a49b9f6f4c2d4c1ccef7661e2615e56efe5fd7300d0c100b8c',
    'held-focused.xml':'c74222a82721df6f6939b1c3592861c01cdda5071693f599c54ef24b7ea85f7a',
    'held-full.xml':'75bba1c8f3e9e51ce3fcf186b7f4d122b8fab50bafdf32b0ee74b0ce9d53a2ca',
}
PARENT_HASHES={'parent-reference.txt':'acb3040e9e0671355fe2728622164a37142c2d9f2ef991398f0486653294e4f0',
               'parent-failed.xml':'bc8e8b37c3fb1a72fb3ac653d304de60aa1a2b0e386a30d70cb03832c75cb55c'}
SOCKET_TESTS='tests/infra/test_kek_pytest_basetemp.py::'
NEW_IDS={SOCKET_TESTS+n for n in ('test_original_long_socket_refuses_before_full_marker',
        'test_104_encoded_bytes_refused_but_103_accepted','test_numbered_stem_collisions_and_redis_are_both_budgeted',
        'test_missing_socket_producer_cannot_certify_short_base')}
def parent_sets(d):
    inp={k:(d/k).read_bytes() for k in PARENT_HASHES}
    assert all(hashlib.sha256(inp[k]).hexdigest()==v for k,v in PARENT_HASHES.items())
    prior=set(inp['parent-reference.txt'].decode('ascii').splitlines()); assert len(prior)==16760
    old,=ET.fromstring(inp['parent-failed.xml'])
    assert {c.get('name') for c in old}==prior and len(old)==len(prior) and old.get('failures')=='11' and old.get('errors')==old.get('skipped')=='0'
    assert old.get('name')=='sc5:50143e92343ea31f19e6577ed38ba2a5a7716d64:d3e456d19edc47f3918b894eced1dfff'
    failed={c.get('name') for c in old if len(c)}
    assert len(failed)==11 and all(n.startswith('tests/browser/test_browser_settings.py::') for n in failed)
    return prior,failed
PROOFS=(
    'tests/billing/test_psp_adapter.py::test_sigkill_after_remote_effect_recovers_without_a_second_create',
    'tests/perf/test_resource_rig.py::test_producer_only_transports_results_and_counts_them',
)
CANARY_FILES={
    'tests/infra/test_kek_native_roles.py','tests/infra/test_kek_native_boundary.py',
    'tests/infra/test_owned_reap_controls.py','tests/infra/test_lifeline_domain.py',
    'tests/infra/test_lifeline_interrupts.py','tests/infra/test_lifeline_deadline_observation.py',
    'tests/infra/test_posture_birth_custody.py','tests/infra/test_posture_group_identity.py',
    'tests/infra/test_posture_signal_custody.py','tests/infra/test_posture_signal_native.py',
}
def populations(directory):
    d=Path(directory);full=set((d/'reference.txt').read_text().splitlines()) if (d/'reference.txt').is_file() else set((d/'gate-reference/reference.txt').read_text().splitlines())
    inp={k:(d/k).read_bytes() for k in HELD_HASHES}
    assert all(hashlib.sha256(inp[k]).hexdigest()==v for k,v in HELD_HASHES.items())
    prior=set(inp['held-reference.txt'].decode().splitlines());parent,failed=parent_sets(d)
    assert len(prior)==16741 and prior<parent<full and full-parent==NEW_IDS and len(full)==16764
    old,=ET.fromstring(inp['held-full.xml']);focused,=ET.fromstring(inp['held-focused.xml'])
    neg={c.get('name') for c in old if len(c)};ofs={c.get('name') for c in focused}
    assert len(neg)==44 and ofs<=prior and focused.get('errors')==focused.get('failures')==focused.get('skipped')=='0'
    assert set(PROOFS)<=neg and 'tests/perf/test_perf_harness.py::test_full_run_reports_every_scenario_and_fairness' in neg
    canary={n for n in full if n.partition('::')[0] in CANARY_FILES}|set(PROOFS)
    selected=ofs|neg|(full-prior)|canary|failed
    assert selected<=full
    return full,prior,neg,selected,canary
def pytest_collection_modifyitems(config,items):
    from sc5_report import public_id
    target=populations(Path(__file__).parent)[3]
    keep=[i for i in items if public_id(i.nodeid) in target]
    assert len(keep)==len(target) and {public_id(i.nodeid) for i in keep}==target
    deselected=[i for i in items if public_id(i.nodeid) not in target]
    config.hook.pytest_deselected(items=deselected);items[:]=keep
if __name__=='__main__':
    *_,target,canary=populations(Path(__file__).parent)
    if sys.argv[1:]==['canary']:print(*PROOFS,*sorted(CANARY_FILES),sep='\n')
    else:print(*sorted({n.partition('::')[0] for n in target}),sep='\n')
