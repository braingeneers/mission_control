"""NRP pod-sizing rollout (docs/nrp-sizing-rollout.md): formula, rounding, verdicts, gate, waves, ledger caps,
no-op refusal, OOM floor, second-window stop, breaker, drift, record builder and the measuring sampler. Offline."""
import importlib
import importlib.util
import json
import math
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from test_escalation_costs import monitor, task  # noqa: F401  (fixtures)

MIB, GIB = 2**20, 2**30
DIGEST = 'sha256:' + 'a' * 64
CODE = 'b' * 64


def mod(monitor, name):
    owned = monitor._modules
    if name in owned:
        return owned[name]
    return importlib.import_module(owned['sizing'].__package__ + '.' + name)


@pytest.fixture
def sz(monitor):
    return mod(monitor, 'sizing')


def ledger(**kw):
    base = dict(jobs=1, pods=1, running=50, starting=0, nrp=[], lab=[], missing=0, measured=50)
    base.update(kw)
    return base


# ---- B2 formula and rounding ------------------------------------------------------------------------------------

def test_limit_is_the_larger_of_115_percent_and_300_mib(sz):
    small, _ = sz.measured_resources(1000 * MIB, 900 * MIB, 1.0, 10)
    assert small['limits']['memory'] == '1300Mi'                       # 1000 + 300 beats 1150
    large, _ = sz.measured_resources(10000 * MIB, 9000 * MIB, 1.0, 10)
    assert large['limits']['memory'] == '11500Mi'                      # 1.15 x beats +300


def test_request_is_limit_over_1_2_and_rounding_never_exceeds_the_ratio(sz):
    for peak in list(range(1, 4000, 37)) + [10**6, 123456]:
        res, _ = sz.measured_resources(peak * MIB + 12345, peak * MIB, 1.0, 10)
        limit, request = (int(res[k]['memory'][:-2]) for k in ('limits', 'requests'))
        assert limit * MIB >= max(1.15 * (peak * MIB + 12345), peak * MIB + 12345 + 300 * MIB) - MIB
        assert limit / request <= 1.2 + 1e-12
        assert request == math.ceil(limit / 1.2)


def test_request_equals_limit_from_100_pods(sz):
    res, _ = sz.measured_resources(2000 * MIB, 1800 * MIB, 2.0, 100)
    assert res['requests'] == res['limits']
    res, _ = sz.measured_resources(2000 * MIB, 1800 * MIB, 2.0, 99)
    assert res['requests'] != res['limits']


def test_cpu_request_is_measured_mean_with_a_floor_and_limit_within_1_2(sz):
    assert sz.measured_resources(GIB, GIB / 2, 0.01, 1)[0]['requests']['cpu'] == '100m'
    res, _ = sz.measured_resources(GIB, GIB / 2, 1.5, 1)
    assert (res['requests']['cpu'], res['limits']['cpu']) == ('1500m', '1800m')


def test_oom_floor_is_a_minimum(sz):
    res, _ = sz.measured_resources(1000 * MIB, 900 * MIB, 1.0, 1, oom_floor=8 * GIB)
    assert int(res['limits']['memory'][:-2]) == 8192


@pytest.mark.parametrize('args', [(0, 1, 1), (1e9, 0, 1), (1e9, 2e9, 1), (1e9, 1e8, float('nan')), (float('inf'), 1, 1)])
def test_unusable_measurements_hold_instead_of_sizing(sz, args):
    with pytest.raises(sz.SizingHold):
        sz.measured_resources(*args, 1)


# ---- B3 feasibility verdict -------------------------------------------------------------------------------------

@pytest.mark.parametrize('mean_mib,fleet,verdict', [
    (440, 10, 'pass'), (430, 10, 'lab-infeasible'), (220, 10, 'lab-infeasible'), (200, 10, 'NRP-infeasible'),
    (530, 100, 'pass'), (510, 100, 'lab-infeasible'), (265, 100, 'lab-infeasible'), (250, 100, 'NRP-infeasible'),
    (250, 99, 'lab-infeasible'),
])
def test_verdict_from_lowest_mean_against_the_real_request(sz, mean_mib, fleet, verdict):
    # peak 1000 MiB gives limit 1300 MiB; request 1084 MiB (below 100 pods) or 1300 MiB (equal sizing)
    assert sz.measured_resources(1000 * MIB, mean_mib * MIB, 1.0, fleet)[1] == verdict


def test_verdict_matches_the_spec_peak_to_mean_ratios(sz):
    """~2.6x below 100 pods, ~2.2x at 100+ (lab); NRP's 20% is ~5.2x / ~4.3x at the same formula."""
    peak = 10000 * MIB
    assert sz.measured_resources(peak, peak / 2.5, 1, 10)[1] == 'pass'
    assert sz.measured_resources(peak, peak / 2.7, 1, 10)[1] == 'lab-infeasible'
    assert sz.measured_resources(peak, peak / 2.1, 1, 100)[1] == 'pass'
    assert sz.measured_resources(peak, peak / 2.3, 1, 100)[1] == 'lab-infeasible'
    assert sz.measured_resources(peak, peak / 4.0, 1, 100)[1] == 'lab-infeasible'
    assert sz.measured_resources(peak, peak / 4.6, 1, 100)[1] == 'NRP-infeasible'
    assert sz.measured_resources(peak, peak / 5.3, 1, 10)[1] == 'NRP-infeasible'


# ---- C3 phases --------------------------------------------------------------------------------------------------

def sample(**kw):
    row = dict(version=1, container='worker', input='a', input_role='heavy', exit_code=0, peak_anon_shmem_bytes=GIB,
               lowest_10m_anon_shmem_bytes=int(.8 * GIB), mean_cpu_cores=1.0, runtime_seconds=3000,
               phases_seconds={'download': 60, 'compute': 2800, 'upload': 60}, gpu_percent=80, memory_limit_bytes=4 * GIB)
    row.update(kw)
    return row


