"""Problem 10 (hschweig-s21-canary, 2026-12-10): pod evidence recorded while the pod exists, canary Jobs where one failed index does
not kill the others, partial canary records, and S3/SSL read errors classified as transient. Offline."""
import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from test_blocked_submit import Blocked
from test_escalation_costs import monitor, task  # noqa: F401  (fixtures)
from test_sizing_rollout import good_record, ledger, mod, prod_doc, sz  # noqa: F401

NOW = 1_800_000_000.0


def pod(name, node='n1', phase='Running', reason=None, message=None, term=None, last=None, init=None):
    status = {'phase': phase}
    if reason:
        status['reason'] = reason
    if message:
        status['message'] = message
    cs = {'name': 'worker', 'state': {'running': {'startedAt': 'x'}}, 'ready': True, 'image': 'img', 'restartCount': 0}
    if term:
        cs['state'] = {'terminated': dict(term, startedAt='2026-12-10T10:00:00Z', containerID='docker://abc')}
    if last:
        cs['lastState'] = {'terminated': dict(last)}
    status['containerStatuses'] = [cs]
    if init:
        status['initContainerStatuses'] = [{'name': 'fetch', 'state': {'terminated': init}}]
    spec = {'nodeName': node} if node else {}
    return {'metadata': {'name': name, 'uid': name + '-uid'}, 'spec': spec, 'status': status}


def stage_with(monitor, **over):
    t = task(monitor)

    def edit(cur):
        cur['stages'][0].update(state='running', attempt=1, **over)
        cur['failure'] = None
    monitor.task_txn(t['name'], edit)
    return monitor.task_load(t['name'])


# ---- evidence capture --------------------------------------------------------------------------------------------------------

def test_snapshot_keeps_termination_node_and_pod_reason_only(monitor):
    pe = mod(monitor, 'pod_evidence')
    p = pod('j-0-abc', node='gpu7', phase='Failed', reason='Evicted', message='The node was low on resource: memory. ' + 'x' * 400,
            term={'reason': 'OOMKilled', 'exitCode': 137, 'finishedAt': '2026-12-10T10:13:00Z'})
    rec = pe.snapshot(p)
    assert rec['node'] == 'gpu7' and rec['phase'] == 'Failed'
    assert rec['status']['reason'] == 'Evicted' and len(rec['status']['message']) == 240
    term = rec['status']['containerStatuses'][0]['state']['terminated']
    assert term == {'reason': 'OOMKilled', 'exitCode': 137, 'finishedAt': '2026-12-10T10:13:00Z'}     # no containerID, startedAt
    assert 'image' not in json.dumps(rec)
    assert pe.snapshot({'metadata': {}}) is None


def test_lastState_terminated_and_init_container_are_recorded(monitor):
    pe = mod(monitor, 'pod_evidence')
    rec = pe.snapshot(pod('j-0-abc', last={'reason': 'OOMKilled', 'exitCode': 137, 'finishedAt': 't'}, init={'exitCode': 2, 'reason': 'Error'}))
    assert rec['status']['containerStatuses'][0]['lastState']['terminated']['reason'] == 'OOMKilled'
    assert rec['status']['initContainerStatuses'][0]['state']['terminated']['exitCode'] == 2


def test_evidence_is_sticky_and_succeeded_pods_are_not_kept(monitor):
    pe = mod(monitor, 'pod_evidence')
    records = {}
    assert pe.update(records, [pod('a'), pod('ok', phase='Succeeded')], 1, NOW)
    assert set(records) == {'a'} and records['a']['attempt'] == 1
    dead = pod('a', phase='Failed', term={'reason': 'OOMKilled', 'exitCode': 137, 'finishedAt': 'f'})
    assert pe.update(records, [dead], 1, NOW + 60)
    assert not pe.update(records, [dead], 1, NOW + 120)                 # unchanged: no write
    pe.update(records, [pod('a', phase='Running')], 1, NOW + 180)
    assert pe.classify_record(records['a']) == 'oom'                     # a later listing never erases what was seen
    assert pe.update(records, [pod('a', phase='Succeeded')], 1, NOW + 240) and 'a' not in records


