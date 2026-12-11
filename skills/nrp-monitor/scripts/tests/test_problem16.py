"""Problem 16 (hschweig-s23-23f-lqe-parity-v2 and -min-match-test, 2026-12-10): a node fault (UnexpectedAdmissionError: GPU is lost, then
TaintManagerEviction) was filed as "unknown" / "node lost ... node ?". Events by pod name, node-fault classification, rule-tier recovery
(auto mode only), the account-wide quarantine, and problem 17's archive format line. Offline."""
import calendar
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from test_canary_evidence import NOW, pod, stage_with  # noqa: F401
from test_escalation_costs import monitor, task  # noqa: F401  (fixtures)
from test_sizing_rollout import mod  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_tasks  # noqa: E402

NODE = 'k8s-3090-02.clemson.edu'
SUBMIT = calendar.timegm((2026, 12, 10, 17, 20, 0))        # the events below are stamped just after this submit


def ev(pod_name, reason, message, host=None, kind='Pod', typ='Warning', ts='2026-12-10T17:20:30Z', component='kubelet'):
    e = {'involvedObject': {'kind': kind, 'name': pod_name}, 'reason': reason, 'message': message, 'type': typ, 'lastTimestamp': ts}
    if host:
        e['source'] = {'component': component, 'host': host}
    return e


GPU_LOST = ("Allocate failed due to device plugin GetPreferredAllocation rpc failed with err: rpc error: code = Unknown desc = failed to get "
            "nvlink state: GPU is lost, which is unexpected")


def real_events(pod_name='j-1-x', host=NODE):
    """What `kubectl get events` showed for the lost pods of problem 16."""
    return [ev(pod_name, 'Scheduled', 'Successfully assigned braingeneers/%s to %s' % (pod_name, host), typ='Normal',
               ts='2026-12-10T17:20:20Z', component='default-scheduler'),
            ev(pod_name, 'UnexpectedAdmissionError', GPU_LOST, host=host, ts='2026-12-10T17:20:21Z'),
            ev(pod_name, 'TaintManagerEviction', 'Marking for deletion Pod braingeneers/%s' % pod_name, typ='Normal',
               ts='2026-12-10T17:20:25Z', component='taint-eviction-controller')]


class Kube:
    """kubectl stand-in: events by involvedObject, Job and pod listings, node Ready; records every call."""

    def __init__(self, events=(), pods=(), job=None):
        self.events, self.pods, self.job, self.calls = list(events), list(pods), job or {}, []

    def __call__(self, *a, **k):
        self.calls.append(a)
        out = lambda o: SimpleNamespace(returncode=0, stdout=json.dumps(o), stderr='')       # noqa: E731
        if a[2:4] == ('get', 'events'):
            sel = dict(x.split('=', 1) for x in a[a.index('--field-selector') + 1].split(','))
            return out({'items': [e for e in self.events if all(e['involvedObject'].get(k.split('.', 1)[1]) == v for k, v in sel.items())]})
        if a[2:4] == ('get', 'job'):
            return out(self.job)
        if a[2:4] == ('get', 'pods'):
            return out({'items': self.pods})
        return SimpleNamespace(returncode=1, stdout='', stderr='unsupported')


def classify_with(monitor, events, pods=(), recorded=None, job_events=True, log=''):
    kube = Kube(events, pods, {'status': {'conditions': [{'type': 'Failed', 'reason': 'BackoffLimitExceeded'}]}})
    if job_events:
        names = sorted({e['involvedObject']['name'] for e in events if e['involvedObject']['kind'] == 'Pod'})
        kube.events += [ev('j', 'SuccessfulCreate', 'Created pod: %s' % n, kind='Job', typ='Normal', ts='2026-12-10T17:20:19Z') for n in names]
    t, s = {'namespace': 'ns'}, {'job': 'j', 'manifest': '/nonexistent', 'pod_evidence': recorded or {}, 'submitted': SUBMIT}
    with patch.object(monitor, 'kubectl', kube), patch.object(monitor, 'now', lambda: SUBMIT + 300):
        return monitor.classify(t, s, log), kube, s


# ---- events by pod name ---------------------------------------------------------------------------------------------------------