def test_gpu_download_and_upload_must_stay_within_five_minutes_or_ten_percent(sz):
    sz.phase_verdict(sample(phases_seconds={'download': 300, 'compute': 2000, 'upload': 0}), gpu=True)
    with pytest.raises(sz.SizingHold, match='download'):
        sz.phase_verdict(sample(runtime_seconds=1000, phases_seconds={'download': 301, 'compute': 600, 'upload': 0}), gpu=True)
    sz.phase_verdict(sample(runtime_seconds=10000, phases_seconds={'download': 1000, 'compute': 8000, 'upload': 0}), gpu=True)
    with pytest.raises(sz.SizingHold, match='upload'):
        sz.phase_verdict(sample(runtime_seconds=3000, phases_seconds={'download': 0, 'compute': 2000, 'upload': 400}), gpu=True)


def test_gpu_below_the_floor_or_missing_phases_hold(sz):
    with pytest.raises(sz.SizingHold, match='40%'):
        sz.phase_verdict(sample(gpu_percent=10), gpu=True)
    with pytest.raises(sz.SizingHold, match='required'):
        sz.phase_verdict(sample(phases_seconds={'compute': 5}), gpu=False)


def test_a_long_low_memory_phase_on_cpu_holds(sz):
    row = sample(phases_seconds={'download': 0, 'compute': 100, 'upload': 0, 'low_memory': 900})
    with pytest.raises(sz.SizingHold, match='low_memory'):
        sz.phase_verdict(row, gpu=False)


# ---- B2 OOM floor and supersession ------------------------------------------------------------------------------

IDENT = {'stage': 'full', 'commit': 'c' * 64, 'images': {'worker': DIGEST}, 'input_tier': 't', 'process_count': 1}


def test_recorded_oom_limits_stay_a_minimum_until_a_lower_measured_run_supersedes(sz):
    stage = {'id': 'full', 'oom_sizing': {'worker': {'limit_bytes': 8 * GIB, 'identity': dict(IDENT, commit='d' * 64)}}}
    low = [sample(memory_limit_bytes=2 * GIB)]
    assert sz.oom_floor({}, stage, 'worker', IDENT, low, single=True) == 0                     # new commit, lower good run
    assert sz.oom_floor({}, stage, 'worker', dict(IDENT, commit='d' * 64), low, single=True) == 8 * GIB   # same commit
    assert sz.oom_floor({}, stage, 'worker', IDENT, [sample(memory_limit_bytes=9 * GIB)], single=True) == 8 * GIB
    assert sz.oom_floor({}, stage, 'worker', IDENT, low, single=False) == 8 * GIB              # unattributed: stays
    task_ = {'attempts': [{'stage': 'full', 'sig': 'oom@12Gi'}]}
    assert sz.oom_floor(task_, {'id': 'full'}, 'worker', IDENT, low, single=True) == 12 * GIB


# ---- D6 exemption and D3 ledger caps ----------------------------------------------------------------------------

def pod_spec(cpu='1', mem='2000000000', init=None, gpu=False):
    res = {'requests': {'cpu': cpu, 'memory': mem}, 'limits': {'cpu': cpu, 'memory': mem}}
    if gpu:
        res['limits']['nvidia.com/gpu'] = '1'
        res['requests']['nvidia.com/gpu'] = '1'
    spec = {'containers': [{'name': 'worker', 'resources': res}]}
    if init:
        spec['initContainers'] = [{'name': 'init', 'resources': {'requests': init, 'limits': init}}]
    return spec


@pytest.mark.parametrize('kw,expected', [
    ({}, True), ({'mem': '2000000001'}, False), ({'mem': '2Gi'}, False), ({'cpu': '1100m'}, False),
    ({'gpu': True, 'cpu': '100m', 'mem': '1Gi'}, False),
    ({'init': {'cpu': '2', 'memory': '1Gi'}}, False), ({'init': {'cpu': '1', 'memory': '1000000000'}}, True),
])
def test_exempt_threshold_is_decimal_bytes_and_re_tested(sz, kw, expected):
    assert sz.pod_exempt(pod_spec(**kw)) is expected


def test_nrp_offender_cap_blocks_all_new_submits_at_two(sz):
    assert sz.ledger_hold(ledger(nrp=[{'pod': 'a'}]), False, False, 400) == ''
    assert 'two NRP' in sz.ledger_hold(ledger(nrp=[{'pod': 'a'}, {'pod': 'b'}]), False, True, 400)
    assert 'two NRP' in sz.ledger_hold(ledger(nrp=[{'pod': 'a'}, {'pod': 'b'}]), True, False, 400)


def test_lab_only_cap_is_ten_percent_of_running_with_a_floor_of_five_and_blocks_only_fanouts(sz):
    big = ledger(running=100, lab=['p'] * 10)
    assert sz.ledger_hold(big, True, False, 400) == ''
    assert 'lab-only' in sz.ledger_hold(ledger(running=100, lab=['p'] * 11), True, False, 400)
    assert sz.ledger_hold(ledger(running=20, lab=['p'] * 5), True, False, 400) == ''
    assert 'lab-only' in sz.ledger_hold(ledger(running=20, lab=['p'] * 6), True, False, 400)
    assert sz.ledger_hold(ledger(running=20, lab=['p'] * 60), False, False, 400) == ''        # nothing is deleted or held


def test_ledger_caps_on_jobs_ramp_up_and_missing_data(sz):
    assert '400 unfinished' in sz.ledger_hold(ledger(jobs=400), False, True, 400)
    assert sz.ledger_hold(ledger(jobs=399), False, True, 400) == ''
    assert 'three non-exempt' in sz.ledger_hold(ledger(starting=3), True, False, 400)
    assert sz.ledger_hold(ledger(starting=3), True, True, 400) == ''                            # exempt pods skip the ramp cap
    assert sz.ledger_hold(ledger(starting=3), False, False, 400) == ''                          # an ordinary single pod is not waved
    assert 'three non-exempt' in sz.ledger_hold(ledger(starting=3), False, False, 400, ramped=True)    # canaries are
    assert 'unavailable' in sz.ledger_hold(None, True, True, 400)
    assert sz.ledger_hold(None, False, True, 400) == ''
    assert 'missing' in sz.ledger_hold(ledger(missing=2), True, True, 400)                      # D7: block fan-outs
    assert sz.ledger_hold(ledger(missing=2), False, True, 400) == ''                            # never a new stop either


# ---- C4 waves ---------------------------------------------------------------------------------------------------