def test_events_are_read_by_pod_name_and_only_for_unhealthy_pods(monitor):
    pe = mod(monitor, 'pod_evidence')
    reads = []
    events = [{'involvedObject': {'name': 'a'}, 'reason': 'Evicted', 'message': 'The node was low on resource: memory.', 'lastTimestamp': 'z'},
              {'involvedObject': {'name': 'other'}, 'reason': 'BackOff', 'message': 'nope'}]

    def read(name):
        reads.append(name)
        return [e for e in events if e['involvedObject']['name'] == name]
    records = {}
    pe.update(records, [pod('healthy')], 1, NOW, events=read)
    assert reads == []                                                   # nothing unhealthy: no events call at all
    pe.update(records, [pod('a', phase='Failed', reason='Evicted'), pod('b', phase='Failed', reason='Evicted')], 1, NOW, events=read)
    assert reads == ['a', 'b']                                           # one read per unhealthy pod, by name
    assert records['a']['events'] == ['Evicted: The node was low on resource: memory.'] and 'events' not in records['b']
    assert records['b']['ev_tries'] == 1


def test_records_are_bounded_and_old_attempts_are_compacted(monitor):
    pe = mod(monitor, 'pod_evidence')
    records = {}
    pe.update(records, [pod('q%d' % i) for i in range(100)] + [pod('dead', phase='Failed', term={'exitCode': 1, 'reason': 'Error'})], 1, NOW)
    pe.bound(records)
    assert len(records) == pe.MAX_PODS and 'dead' in records            # quiet pods go first, termination evidence stays
    records['dead']['events'] = ['Warning: x']
    assert pe.compact(records, 2)
    assert records['dead']['compact'] and records['dead']['outcome'] == 'exit 1' and 'status' not in records['dead']
    assert 'events' not in records['dead']
    assert not pe.compact(records, 2)                                    # idempotent
    for i in range(60):
        records['old%d' % i] = {'attempt': 1, 'node': 'n', 'compact': True, 'outcome': 'quiet', 'last': i}
    pe.compact(records, 2)
    assert sum(1 for r in records.values() if r.get('compact')) <= pe.KEEP_COMPACT


def test_observe_writes_task_state_from_the_cached_listing_and_skips_unchanged_passes(monitor):
    pe = mod(monitor, 'pod_evidence')
    t = stage_with(monitor)
    s = t['stages'][0]
    calls = []
    listing = [pod('work-17-0-abc', node='gpu7')]
    kube = SimpleNamespace(returncode=0, stdout=json.dumps({'items': []}), stderr='')
    with patch.object(monitor, 'job_pods', lambda ns, job: calls.append((ns, job)) or listing), \
         patch.object(monitor, 'kubectl', return_value=kube) as k:
        assert pe.observe(t, s)
        cur = monitor.tstage(monitor.task_load(t['name']), 'a')
        assert cur['pod_evidence']['work-17-0-abc']['node'] == 'gpu7'
        assert not pe.observe(t, cur)                                    # same listing: no write
        listing[:] = [pod('work-17-0-abc', node='gpu7', phase='Failed', reason='Evicted', message='low on memory')]
        assert pe.observe(t, cur)
    assert calls == [('test', 'work-17')] * 3                            # the per-Job listing only
    assert [a[3] for a in (c.args for c in k.call_args_list)] == ['events']   # one by-name events read, only after the pod went bad
    cur = monitor.tstage(monitor.task_load(t['name']), 'a')
    assert cur['pod_evidence']['work-17-0-abc']['status']['reason'] == 'Evicted'


def test_observe_never_raises(monitor):
    pe = mod(monitor, 'pod_evidence')
    t = stage_with(monitor)
    with patch.object(monitor, 'job_pods', side_effect=RuntimeError('boom')):
        assert pe.observe(t, t['stages'][0]) is False


def test_observe_task_records_evidence_before_the_pod_is_gone(monitor):
    t = stage_with(monitor)
    listing = [pod('work-17-0-abc', node='gpu7', phase='Failed', term={'reason': 'OOMKilled', 'exitCode': 137, 'finishedAt': 'f'})]
    jobs = {'work-17': {'state': 'running', 'start': NOW, 'succeeded': 0, 'deadline': 3600}}
    with patch.object(monitor, 'job_pods', lambda ns, job: listing), patch.object(monitor, 'kubectl',
         return_value=SimpleNamespace(returncode=0, stdout='{"items": []}', stderr='')), patch.object(monitor, 'pod_started', return_value=NOW), \
         patch.object(monitor, 'deadline_watch'):
        monitor.observe_task(t['name'], jobs)
    stage = monitor.tstage(monitor.task_load(t['name']), 'a')
    assert monitor_rec_outcome(monitor, stage) == 'oom'