def test_events_are_read_by_pod_name_all_types(monitor):
    pe = mod(monitor, 'pod_evidence')
    kube = Kube(real_events() + [ev('other', 'BackOff', 'nope')])
    with patch.object(monitor, 'kubectl', kube):
        rows = pe.events_by_name('ns', 'j-1-x')
    assert [e['reason'] for e in rows] == ['Scheduled', 'UnexpectedAdmissionError', 'TaintManagerEviction']     # Normal events too
    call = kube.calls[0]
    assert call[:4] == ('-n', 'ns', 'get', 'events') and 'involvedObject.name=j-1-x' in call[call.index('--field-selector') + 1]


def test_events_unreadable_is_empty_not_an_error(monitor):
    pe = mod(monitor, 'pod_evidence')
    with patch.object(monitor, 'kubectl', side_effect=TimeoutError('slow')):
        assert pe.events_by_name('ns', 'j-1-x') == []


def test_events_of_a_pod_that_no_pass_ever_saw_are_captured_from_the_jobs_own_events(monitor):
    pe = mod(monitor, 'pod_evidence')
    t = stage_with(monitor, submitted=SUBMIT)
    s = monitor.tstage(t, 'a')
    kube = Kube(real_events('work-17-zz') + [ev('work-17', 'SuccessfulCreate', 'Created pod: work-17-zz', kind='Job', typ='Normal',
                                                ts='2026-12-10T17:20:19Z'),
                                             ev('work-17', 'SuccessfulCreate', 'Created pod: old-attempt-pod', kind='Job', typ='Normal',
                                                ts='2020-01-01T00:00:00Z')])
    with patch.object(monitor, 'kubectl', kube), patch.object(monitor, 'now', lambda: SUBMIT + 300):
        out = pe.capture(t, s, [])                                        # no live pod, no record
    assert list(out) == ['work-17-zz']                                    # an earlier Job's pod (before this submit) is not read
    assert out['work-17-zz']['fault']['node'] == NODE and out['work-17-zz']['fault']['kind'] == 'gpu'
    rec = monitor.tstage(monitor.task_load(t['name']), 'a')['pod_evidence']['work-17-zz']          # stored in the task, not only returned
    assert rec['node'] == NODE and rec['fault']['reason'] == 'UnexpectedAdmissionError'
    assert any('TaintManagerEviction' in line for line in rec['events'])
    assert 'node-fault: kind=gpu reason=UnexpectedAdmissionError node=%s (also TaintManagerEviction)' % NODE in pe.report({'work-17-zz': rec})


def test_capture_reads_at_most_max_named_pods_and_never_raises(monitor):
    pe = mod(monitor, 'pod_evidence')
    t = stage_with(monitor)
    pods = [pod('p%d' % i, phase='Failed', reason='x') for i in range(20)]
    kube = Kube([])
    with patch.object(monitor, 'kubectl', kube):
        pe.capture(t, monitor.tstage(t, 'a'), pods)
    assert len([c for c in kube.calls if c[3] == 'events' and 'involvedObject.kind=Pod' in c[c.index('--field-selector') + 1]]) == pe.MAX_NAMED
    with patch.object(pe, 'job_pod_names', side_effect=RuntimeError('boom')):
        assert pe.capture(t, monitor.tstage(t, 'a'), pods) == {}


def test_observe_retries_events_when_the_listing_did_not_change_then_stops(monitor):
    """Why problem 10 missed it: events were read once, only Warning ones, and never again once the listing stopped changing."""
    pe = mod(monitor, 'pod_evidence')
    t = stage_with(monitor)
    listing = [pod('work-17-0-abc', node='gpu7', phase='Failed', reason='UnexpectedAdmissionError')]
    kube = Kube([])
    with patch.object(monitor, 'job_pods', lambda ns, job: listing), patch.object(monitor, 'kubectl', kube):
        assert pe.observe(t, monitor.tstage(monitor.task_load(t['name']), 'a'))          # first sight: read, nothing there yet
        reads = lambda: len([c for c in kube.calls if c[3] == 'events'])               # noqa: E731
        assert reads() == 1
        kube.events = [ev('work-17-0-abc', 'TaintManagerEviction', 'Marking for deletion', typ='Normal', host=None)]
        cur = monitor.tstage(monitor.task_load(t['name']), 'a')
        assert pe.observe(t, cur)                                                        # same listing: the event read is retried
        cur = monitor.tstage(monitor.task_load(t['name']), 'a')
        rec = cur['pod_evidence']['work-17-0-abc']
        assert rec['events'] == ['TaintManagerEviction: Marking for deletion'] and rec['fault']['kind'] == 'node'    # a Normal event
        n = reads()
        assert not pe.observe(t, cur) and reads() == n                                   # events found: no more reads, no write
    # an unhealthy pod with nothing to find is retried EVENT_TRIES times in all, then left alone
    rec = {'p': dict(pe.snapshot(pod('p', phase='Failed', reason='x')), attempt=1, ev_tries=pe.EVENT_TRIES)}
    assert not pe.update(rec, [pod('p', phase='Failed', reason='x')], 1, NOW, events=lambda n: pytest.fail('read after the last try'))