def test_first_wave_is_ten_and_at_most_three_non_exempt_ramp_at_once(sz):
    assert sz.first_wave(400, True, 0) == 10
    assert sz.first_wave(400, False, 0) == 3
    assert sz.first_wave(400, False, 2) == 1
    assert sz.first_wave(2, False, 0) == 2
    assert sz.first_wave(5, True, 3) == 5


def test_waves_are_staggered_gated_and_bounded(sz):
    wave = {'requested': 400, 'current': 3, 'stepped': 1000, 'exempt': False}
    assert sz.next_wave(wave, ledger(), False, 1030) is None                                    # staggered 60 s
    assert sz.next_wave(wave, ledger(), False, 1061) == 6
    assert sz.next_wave(wave, ledger(starting=2), False, 1061) == 4                             # only free ramp slots
    assert sz.next_wave(wave, ledger(starting=3), False, 1061) is None
    assert sz.next_wave(wave, ledger(nrp=[{'pod': 'a'}, {'pod': 'b'}]), False, 1061) is None
    assert sz.next_wave(wave, None, False, 1061) is None                                        # no data: no new pods
    assert sz.next_wave(wave, ledger(missing=1), False, 1061) is None
    first_full = {'requested': 400, 'current': 10, 'stepped': 1000, 'exempt': True}
    assert sz.next_wave(first_full, ledger(), True, 1200) is None                               # first wave not past ramp-up
    assert sz.next_wave(first_full, ledger(starting=1), True, 2000) is None
    assert sz.next_wave(first_full, ledger(nrp=[{'pod': 'a'}]), True, 2000) is None
    assert sz.next_wave(first_full, ledger(running=20, lab=['p'] * 6), True, 2000) is None
    assert sz.next_wave(first_full, ledger(), True, 2000) == 20
    opened = dict(first_full, rest=True, current=20, stepped=1990)
    assert sz.next_wave(opened, ledger(), True, 2050) == 30                                     # sub-waves stagger, no re-gate
    assert sz.next_wave(dict(opened, current=395), ledger(), True, 2050) == 400
    assert sz.next_wave(dict(opened, current=400), ledger(), True, 2050) is None


def test_advance_waves_patches_parallelism_with_kubectl_and_records_it(monitor, sz):
    t = task(monitor)
    monitor.task_txn(t['name'], lambda v: v['stages'][0].update(
        state='running', wave={'requested': 400, 'current': 3, 'stepped': 0, 'exempt': False}))
    calls = []
    fake = lambda *a, **k: calls.append(a) or SimpleNamespace(returncode=0, stdout='', stderr='')
    with patch.object(sz, 'account_ledger', return_value=ledger()), patch.object(mod(monitor, 'cluster'), 'kubectl', fake), \
            patch.object(mod(monitor, 'state'), 'now', return_value=1000.0):
        sz.advance_waves(SimpleNamespace(dry_run=False), None)
        sz.advance_waves(SimpleNamespace(dry_run=True), None)
    assert len(calls) == 1 and calls[0][2:5] == ('patch', 'job', 'work-17')
    assert json.loads(calls[0][-1]) == {'spec': {'parallelism': 6}}
    assert monitor.task_load(t['name'])['stages'][0]['wave']['current'] == 6


# ---- C1/C2 record, gate -----------------------------------------------------------------------------------------

def prod_doc(parallelism=20, storage=True, cpu='1', mem='4Gi', env=True):
    res = {'requests': {'cpu': cpu, 'memory': mem}, 'limits': {'cpu': cpu, 'memory': mem}}
    if storage:
        res['requests']['ephemeral-storage'] = '10Gi'
        res['limits']['ephemeral-storage'] = '10Gi'
    c = {'name': 'worker', 'image': 'img@' + DIGEST, 'resources': res}
    if env:
        c['env'] = [{'name': 'NRP_CODE_SHA256', 'value': CODE}]
    return {'kind': 'Job', 'metadata': {'name': 'work-17'}, 'spec': {'parallelism': parallelism, 'completions': parallelism, 'template': {'spec': {'containers': [c]}}}}


def good_record(**over):
    rows = [sample(input='h1', input_role='heavy', peak_anon_shmem_bytes=3 * GIB, lowest_10m_anon_shmem_bytes=2 * GIB),
            sample(input='h2', input_role='heavy', peak_anon_shmem_bytes=int(2.6 * GIB), lowest_10m_anon_shmem_bytes=int(1.9 * GIB)),
            sample(input='t', input_role='typical', peak_anon_shmem_bytes=int(2.4 * GIB), lowest_10m_anon_shmem_bytes=int(1.6 * GIB))]
    rec = {'version': 1, 'identity': dict(IDENT, commit=CODE), 'samples': rows}
    rec.update(over)
    return rec


def stage_():
    return {'id': 'full', 'sizing': {'canary': 'probe', 'record': 's3://b/rec.json', 'input_tier': 't', 'process_count': 1}}


def test_a_passing_record_sets_limit_request_and_cpu_from_the_measured_peak(sz):
    doc = prod_doc()
    out = sz.apply_sizing_record({}, stage_(), doc, good_record(), 21)
    res = doc['spec']['template']['spec']['containers'][0]['resources']
    assert res['limits']['memory'] == '3533Mi' and res['requests']['memory'] == '2945Mi'       # 3 GiB x 1.15, / 1.2
    assert res['requests']['cpu'] == '1000m' and res['limits']['cpu'] == '1200m'
    assert out['verdict'] == 'pass' and out['means']['worker'] == int(1.6 * GIB)


def test_an_infeasible_record_is_refused_and_cannot_be_waived(sz):
    rec = good_record()
    rec['samples'][2]['lowest_10m_anon_shmem_bytes'] = int(.3 * GIB)          # 3 GiB peak vs 0.3 GiB mean: 10x
    with pytest.raises(sz.SizingHold, match='infeasible; redesign before fan-out'):
        sz.apply_sizing_record({}, stage_(), prod_doc(), rec, 21)
    stage = dict(stage_(), waiver=True, run_anyway=True, coordinator_sized=1)
    with pytest.raises(sz.SizingHold, match='redesign'):
        sz.apply_sizing_record({}, stage, prod_doc(), rec, 21)