def monitor_rec_outcome(monitor, stage):
    pe = mod(monitor, 'pod_evidence')
    return pe.classify_record(stage['pod_evidence']['work-17-0-abc'])


# ---- classification from recorded evidence -------------------------------------------------------------------------------------

def classify_with(monitor, live, recorded, log='', freason='BackoffLimitExceeded', node_ready=None):
    t = {'namespace': 'ns'}
    s = {'job': 'j', 'manifest': '/nonexistent', 'pod_evidence': recorded}
    job = {'status': {'conditions': [{'type': 'Failed', 'reason': freason}]}}
    out = lambda o: SimpleNamespace(returncode=0, stdout=json.dumps(o), stderr='')       # noqa: E731

    def kube(*a, **k):
        if a[:3] == ('get', 'node', 'gpu7'):
            if node_ready is None:
                return SimpleNamespace(returncode=1, stdout='', stderr='forbidden')
            return SimpleNamespace(returncode=0, stdout='True' if node_ready else 'False', stderr='')
        return out(job if a[3] == 'job' else {'items': live})
    with patch.object(monitor, 'kubectl', kube):
        return monitor.classify(t, s, log)


def recorded_of(monitor, *pods):
    pe = mod(monitor, 'pod_evidence')
    records = {}
    pe.update(records, list(pods), 1, NOW)
    return records


def test_a_gone_pod_recorded_as_oomkilled_is_a_resources_failure(monitor):
    rec = recorded_of(monitor, pod('j-1-x', node='gpu7', phase='Failed', term={'reason': 'OOMKilled', 'exitCode': 137, 'finishedAt': 'f'}))
    cls, sig, detail = classify_with(monitor, [], rec, '(kubectl failed rc=1: error: timed out waiting for the condition)')
    assert (cls, sig.startswith('oom@')) == ('resources', True) and 'OOMKilled' in detail


def test_a_gone_pod_recorded_as_evicted_is_a_resources_failure(monitor):
    rec = recorded_of(monitor, pod('j-1-x', node='gpu7', phase='Failed', reason='Evicted', message='The node was low on resource: memory.'))
    cls, sig, detail = classify_with(monitor, [], rec)
    assert cls == 'resources' and sig.startswith('evicted@') and 'low on resource' in detail


def test_a_vanished_pod_with_no_termination_is_node_lost_not_unknown(monitor):
    rec = recorded_of(monitor, pod('j-1-x', node='gpu7'))
    cls, sig, detail = classify_with(monitor, [], rec, node_ready=True)
    assert (cls, sig) == ('infra', monitor.LOST_SIG)
    assert 'node lost' in detail and 'j-1-x' in detail and 'gpu7' in detail and 'BackoffLimitExceeded' in detail


def test_a_pod_on_a_notready_node_is_node_lost(monitor):
    live = [pod('j-1-x', node='gpu7')]
    cls, sig, detail = classify_with(monitor, live, {}, node_ready=False)
    assert (cls, sig) == ('infra', monitor.LOST_SIG) and 'node gpu7 is NotReady' in detail


def test_no_pod_and_no_evidence_is_unknown_and_still_infra(monitor):
    cls, sig, detail = classify_with(monitor, [], {})
    assert (cls, sig) == ('infra', monitor.LOST_SIG) and 'unknown' in detail
    live = [pod('j-1-x', node='gpu7')]
    assert 'unknown' in classify_with(monitor, live, {}, node_ready=True)[2]
    assert 'unknown' in classify_with(monitor, live, {}, node_ready=None)[2]      # node unreadable: say unknown, do not guess


def test_the_live_pod_wins_over_its_recorded_copy(monitor):
    rec = recorded_of(monitor, pod('j-1-x', node='gpu7'))
    live = [pod('j-1-x', node='gpu7', phase='Failed', term={'reason': 'Error', 'exitCode': 1, 'finishedAt': 'f'})]
    assert classify_with(monitor, live, rec, 'Traceback\nKeyError: x\n')[0] == 'code'


def test_warning_events_of_a_vanished_pod_reach_the_failure_detail(monitor):
    rec = recorded_of(monitor, pod('j-1-x', node='gpu7'))
    rec['j-1-x']['events'] = ['NodeNotReady: Node is not ready']
    assert 'NodeNotReady' in classify_with(monitor, [], rec)[2]