def test_the_unreachable_events_of_a_healthy_pod_are_never_read(monitor):
    pe = mod(monitor, 'pod_evidence')
    t = stage_with(monitor)
    kube = Kube([])
    with patch.object(monitor, 'job_pods', lambda ns, job: [pod('ok', node='n')]), patch.object(monitor, 'kubectl', kube):
        pe.observe(t, monitor.tstage(t, 'a'))
    assert not [c for c in kube.calls if c[3:4] == ('events',)]


# ---- classification ---------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('reason,message,kind', [
    ('UnexpectedAdmissionError', GPU_LOST, 'gpu'),
    ('UnexpectedAdmissionError', 'Allocate failed: some other admission problem', 'node'),
    ('TaintManagerEviction', 'Marking for deletion Pod ns/j-1-x', 'node'),
    ('NodeNotReady', 'Node is not ready', 'node'),
    ('NodeLost', 'node is lost', 'node'),
    ('Evicted', 'Pod was evicted: the node(s) had untolerated taint {node.kubernetes.io/unreachable}', 'node'),
    ('FailedCreatePodSandBox', 'failed to create sandbox: nvidia-container-cli: initialization error', 'gpu'),
    ('Warning', 'NVRM: Xid 79, GPU has fallen off the bus', 'gpu'),
])
def test_each_node_fault_event_is_classified_with_its_node(monitor, reason, message, kind):
    events = [ev('j-1-x', reason, message, host=NODE)]
    (cls, sig, detail), _, _ = classify_with(monitor, events)
    assert (cls, sig) == ('infra', 'node-fault:' + NODE), detail
    assert NODE in detail and reason in detail and '%s fault' % kind in detail and 'node ?' not in detail
    assert (classify_with(monitor, events)[2]['pod_evidence']['j-1-x']['fault']['kind']) == kind


@pytest.mark.parametrize('reason,message', [
    ('FailedScheduling', "0/50 nodes are available: 3 node(s) had untolerated taint {nautilus.io/ceph: true}"),   # a scheduling answer
    ('BackOff', 'Back-off restarting failed container'),
    ('Pulled', 'Container image already present'),
    ('FailedMount', 'MountVolume.SetUp failed for volume "cfg": configmap "x" not found'),                          # user config, not a node
])
def test_events_that_are_not_node_faults_stay_lost_pod(monitor, reason, message):
    (cls, sig, detail), _, _ = classify_with(monitor, [ev('j-1-x', reason, message, host=NODE)])
    assert (cls, sig) == ('infra', monitor.LOST_SIG) and 'node-fault' not in sig


def test_the_real_problem_16_events_name_the_node_the_record_lacks(monitor):
    """min-match-test: the record said node "" (Pending when last seen); the classifier said 'recorded on node ?'. The events name it."""
    pe = mod(monitor, 'pod_evidence')
    recorded = {}
    pe.update(recorded, [pod('j-1-x', node=None, phase='Pending')], 1, NOW)
    assert recorded['j-1-x']['node'] == ''
    (cls, sig, detail), _, s = classify_with(monitor, real_events(), recorded=recorded)
    assert sig == 'node-fault:' + NODE and 'UnexpectedAdmissionError+TaintManagerEviction' in detail and 'GPU is lost' in detail
    assert s['pod_evidence']['j-1-x']['node'] == NODE                                             # the record now names it
    assert 'node ?' not in detail


def test_the_node_comes_from_the_scheduler_message_when_no_event_has_a_host(monitor):
    events = [ev('j-1-x', 'Scheduled', 'Successfully assigned ns/j-1-x to gpu-9', typ='Normal', component='default-scheduler'),
              ev('j-1-x', 'TaintManagerEviction', 'Marking for deletion Pod ns/j-1-x', typ='Normal', component='taint-eviction-controller')]
    assert classify_with(monitor, events)[0][1] == 'node-fault:gpu-9'