def test_a_record_needs_two_heavy_and_one_typical_input_and_ephemeral_storage(sz):
    rec = good_record()
    rec['samples'][1]['input_role'] = 'typical'
    with pytest.raises(sz.SizingHold, match='two heavy inputs and one typical'):
        sz.apply_sizing_record({}, stage_(), prod_doc(), rec, 21)
    with pytest.raises(sz.SizingHold, match='ephemeral-storage'):
        sz.apply_sizing_record({}, stage_(), prod_doc(storage=False), good_record(), 21)
    rec = good_record()
    del rec['samples'][0]['mean_cpu_cores']
    with pytest.raises(sz.SizingHold, match='measurements'):
        sz.apply_sizing_record({}, stage_(), prod_doc(), rec, 21)


def test_from_100_pods_request_equals_limit_including_ephemeral_storage(sz):
    doc = prod_doc(parallelism=150)
    doc['spec']['template']['spec']['containers'][0]['resources']['requests']['ephemeral-storage'] = '9Gi'
    sz.apply_sizing_record({}, stage_(), doc, good_record(), 150)
    res = doc['spec']['template']['spec']['containers'][0]['resources']
    assert res['requests'] == res['limits']


def test_fanout_without_a_record_is_refused_and_a_single_pod_is_not(sz, monitor):
    t = task(monitor)
    stage = {'id': 'full', 'state': 'pending'}
    with pytest.raises(sz.SizingHold, match='measuring Job'):
        sz.prepare_submission(t, stage, prod_doc(), ledger())
    out = sz.prepare_submission(t, stage, prod_doc(parallelism=1), ledger())
    assert out == {'sizing': None, 'wave': None}


def test_the_gate_spares_tasks_registered_before_the_rollout(sz, monitor):
    t = task(monitor)                                                          # created=1
    with patch.object(sz, 'config_gate_since', return_value=100):
        out = sz.prepare_submission(t, {'id': 'full'}, prod_doc(parallelism=50, env=False), ledger())
    assert out == {'sizing': None, 'wave': None}                              # registered before the rollout: as registered
    with pytest.raises(sz.SizingHold, match='two NRP'):                       # but the account caps still apply
        with patch.object(sz, 'config_gate_since', return_value=100):
            sz.prepare_submission(t, {'id': 'full'}, prod_doc(parallelism=50, env=False), ledger(nrp=[{'pod': 'a'}, {'pod': 'b'}]))
    with patch.object(sz, 'config_gate_since', return_value=0.5), pytest.raises(sz.SizingHold):
        sz.prepare_submission(t, {'id': 'full'}, prod_doc(parallelism=50), ledger())


def test_a_valid_record_flows_through_prepare_submission_with_waves(sz, monitor):
    t = task(monitor)
    stage = stage_()
    doc = prod_doc(parallelism=40)
    with patch.object(sz, 'read_sizing_record', return_value=good_record()):
        out = sz.prepare_submission(t, stage, doc, ledger())
    assert out['sizing']['verdict'] == 'pass'
    assert doc['spec']['parallelism'] == 3 and out['wave'] == {'requested': 40, 'current': 3, 'stepped': 0, 'exempt': False}
    with patch.object(sz, 'read_sizing_record', return_value=good_record()), \
            pytest.raises(sz.SizingHold, match='two NRP'):
        sz.prepare_submission(t, stage, prod_doc(parallelism=40), ledger(nrp=[{'pod': 'a'}, {'pod': 'b'}]))


def test_the_dry_run_command_reports_a_hold_without_changing_state(sz, monitor, capsys):
    t = task(monitor)
    manifest = Path(t['stages'][0]['manifest'])
    manifest.write_text(json.dumps(prod_doc(parallelism=30)))
    before = json.dumps(monitor.task_load(t['name']), sort_keys=True)
    with patch.object(sz, 'account_ledger', return_value=ledger()):
        assert sz.cmd_sizing_gate(SimpleNamespace(name=t['name'], stage='a')) == 1
    assert capsys.readouterr().out.startswith('HELD:')
    assert json.dumps(monitor.task_load(t['name']), sort_keys=True) == before


def test_the_record_is_built_from_the_measuring_jobs_own_markers(sz, monitor):
    t = task(monitor)
    stage = stage_()
    doc = prod_doc()
    rows = good_record()['samples']
    markers = [{'nrp_sizing': rows[:2]}, {'nrp_sizing': rows[2]}, {'other': 1}, None]
    rec = sz.build_sizing_record(t, stage, doc, markers)
    assert rec['samples'] == rows and rec['identity'] == dict(IDENT, commit=CODE)
    with pytest.raises(sz.SizingHold, match='no NRP_SIZING'):
        sz.build_sizing_record(t, stage, doc, [{'x': 1}])
    with pytest.raises(sz.SizingHold, match='pinned images'):
        sz.build_sizing_record(t, stage, prod_doc(env=False), markers)


# ---- D1 no-op restarts, D4 second window, D5 --------------------------------------------------------------------

def test_a_restart_needs_a_size_at_least_twenty_percent_different(monitor):
    util = mod(monitor, 'util')
    live = {'worker': {'requests': {'memory': '10Gi', 'cpu': '2'}, 'limits': {'memory': '10Gi', 'cpu': '2'}}}
    same = {'worker': {'requests': {'memory': '10Gi'}, 'limits': {'memory': '10Gi'}}}
    near = {'worker': {'requests': {'memory': '11Gi'}, 'limits': {'memory': '11Gi'}}}
    far = {'worker': {'requests': {'memory': '8Gi'}, 'limits': {'memory': '8Gi'}}}
    assert not util.restart_changes_size(live, same)
    assert not util.restart_changes_size(live, near)
    assert util.restart_changes_size(live, far)
    assert util.restart_changes_size(live, {'worker': {'requests': {'cpu': '1'}, 'limits': {}}})


def test_a_second_ten_minute_window_is_needed_and_overlaps_do_not_count_twice(monitor):
    util = mod(monitor, 'util')
    first = util.shadow_window({}, True, 1000, 600)
    assert first == {'first': 1000, 'last': 1000, 'ready': False}
    assert util.shadow_window(first, True, 1300, 600)['ready'] is False        # same window re-observed
    assert util.shadow_window(first, True, 1600, 600)['ready'] is True
    assert util.shadow_window(first, True, 2000, 600) == {'first': 2000, 'last': 2000, 'ready': False}   # gap: starts over
    assert util.shadow_window(first, False, 1600, 600) == {}                   # back in band resets