def test_the_saved_failure_log_carries_the_recorded_evidence_when_kubectl_has_nothing(monitor):
    rec = recorded_of(monitor, pod('j-1-x', node='gpu7', phase='Failed', term={'reason': 'OOMKilled', 'exitCode': 137, 'finishedAt': 'F1'}))
    rec['j-1-x']['events'] = ['Evicted: low memory']
    t = stage_with(monitor, pod_evidence=rec)
    s = t['stages'][0]
    fail = SimpleNamespace(returncode=1, stdout='', stderr='error: timed out waiting for the condition')
    with patch.object(monitor, 'kubectl', return_value=fail):
        path, logtxt = monitor.save_task_logs(t, s, 'Job failed')
    text = Path(path).read_text()
    assert 'kubectl failed rc=1' in text and '## recorded pod evidence' in text
    assert 'j-1-x' in text and 'node=gpu7' in text and 'OOMKilled' in text and 'F1' in text and 'event: Evicted: low memory' in text


def test_a_resubmit_compacts_the_earlier_attempts_records(monitor):
    pe = mod(monitor, 'pod_evidence')
    rec = recorded_of(monitor, pod('j-1-x', node='gpu7', phase='Failed', term={'reason': 'OOMKilled', 'exitCode': 137, 'finishedAt': 'F1'}))
    rec['j-1-x']['events'] = ['x' * 150]
    t = stage_with(monitor, pod_evidence=rec)
    assert pe.compact(t['stages'][0]['pod_evidence'], 2)
    assert t['stages'][0]['pod_evidence']['j-1-x']['outcome'] == 'oom'
    assert len(json.dumps(t['stages'][0]['pod_evidence'])) < 200


# ---- S3 / SSL transients -------------------------------------------------------------------------------------------------------

SSL_LOG = '''Traceback (most recent call last):
  File "/usr/local/lib/python3.10/dist-packages/urllib3/response.py", line 903, in _error_catcher
    yield
ssl.SSLError: [SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC] decryption failed or bad record mac (_ssl.c:2578)

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "x.py", line 60, in _error_catcher
    raise SSLError(e) from e
urllib3.exceptions.SSLError: [SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC] decryption failed or bad record mac (_ssl.c:2578)

The above exception was the direct cause of the following exception:

Traceback (most recent call last):
  File "subprocess.py", line 526, in run
    raise CalledProcessError(retcode, process.args,
subprocess.CalledProcessError: Command '['/usr/bin/python3', '-m', 'revision.score', '--variant', 'random1']' returned non-zero exit status 1.
'''


def term_pod():
    return [pod('j-1-x', term={'reason': 'Error', 'exitCode': 1, 'finishedAt': 'f'})]


def test_an_s3_ssl_read_error_under_a_wrapper_exception_is_infra_transient(monitor):
    cls, sig, detail = classify_with(monitor, term_pod(), {}, SSL_LOG, freason='BackoffLimitExceeded')
    assert cls == 'infra' and sig.startswith('transient:') and 'DECRYPTION_FAILED_OR_BAD_RECORD_MAC' in detail


@pytest.mark.parametrize('line', ['botocore.exceptions.ConnectionClosedError: Connection was closed before we received a valid response',
                                  'ConnectionResetError: [Errno 104] Connection reset by peer',
                                  'urllib3.exceptions.ReadTimeoutError: HTTPSConnectionPool(host=x): Read timed out.',
                                  'http.client.IncompleteRead: IncompleteRead(100 bytes read, 20 more expected)',
                                  'ssl.SSLError: [SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol'])
def test_connection_reset_read_timeout_and_tls_eof_are_transient(monitor, line):
    log = 'Traceback (most recent call last):\n  File "a.py", line 1\n%s\n' % line
    if 'ConnectionClosedError' in line:                       # not in the list on purpose: only listed signatures are transient
        assert classify_with(monitor, term_pod(), {}, log)[0] == 'code'
    else:
        assert classify_with(monitor, term_pod(), {}, log)[:1] == ('infra',)


