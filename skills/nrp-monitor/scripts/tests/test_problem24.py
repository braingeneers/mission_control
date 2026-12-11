"""Problem 24 (hschweig-nup-p3-waveforms, stage prod-s007): a record-sized pod (limit 1342Mi) was OOMKilled; the old code recorded `oom@4Gi`
(the manifest file's value) in its attempts. After the coordinator's `task resize --cpu 1 --mem 2000000000` the stage was held "NRP-infeasible":
the 4Gi x 1.3 = 5.2Gi floor against a post-ramp mean of 0.81 GB overrode the explicit resize. (1) a stale oom@ limit is corrected to the limit
the pod ran with (sizing_applied or pod evidence), with a task event, every pass and by `task oom-limit`; (2) an explicit resize made after an
OOM stands at submit when it is at least 1.3 x the true killed limit, and is refused at the resize command below that; (3) infeasible verdicts
print their numbers. Offline."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from test_escalation_costs import monitor, task  # noqa: F401  (fixtures)
from test_problem23 import applied, pod, record_task, DIGEST
from test_sizing_exemption_and_one_rule import record
from test_sizing_rollout import ledger, mod, prod_doc

MIB, GIB = 2**20, 2**30
ROWS = [dict(peak_anon_shmem_bytes=1042 * MIB, lowest_10m_anon_shmem_bytes=775e6, mean_cpu_cores=0.745, runtime_seconds=1800)] * 3
STAGE = {'id': 'prod-s007', 'sizing': {'canary': 'probe', 'record': 's3://b/rec.json', 'input_tier': 't', 'process_count': 1}}


@pytest.fixture
def sz(monitor):
    return mod(monitor, 'sizing')


def oom_attempt(stage='s1', sig='oom@4Gi', detail='OOMKilled at memory limit 4Gi', ts=100):
    return {'stage': stage, 'job': 'prod-' + stage, 'cls': 'resources', 'sig': sig, 'detail': detail, 'ts': ts, 'by': 'person'}


def stale_task(m, name='sample', with_applied=True):
    """s1 failed once with a pod limited to 1342Mi; the signature says 4Gi."""
    t = record_task(m, ids=('s1',), name=name)
    def edit(v):
        s = v['stages'][0]
        s['oom_limits_gi'] = [4.0]
        v['attempts'].append(oom_attempt())
        if not with_applied:
            s.pop('sizing_applied')
    m.task_txn(name, edit)
    return m.task_load(name)


# ---- (1) the stale OOM limit is corrected -------------------------------------------------------------------------------------------

def test_a_stale_oom_signature_is_corrected_to_the_applied_limit_with_an_event(monitor, sz):
    m = monitor
    stale_task(m)
    done = sz.correct_stale_oom_limits('sample')
    assert done == ['stage s1: corrected OOM limit 4Gi -> 1342Mi (source: sizing_applied)']
    t = m.task_load('sample')
    assert t['attempts'][0]['sig'] == 'oom@1342Mi' and 'limit from the applied sizing record' in t['attempts'][0]['detail']
    assert t['stages'][0]['oom_limits_gi'] == [1342 / 1024]
    assert any('corrected OOM limit 4Gi -> 1342Mi (source: sizing_applied)' in e for e in t['events'])
    assert sz.correct_stale_oom_limits('sample') == []                                      # nothing left to correct: no second event
    assert sum('corrected OOM limit' in e for e in m.task_load('sample')['events']) == 1


def test_the_open_failure_is_corrected_too_and_the_floor_follows(monitor, sz):
    m = monitor
    stale_task(m)
    m.task_txn('sample', lambda v: v.update(failure={'stage': 's1', 'job': 'prod-s1', 'cls': 'resources', 'sig': 'oom@4Gi', 'detail': 'OOMKilled at memory limit 4Gi', 'ts': 150}))
    sz.correct_stale_oom_limits('sample')
    t = m.task_load('sample')
    assert t['failure']['sig'] == 'oom@1342Mi'
    floor = sz.oom_floor(t, t['stages'][0], 'worker', {'stage': 'p', 'commit': 'c', 'images': ['i']}, [], single=True)
    assert floor == pytest.approx(1342 * MIB * 1.3, abs=1)                                  # 1745Mi, not 5324Mi


def test_pod_evidence_limits_are_a_source_and_a_signature_that_names_its_source_is_left_alone(monitor, sz):
    m = monitor
    stale_task(m, with_applied=False)
    m.task_txn('sample', lambda v: v['stages'][0].update(pod_evidence={'prod-s1-abc': {'attempt': 1, 'node': 'n', 'phase': 'Failed',
        'limits': {'worker': {'limit': '1342Mi', 'request': '1119Mi'}},
        'status': {'containerStatuses': [{'name': 'worker', 'state': {'terminated': {'reason': 'OOMKilled', 'exitCode': 137}}}]}}}))
    assert sz.correct_stale_oom_limits('sample') == ['stage s1: corrected OOM limit 4Gi -> 1342Mi (source: pod evidence)']
    stale_task(m, name='named')
    m.task_txn('named', lambda v: v['attempts'][0].update(detail='OOMKilled at memory limit 4Gi (container worker of pod p; limit from the pod)'))
    assert sz.correct_stale_oom_limits('named') == []                                       # the pod itself said 4Gi: never touched
    assert m.task_load('named')['attempts'][0]['sig'] == 'oom@4Gi'


def test_a_limit_at_or_below_the_applied_one_is_never_raised_or_changed(monitor, sz):
    m = monitor
    stale_task(m)
    m.task_txn('sample', lambda v: v['attempts'][0].update(sig='oom@1Gi', detail='OOMKilled at memory limit 1Gi'))
    assert sz.correct_stale_oom_limits('sample') == []
    assert m.task_load('sample')['attempts'][0]['sig'] == 'oom@1Gi'


def test_the_monitor_pass_runs_the_correction(monitor):
    m = monitor
    stale_task(m)
    pass_ = mod(m, 'task').pass_
    with patch.object(mod(m, 'ladder'), 'terminal_task', return_value=True):                # the correction runs before anything else in the task's pass
        pass_.advance_task('sample', {}, SimpleNamespace(dry_run=False))
    assert m.task_load('sample')['attempts'][0]['sig'] == 'oom@1342Mi'
    stale_task(m, name='dry')
    with patch.object(mod(m, 'ladder'), 'terminal_task', return_value=True):
        pass_.advance_task('dry', {}, SimpleNamespace(dry_run=True))
    assert m.task_load('dry')['attempts'][0]['sig'] == 'oom@4Gi'                            # a dry run changes nothing


def test_the_command_corrects_from_the_applied_sizing_even_when_the_pod_named_the_limit(monitor):
    m = monitor
    cmds = mod(m, 'task_commands')
    stale_task(m)
    m.task_txn('sample', lambda v: v['attempts'][0].update(detail='OOMKilled at memory limit 4Gi (limit from the pod)'))
    args = SimpleNamespace(name='sample', stage='s1', from_applied=True, container=None)
    assert cmds.cmd_oom_limit(args) == 0
    t = m.task_load('sample')
    assert t['attempts'][0]['sig'] == 'oom@1342Mi'
    assert any('corrected OOM limit 4Gi -> 1342Mi (source: sizing_applied)' in e for e in t['events'])
    assert cmds.cmd_oom_limit(args) == 0                                                    # idempotent
    assert cmds.cmd_oom_limit(SimpleNamespace(name='sample', stage='nope', from_applied=True, container=None)) == 1
    m.task_txn('sample', lambda v: v['stages'][0].pop('sizing_applied'))
    assert cmds.cmd_oom_limit(args) == 1                                                    # no applied sizing to read from


def test_the_parser_has_the_command():
    import sys
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / 'nrp_monitor' / 'cli_args.py').read_text()
    assert '"oom-limit"' in text and '--from-applied' in text


# ---- (2) an explicit resize stands ----------------------------------------------------------------------------------------------------

def resized_stage(**over):
    """prod-s007 as the coordinator left it: OOMKilled (attempt ts 100), resumed, then resized (coordinator_sized 200), pending, not submitted."""
    stage = dict(STAGE, state='pending', attempt=3, coordinator_sized=200, sizing_replacement='t/prod-s007/4', sizing_applied=applied())
    stage.update(over)
    return stage


def one_pod_doc(mem='2000000000', cpu='1'):
    return prod_doc(parallelism=1, cpu=cpu, mem=mem)


def task_with_ooms(sig='oom@4Gi', ts=100, **extra):
    return dict({'name': 'sample', 'attempts': [oom_attempt(stage='prod-s007', sig=sig, ts=ts, detail='OOMKilled at memory limit ' + sig[4:])]}, **extra)


def test_an_explicit_resize_after_an_oom_stands_over_the_record_and_the_floor(sz):
    doc = one_pod_doc()
    stage = resized_stage()
    out = sz.apply_sizing_record(task_with_ooms(), stage, doc, record(ROWS), 21)
    res = out['resources']['worker']
    assert (res['requests']['memory'], res['limits']['memory'], res['requests']['cpu']) == ('2000000000', '2000000000', '1')
    assert out['verdict'] == 'exempt' and out['exempt'] is True and out['explicit_resize'] == 200
    c = doc['spec']['template']['spec']['containers'][0]['resources']
    assert c['requests']['memory'] == '2000000000' and c['limits']['memory'] == '2000000000'     # the manifest's numbers are what is submitted


def test_without_the_explicit_resize_the_same_stale_floor_holds_the_stage(sz):
    stage = resized_stage(coordinator_sized=None)               # no explicit resize, and no applied sizing to correct from: the 4Gi floor stands
    stage.pop('sizing_applied')
    with pytest.raises(sz.SizingHold, match='NRP-infeasible; redesign before fan-out'):
        sz.apply_sizing_record(task_with_ooms(), stage, one_pod_doc(), record(ROWS), 21)


def test_a_resize_made_before_the_oom_or_on_a_stage_without_one_does_not_stand(sz):
    for task_, stage in ((task_with_ooms(ts=300), resized_stage()), ({'name': 'sample', 'attempts': []}, resized_stage())):
        out = sz.apply_sizing_record(task_, stage, one_pod_doc(), record(ROWS), 21)
        assert out['resources']['worker']['limits']['memory'] != '2000000000' and 'explicit_resize' not in out


def test_the_stale_4gi_is_read_as_1342mi_so_the_floor_is_1745mi(sz):
    doc = prod_doc(parallelism=1, cpu='1', mem='5Gi')
    out = sz.apply_sizing_record(task_with_ooms(), resized_stage(coordinator_sized=None), doc, record(ROWS), 21)
    assert out['resources']['worker']['limits']['memory'] == '1745Mi'                            # 1342Mi x 1.3 = 1744.6Mi (not 5324Mi)
    assert out['verdict'] == 'pass'                                                               # 1454Mi request: 53% of it is the 775 MB mean


def test_an_explicit_resize_still_meets_the_band_when_it_is_not_exempt(sz):
    big = one_pod_doc(mem='6Gi', cpu='2')                        # 2 CPU: not exempt; 775 MB mean / 6 GiB = 12%: NRP-infeasible
    with pytest.raises(sz.SizingHold, match='NRP-infeasible; redesign before fan-out') as held:
        sz.apply_sizing_record(task_with_ooms(), resized_stage(), big, record(ROWS), 21)
    assert "the coordinator's explicit resize" in str(held.value)


def test_a_stored_resize_marker_stands_only_while_the_manifest_is_unchanged(sz):
    stage_jobs = mod(sz_monitor(sz), 'stage_jobs')
    doc = one_pod_doc()
    mark = {'ts': 200, 'resources': stage_jobs.resource_values(doc)}
    stage = resized_stage(explicit_resize=mark, coordinator_sized=200, sizing_replacement=None, state='running', submitted=1)
    assert sz.explicit_resize(task_with_ooms(), stage, doc)
    edited = one_pod_doc(mem='3000000000')
    assert sz.explicit_resize(task_with_ooms(), stage, edited) == {}


def sz_monitor(sz):
    import importlib
    return SimpleNamespace(_modules={'stage_jobs': importlib.import_module(sz.__package__ + '.stage_jobs')})


def pending_with_stale_oom(m):
    stale_task(m)
    m.task_txn('sample', lambda v: v['stages'][0].update(state='pending'))


def test_a_resize_below_1_3_times_the_true_limit_is_refused_with_the_numbers(monitor):
    m = monitor
    pending_with_stale_oom(m)
    before = m.task_load('sample')
    ok, message = m.utilization_restart('sample', 's1', mem='1500Mi', coordinator_sized=True)
    assert not ok
    for needle in ('refused', 'worker memory limit 1500Mi', 'below 1.3 x the killed limit 1342Mi = 1745Mi', 'corrected to 1342Mi (sizing_applied)', 'at least 1745Mi'):
        assert needle in message, needle
    assert m.task_load('sample') == before


def test_a_resize_at_2e9_bytes_is_accepted_and_recorded_as_explicit(monitor):
    m = monitor
    pending_with_stale_oom(m)
    jobs = mod(m, 'stage_jobs')
    with patch.object(jobs, 'delete_stage_job', return_value=SimpleNamespace(returncode=0, stderr='')):
        ok, message = m.utilization_restart('sample', 's1', cpu='1', mem='2000000000', coordinator_sized=True)
    assert ok, message
    stage = m.task_load('sample')['stages'][0]
    assert stage['explicit_resize']['resources'][0]['limits']['memory'] == '2000000000' and stage['explicit_resize']['ts'] == stage['coordinator_sized']


def test_a_resize_on_a_stage_without_an_oom_has_no_floor_to_meet(monitor):
    m = monitor
    record_task(m, ids=('s1',), name='plain')
    m.task_txn('plain', lambda v: v['stages'][0].update(state='pending'))
    jobs = mod(m, 'stage_jobs')
    with patch.object(jobs, 'delete_stage_job', return_value=SimpleNamespace(returncode=0, stderr='')):
        assert m.utilization_restart('plain', 's1', mem='600Mi', coordinator_sized=True)[0]


# ---- (3) infeasible verdicts show their numbers --------------------------------------------------------------------------------------------

def test_the_nrp_infeasible_verdict_prints_request_limit_floor_source_and_mean(sz):
    stage = resized_stage(coordinator_sized=None)
    stage.pop('sizing_applied')
    with pytest.raises(sz.SizingHold) as held:
        sz.apply_sizing_record(task_with_ooms(), stage, one_pod_doc(), record(ROWS), 21)
    text = str(held.value)
    for needle in ('NRP-infeasible; redesign before fan-out', 'sized memory request 4438Mi / limit 5325Mi', 'floor from record peak 1042Mi -> rule limit 1342Mi',
                   'OOM floor 5325Mi = 1.3 x killed limit 4Gi (attempt signature oom@4Gi)', 'post-ramp mean 739Mi = 17% of the request',
                   'NRP needs 20%', 'mean CPU 0.74 cores'):
        assert needle in text, (needle, text)


def test_the_recorded_size_is_in_the_numbers_and_the_gate_and_hold_text_carry_them(monitor, sz):
    m = monitor
    t = task_with_ooms(created=1)
    stage = resized_stage(coordinator_sized=None, sizing_applied=applied(limit='1342Mi', request='1119Mi'))
    t['stages'] = [stage]
    t['attempts'] = [oom_attempt(stage='prod-s007', sig='oom@3Gi', detail='OOMKilled at memory limit 3Gi (limit from the pod)')]
    with patch.object(sz, 'read_sizing_record', return_value=record(ROWS)), patch.object(sz, 'registry_doc', return_value=one_pod_doc(mem='4Gi')):
        ok, text = sz.gate_core(t, stage, ledger())
    assert not ok and text.startswith('HELD: ') and 'infeasible; redesign before fan-out' in text
    for needle in ('sized memory request', 'floor from', 'OOM floor', 'killed limit 3Gi', 'recorded size 1119Mi / 1342Mi', 'post-ramp mean'):
        assert needle in text, (needle, text)