def test_a_node_fault_with_no_node_anywhere_is_still_classified_but_has_no_node(monitor):
    (cls, sig, detail), _, _ = classify_with(monitor, [ev('j-1-x', 'NodeNotReady', 'Node is not ready', component='node-controller')])
    assert (cls, sig) == ('infra', 'node-fault:?')


def test_a_real_exit_code_or_traceback_beats_node_fault_events(monitor):
    p = pod('j-1-x', node=NODE, phase='Failed', term={'reason': 'Error', 'exitCode': 1, 'finishedAt': 'f'})
    (cls, sig, _), _, _ = classify_with(monitor, real_events(), pods=[p], log='Traceback (most recent call last):\nKeyError: x\n')
    assert cls == 'code'


def test_the_saved_failure_log_carries_the_events_and_the_format_line(monitor):
    t = stage_with(monitor, submitted=SUBMIT)
    s = monitor.tstage(t, 'a')
    kube = Kube(real_events('work-17-zz') + [ev('work-17', 'SuccessfulCreate', 'Created pod: work-17-zz', kind='Job', typ='Normal',
                                                ts='2026-12-10T17:20:19Z')])
    fail = SimpleNamespace(returncode=1, stdout='', stderr='error: timed out waiting for the condition')

    def run(*a, **k):
        return kube(*a, **k) if a[2:4] == ('get', 'events') else fail
    with patch.object(monitor, 'kubectl', run), patch.object(monitor, 'job_pods', lambda ns, job: []), patch.object(monitor, 'now', lambda: SUBMIT + 300):
        path, _ = monitor.save_task_logs(t, s, 'Job failed')
    text = Path(path).read_text()
    assert text.splitlines()[0] == 'nrp-monitor-archive-format: 2'
    assert '## recorded pod evidence' in text and 'event: UnexpectedAdmissionError: ' in text and 'event: TaintManagerEviction' in text
    assert 'node-fault: kind=gpu reason=UnexpectedAdmissionError node=%s' % NODE in text


# ---- problem 17: archive format version ------------------------------------------------------------------------------------------

def test_every_saved_archive_starts_with_the_format_line_and_keeps_its_three_sections_in_order(monitor):
    t = stage_with(monitor)
    s = monitor.tstage(t, 'a')
    ok = SimpleNamespace(returncode=0, stdout='LINE\n', stderr='')
    for reason in ('Job failed', 'Job succeeded'):
        with patch.object(monitor, 'kubectl', return_value=ok), patch.object(monitor, 'job_pods', lambda ns, job: []):
            path, _ = monitor.save_task_logs(t, s, reason, attempt=1 if reason == 'Job failed' else 2)
        lines = Path(path).read_text().splitlines()
        assert lines[0] == 'nrp-monitor-archive-format: 2'
        heads = [l for l in lines if l.startswith('## ')]
        assert heads == ['## logs (last 300 lines)', '## describe job', '## describe pods']


def test_the_format_line_survives_the_size_bound(monitor):
    t = stage_with(monitor)
    big = SimpleNamespace(returncode=0, stdout='x' * 60000 + '\n', stderr='')
    with patch.object(monitor, 'kubectl', return_value=big), patch.object(monitor, 'job_pods', lambda ns, job: []):
        path, _ = monitor.save_task_logs(t, monitor.tstage(t, 'a'), 'Job failed')
    text = Path(path).read_text()
    assert text.startswith('nrp-monitor-archive-format: 2\n') and len(text) <= 120100


def test_a_format_1_archive_that_gains_the_evidence_section_gets_the_format_line(monitor):
    pe = mod(monitor, 'pod_evidence')
    t = stage_with(monitor, pod_evidence={'j-1-x': dict(pe.snapshot(pod('j-1-x', node='n1', phase='Failed', reason='Evicted')), attempt=1)})
    s = monitor.tstage(t, 'a')
    old = monitor.task_dir(t['name']) / 'logs' / ('%s-a1.txt' % s['job'])
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text('# task x\n# reason: Job failed\n\n## logs (last 300 lines)\n' + 'line\n' * 60 + '\n## describe job\nd\n\n## describe pods\np\n')
    with patch.object(monitor, 'kubectl', Kube([])), patch.object(monitor, 'job_pods', lambda ns, job: []):
        path, _ = monitor.save_task_logs(t, s, 'Job failed')
    text = Path(path).read_text()
    assert text.splitlines()[0] == 'nrp-monitor-archive-format: 2' and '## recorded pod evidence' in text