def test_a_real_code_error_after_an_earlier_handled_transient_stays_code(monitor):
    log = SSL_LOG + '\nretrying...\nTraceback (most recent call last):\n  File "a.py", line 3\nKeyError: \'sample\'\n'
    cls, sig, _ = classify_with(monitor, term_pod(), {}, log)
    assert cls == 'code' and sig.startswith('code:')
    assert classify_with(monitor, term_pod(), {}, 'Traceback (most recent call last):\nssl.SSLError: certificate verify failed\n')[0] == 'code'


# ---- canary Jobs: backoffLimitPerIndex ----------------------------------------------------------------------------------------

def canary_doc(n=3, mode='Indexed'):
    doc = prod_doc(parallelism=n)
    doc['spec'].update(backoffLimit=0, completionMode=mode, activeDeadlineSeconds=3600, ttlSecondsAfterFinished=3600)
    return doc


def test_canary_render_isolates_each_index_and_leaves_the_job_ending(sz):
    doc = canary_doc(3)
    assert sz.render_canary_indexes(doc)
    spec = doc['spec']
    assert spec['backoffLimitPerIndex'] == 0 and spec['maxFailedIndexes'] == 3
    assert 'backoffLimit' not in spec                       # the Job-wide limit of 0 is what deleted the survivors
    assert spec['activeDeadlineSeconds'] == 3600 and spec['completionMode'] == 'Indexed'


@pytest.mark.parametrize('doc', [canary_doc(3, mode='NonIndexed'), canary_doc(1)])
def test_canary_render_leaves_other_jobs_alone(sz, doc):
    before = json.dumps(doc, sort_keys=True)
    assert not sz.render_canary_indexes(doc)
    assert json.dumps(doc, sort_keys=True) == before


def submitted_manifest(monitor, stage_update, doc):
    seen = {}

    def apply(ns, path):
        seen['doc'] = json.loads(Path(path).read_text()) if Path(path).read_text().lstrip().startswith('{') else \
            __import__('yaml').safe_load(Path(path).read_text())
        return 'ok'
    with Blocked(monitor) as b:
        Path(b.t['stages'][0]['manifest']).write_text(json.dumps(doc))
        monitor.task_txn(b.name, lambda t: t['stages'][0].update(**stage_update))
        with patch.object(monitor, 'apply_manifest', apply), patch.object(mod(monitor, 'sizing'), 'account_ledger', lambda *a, **k: ledger()), \
             patch.object(mod(monitor, 'code_shipping'), 'ensure_bundle', return_value=None):
            ok, msg = b.submit()
    return ok, msg, seen.get('doc')


def test_only_canary_submissions_are_rendered_with_backoff_per_index(monitor):
    ok, msg, doc = submitted_manifest(monitor, {'sizing_canary': True}, canary_doc(3))
    assert ok, msg
    assert doc['spec']['backoffLimitPerIndex'] == 0 and doc['spec']['maxFailedIndexes'] == 3 and 'backoffLimit' not in doc['spec']
    ok, msg, doc = submitted_manifest(monitor, {'sizing_canary': False, 'purpose': 'small'}, canary_doc(1))
    assert ok, msg
    assert doc['spec']['backoffLimit'] == 0 and 'backoffLimitPerIndex' not in doc['spec']


def test_the_registered_manifest_file_keeps_backoff_limit_zero(monitor):
    with Blocked(monitor) as b:
        path = b.t['stages'][0]['manifest']
        Path(path).write_text(json.dumps(canary_doc(3)))
        monitor.task_txn(b.name, lambda t: t['stages'][0].update(sizing_canary=True))
        with patch.object(monitor, 'apply_manifest', return_value='ok'), patch.object(mod(monitor, 'code_shipping'), 'ensure_bundle', return_value=None):
            b.submit()
        assert json.loads(Path(path).read_text())['spec']['backoffLimit'] == 0


# ---- partial canaries ---------------------------------------------------------------------------------------------------------

