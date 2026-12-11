"""Problem 23 (hschweig-nup-p3-waveforms, stage prod-s007): a record-sized pod (request 1119Mi, limit 1342Mi, applied by the gate) was
OOMKilled on one heavy recording and the wake said "OOMKilled at memory limit 4Gi", the unsized value in the manifest file.
(a) every place the OOM path reads the killed limit uses the limit the pod was submitted with (the pod, its recorded evidence, the applied
sizing record; the manifest file only as the last resort); (b) what an OOM does to the shared record and the stages sharing it (one OOM:
that stage only; a second OOM or OOMs on more than 10% of the stages: the record's not-yet-started stages are held and the coordinator is
woken once); (c) the resize message for a failed stage. Offline."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from test_escalation_costs import monitor, task  # noqa: F401  (fixtures)
from test_sizing_rollout import good_record, ledger, mod, prod_doc

MIB, GIB = 2**20, 2**30
DIGEST = 'D' * 64
URI = 's3://bucket/P3/_sizing/standard.json'


def pod(name='prod-s007-abc', limit='1342Mi', request='1119Mi', node='n1', oom=True, container='worker', with_spec=True):
    status = {'name': container, 'state': {'terminated': {'reason': 'OOMKilled', 'exitCode': 137}}} if oom else {'name': container, 'state': {'running': {}}}
    spec = {'nodeName': node}
    if with_spec:
        spec['containers'] = [{'name': container, 'resources': {'limits': {'memory': limit}, 'requests': {'memory': request}}}]
    return {'metadata': {'name': name}, 'spec': spec, 'status': {'phase': 'Failed', 'containerStatuses': [status]}}


def applied(limit='1342Mi', request='1119Mi', record=DIGEST):
    return {'record': record, 'identity': {'stage': 'p', 'commit': 'c', 'images': ['i']},
            'resources': {'worker': {'requests': {'cpu': '1', 'memory': request}, 'limits': {'cpu': '1', 'memory': limit}}}}


def write_manifest(m, name, sid, mem='4Gi'):
    path = m.task_dir(name) / (sid + '.json')
    path.write_text(json.dumps({'kind': 'Job', 'metadata': {'name': 'prod-' + sid}, 'spec': {'template': {'spec': {'containers': [
        {'name': 'worker', 'image': 'w:v1', 'resources': {'requests': {'memory': mem}, 'limits': {'memory': mem}}}]}}}}))
    return str(path)


def record_task(m, ids=('s1', 's2', 's3', 's4'), name='sample', states=None, record=DIGEST, uri=URI):
    """A task whose stages share one sizing record; every stage was sized by it (applied 1342Mi), the manifest files say 4Gi."""
    m.task_dir(name).mkdir(parents=True, exist_ok=True)
    states = states or {}
    stages = []
    for sid in ids:
        state = states.get(sid, 'running')
        stage = dict(id=sid, job='prod-' + sid, state=state, attempt=1, after=[], manifest=write_manifest(m, name, sid), done_s3=['s3://b/%s/_SUCCESS' % sid],
                     sizing={'canary': 'canary', 'record': uri, 'input_tier': 't', 'process_count': 1}, input_bytes=50e9)
        if state != 'pending':
            stage.update(submitted=1000, sizing_applied=applied(record=record))
        stages.append(stage)
    t = dict(name=name, label=name, namespace='test', status='running', mode='auto', notes='', goal='g', approved='ok', max_retries=4,
             origin={'harness': 'codex', 'session': 'fake-session'}, created=1, stages=stages, attempts=[], failure=None)
    m.task_write(t)
    return t


def digests(m):
    path = m.DIGEST
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


# ---- (a) the limit actually submitted ----------------------------------------------------------------------------------------------

def classify(m, pods, t, stage, captured=None):
    job = {'metadata': {'name': stage['job']}, 'status': {'conditions': [{'type': 'Failed', 'status': 'True', 'reason': 'BackoffLimitExceeded'}]}}
    answers = iter([SimpleNamespace(stdout=json.dumps(job), returncode=0), SimpleNamespace(stdout=json.dumps({'items': pods}), returncode=0)])
    with patch.object(mod(m, 'cluster'), 'kubectl', side_effect=lambda *a, **k: next(answers)), \
            patch.object(mod(m, 'pod_evidence'), 'capture', return_value=captured or {}):
        return m.classify(t, stage, '')


def test_the_wake_names_the_limit_the_pod_was_submitted_with_not_the_manifest_file(monitor):
    m = monitor
    t = record_task(m, ids=('prod-s007',))
    s = t['stages'][0]
    assert m.manifest_mem(t, s) == '4Gi'                                   # the file holds the unsized value
    cls, sig, detail = classify(m, [pod()], t, s)
    assert (cls, sig) == ('resources', 'oom@1342Mi')
    assert 'memory limit 1342Mi' in detail and '4Gi' not in detail
    assert 'container worker of pod prod-s007-abc' in detail


def test_a_pod_that_is_gone_is_judged_by_its_recorded_limit(monitor):
    m = monitor
    pe = mod(m, 'pod_evidence')
    t = record_task(m, ids=('s1',))
    rec = pe.snapshot(pod())
    assert rec['limits'] == {'worker': {'limit': '1342Mi', 'request': '1119Mi'}}      # captured while the pod existed
    t['stages'][0]['pod_evidence'] = {'prod-s1-abc': dict(rec, attempt=1, seen=1, last=1)}
    m.task_write(t)
    cls, sig, detail = classify(m, [], t, t['stages'][0])                              # the pod is no longer listed
    assert sig == 'oom@1342Mi' and '4Gi' not in detail


def test_without_a_pod_spec_the_applied_sizing_record_is_the_next_source_then_the_manifest(monitor):
    m = monitor
    t = record_task(m, ids=('s1',))
    s = t['stages'][0]
    assert classify(m, [pod(with_spec=False)], t, s)[1] == 'oom@1342Mi'                # sizing_applied
    s.pop('sizing_applied')
    cls, sig, detail = classify(m, [pod(with_spec=False)], t, s)
    assert sig == 'oom@4Gi' and 'manifest file' in detail                              # an unsized stage: the file is what was submitted


def test_exit_137_uses_the_pods_limit_too(monitor):
    m = monitor
    t = record_task(m, ids=('s1',))
    p = pod(oom=False)
    p['status']['containerStatuses'][0]['state'] = {'terminated': {'reason': 'Error', 'exitCode': 137}}
    assert classify(m, [p], t, t['stages'][0])[1] == '137@1342Mi'


def test_snapshot_keeps_limits_sticky_and_compact_keeps_an_oom_limit(monitor):
    pe = mod(monitor, 'pod_evidence')
    first = pe.snapshot(pod())
    later = pe.snapshot(pod(with_spec=False))                                          # a later listing without a spec never erases it
    assert pe._merge(first, later)['limits']['worker']['limit'] == '1342Mi'
    records = {'p': dict(first, attempt=1, last=1), 'q': dict(pe.snapshot(pod(name='q', oom=False)), attempt=1, last=1)}
    pe.compact(records, keep_attempt=2)
    assert records['p']['outcome'] == 'oom' and records['p']['limits']['worker']['limit'] == '1342Mi'
    assert 'limits' not in records['q']
    assert 'worker.memory.limit=1342Mi' in pe.report({'p': records['p']})
    assert [v[2] for v in pe.oom_victims(pe.synthetic_pods({'p': dict(first, attempt=1)}, set()))] == ['1342Mi']


def tier0(m, t, s, pods, peak=GIB):
    f = {'stage': s['id'], 'sig': 'oom@1342Mi'}
    with patch.object(mod(m, 'cluster'), 'job_pods', return_value=pods), patch.object(mod(m, 'sizing'), 'thanos_peak_mem', return_value=peak), \
            patch.object(mod(m, 'sizing'), 'container_memory_peak', return_value=peak):
        return m.tier0_oom(t, s, f)


def test_the_tier0_raise_is_computed_from_the_killed_limit_not_the_manifest(monitor):
    m = monitor
    t = record_task(m, ids=('s1',))
    s = t['stages'][0]
    s.pop('sizing_applied')                                                            # the pod alone knows its limit
    doc, reason, rec = tier0(m, t, s, [pod()])
    assert reason.startswith('OOM at 1342Mi')
    assert rec['memory'] == '2Gi'                                                      # 1342Mi x 1.3 = 1745Mi, not 4Gi x 1.3 = 6Gi
    assert doc['spec']['template']['spec']['containers'][0]['resources']['limits']['memory'] == '2Gi'


def test_the_tier0_raise_reads_a_recorded_pod_when_the_pod_is_gone(monitor):
    m = monitor
    pe = mod(m, 'pod_evidence')
    t = record_task(m, ids=('s1',))
    s = t['stages'][0]
    s.pop('sizing_applied')
    s['pod_evidence'] = {'prod-s1-abc': dict(pe.snapshot(pod()), attempt=1, seen=1, last=1)}
    m.task_write(t)
    doc, reason, rec = tier0(m, t, s, [])
    assert reason.startswith('OOM at 1342Mi') and rec['memory'] == '2Gi'


def test_the_oom_limit_floor_is_the_killed_limit_times_1_3(monitor):
    m = monitor
    sz = mod(m, 'sizing')
    t = record_task(m, ids=('s1',))
    m.task_fail('sample', 's1', 'resources', 'oom@1342Mi', 'OOMKilled at memory limit 1342Mi')
    t = m.task_load('sample')
    floor = sz.oom_floor(t, t['stages'][0], 'worker', applied()['identity'], [])
    assert floor == pytest.approx(1342 * MIB * 1.3, abs=1)                              # not 4Gi x 1.3 = 5.2Gi
    assert t['stages'][0]['oom_sizing']['worker']['limit_bytes'] == 1342 * MIB          # the sig now matches the applied limit
    assert t['stages'][0]['sizing_oom_pending'] == DIGEST


def test_the_evidence_lists_the_limit_of_a_recorded_oom_pod(monitor):
    m = monitor
    sz, pe = mod(m, 'sizing'), mod(m, 'pod_evidence')
    t = record_task(m, ids=('s1',))
    s = t['stages'][0]
    s['pod_evidence'] = {'prod-s1-abc': dict(pe.snapshot(pod()), attempt=1, seen=1, last=1)}
    m.task_write(t)
    live = pod(name='prod-s1-def', oom=False, limit='1342Mi')
    with patch.object(mod(m, 'cluster'), 'job_pods', return_value=[live]), patch.object(sz, 'thanos_peak_mem', return_value={'prod-s1-def': 1.0 * GIB}), \
            patch.object(sz, 'container_memory_peak', return_value=None):
        evidence = sz.memory_low_evidence(t, s, 'prod-s1-def')
    assert evidence['oom_limits_gi'] == [pytest.approx(1342 / 1024)]                    # the gone pod's real limit, not the file's 4Gi


# ---- (b) the shared record after OOMs ---------------------------------------------------------------------------------------------

def fail(m, sid, limit='1342Mi'):
    m.task_txn('sample', lambda t: t.update(failure=None, status='running'))
    assert m.task_fail('sample', sid, 'resources', 'oom@' + limit, 'OOMKilled at memory limit ' + limit)


def check(m, **kw):
    ladder = mod(m, 'ladder')
    with patch.object(ladder, 'to_coordinator') as wake:
        ladder.check_record_oom('sample', SimpleNamespace(dry_run=False))
        return wake


def test_one_oom_notes_the_record_once_and_holds_nothing(monitor):
    m = monitor
    sz = mod(m, 'sizing')
    record_task(m, states={'s3': 'pending', 's4': 'pending'})
    fail(m, 's1')
    t = m.task_load('sample')
    assert [e['limit_bytes'] for e in t['stages'][0]['sizing_oom_events']] == [1342 * MIB]
    assert 'sizing_oom_events' not in t['stages'][1]                                   # the other stages are not touched
    wake = check(m)
    check(m)                                                                           # a second pass says nothing more
    wake.assert_not_called()
    rows = [d for d in digests(m) if d['kind'] == 'sizing-remeasure']
    assert len(rows) == 1 and 'needs re-measure' in rows[0]['msg'] and 'other stages keep running' in rows[0]['msg']
    assert not m.task_load('sample').get('sizing_oom_holds')
    assert sz.stage_local_oom(m.task_load('sample'))                                   # the open failure concerns that stage only


def test_a_pending_sibling_is_not_waiting_on_a_record_sized_oom_failure(monitor):
    m = monitor
    record_task(m, states={'s3': 'pending'})
    fail(m, 's1')
    t = m.task_load('sample')
    reason = m.stage_wait_reason(t, t['stages'][2])
    assert 'open failure' not in reason
    t['failure']['sig'] = 'code:boom'                                                  # any other failure still holds the task as before
    assert 'open failure' in m.stage_wait_reason(t, t['stages'][2])


def test_siblings_keep_submitting_while_the_oom_failure_is_handled(monitor):
    m = monitor
    record_task(m, states={'s3': 'pending', 's4': 'pending'})
    fail(m, 's1')
    submitted = []
    ladder, tier0, pass_, stage_jobs = (mod(m, x) for x in ('ladder', 'tier0', 'task.pass_', 'stage_jobs'))
    with patch.object(ladder, 'terminal_task', return_value=False), patch.object(ladder, 'observe_task'), \
            patch.object(tier0, 'report_long_pending'), patch.object(mod(m, 'util'), 'process_util_event'), \
            patch.object(tier0, 'tier0_fix', return_value=False), patch.object(ladder, 'handle_failure') as handled, \
            patch.object(mod(m, 'sizing'), 'auto_records'), patch.object(mod(m, 'cluster'), 'job_pods', return_value=[]), \
            patch.object(stage_jobs, 'do_submit', side_effect=lambda n, sid, why, by: submitted.append(sid) or (True, 'ok')):
        pass_.advance_task('sample', {}, SimpleNamespace(dry_run=False))
    handled.assert_called_once()
    assert submitted == ['s3', 's4']
    # any other open failure still stops the task's submits for the pass
    m.task_txn('sample', lambda t: t['failure'].update(sig='code:boom'))
    submitted.clear()
    with patch.object(ladder, 'terminal_task', return_value=False), patch.object(ladder, 'observe_task'), \
            patch.object(tier0, 'report_long_pending'), patch.object(mod(m, 'util'), 'process_util_event'), \
            patch.object(tier0, 'tier0_fix', return_value=False), patch.object(ladder, 'handle_failure'), \
            patch.object(stage_jobs, 'do_submit', side_effect=lambda n, sid, why, by: submitted.append(sid) or (True, 'ok')):
        pass_.advance_task('sample', {}, SimpleNamespace(dry_run=False))
    assert submitted == []


def test_a_second_oom_on_another_stage_holds_the_pending_stages_and_wakes_once_with_the_evidence(monitor):
    m = monitor
    record_task(m, states={'s3': 'pending', 's4': 'pending'})
    m.task_txn('sample', lambda t: t['stages'][1].update(memory_rss_peaks_gi={'p': 1.2}))
    fail(m, 's1')
    check(m)
    fail(m, 's2', '1342Mi')
    wake = check(m)
    wake.assert_called_once()
    reason = wake.call_args.args[1]
    for needle in ('stage s1', 'stage s2', 'OOMKilled at limit 1342Mi', 'peak 1229Mi (92% of the limit)', 'input 50.0 GB', '2 OOM(s) among its 4 stages',
                   '2 not-yet-started stage(s) are held', 'running stages are untouched', URI):
        assert needle in reason, needle
    assert wake.call_args.kwargs == {'deputy': False}
    assert check(m).call_count == 0                                                   # once: a later pass does not wake again
    t = m.task_load('sample')
    assert set(t['sizing_oom_holds'][DIGEST]['stages']) == {'s1', 's2'}
    assert [d['kind'] for d in digests(m)].count('sizing-oom-hold') == 1


def held_gate(m, stage, task_):
    """apply_sizing_record on a record whose digest is DIGEST: the digest is computed from the record, so the hold is keyed to it."""
    sz = mod(m, 'sizing')
    record = good_record()
    import hashlib
    digest = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
    return sz, record, digest


def test_the_hold_applies_to_not_yet_started_stages_only(monitor):
    m = monitor
    sz, record, digest = held_gate(m, None, None)
    t = record_task(m, states={'s3': 'pending', 's4': 'pending'}, record=digest)
    t['sizing_oom_holds'] = {digest: {'since': 1, 'uri': URI, 'events': 2, 'stages': ['s1', 's2'], 'summary': 'stage s1 ...; stage s2 ...'}}
    pending, running = t['stages'][2], t['stages'][0]
    doc = prod_doc(parallelism=1)
    with pytest.raises(sz.SizingHold, match='held after OOMs on 2 of its stages') as held:
        sz.apply_sizing_record(t, pending, json.loads(json.dumps(doc)), record, 21)
    assert 'task resume NAME --release-record-hold' in str(held.value) and 're-measuring' in str(held.value)
    # a stage that already started (a raised retry of an OOMed stage, a running one) is not a not-yet-started stage
    sz.apply_sizing_record(t, dict(running, state='failed'), json.loads(json.dumps(doc)), record, 21)
    sz.apply_sizing_record(t, dict(pending, submitted=5), json.loads(json.dumps(doc)), record, 21)
    # a re-measured record has another digest: the hold does not apply to it
    sz.apply_sizing_record(t, pending, json.loads(json.dumps(doc)), good_record(version=1, notes='remeasured'), 21)


def test_the_same_stage_oomed_again_after_its_raised_retry_is_a_second_oom(monitor):
    m = monitor
    record_task(m)
    fail(m, 's1')
    assert check(m).call_count == 0
    fail(m, 's1', '2Gi')
    wake = check(m)
    wake.assert_called_once()
    assert 'stage s1 (job prod-s1, attempt 1' in wake.call_args.args[1]


def test_trip_rule_second_oom_or_more_than_ten_percent_of_the_stages(monitor):
    sz = mod(monitor, 'sizing')

    def group(events, total):
        return {'uri': URI, 'stages': ['s%d' % i for i in range(total)], 'events': [({'id': 's%d' % (i % max(1, total))}, {}) for i in range(events)]}
    assert not sz.record_oom_tripped(group(1, 3))                                      # one OOM never trips it, even in a small record
    assert not sz.record_oom_tripped(group(1, 100))
    assert sz.record_oom_tripped(group(2, 3)) and sz.record_oom_tripped(group(2, 100))
    assert sz.record_oom_tripped({'uri': URI, 'stages': ['a'] * 20, 'events': [({'id': x}, {}) for x in 'abc']})   # more than 10% of 20 stages
    assert sz.OOM_HOLD_EVENTS == 2 and sz.OOM_HOLD_FRACTION == .10


def test_releasing_the_hold_on_resume_counts_only_later_ooms(monitor):
    m = monitor
    record_task(m)
    fail(m, 's1')
    fail(m, 's2')
    check(m)
    assert m.task_load('sample')['sizing_oom_holds']
    m.task_txn('sample', lambda t: t.update(status='WITH_COORDINATOR', failure=None, reason='x'))
    m.cmd_task_resume(SimpleNamespace(name='sample', skip=[], retries=None, gpu_ok_until=None, note='seen', decide=None, release_record_hold=False))
    assert m.task_load('sample')['sizing_oom_holds']                                   # a plain resume keeps the hold
    m.task_txn('sample', lambda t: t.update(status='WITH_COORDINATOR', failure=None, reason='x'))
    with patch.object(m, 'now', return_value=m.task_load('sample')['stages'][0]['sizing_oom_events'][0]['ts'] + 10):
        m.cmd_task_resume(SimpleNamespace(name='sample', skip=[], retries=None, gpu_ok_until=None, note='seen', decide=None, release_record_hold=True))
    t = m.task_load('sample')
    assert not t['sizing_oom_holds'] and t['sizing_oom_released'][DIGEST]
    assert check(m).call_count == 0                                                    # the old events no longer count
    with patch.object(m, 'now', return_value=t['sizing_oom_released'][DIGEST] + 100):
        fail(m, 's3')
    assert check(m).call_count == 0                                                    # one new OOM: stage-local again
    with patch.object(m, 'now', return_value=t['sizing_oom_released'][DIGEST] + 200):
        fail(m, 's4')
    assert check(m).call_count == 1


def test_the_hold_never_stops_a_dry_run_and_a_non_sized_oom_records_nothing(monitor):
    m = monitor
    record_task(m)
    fail(m, 's1')
    fail(m, 's2')
    ladder = mod(m, 'ladder')
    with patch.object(ladder, 'to_coordinator') as wake:
        ladder.check_record_oom('sample', SimpleNamespace(dry_run=True))
    wake.assert_not_called()
    assert not m.task_load('sample').get('sizing_oom_holds')
    # an OOM on a stage that was not sized by a record is not a record event
    t = record_task(m, name='plain')
    m.task_txn('plain', lambda v: v['stages'][0].pop('sizing_applied'))
    m.task_fail('plain', 's1', 'resources', 'oom@4Gi', 'OOMKilled')
    assert 'sizing_oom_events' not in m.task_load('plain')['stages'][0]


# ---- (c) resize on a failed stage ---------------------------------------------------------------------------------------------------

def test_resize_on_a_failed_stage_says_to_resume_first_and_changes_nothing(monitor):
    m = monitor
    record_task(m, states={'s1': 'failed'})
    before = m.task_load('sample')
    ok, message = m.utilization_restart('sample', 's1', mem='2Gi')
    assert not ok
    assert 'resume the stage first (`task resume sample`), then resize' in message and message.startswith('stage s1 is failed')
    assert m.task_load('sample') == before
    m.task_txn('sample', lambda v: v['stages'][1].update(state='done'))
    assert m.utilization_restart('sample', 's2', mem='2Gi')[1] == 'select a running or pending stage'     # other states keep the old message