def test_the_docs_list_the_archive_sections_and_tell_consumers_to_ignore_unknown_ones():
    doc = (Path(__file__).resolve().parents[2] / 'references' / 'operations.md').read_text()
    assert 'nrp-monitor-archive-format: 2' in doc and 'ignore' in doc.split('nrp-monitor-archive-format')[1][:2500].lower()
    for head in ('## logs (last 300 lines)', '## describe job', '## describe pods', '## recorded pod evidence'):
        assert head in doc


# ---- quarantine list ----------------------------------------------------------------------------------------------------------------

def test_quarantine_kinds_cap_digest_and_cpu_exemption(monitor):
    digests = []
    with patch.object(monitor, 'digest', lambda kind, msg, task='-': digests.append((kind, msg, task))), patch.object(monitor, 'now', lambda: 1000):
        assert monitor.record_bad_node('gpu-a', 'UnexpectedAdmissionError: GPU is lost', 'k/s/1', kind='gpu', task='k')
        assert monitor.record_bad_node('nr-b', 'NodeNotReady', 'k/s/2', kind='node', task='k')
        assert not monitor.record_bad_node('gpu-a', 'again', 'k/s/3', kind='gpu')               # not new: no second digest line
        assert monitor.record_bad_node('legacy', 'ECC', 'k/s/4')                                  # kind from the text
    assert [d[0] for d in digests] == ['node-quarantine', 'node-quarantine', 'node-quarantine'] and digests[0][2] == 'k'
    assert 'gpu-a' in digests[0][1] and 'GPU stages only' in digests[0][1] and '24h' in digests[0][1]
    assert 'GPU stages only' not in digests[1][1]
    with patch.object(monitor, 'now', lambda: 1000):
        assert set(monitor.bad_nodes()) == {'gpu-a', 'nr-b', 'legacy'}
        assert monitor.bad_nodes()['gpu-a']['kind'] == 'gpu' and monitor.bad_nodes()['nr-b']['kind'] == 'node'
        assert monitor.bad_nodes()['legacy']['kind'] == 'node'                                      # no GPU words: every stage
        assert set(monitor.bad_nodes(gpu=False)) == {'nr-b', 'legacy'}                              # a CPU stage skips GPU-lost faults
        assert set(monitor.bad_nodes(gpu=True)) == {'gpu-a', 'nr-b', 'legacy'}
        assert 'GPU' not in ''.join(l for l in monitor.bad_node_lines() if 'nr-b' in l) and 'CPU stages exempt' in ''.join(monitor.bad_node_lines())


def test_a_node_level_fault_widens_a_gpu_entry_and_a_gpu_fault_never_narrows_a_node_entry(monitor):
    with patch.object(monitor, 'digest'), patch.object(monitor, 'now', lambda: 1000):
        monitor.record_bad_node('n', 'GPU is lost', 'a', kind='gpu')
        monitor.record_bad_node('n', 'NodeNotReady', 'b', kind='node')
        assert monitor.bad_nodes()['n']['kind'] == 'node'
        monitor.record_bad_node('n', 'GPU is lost', 'c', kind='gpu')
        assert monitor.bad_nodes()['n']['kind'] == 'node'


def test_the_quarantine_is_capped_at_ten_nodes_dropping_the_oldest_and_says_so(monitor):
    digests = []
    with patch.object(monitor, 'digest', lambda kind, msg, task='-': digests.append(msg)):
        for i in range(12):
            with patch.object(monitor, 'now', lambda i=i: 1000 + i):
                monitor.record_bad_node('n%02d' % i, 'NodeNotReady', 'k/s/%d' % i, kind='node')
        with patch.object(monitor, 'now', lambda: 2000):
            live = monitor.bad_nodes()
    assert len(live) == 10 and set(live) == {'n%02d' % i for i in range(2, 12)}
    assert len(digests) == 12 and 'dropped the oldest entry n00' in digests[10] and 'dropped the oldest entry n01' in digests[11]