def test_a_record_built_from_survivors_is_marked_partial_and_never_gates(sz, monitor):
    t = task(monitor)
    rows = good_record()['samples']
    stage = {'id': 'full', 'sizing': {'canary': 'probe', 'record': 's3://b/rec.json', 'input_tier': 't', 'process_count': 1}}
    rec = sz.build_sizing_record(t, stage, prod_doc(), [{'nrp_sizing': [rows[0]]}, None, {'nrp_sizing': [rows[2]]}])
    assert rec['partial'] == {'markers': 3, 'missing': 1} and rec['samples'] == [rows[0], rows[2]]
    assert 'heaviest-input measurement missing' in sz.partial_reason(rec)
    with pytest.raises(sz.SizingHold, match='partial.*heaviest-input'):
        sz.apply_sizing_record({}, stage, prod_doc(), rec, 21)
    # the typical input failing is also a block: the 40% lab floor would be unchecked
    rec = sz.build_sizing_record(t, stage, prod_doc(), [{'nrp_sizing': [rows[0]]}, {'nrp_sizing': [rows[1]]}, None])
    assert 'typical-input measurement missing' in sz.partial_reason(rec) and 'heaviest' not in sz.partial_reason(rec)
    with pytest.raises(sz.SizingHold, match='partial'):
        sz.apply_sizing_record({}, stage, prod_doc(), rec, 21)


def test_a_complete_record_is_not_partial(sz, monitor):
    t = task(monitor)
    rows = good_record()['samples']
    stage = {'id': 'full', 'sizing': {'canary': 'probe', 'record': 's3://b/rec.json', 'input_tier': 't', 'process_count': 1}}
    rec = sz.build_sizing_record(t, stage, prod_doc(), [{'nrp_sizing': [r]} for r in rows])
    assert 'partial' not in rec and sz.partial_reason(rec) == ''


def test_note_partial_canary_keeps_the_survivors_measurements_once_per_attempt(sz, monitor):
    rows = good_record()['samples']
    t = stage_with(monitor, sizing_canary=True, done_s3=['s3://b/m0', 's3://b/m1', 's3://b/m2'])
    s = t['stages'][0]
    store = {'s3://b/m0': {'nrp_sizing': [rows[0]]}, 's3://b/m2': {'nrp_sizing': [rows[2]]}}
    job = {'status': {'failedIndexes': '1', 'completedIndexes': '0,2', 'conditions': [{'type': 'Failed', 'reason': 'FailedIndexes'}]}}
    reads = []
    with patch.object(sz, 'read_s3_json', lambda u: reads.append(u) or store.get(u)):
        note = sz.note_partial_canary(t, s, job)
        assert note['failed_indexes'] == '1' and note['markers_present'] == 2 and note['markers_expected'] == 3
        assert [x['input_role'] for x in note['survivors']] == ['heavy', 'typical']
        cur = monitor.tstage(monitor.task_load(t['name']), 'a')
        assert cur['partial_canary']['completed_indexes'] == '0,2'
        assert any('failed indexes [1]' in str(e) for e in monitor.task_load(t['name'])['events'])
        n = len(reads)
        sz.note_partial_canary(monitor.task_load(t['name']), cur, job)
        assert len(reads) == n                                    # already noted for this attempt: no S3 reads
    assert sz.note_partial_canary(t, s, {'status': {}}) is None and sz.note_partial_canary(t, dict(s, sizing_canary=False), job) is None


def test_sizing_record_command_shows_survivors_but_writes_nothing_for_a_partial_canary(sz, monitor, capsys):
    rows = good_record()['samples']
    t = task(monitor)
    prod = Path(t['stages'][0]['manifest'])
    prod.write_text(json.dumps(prod_doc()))
    canary = dict(id='probe', job='probe-job', state='failed', manifest=str(prod), sizing_canary=True, partial_canary={'attempt': 1},
                  done_s3=['s3://b/m0', 's3://b/m1', 's3://b/m2'], after=[])
    sizing = {'canary': 'probe', 'record': 's3://b/rec.json', 'input_tier': 't', 'process_count': 1}
    monitor.task_txn(t['name'], lambda cur: (cur['stages'].insert(0, canary), cur['stages'][1].update(sizing=sizing)))
    store = {'s3://b/m0': {'nrp_sizing': [rows[0]]}, 's3://b/m2': {'nrp_sizing': [rows[2]]}}
    writes = []
    with patch.object(sz, 'read_s3_json', lambda u: store.get(u)), patch.object(sz, 'write_sizing_record', lambda *a: writes.append(a) or (True, '')), \
         patch.object(sz, 'sizing_identity', return_value={'stage': 'a'}):
        args = argparse.Namespace(name=t['name'], stage='a', dry_run=True)
        assert sz.cmd_sizing_record(args) == 0
        assert json.loads(capsys.readouterr().out)['partial'] == {'markers': 3, 'missing': 1}
        args.dry_run = False
        assert sz.cmd_sizing_record(args) == 1 and 'partial' in capsys.readouterr().out
    assert writes == []