NRP_LINE = 'LOW {} age 40m, 10m mean: cpu 0.10/2.00 (5%) [NRP violation] rule=nrp'


def test_shadow_logs_the_would_stop_next_to_the_live_decision_without_acting(monitor):
    util, state = mod(monitor, 'util'), mod(monitor, 'state')
    t = task(monitor)
    monitor.task_txn(t['name'], lambda v: v['stages'][0].update(state='running'))
    live = monitor.task_load(t['name'])
    deleted, clock = [], [1000.0]
    with patch.object(mod(monitor, 'sizing'), 'account_ledger', return_value=ledger()), \
            patch.object(mod(monitor, 'stage_jobs'), 'delete_stage_job', lambda *a, **k: deleted.append(a)), \
            patch.object(state, 'now', lambda: clock[0]):
        util.shadow_utilization(live, live['stages'][0], 'p1', NRP_LINE.format('p1'), 'NRP safety stop')
        clock[0] = 1600.0
        win = monitor.task_load(t['name'])['stages'][0]['sizing_windows']['p1']
        assert 'wake coordinator once' in win['proposed'] and win['live'] == 'NRP safety stop'
        live = monitor.task_load(t['name'])
        util.shadow_utilization(live, live['stages'][0], 'p1', NRP_LINE.format('p1'), 'NRP safety stop')
    win = monitor.task_load(t['name'])['stages'][0]['sizing_windows']['p1']
    assert win['proposed'] == 'stop after second ten-minute window'
    assert not deleted
    assert 'sizing-shadow' in Path(state.DIGEST).read_text()


def test_shadow_proposes_stopping_the_newest_offender_at_the_account_cap(monitor):
    util, state = mod(monitor, 'util'), mod(monitor, 'state')
    t = task(monitor)
    monitor.task_txn(t['name'], lambda v: v['stages'][0].update(state='running'))
    live = monitor.task_load(t['name'])
    two = ledger(nrp=[{'pod': 'old', 'created': '2026-12-01T00:00:00Z'}, {'pod': 'new', 'created': '2026-12-09T00:00:00Z'}])
    with patch.object(mod(monitor, 'sizing'), 'account_ledger', return_value=two):
        util.shadow_utilization(live, live['stages'][0], 'new', NRP_LINE.format('new'), 'NRP safety stop')
    assert monitor.task_load(t['name'])['stages'][0]['sizing_windows']['new']['proposed'] == 'stop newest offender'


def test_lab_floor_shadow_lets_a_nearly_finished_stage_finish_and_invalidates_on_a_repeat(monitor):
    util, state = mod(monitor, 'util'), mod(monitor, 'state')
    t = task(monitor)
    line = 'LOW {} age 90m, 10m mean: cpu 0.30/1.00 (30%) [lab 40% rule] rule=lab'
    monitor.task_txn(t['name'], lambda v: v['stages'][0].update(state='running', measured_runtime_seconds=5400 + 20 * 60,
                                                                  sizing_applied={'record': 'r'}))
    clock = [0.0]
    with patch.object(state, 'now', lambda: clock[0]):
        for clock[0] in (0.0, 600.0, 1200.0, 1800.0):
            cur = monitor.task_load(t['name'])
            util.shadow_utilization(cur, cur['stages'][0], 'p', line.format('p'), 'legacy utilization review')
    # ready after 30 min of lab flags; 20 min remain, so the record-size decision is "let finish"
    assert 'let finish within 30 minutes' in monitor.task_load(t['name'])['stages'][0]['sizing_windows']['p']['proposed']


# ---- D7 missing data and scheduled stops ------------------------------------------------------------------------

def scheduled(monitor, name='sample'):
    t = task(monitor, name)
    monitor.task_txn(name, lambda v: v['stages'][0].update(
        state='running', nrp_stop_observation={'deadline': 500.0, 'pod': 'p1', 'line': NRP_LINE.format('p1')}))
    return t


def test_a_scheduled_nrp_stop_keeps_its_deadline_through_a_metrics_outage(monitor):
    util, state, cluster = mod(monitor, 'util'), mod(monitor, 'state'), mod(monitor, 'cluster')
    scheduled(monitor)
    acted = []
    with patch.object(state, 'now', return_value=1000.0), patch.object(cluster, 'namespace_offenders', side_effect=RuntimeError('down')), \
            patch.object(util, 'utilization_band_action', lambda *a, **k: acted.append((a, k))):
        util.due_nrp_stops()
    assert acted and acted[0][1] == {'scheduled': True}


def test_a_scheduled_stop_is_released_when_the_pod_is_back_in_band_and_never_early(monitor):
    util, state, cluster = mod(monitor, 'util'), mod(monitor, 'state'), mod(monitor, 'cluster')
    scheduled(monitor)
    acted = []
    with patch.object(state, 'now', return_value=400.0), patch.object(cluster, 'namespace_offenders', return_value=[]), \
            patch.object(util, 'utilization_band_action', lambda *a, **k: acted.append(a)):
        util.due_nrp_stops()                                       # deadline not reached
    assert not acted and monitor.task_load('sample')['stages'][0].get('nrp_stop_observation')
    with patch.object(state, 'now', return_value=1000.0), patch.object(cluster, 'namespace_offenders', return_value=[]), \
            patch.object(util, 'utilization_band_action', lambda *a, **k: acted.append(a)):
        util.due_nrp_stops()                                       # readable data, in band: released, not deleted
    assert not acted and not monitor.task_load('sample')['stages'][0].get('nrp_stop_observation')


# ---- D8 breaker, D9 drift, D10 health, C5 stale ----------------------------------------------------------------