def test_a_cpu_stage_submit_skips_gpu_lost_entries_and_a_gpu_stage_does_not(monitor):
    t0 = mod(monitor, 'tier0')
    cpu = {'spec': {'template': {'spec': {'containers': [{'name': 'c', 'resources': {'limits': {'cpu': '1'}}}]}}}}
    gpu = {'spec': {'template': {'spec': {'containers': [{'name': 'c', 'resources': {'limits': {'nvidia.com/gpu': '1'}}}]}}}}
    assert not t0.doc_wants_gpu(cpu) and t0.doc_wants_gpu(gpu) and not t0.doc_wants_gpu({})
    with patch.object(monitor, 'digest'), patch.object(monitor, 'now', lambda: 1000):
        monitor.record_bad_node('gpu-a', 'GPU is lost', 'a', kind='gpu')
        monitor.record_bad_node('nr-b', 'NodeNotReady', 'b', kind='node')
        for doc in (cpu, gpu):
            for n in monitor.bad_nodes(gpu=t0.doc_wants_gpu(doc)):
                t0.exclude_node(doc, n)
    def excluded(d):
        terms = d['spec']['template']['spec']['affinity']['nodeAffinity']['requiredDuringSchedulingIgnoredDuringExecution']['nodeSelectorTerms']
        return terms[0]['matchExpressions'][0]['values']
    assert excluded(cpu) == ['nr-b'] and sorted(excluded(gpu)) == ['gpu-a', 'nr-b']


# ---- end to end: rule-tier recovery (auto), owner for watch, caps ---------------------------------------------------------------------

Base = type('Base', (test_tasks.T,), {k: None for k in dir(test_tasks.T) if k.startswith('test_')})


