"""Problem 14 (second tester, hschweig-nup-p3-waveforms) and problem 15 (hschweig-s21-canary-v2/canary-trained):
preview manifest paths, ramp warnings, and the short-run canary that could not produce a record at the default ramp."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from test_escalation_costs import monitor, task  # noqa: F401  (fixtures)
from test_sizing_exemption_and_one_rule import prod_doc, record  # noqa: F401
from test_sizing_rollout import GIB, FakeChild, load_memory_peak, mod, stage_  # noqa: F401


@pytest.fixture
def sz(monitor):
    return mod(monitor, 'sizing')


def manifest_with(tmp_path, command, name='job.yaml'):
    doc = prod_doc(parallelism=1)
    doc['spec']['template']['spec']['containers'][0]['command'] = command
    path = tmp_path / name
    path.write_text(yaml.safe_dump(doc))
    return path


# ---- 1. preview manifest paths ----------------------------------------------------------------------------------

def test_a_relative_manifest_in_a_stage_json_resolves_beside_the_json_not_the_cwd(sz, tmp_path, monkeypatch):
    folder = tmp_path / 'task'
    folder.mkdir()
    manifest_with(folder, ['python', '-c', '1'])
    (folder / 'TASK.json').write_text(json.dumps({'name': 'new', 'stages': [{'id': 'p', 'manifest': 'job.yaml'}]}))
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    drafts, _, err = sz.draft_stages(SimpleNamespace(stage_json=[str(folder / 'TASK.json')], stage=None, manifest=None))
    assert err is None and drafts[0]['manifest'] == str(folder.resolve() / 'job.yaml')


def test_a_missing_manifest_prints_an_explicit_error_and_a_distinct_exit_code(sz, tmp_path, monkeypatch, capsys):
    (tmp_path / 'draft.json').write_text(json.dumps({'id': 'p', 'manifest': 'nope.yaml', 'sizing': {}}))
    for command in (sz.cmd_sizing_gate, sz.cmd_sizing_identity):
        code = command(SimpleNamespace(name='brand-new', stage=None, stage_json=str(tmp_path / 'draft.json'), manifest=None))
        out = capsys.readouterr().out
        assert code == sz.MANIFEST_NOT_FOUND_EXIT == 3
        assert out.startswith('ERROR: manifest not found: ') and out.strip().endswith('nope.yaml')
        assert 'HELD' not in out and 'Errno' not in out


def test_a_registered_stage_whose_manifest_vanished_is_not_reported_as_held_errno(sz):
    ok, text = sz.gate_core({'stages': []}, {'id': 's', 'manifest': '/no/such/manifest.yaml'}, None)
    assert not ok and text == 'ERROR: manifest not found: /no/such/manifest.yaml'


# ---- 2. ramp warnings -------------------------------------------------------------------------------------------

def stage_with_ramp(tmp_path, ramp, **extra):
    path = manifest_with(tmp_path, ['python', 'memory_peak.py', '--sizing', f'--ramp-seconds={ramp}', '--', 'python', 'x.py'])
    return dict({'id': 'p', 'job': 'j', 'manifest': str(path)}, **extra)


def test_a_ramp_below_the_records_time_to_band_warns(sz, tmp_path):
    rec = {'samples': [{'time_to_band_seconds': 400}, {'time_to_band_seconds': 150}]}
    stage = stage_with_ramp(tmp_path, 120, sizing=stage_()['sizing'])
    with patch.object(sz, 'read_s3_json', return_value=rec):
        warnings = sz.ramp_warnings(stage)
        assert len(warnings) == 1 and 'ramp 120 s (--ramp-seconds) is shorter than the record\'s time_to_band (400 s)' in warnings[0]
        assert sz.ramp_warnings(dict(stage, ramp_seconds=450)) == []            # the stage's own ramp field wins and is long enough
        assert sz.ramp_warnings(stage_with_ramp(tmp_path, 400, sizing=stage_()['sizing'])) == []


def test_without_a_record_a_short_ramp_warns_only_for_large_declared_inputs(sz, tmp_path):
    stage = stage_with_ramp(tmp_path, 120)
    assert sz.ramp_warnings(stage) == []                                          # no declared input size: skipped
    assert sz.ramp_warnings(dict(stage, input_bytes=1e9)) == []                   # small input
    warnings = sz.ramp_warnings(dict(stage, input_bytes=30e9))
    assert len(warnings) == 1 and 'no sizing record yet' in warnings[0] and 'under 600 s' in warnings[0]
    assert sz.ramp_warnings(dict(stage_with_ramp(tmp_path, 600), input_bytes=30e9)) == []
    bare = manifest_with(tmp_path, ['python', 'x.py'], 'bare.yaml')               # no ramp declared: memory_peak.py's default of 600 applies
    assert sz.ramp_warnings({'id': 'q', 'manifest': str(bare), 'input_bytes': 30e9}) == []


def test_the_preview_prints_the_warning_after_the_verdict_and_the_record_window_stays_clamped(sz, tmp_path):
    stage = dict(stage_with_ramp(tmp_path, 120, input_bytes=30e9), sizing_canary=True)
    ok, text = sz.gate_verdict({'stages': [stage]}, stage, None)
    assert ok and text.startswith(sz.CANARY_EXEMPT) and '\n  WARNING: stage p: no sizing record yet' in text
    assert sz.ramp_window(1200) == sz.RAMP_MAX_S == 900 and sz.ramp_window(30) == sz.RAMP_MIN_S == 300     # the 5-15 minute clamp is unchanged


# ---- problem 15: a canary shorter than the default ramp ---------------------------------------------------------

def timed_row(tmp_path, polls, cpu=True, ramp=600, items=1):
    mp = load_memory_peak()
    clock = [0.0]

    def monotonic():
        clock[0] += 1.0
        return clock[0]

    def stats(path):
        if path.name == 'memory.stat':
            return {'anon': GIB, 'shmem': 0, 'file': 0, 'workingset_refault_file': 0}
        if path.name == 'memory.events':
            return {'max': 0, 'oom': 0, 'oom_kill': 0}
        return {'usage_usec': int(clock[0] * 1e6) if cpu else 0}

    progress = tmp_path / 'progress.json'
    progress.write_text(json.dumps({'items': items}))
    args = SimpleNamespace(ramp_seconds=ramp, gpu=False, progress_json=progress, container='w', input='a', input_role='heavy')
    (tmp_path / 'memory.max').write_text('max\n')
    with patch.object(mp, 'cgroup_v2', return_value=tmp_path), patch.object(mp.time, 'monotonic', monotonic), \
            patch.object(mp, 'stat_dict', stats), patch.object(mp.subprocess, 'Popen', lambda c: FakeChild(polls)), \
            patch.object(mp, 'measure', return_value={'bytes': 1}):
        return mp.sample_workload(['x'], args)[1]


def test_a_run_that_ends_inside_the_fixed_ramp_uses_time_to_band_as_the_ramp(tmp_path):
    row = timed_row(tmp_path, 150)                       # about 300 s of a 600 s ramp, the band reached within seconds
    assert row['runtime_seconds'] < row['configured_ramp_seconds'] == 600
    assert row['time_to_band_seconds'] is not None
    assert row['ramp_source'] == 'time_to_band' and row['ramp_seconds'] == row['time_to_band_seconds']
    assert row['short_run'] is True and row['lowest_10m_anon_shmem_bytes'] == GIB and row['items'] == 1
    assert row['post_ramp_seconds'] >= 60


def test_a_run_longer_than_the_ramp_keeps_the_fixed_ramp(tmp_path):
    row = timed_row(tmp_path, 400, ramp=300)             # more than 60 s follow the fixed ramp: the old short-run path
    assert row['ramp_source'] == 'fixed' and row['ramp_seconds'] == 300 and row['short_run'] is True


def test_a_run_that_never_reaches_the_band_stays_unmeasured(tmp_path):
    row = timed_row(tmp_path, 150, cpu=False)
    assert row['time_to_band_seconds'] is None and row['short_run'] is False and row['lowest_10m_anon_shmem_bytes'] is None
    assert row['ramp_source'] == 'fixed'


def test_a_run_with_under_a_minute_left_after_the_band_stays_unmeasured(tmp_path):
    row = timed_row(tmp_path, 25)                        # about 50 s in total, the band at about 11 s
    assert row['short_run'] is False and row['lowest_10m_anon_shmem_bytes'] is None and row['ramp_source'] == 'fixed'


def test_post_ramp_mean_matches_the_live_accounting():
    mp = load_memory_peak()
    series = [(0, 10, 0), (2, 20, 0), (4, 30, 0)]
    assert mp.post_ramp_mean(series, 1) == (3.0, (1 * 10 + 2 * 20) / 3)
    assert mp.post_ramp_mean(series, 99) == (0.0, None)
    assert mp.post_ramp_mean([(0, 10, 0), (9, 10, 0)], 0) == (0.0, None)        # a gap over 5 s is not covered


# ---- problem 15b: the refusal names the cause ------------------------------------------------------------------

def trained_rows(**over):
    """The hschweig-s21-canary-v2 canary-trained heavy pod: 333 s run, default ramp 600, band at 97.5 s, exit 0."""
    row = dict(peak_anon_shmem_bytes=2568536064, lowest_10m_anon_shmem_bytes=None, mean_cpu_cores=0.7396, runtime_seconds=333.2,
               ramp_seconds=600, configured_ramp_seconds=600, time_to_band_seconds=97.5, short_run=False, items=1)
    row.update(over)
    return [row, dict(row), dict(row)]


def test_the_refusal_for_a_short_canary_names_the_ramp_the_band_and_the_remedy(sz):
    with pytest.raises(sz.SizingHold) as info:
        sz.apply_sizing_record({}, stage_(), prod_doc(cpu='1', mem='5Gi'), record(trained_rows()), 21)
    text = str(info.value)
    assert 'run ended inside the ramp (333 s < 600 s)' in text
    assert 'only 236 s remained after time_to_band (98 s' in text or 'only 235 s remained after time_to_band (98 s' in text
    assert 'batch more items per pod or lower --ramp-seconds' in text
    assert 'cgroup v2 measurements and a full post-ramp' not in text


def test_the_refusal_says_when_the_pod_never_reached_the_band(sz):
    with pytest.raises(sz.SizingHold, match=r'run ended inside the ramp \(333 s < 600 s\) and the pod never reached NRP.s band'):
        sz.apply_sizing_record({}, stage_(), prod_doc(cpu='1', mem='5Gi'), record(trained_rows(time_to_band_seconds=None)), 21)


def test_the_refusal_for_a_failed_measurement_names_which_check_failed(sz):
    with pytest.raises(sz.SizingHold, match=r'successful cgroup v2 measurements are required: the measured run exited with 1'):
        sz.apply_sizing_record({}, stage_(), prod_doc(), record(trained_rows(exit_code=1, lowest_10m_anon_shmem_bytes=GIB)), 21)
    with pytest.raises(sz.SizingHold, match='no mean CPU was read'):
        sz.apply_sizing_record({}, stage_(), prod_doc(), record(trained_rows(mean_cpu_cores=None, lowest_10m_anon_shmem_bytes=GIB)), 21)


def test_a_short_run_row_measured_from_time_to_band_is_accepted_with_the_same_items_per_pod(sz):
    rows = trained_rows(lowest_10m_anon_shmem_bytes=int(2.2 * GIB), short_run=True, ramp_source='time_to_band', ramp_seconds=97.5)
    stage = stage_()
    stage['sizing']['items_per_pod'] = 1                                         # production runs the canary's batch
    out = sz.apply_sizing_record({}, stage, prod_doc(cpu='1', mem='5Gi'), record(rows), 21)
    assert out['verdict'] in ('pass', 'exempt')
    stage['sizing']['items_per_pod'] = 5
    with pytest.raises(sz.SizingHold, match='canary batch shorter than production'):
        sz.apply_sizing_record({}, stage, prod_doc(cpu='1', mem='5Gi'), record(rows), 21)