def test_circuit_breaker_trips_on_reflags_or_deletion_rate_and_stays_observe_only(monitor):
    sh = mod(monitor, 'sizing_health')
    rows = [{'kind': 'restart', 'replacement': f'r{i}'} for i in range(10)]
    assert sh.breaker_reason(rows, 10) == ''
    assert 'deletions' in sh.breaker_reason(rows + [{'kind': 'stop'}], 10)
    flagged = rows[:4] + [{'kind': 'reflag', 'replacement': f'r{i}'} for i in range(4)]
    assert '4/4' in sh.breaker_reason(flagged, 10)
    assert sh.breaker_reason(rows[:10] + [{'kind': 'reflag', 'replacement': 'r0'}, {'kind': 'reflag', 'replacement': 'r1'},
                                          {'kind': 'reflag', 'replacement': 'r2'}], 10) == ''    # 3/10 is not above 30%
    pushed = []
    with patch.object(sh.notify, 'push', lambda *a, **k: pushed.append(a)):
        for _ in range(11):
            sh.event('restart', replacement='x', noop=False)
        assert not sh.breaker_active()
        sh.check_breaker()
        sh.check_breaker()
    assert sh.breaker_active() and len(pushed) == 1                # one Slack DM


def test_policy_drift_alerts_once_per_change_and_checks_weekly(monitor):
    sh, state = mod(monitor, 'sizing_health'), mod(monitor, 'state')
    pushed = []
    prints = iter([{'policy': 'a', 'memory_rules': 'm'}, {'policy': 'a', 'memory_rules': 'm'}, {'policy': 'b', 'memory_rules': 'm'}])
    clock = [1.8e9]
    with patch.object(sh, 'policy_fingerprints', lambda: next(prints)), patch.object(sh.notify, 'push', lambda *a, **k: pushed.append(a)), \
            patch.object(state, 'now', lambda: clock[0]):
        sh.check_drift()
        clock[0] += 86400
        sh.check_drift()                                           # too soon: not even fetched
        clock[0] += 7 * 86400
        sh.check_drift()
        assert not pushed
        clock[0] += 8 * 86400
        sh.check_drift()
    assert len(pushed) == 1 and 'policy' in pushed[0][0]


def test_refusal_with_zero_ledger_offenders_checks_drift_and_is_counted(monitor):
    sh = mod(monitor, 'sizing_health')
    pushed = []
    with patch.object(sh.sizing, 'account_ledger', return_value=ledger()), patch.object(sh, 'policy_fingerprints',
            return_value={'policy': 'z', 'memory_rules': 'm'}), patch.object(sh.notify, 'push', lambda *a, **k: pushed.append(a)):
        sh.notify.write_json(sh.state.STATE / 'sizing-policy-drift.json', {'policy': 'a', 'memory_rules': 'm', 'checked': 1})
        sh.on_refusal('test', 'denied')
    assert [r['kind'] for r in sh.recent(1)] == ['refusal'] and pushed and 'policy' in pushed[0][0]


def test_weekly_health_lines_cover_the_d10_numbers(monitor):
    sh = mod(monitor, 'sizing_health')
    for kind, kw in (('sample', dict(nrp=2, lab=1, measured=10, running=10, missing=0)), ('restart', dict(noop=True)),
                     ('completed', dict(pods=4)), ('oom', dict(new_limit=True)), ('attempt-pod', dict(uid='u')),
                     ('fanout-record', dict(pods=3)), ('fanout-legacy', dict(pods=1)), ('refusal', {}), ('stop', dict(age_s=7200))):
        sh.event(kind, **kw)
    text = '\n'.join(sh.weekly_summary())
    for needle in ('NRP offender pod-minutes', 'peak simultaneous offenders 2', 'under the lab floor', 'OOMs per 100',
                   'recently set limit 1', 'no-op restarts 1', 'with a sizing record 75.0%', 'admission refusals 1', 'safety stops 2.0'):
        assert needle in text, needle


def test_a_record_goes_stale_when_fleet_p95_peaks_near_the_limit_or_the_median_mean_is_low(monitor):
    sh = mod(monitor, 'sizing_health')
    res = {'worker': {'requests': {'memory': '1000Mi'}, 'limits': {'memory': '1200Mi'}}}
    def rows(peak, mean, n=20):
        return [{'container': 'worker', 'exit_code': 0, 'peak_anon_shmem_bytes': peak * MIB, 'lowest_10m_anon_shmem_bytes': mean * MIB}] * n
    assert not sh.fleet_stale(rows(1000, 800), res)
    assert sh.fleet_stale(rows(1100, 800), res)                     # p95 peak > 0.9 x limit (1080)
    assert sh.fleet_stale(rows(1000, 400), res)                     # median mean < 0.5 x request
    ok = rows(900, 800, 19) + rows(1150, 800, 1)
    assert not sh.fleet_stale(ok, res)                              # one outlier is below p95


# ---- A1 / A2 ----------------------------------------------------------------------------------------------------

def test_the_job_cap_is_nrps_400_in_code_and_in_the_shared_policy(monitor):
    root = Path(__file__).resolve().parents[3]
    assert json.loads((root / 'nrp-cluster/references/utilization-policy.json').read_text())['max_concurrent_jobs'] == 400
    assert monitor.DEFAULT_MAX_JOBS == 400
    example = json.loads((Path(__file__).resolve().parents[1] / 'templates/utilization-policy.local.json.example').read_text())
    assert 'max_concurrent_jobs' not in example


# ---- B1 measuring sampler ---------------------------------------------------------------------------------------