class NodeFaultE2E(Base):
    def fault_job(self, node='node-9', job='alice-t1-a', pod_suffix='lost'):
        """The Job failed, the pod is gone; only the events remain (Job SuccessfulCreate and the pod's own)."""
        self.set_job(job, state='FAILED', reason='BackoffLimitExceeded', log='')
        pod_name = '%s-%s' % (job, pod_suffix)
        c = json.loads((self.fake / 'cluster.json').read_text())
        import time
        now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        c['events'] = [{'involvedObject': {'kind': 'Job', 'name': job}, 'reason': 'SuccessfulCreate', 'message': 'Created pod: ' + pod_name,
                        'type': 'Normal', 'lastTimestamp': now},
                       {'involvedObject': {'kind': 'Pod', 'name': pod_name}, 'reason': 'UnexpectedAdmissionError', 'message': GPU_LOST,
                        'type': 'Warning', 'lastTimestamp': now, 'source': {'component': 'kubelet', 'host': node}},
                       {'involvedObject': {'kind': 'Pod', 'name': pod_name}, 'reason': 'TaintManagerEviction',
                        'message': 'Marking for deletion Pod braingeneers/' + pod_name, 'type': 'Normal', 'lastTimestamp': now}]
        (self.fake / 'cluster.json').write_text(json.dumps(c))

    def applied(self):
        p = self.fake / 'applied.log'
        return p.read_text() if p.exists() else ''

    def bad_nodes(self):
        p = self.state / 'bad-nodes.json'
        return json.loads(p.read_text()) if p.exists() else {}

    def digest_kinds(self):
        p = self.state / 'digest.log'
        return [json.loads(l)['kind'] for l in p.read_text().splitlines()] if p.exists() else []

    def test_auto_mode_excludes_the_node_replaces_our_failed_job_and_never_wakes_anyone(self):
        self.assertEqual(self.add()[0], 0)
        self.run_pass()
        self.fault_job()
        self.run_pass()
        t = self.task()
        self.assertEqual(len(self.prompts()), 0)
        self.assertFalse(self.pushes())
        rec = t['tier0'][0]
        self.assertEqual((rec['rule'], rec['node'], rec['source'], rec['kind']), ('node', 'node-9', 'events', 'gpu'))
        self.assertEqual(t['attempts'][0]['sig'], 'node-fault:node-9')
        self.assertEqual((t['attempts'][0]['cls'], t['attempts'][0]['by']), ('infra', 'tier0'))             # counts as an infra retry
        self.assertEqual(t['status'], 'retrying')
        self.assertIn('alice-t1-a', (self.fake / 'deleted.log').read_text())                                # our own failed Job, after its logs were saved
        log = self.state / 'tasks' / 'alice-t1' / 'logs' / 'alice-t1-a-a1.txt'
        text = log.read_text()
        self.assertEqual(text.splitlines()[0], 'nrp-monitor-archive-format: 2')
        self.assertIn('node-fault: kind=gpu reason=UnexpectedAdmissionError node=node-9', text)
        app = self.applied().split('alice-t1-a')[-1]
        self.assertTrue('NotIn' in app and 'node-9' in app)
        self.assertIn('node-9', self.bad_nodes())
        self.assertEqual(self.bad_nodes()['node-9']['kind'], 'gpu')
        self.assertIn('node-quarantine', self.digest_kinds())
        self.assertIn('retry', self.digest_kinds())                                                          # the exclusion's own digest line
        self.assertTrue(any('node fault on node-9' in e for e in t['events']))

    def test_at_most_two_node_fault_retries_per_stage_then_the_coordinator(self):
        self.assertEqual(self.add(max_retries=6)[0], 0)
        self.run_pass()
        for i, node in enumerate(('node-1', 'node-2'), 1):
            self.fault_job(node=node)
            self.run_pass()
            self.assertEqual(len(self.task()['tier0']), i, self.task()['events'][-3:])
            self.assertIn(node, self.applied().split('alice-t1-a')[-1])
        applied_before = self.applied()
        self.fault_job(node='node-3')
        self.run_pass()
        t = self.task()
        self.assertEqual(len(t['tier0']), 2)                                                                # no third rule retry
        self.assertEqual(self.applied(), applied_before)                                                    # nothing submitted
        self.assertNotEqual(t['status'], 'running')
        self.assertIn('node-3', self.bad_nodes())                                                           # still quarantined
        self.assertEqual(self.task()['failure']['sig'], 'node-fault:node-3')

    def test_a_repeat_on_the_same_node_goes_up_instead_of_looping(self):
        self.assertEqual(self.add(max_retries=6)[0], 0)
        self.run_pass()
        self.fault_job(node='node-1')
        self.run_pass()
        self.fault_job(node='node-1')                                                                       # the exclusion did not hold
        self.run_pass()
        self.assertEqual(len(self.task()['tier0']), 1)

    def test_watch_mode_goes_to_the_owner_but_still_gets_classification_events_and_quarantine(self):
        self.assertEqual(self.add(mode='watch')[0], 0)
        self.run_pass()
        self.fault_job()
        self.run_pass()
        t = self.task()
        self.assertEqual(t['status'], 'NEEDS_OWNER')
        self.assertNotIn('tier0', t)                                                                         # no auto recovery in watch mode
        self.assertEqual(t['failure']['sig'], 'node-fault:node-9')
        self.assertIn('UnexpectedAdmissionError', t['failure']['detail'])
        self.assertIn('node-9', self.bad_nodes())
        self.assertIn('node-quarantine', self.digest_kinds())
        self.assertIn('event: TaintManagerEviction', (self.state / 'tasks' / 'alice-t1' / 'logs' / 'alice-t1-a-a1.txt').read_text())
        self.assertEqual(len(self.applied().splitlines()), 1)                                                # only the first submit

    def test_every_task_submits_off_a_quarantined_node_and_a_cpu_stage_ignores_gpu_lost_entries(self):
        import time
        now = time.time()
        (self.state / 'bad-nodes.json').write_text(json.dumps({
            'gpu-bad': {'last_fault': now, 'expires': now + 3600, 'reason': 'GPU is lost', 'fault': 'x/y/1', 'kind': 'gpu'},
            'down': {'last_fault': now, 'expires': now + 3600, 'reason': 'NodeNotReady', 'fault': 'x/y/2', 'kind': 'node'}}))
        self.assertEqual(self.add()[0], 0)
        self.run_pass()
        app = self.applied()
        self.assertIn('down', app)                                                                           # node-level: every stage
        self.assertNotIn('gpu-bad', app)                                                                     # GPU-lost: not a CPU stage
        st = {'id': 'a', 'job': 'alice-t2-a', 'manifest': self.gpu_manifest('alice-t2-a'), 'done_s3': ['s3://braingeneersdev/t/a'],
              'gpu_ok_until': '2999-01-01'}
        self.assertEqual(self.add(name='alice-t2', stages=[st])[0], 0)
        self.run_pass()
        gpu_app = self.applied().split('alice-t2-a')[-1]
        self.assertIn('gpu-bad', gpu_app)
        self.assertIn('down', gpu_app)

    def gpu_manifest(self, job):
        p = self.manifest(job)
        Path(p).write_text(Path(p).read_text().replace('memory: 512Mi,', 'memory: 512Mi, nvidia.com/gpu: "1",'))
        return p


if __name__ == '__main__':
    unittest.main()
