"""Problem 19 (hschweig-nup-p3-waveforms, 2026-12-10 18:07-18:26): util-stop fired on three sizing canaries that were still downloading
13-90 GB files (RSS 0.2-1.1 GiB at 18 min), then util-restart resized them from those download-phase peaks (547Mi / 1287Mi / 1387Mi limits)
and the extraction (0.8-1.5 GB RSS) was OOMKilled. The restart did use RSS peaks (never means), but peaks of the phase the pods had reached;
nothing floored the size at what the pod needed or kept a measuring Job from being shrunk. Under test: the restart floor (memory rule on the
largest peak seen, memory.peak, OOM limits, the recorded size), canaries going to NRP's exempt size when their peak fits and waking the
coordinator with the numbers when it does not, the download hint on the stop, and the logged restart values. Offline."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from test_escalation_costs import monitor, task  # noqa: F401
from test_util_actions import result

GI = 2**30
LINE = 'LOW work-17-abc cpu 0.1/1 (10%) mem 2.0/4.0Gi (50%, max 3.0, rss 0.8Gi 19%) rule=nrp'


def canary_stage(m, canary=True, resumable=True, **fields):
    task(m)
    m.task_txn('sample', lambda t: (t.update(failure=None), t['stages'][0].update(
        state='running', submitted=1, pod_started=1, resumable=resumable, sizing_canary=canary, **fields)))
    t = m.task_load('sample')
    doc = m.manifest_doc(t['stages'][0]['manifest'])
    doc['spec']['template']['spec']['containers'][0].update(
        name='worker', resources={'requests': {'cpu': '1', 'memory': '4Gi'}, 'limits': {'cpu': '1', 'memory': '4Gi'}})
    m.manifest_write(t['stages'][0]['manifest'], doc)
    return m.task_load('sample')


def act(m, evidence, *, elapsed=0, count=0, restart=None, line=LINE):
    """Run the band action with a fake cluster; returns (restart mock, delete mock, push mock)."""
    m.task_txn('sample', lambda t: t['stages'][0].update(nrp_flag_since=10000 - elapsed))
    restart = restart or (True, 'queued')
    with patch.object(m, 'job_pods', return_value=[]), patch.object(m, 'now', return_value=10000), \
         patch.object(m, 'namespace_offenders', return_value=[{'ours': True}] * count), \
         patch.object(m, 'memory_low_evidence', return_value=evidence), patch.object(m, 'thanos_query', return_value=[{'value': [0, '0.5']}]), \
         patch.object(m, 'saved_memory_peak', return_value=None), patch.object(m, 'save_task_logs'), \
         patch.object(m, 'delete_owned_job', return_value=result([])) as kc, \
         patch.object(m, 'utilization_restart', return_value=restart) as rs, patch.object(m, 'push') as push:
        m.utilization_band_action('sample', 'a', 'work-17-abc', line)
    return rs, kc, push


def events(m):
    return '\n'.join(str(e) for e in m.task_load('sample').get('events', []))


def outbox(m):
    return ' '.join(w.get('summary', '') for w in m.task_load('sample').get('webhook_outbox', []))


# ---- the floor itself

def test_memory_floor_is_the_rule_on_the_largest_peak_seen(monitor):
    m = monitor
    t = canary_stage(m)
    s = t['stages'][0]
    # live peak 0.5 GiB, a stored pod peak 3 GiB: P = 3 GiB -> limit = 1.15 x P = 3533Mi, request = limit / 1.2
    floor = m.memory_floor(t, s, 'worker', 1, peak_bytes=0.5 * GI, rss_peaks=[1.0, 3.0])
    assert floor[:2] == (2945, 3533) and floor[2] == 3 * GI
    # memory.peak (a saved cgroup peak) counts too, as a floor only
    with patch.object(m, 'container_memory_peak', return_value=5 * GI):
        assert m.memory_floor(t, s, 'worker', 1, peak_bytes=GI)[:2] == (4907, 5888)
    # the recorded size of an applied sizing record is a floor
    s2 = dict(s, sizing_applied={'resources': {'worker': {'requests': {'memory': '3000Mi'}, 'limits': {'memory': '3600Mi'}}}})
    assert m.memory_floor(t, s2, 'worker', 1, peak_bytes=GI)[:2] == (3000, 3600)
    assert m.memory_floor(t, s, 'worker', 1) is None
    # raise_to_floor lifts and never lowers
    assert m.raise_to_floor('456Mi', '547Mi', (2945, 3533, 3 * GI)) == ('2945Mi', '3533Mi', True)
    assert m.raise_to_floor('9000Mi', '10000Mi', (2945, 3533, 3 * GI)) == ('9000Mi', '10000Mi', False)


def test_restart_never_goes_below_the_peak_rule(monitor):
    m = monitor
    canary_stage(m, canary=False)
    m.task_txn('sample', lambda t: t['stages'][0].update(memory_rss_peaks_gi={'earlier-pod': 3.0}))
    # the live evidence only saw a 0.25 GiB peak (547Mi limit, the incident's size); an earlier pod showed 3 GiB
    rs, kc, push = act(m, {'right_gi': 456 / 1024, 'right_limit_gi': 547 / 1024, 'need_gi': .25, 'peaks_gi': {'work-17-abc': .25}})
    sizes = rs.call_args.kwargs['container_resources']['worker']
    assert (sizes['memory'], sizes['memory_limit']) == ('2945Mi', '3533Mi')
    assert 'largest peak seen so far' in outbox(m) or not m.task_load('sample').get('webhook_outbox')
    assert not kc.called


def test_utilization_restart_refuses_memory_below_the_floor_but_not_a_coordinator_resize(monitor):
    m = monitor
    canary_stage(m, canary=False)
    m.task_txn('sample', lambda t: t['stages'][0].update(memory_rss_peaks_gi={'p': 3.0}))
    with patch.object(m, 'save_task_logs'), patch.object(m, 'delete_owned_job', return_value=result([])) as kc, patch.object(m, 'push'):
        ok, why = m.utilization_restart('sample', 'a', None, '547Mi')
        assert not ok and 'below the largest peak' in why and not kc.called
        ok, why = m.utilization_restart('sample', 'a', None, '547Mi', container_resources={'worker': {'cpu': '1', 'memory': '2945Mi', 'memory_limit': '500Mi'}})
        assert not ok and 'limit' in why
        assert m.utilization_restart('sample', 'a', None, '3000Mi', container_resources={'worker': {'memory': '3000Mi', 'memory_limit': '3600Mi'}})[0]
        canary_stage(m, canary=False)
        m.task_txn('sample', lambda t: t['stages'][0].update(memory_rss_peaks_gi={'p': 3.0}))
        assert m.utilization_restart('sample', 'a', None, '547Mi', coordinator_sized=True)[0]    # the coordinator's own decision


# ---- sizing canaries

@pytest.mark.parametrize('elapsed', [0, 1801])      # review branch, and the stop branch after the grace
def test_canary_whose_peak_fits_restarts_at_exempt_size(monitor, elapsed):
    m = monitor
    canary_stage(m)
    rs, kc, push = act(m, {'right_gi': .5, 'right_limit_gi': .6, 'need_gi': 1.5, 'peaks_gi': {'p': 1.5}}, elapsed=elapsed)
    assert kc.call_count == 0                           # the monitor does not delete it: utilization_restart does
    assert rs.call_args.kwargs['container_resources'] == {
        'worker': {'cpu': '1', 'cpu_limit': '1', 'memory': '2000000000', 'memory_limit': '2400000000'}}
    push.assert_not_called()


@pytest.mark.parametrize('elapsed,count', [(0, 0), (1801, 0), (0, 3)])
def test_canary_whose_peak_does_not_fit_is_never_restarted_smaller(monitor, elapsed, count):
    m = monitor
    canary_stage(m)
    rs, kc, push = act(m, {'right_gi': .5, 'right_limit_gi': .6, 'need_gi': 2.5, 'peaks_gi': {'p': 2.5}}, elapsed=elapsed, count=count)
    assert not rs.called
    t = m.task_load('sample')
    text = events(m) + outbox(m)
    assert 'prestage Job' in text and 'spec C3' in text and 'P=2.50 GiB' in text and 'does not fit' in text
    assert 'prestage Job' in events(m) or 'prestage Job' in outbox(m)
    assert t['status'] == 'WITH_COORDINATOR' or t['webhook_outbox']          # the coordinator is woken
    assert kc.called == bool(elapsed or count)                              # the NRP rule stays: a LOW stop is still a stop


def test_canary_without_peak_evidence_is_not_restarted(monitor):
    m = monitor
    canary_stage(m)
    rs, kc, push = act(m, {'right_gi': None, 'right_limit_gi': None, 'need_gi': 0, 'peaks_gi': {}})
    assert not rs.called
    assert 'no peak was observed' in events(m) + outbox(m)


def test_canary_stop_keeps_the_nrp_rule_when_evidence_cannot_be_read(monitor):
    m = monitor
    canary_stage(m)
    m.task_txn('sample', lambda t: t['stages'][0].update(nrp_flag_since=10000 - 1801))
    with patch.object(m, 'job_pods', return_value=[]), patch.object(m, 'now', return_value=10000), patch.object(m, 'namespace_offenders', return_value=[]), \
         patch.object(m, 'memory_low_evidence', side_effect=RuntimeError('thanos down')), patch.object(m, 'save_task_logs'), \
         patch.object(m, 'delete_owned_job', return_value=result([])) as kc, patch.object(m, 'utilization_restart') as rs, patch.object(m, 'push'):
        m.utilization_band_action('sample', 'a', 'work-17-abc', LINE)
    assert kc.called and not rs.called and 'peak evidence unavailable' in events(m)


def test_non_canary_stop_is_unchanged_and_carries_the_download_hint_for_large_inputs(monitor):
    m = monitor
    canary_stage(m, canary=False, input_bytes=20 * 10**9)
    rs, kc, push = act(m, {'right_gi': 10, 'right_limit_gi': 12, 'need_gi': 6.1}, elapsed=1801)
    assert kc.called and not rs.called
    text = events(m) + outbox(m)
    assert 'NRP band violation safety stop' in text and 'declared input 20.0 GB per pod' in text and 'prestage Job' in text
    canary_stage(m, canary=False, input_bytes=4 * 10**9)
    m.task_txn('sample', lambda t: t.update(status='running'))
    act(m, {'right_gi': 10, 'right_limit_gi': 12, 'need_gi': 6.1}, elapsed=1801)
    assert 'declared input 4.0 GB' not in events(m) + outbox(m)


# ---- the logged values

def test_restart_event_logs_the_values_that_were_set(monitor):
    m = monitor
    canary_stage(m, canary=False)
    sizes = {'worker': {'cpu': '1156m', 'cpu_limit': '1387m', 'memory': '1156Mi', 'memory_limit': '1387Mi'}}
    with patch.object(m, 'save_task_logs'), patch.object(m, 'delete_owned_job', return_value=result([])), patch.object(m, 'push'):
        assert m.utilization_restart('sample', 'a', container_resources=sizes)[0]
    text = events(m)
    assert 'cpu=1156m/1387m memory=1156Mi/1387Mi' in text and 'was cpu=1 memory=4Gi' in text and 'None' not in text.split('utilization restart')[-1]
    digest = (m.DIGEST.read_text() if m.DIGEST.exists() else '')
    assert 'cpu=None' not in digest


def test_explicit_cpu_and_memory_are_logged_too(monitor):
    m = monitor
    canary_stage(m, canary=False)
    with patch.object(m, 'save_task_logs'), patch.object(m, 'delete_owned_job', return_value=result([])), patch.object(m, 'push'):
        assert m.utilization_restart('sample', 'a', '2', '8Gi')[0]
    assert 'cpu=2 memory=8Gi' in events(m)