def load_memory_peak():
    path = Path(__file__).resolve().parents[3] / 'nrp-cluster/references/memory_peak.py'
    spec = importlib.util.spec_from_file_location('memory_peak_under_test', path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class FakeChild:
    def __init__(self, polls):
        self.polls = polls

    def poll(self):
        self.polls -= 1
        return 0 if self.polls <= 0 else None

    def wait(self, timeout=None):
        return None


def test_sampler_reports_anon_plus_shmem_peak_cache_events_and_the_lowest_post_ramp_ten_minute_mean(tmp_path):
    mp = load_memory_peak()
    clock = [0.0]
    def monotonic():
        clock[0] += 1.0
        return clock[0]
    def stat_dict(path):
        if path.name == 'memory.stat':
            spike = clock[0] < 100
            return {'anon': (5 if spike else 1) * GIB, 'shmem': (1 if spike else 0) * GIB, 'file': 9 * GIB, 'workingset_refault_file': 7}
        if path.name == 'memory.events':
            return {'max': 2, 'oom': 0, 'oom_kill': 0, 'low': 9}
        return {'usage_usec': int(clock[0] * 1e6 * 1.5)}
    (tmp_path / 'memory.max').write_text('8589934592\n')
    args = SimpleNamespace(ramp_seconds=300, gpu=False, progress_json=None, container='worker', input='a', input_role='heavy')
    with patch.object(mp, 'cgroup_v2', return_value=tmp_path), patch.object(mp.time, 'monotonic', monotonic), \
            patch.object(mp, 'stat_dict', stat_dict), patch.object(mp.subprocess, 'Popen', lambda c: FakeChild(2000)), \
            patch.object(mp, 'measure', return_value={'bytes': 1}):
        code, row = mp.sample_workload(['x'], args)
    assert code == 0 and row['version'] == 1
    assert row['peak_anon_shmem_bytes'] == 6 * GIB                  # anon + shmem, shmem counted once
    assert row['file_cache_peak_bytes'] == 9 * GIB                  # file cache minus the shmem already counted (8 during the spike)
    assert row['lowest_10m_anon_shmem_bytes'] == GIB                # the early spike is inside the ramp window
    assert row['memory_events'] == {'max': 2, 'oom': 0, 'oom_kill': 0} and row['workingset_refault_file'] == 7
    assert row['memory_limit_bytes'] == 8 * GIB and 1.4 < row['mean_cpu_cores'] < 1.6


def test_sampler_has_no_ten_minute_mean_for_a_run_shorter_than_ramp_plus_ten_minutes(tmp_path):
    mp = load_memory_peak()
    clock = [0.0]
    def monotonic():
        clock[0] += 1.0
        return clock[0]
    args = SimpleNamespace(ramp_seconds=300, gpu=False, progress_json=None, container='w', input='a', input_role='typical')
    stats = lambda p: ({'anon': GIB, 'shmem': 0, 'file': 0, 'workingset_refault_file': 0} if p.name == 'memory.stat'
                       else {'max': 0, 'oom': 0, 'oom_kill': 0} if p.name == 'memory.events' else {'usage_usec': 0})
    (tmp_path / 'memory.max').write_text('max\n')
    with patch.object(mp, 'cgroup_v2', return_value=tmp_path), patch.object(mp.time, 'monotonic', monotonic), \
            patch.object(mp, 'stat_dict', stats), patch.object(mp.subprocess, 'Popen', lambda c: FakeChild(300)), \
            patch.object(mp, 'measure', return_value={'bytes': 1}):
        _, row = mp.sample_workload(['x'], args)
    assert row['lowest_10m_anon_shmem_bytes'] is None and row['memory_limit_bytes'] is None
    # such a record cannot size a fan-out: the gate demands a positive lowest mean
    assert not isinstance(row['lowest_10m_anon_shmem_bytes'], (int, float))


def test_main_emits_one_machine_readable_line_and_appends_the_row_to_the_done_marker(tmp_path, capsys):
    mp = load_memory_peak()
    marker = tmp_path / 'done.json'
    marker.write_text('{"ok": true}')
    row = {'version': 1, 'container': 'w'}
    with patch.object(mp, 'sample_workload', return_value=(0, row)), patch.object(mp, 'measure', return_value={'bytes': 5}), \
            patch('sys.argv', ['memory_peak.py', '--sizing', '--container', 'w', '--input', 'a', '--input-role', 'heavy',
                               '--done-json', str(marker), '--', 'true']):
        assert mp.main() == 0
    out = capsys.readouterr().out.splitlines()
    sizing_lines = [l for l in out if l.startswith('NRP_SIZING ')]
    assert len(sizing_lines) == 1 and json.loads(sizing_lines[0].split(' ', 1)[1]) == row
    assert json.loads(marker.read_text())['nrp_sizing'] == [row]
    with patch.object(mp, 'sample_workload', return_value=(0, dict(row, container='x'))), patch.object(mp, 'measure', return_value={'bytes': 5}), \
            patch('sys.argv', ['memory_peak.py', '--sizing', '--container', 'x', '--input', 'a', '--input-role', 'heavy',
                               '--done-json', str(marker), '--', 'true']):
        mp.main()
    assert [r['container'] for r in json.loads(marker.read_text())['nrp_sizing']] == ['w', 'x']


def test_production_pods_parse_into_sizing_rows(sz):
    line = 'NRP_SIZING ' + json.dumps({'version': 1, 'container': 'w'})
    assert sz.parse_sizing_lines('noise\n' + line + '\nNRP_SIZING {bad\nNRP_SIZING {"version": 2}') == [{'version': 1, 'container': 'w'}]


# ---- D2 bounded OOM raises on record-sized stages ---------------------------------------------------------------

def record_sized(tmp_path, mean):
    doc = {'kind': 'Job', 'metadata': {'name': 'work'}, 'spec': {'template': {'spec': {'containers': [{'name': 'worker', 'image': 'w',
           'resources': {'requests': {'memory': '1Gi', 'cpu': '1'}, 'limits': {'memory': '1Gi', 'cpu': '1'}}}]}}}}
    path = tmp_path / 'a.json'
    path.write_text(json.dumps(doc))
    return {'id': 'a', 'job': 'work', 'manifest': str(path), 'sizing_applied': {
        'resources': {'worker': {'requests': {'memory': '3000Mi'}, 'limits': {'memory': '3600Mi'}}}, 'means': {'worker': mean}}}


def tier0(monitor, s, led):
    with patch.object(monitor, 'job_pods', return_value=[]), patch.object(monitor, 'saved_memory_peak', return_value=3.5 * GIB), \
            patch.object(monitor, 'thanos_peak_mem', return_value=3.5 * GIB), patch.object(monitor, 'util_policy', return_value={}), \
            patch.object(mod(monitor, 'sizing'), 'account_ledger', return_value=led):
        return monitor.tier0_oom({'name': 't', 'namespace': 'test'}, s, {'sig': 'oom@3600Mi'})


def test_a_raise_on_a_record_sized_stage_starts_from_the_applied_limit_and_keeps_the_band(monitor, tmp_path):
    result = tier0(monitor, record_sized(tmp_path, 2 * GIB), ledger())
    assert result is not None
    new_limit = monitor.mem_bytes(result[2]['memory'])
    assert new_limit > 3600 * MIB
    s = record_sized(tmp_path, 2 * GIB)
    assert tier0(monitor, s, ledger()) is not None


def test_a_raise_that_would_leave_rss_under_20_percent_is_not_applied_so_it_escalates_as_spiky(monitor, tmp_path):
    assert tier0(monitor, record_sized(tmp_path, .1 * GIB), ledger()) is None


def test_no_raise_on_a_record_sized_stage_without_account_data(monitor, tmp_path):
    assert tier0(monitor, record_sized(tmp_path, 2 * GIB), None) is None
    assert tier0(monitor, record_sized(tmp_path, 2 * GIB), ledger(missing=1)) is None


# ---- submit path: gate, hold and waves end to end ---------------------------------------------------------------

def test_the_submit_path_refuses_a_fanout_without_a_record_and_never_applies_it(monitor):
    from test_blocked_submit import Blocked
    sizing = mod(monitor, 'sizing')
    with Blocked(monitor) as b:
        b.blocked = False
        Path(b.t['stages'][0]['manifest']).write_text(json.dumps(prod_doc(parallelism=20)))
        with patch.object(sizing, 'account_ledger', return_value=ledger()):
            ok, msg = b.submit()
    assert not ok and msg.startswith('SIZING HOLD:') and b.applies == 0
    assert b.t['stages'][0]['state'] == 'pending'


def test_the_submit_path_lets_a_grandfathered_fanout_through_unchanged(monitor):
    from test_blocked_submit import Blocked
    sizing = mod(monitor, 'sizing')
    with Blocked(monitor) as b:
        b.blocked = False
        Path(b.t['stages'][0]['manifest']).write_text(json.dumps(prod_doc(parallelism=20, env=False)))
        with patch.object(sizing, 'account_ledger', return_value=ledger()), patch.object(sizing, 'config_gate_since', return_value=100):
            ok, msg = b.submit()
    assert ok and b.applies == 1
    stage = b.t['stages'][0]
    assert stage['state'] == 'running' and 'wave' not in stage and 'sizing_applied' not in stage


# ---- account ledger (nrp-util-check --sizing-ledger) ------------------------------------------------------------

def load_util_check():
    from importlib import machinery
    path = Path(__file__).resolve().parents[1] / 'nrp-util-check'
    loader = machinery.SourceFileLoader('nrp_util_check_ledger_test', str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


def k8s_pod(name, user=None, job=None, phase='Running', cpu='2', mem='4Gi', started='2026-12-10T00:00:00Z', deleting=False):
    meta = {'name': name, 'uid': 'u-' + name, 'creationTimestamp': started, 'annotations': {'nrp.ai/username': user} if user else {}}
    if job:
        meta['ownerReferences'] = [{'kind': 'Job', 'name': job, 'uid': 'ju-' + job}]
    if deleting:
        meta['deletionTimestamp'] = started
    return {'kind': 'Pod', 'metadata': meta, 'status': {'phase': phase, 'startTime': started},
            'spec': {'containers': [{'resources': {'requests': {'cpu': cpu, 'memory': mem}}}]}}


def k8s_job(name, user=None, done=False):
    return {'kind': 'Job', 'metadata': {'name': name, 'uid': 'ju-' + name, 'annotations': {'nrp.ai/username': user} if user else {}},
            'status': {'conditions': [{'type': 'Complete', 'status': 'True'}] if done else []}}


def test_account_snapshot_counts_offenders_by_username_including_job_inherited_identity_and_workflow_pods():
    uc = load_util_check()
    uc.USER = 'me'
    items = [k8s_job('j1', 'me'), k8s_job('j2', 'me', done=True), k8s_job('other', 'someone'),
             k8s_pod('mine-low', 'me', 'j1'), k8s_pod('mine-ok', 'me', 'j1'), k8s_pod('inherited', None, 'j1'),
             k8s_pod('theirs', 'someone', 'other'), k8s_pod('workflows-driver'), k8s_pod('nf-task-1', None),
             k8s_pod('gone', 'me', 'j1', deleting=True), k8s_pod('done-pod', 'me', 'j2', phase='Succeeded'),
             k8s_pod('new-big', 'me', 'j1', started='2999-01-01T00:00:00Z', mem='8Gi'),
             k8s_pod('new-small', 'me', 'j1', started='2999-01-01T00:00:00Z', cpu='1', mem='2000000000')]
    meas = lambda cpu, rss: {'req': {'cpu': 2, 'memory': 4 * GIB}, 'cpu': cpu, 'rss': rss, 'mem': rss, 'gpus': []}
    fake = {'mine-low': meas(.1, .1 * GIB), 'mine-ok': meas(1.5, 3 * GIB), 'inherited': meas(1.5, 1 * GIB)}
    with patch.object(uc, 'q', lambda argv: json.dumps({'items': items})), patch.object(uc, 'metrics', lambda ns, names, w: {n: fake[n] for n in names if n in fake}):
        snap = uc.account_snapshot('braingeneers')
    assert [o['pod'] for o in snap['nrp']] == ['mine-low']
    assert snap['lab'] == ['inherited']                              # inside NRP's bands but under the 40% lab floor
    assert snap['jobs'] == 1 and snap['running'] == 5
    assert snap['missing'] == 2                                       # unannotated workflows-/nf- pods: ownership unknown
    assert snap['measured'] == 3 and snap['starting'] == 1            # only the new non-exempt pod is ramping


def test_kube_quantities_cover_milli_memory_exponents_and_binary_suffixes():
    uc = load_util_check()
    assert uc.kube_quantity('250m') == .25 and uc.kube_quantity('2') == 2
    assert uc.kube_quantity('7086696038400m') == pytest.approx(7086696038.4)         # Kubernetes' canonical form of a fractional byte count
    assert uc.kube_quantity('4Gi') == 4 * GIB and uc.kube_quantity('2G') == 2e9 and uc.kube_quantity('1e3') == 1000
    for bad in ('', 'abc', '1 Gi', None):
        with pytest.raises(ValueError):
            uc.kube_quantity(bad)


def test_policy_fetch_identifies_as_a_generic_monitor_because_nrp_ai_refuses_the_default_client(monitor):
    sh = mod(monitor, 'sizing_health')
    seen = []
    class Response:
        def __enter__(self): return self
        def __exit__(self, *a): return False
    with patch.object(sh.urllib.request, 'urlopen', lambda req, timeout: seen.append(req) or Response()):
        sh.fetch('https://example.invalid/x')
    assert seen[0].get_header('User-agent') == 'nrp-monitor-policy-check/1.0'
