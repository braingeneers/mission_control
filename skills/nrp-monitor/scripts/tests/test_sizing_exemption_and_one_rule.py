"""2026-12-10 follow-ups to the sizing rollout (docs/nrp-sizing-rollout.md):
1. the feasibility verdict honors NRP's exemption (D6): a pod whose right-sized request is at most 1 CPU and 2,000,000,000 bytes
   (init containers included, never a GPU pod) is sized there instead of sent to redesign; anything above it is still refused;
2. the retired 1.5 x working-set rule is gone: agents, templates and docs point at the one rule in sizing.memory_sizing."""
import copy
import math
import re
from pathlib import Path

import pytest
from test_escalation_costs import monitor, task  # noqa: F401  (fixtures)
from test_sizing_rollout import DIGEST, GIB, IDENT, MIB, CODE, good_record, mod, prod_doc, sample, stage_  # noqa: F401

SCRIPTS = Path(__file__).resolve().parents[1]
SKILLS = SCRIPTS.parents[1]


@pytest.fixture
def sz(monitor):
    return mod(monitor, 'sizing')


def measured(sz, *args, **kw):
    """measured_resources for the memory rules: a 1-core manifest CPU request is kept (no CPU peak)."""
    return sz.measured_resources(*args, manifest_cpu=('1', '1'), **kw)


def record(rows):
    roles = ['heavy', 'heavy', 'typical']
    return {'version': 1, 'identity': dict(IDENT, commit=CODE),
            'samples': [sample(input=f'i{i}', input_role=roles[i], **{'phases_seconds': None, **row}) for i, row in enumerate(rows)]}


# Measurements read from the real canaries (task state under ~/.local/state/nrp-monitor/tasks, 2026-12-10).
S21_RATES = [dict(peak_anon_shmem_bytes=669609984, lowest_10m_anon_shmem_bytes=296638562.8, mean_cpu_cores=0.4589, runtime_seconds=1814),
             dict(peak_anon_shmem_bytes=533999616, lowest_10m_anon_shmem_bytes=283240846.6, mean_cpu_cores=0.4015, runtime_seconds=1685),
             dict(peak_anon_shmem_bytes=459321344, lowest_10m_anon_shmem_bytes=296168635.5, mean_cpu_cores=0.3858, runtime_seconds=1413)]
LQE_V1 = [dict(peak_anon_shmem_bytes=401727488, lowest_10m_anon_shmem_bytes=372102263.0, mean_cpu_cores=0.0306, runtime_seconds=1357),
          dict(peak_anon_shmem_bytes=380219392, lowest_10m_anon_shmem_bytes=362566108.7, mean_cpu_cores=0.0289, runtime_seconds=1369),
          dict(peak_anon_shmem_bytes=377274368, lowest_10m_anon_shmem_bytes=357983345.7, mean_cpu_cores=0.0314, runtime_seconds=1364)]
LQE_V2 = [dict(peak_anon_shmem_bytes=374919168, lowest_10m_anon_shmem_bytes=None, mean_cpu_cores=0.1425, runtime_seconds=40.4, short_run=False, items=17),
          dict(peak_anon_shmem_bytes=369647616, lowest_10m_anon_shmem_bytes=None, mean_cpu_cores=0.1216, runtime_seconds=47.4, short_run=False, items=17),
          dict(peak_anon_shmem_bytes=362672128, lowest_10m_anon_shmem_bytes=None, mean_cpu_cores=0.2193, runtime_seconds=26.1, short_run=False, items=17)]


def sized(sz, rows, doc=None, fleet=21, **kw):
    doc = doc or prod_doc(cpu='1', mem='5Gi')
    out = sz.apply_sizing_record({}, kw.pop('stage', stage_()), doc, record(rows), fleet)
    return out, doc['spec']['template']['spec']['containers'][0]['resources']


# ---- the exemption --------------------------------------------------------------------------------------------

def test_s21_rates_canary_is_sized_into_the_exemption_not_sent_to_redesign(sz):
    """Lowest mean 283 MB against the 783 Mi request is 34.5%: under the lab floor, but the pod (459m, 783 Mi) is exempt."""
    assert measured(sz, 669609984, 283240846.6, 0.4589, 21)[1] == 'lab-infeasible'      # what the verdict said without the exemption
    out, res = sized(sz, S21_RATES)
    assert out['verdict'] == 'exempt' and out['exempt'] is True
    assert (res['requests']['memory'], res['limits']['memory']) == ('783Mi', '939Mi')      # 638.6 MiB x 1.15 = 734 < P + 300 = 939
    assert (res['requests']['cpu'], res['limits']['cpu']) == ('1', '1')      # no peak: manifest kept


def test_lqe_prep_canary_is_sized_into_the_exemption(sz):
    """0.03 cores against the kept request is above NRP's band cap, and the pod is exempt."""
    assert measured(sz, 401727488, 357983345.7, 0.0314, 1)[1] == 'pass'        # memory is at 60% of the request; the CPU cap refuses it
    refused = prod_doc(cpu='2', mem='5Gi')
    refused['spec']['template']['spec']['initContainers'] = [{'name': 'fetch', 'image': 'img@' + DIGEST, 'resources': {
        'requests': {'cpu': '2', 'memory': '1Gi', 'ephemeral-storage': '10Gi'}, 'limits': {'cpu': '2', 'memory': '1Gi', 'ephemeral-storage': '10Gi'}}}]
    with pytest.raises(sz.SizingHold, match="needs the coordinator: CPU request 2 "):     # the same record, pod made non-exempt: held
        sized(sz, LQE_V1, doc=refused)
    out, res = sized(sz, LQE_V1, stage={'id': 'prep', 'sizing': stage_()['sizing']})
    assert out['verdict'] == 'pass' and out['exempt'] is True
    assert (res['requests']['cpu'], res['requests']['memory'], res['limits']['memory']) == ('1', '570Mi', '684Mi')


def test_a_run_too_short_for_a_post_ramp_mean_is_sized_when_the_pod_is_exempt(sz):
    """The lqe v2 re-measure: 26-47 s runs have no ten-minute mean, which only the utilization verdict needs."""
    assert measured(sz, 374919168, None, 0.1425, 1)[1] == 'unmeasured'
    out, res = sized(sz, LQE_V2)
    assert out['verdict'] == 'exempt' and out['means']['worker'] is None
    assert (res['requests']['cpu'], res['limits']['cpu'], res['requests']['memory']) == ('1', '1', '549Mi')


def test_a_run_too_short_for_a_mean_is_held_when_the_pod_is_not_exempt(sz):
    rows = [dict(r, peak_anon_shmem_bytes=3 * GIB) for r in LQE_V2]
    with pytest.raises(sz.SizingHold, match='post-ramp ten-minute window'):
        sized(sz, rows)


def test_above_the_exemption_the_verdict_still_refuses(sz):
    low = [dict(r, lowest_10m_anon_shmem_bytes=.3 * GIB) for r in [dict(peak_anon_shmem_bytes=3 * GIB, mean_cpu_cores=1.0, runtime_seconds=3000)] * 3]
    with pytest.raises(sz.SizingHold, match='infeasible; redesign before fan-out'):     # 2945 Mi request is over 2,000,000,000 bytes
        sized(sz, low)
    cpu = [dict(r, mean_cpu_cores=1.3, peak_cpu_cores=1.2) for r in S21_RATES]           # 2000m request is over 1 CPU
    with pytest.raises(sz.SizingHold, match='lab-infeasible; redesign'):
        sized(sz, cpu)


def test_the_exemption_is_judged_on_the_sized_request_not_the_manifest_or_the_limit(sz):
    peaked = [dict(r, peak_cpu_cores=0.6) for r in S21_RATES]                          # 0.6 cores x 1.1 -> 1 core
    out, res = sized(sz, peaked, doc=prod_doc(cpu='1', mem='64Gi'))                    # a huge memory manifest is resized into the exemption
    assert out['exempt'] is True and res['requests']['memory'] == '783Mi'
    # limit 2.4e9 is fine as long as the request stays at or under 2,000,000,000 bytes (D6 tests requests)
    big = [dict(r, peak_anon_shmem_bytes=int(2.025e9), lowest_10m_anon_shmem_bytes=.1e9) for r in S21_RATES]
    out, res = sized(sz, big)
    assert sz.mem_bytes(res['requests']['memory']) <= 2_000_000_000 < sz.mem_bytes(res['limits']['memory']) and out['exempt'] is True
    over = [dict(r, peak_anon_shmem_bytes=int(2.1e9)) for r in big]                  # request 2.01e9: not exempt, so refused
    with pytest.raises(sz.SizingHold, match='infeasible'):
        sized(sz, over)


def test_an_init_container_above_the_exemption_makes_the_pod_non_exempt(sz):
    doc = prod_doc(cpu='1', mem='5Gi')
    spec = doc['spec']['template']['spec']
    spec['initContainers'] = [{'name': 'fetch', 'image': 'img@' + DIGEST, 'resources': {
        'requests': {'cpu': '500m', 'memory': '3Gi', 'ephemeral-storage': '10Gi'}, 'limits': {'cpu': '500m', 'memory': '3Gi', 'ephemeral-storage': '10Gi'}}}]
    with pytest.raises(sz.SizingHold, match='lab-infeasible; redesign'):
        sized(sz, S21_RATES, doc=doc)
    spec['initContainers'][0]['resources']['requests']['memory'] = spec['initContainers'][0]['resources']['limits']['memory'] = '1Gi'
    assert sized(sz, S21_RATES, doc=doc)[0]['exempt'] is True


def test_a_gpu_pod_is_never_exempt(sz):
    doc = prod_doc(cpu='1', mem='5Gi')
    c = doc['spec']['template']['spec']['containers'][0]
    c['resources']['requests']['nvidia.com/gpu'] = c['resources']['limits']['nvidia.com/gpu'] = '1'
    rows = [dict(r, gpu_percent=80, phases_seconds={'download': 10, 'compute': 1000, 'upload': 10}) for r in S21_RATES]
    with pytest.raises(sz.SizingHold, match='lab-infeasible; redesign'):
        sized(sz, rows, doc=doc)


def test_a_passing_non_exempt_record_is_unchanged(sz):
    doc = prod_doc()
    out = sz.apply_sizing_record({}, stage_(), doc, good_record(), 21)
    assert out['verdict'] == 'pass' and out['exempt'] is False


def test_slow_band_entry_is_waived_only_for_exempt_pods(sz):
    rows = [dict(r, time_to_band_seconds=1200) for r in S21_RATES]
    assert sized(sz, rows)[0]['exempt'] is True
    over = [dict(r, time_to_band_seconds=1200, mean_cpu_cores=1.3, peak_cpu_cores=1.2) for r in S21_RATES]
    with pytest.raises(sz.SizingHold, match='to reach NRP|infeasible'):
        sized(sz, over)


# ---- one sizing rule ---------------------------------------------------------------------------------------------

def test_memory_sizing_is_the_one_rule(sz):
    assert sz.memory_sizing(1000 * MIB) == (1084, 1300)                  # +300 MiB beats 1.15x
    assert sz.memory_sizing(10000 * MIB) == (9584, 11500)                # 1.15x beats +300 MiB; request = limit / 1.2
    assert sz.memory_sizing(10000 * MIB, fleet_size=100) == (11500, 11500)
    assert sz.memory_sizing(1000 * MIB, oom_floor=8 * GIB)[1] == 8192
    for peak in (1, 123456789, 5 * GIB, 40 * GIB):
        request, limit = sz.memory_sizing(peak)
        assert limit / request <= 1.2 + 1e-12 and request == math.ceil(limit / 1.2)
        assert measured(sz, peak, peak / 2, 1.0, 1)[0]['limits']['memory'] == f'{limit}Mi'



def test_the_review_of_the_logged_case_no_longer_says_ceil_times_1_5(sz, monitor):
    """2026-12-10 16:26:19 hschweig-s23-23e-analysis-v3: P = 2.1 GiB, request 5 GiB. The old rule said right = ceil(2.1 x 1.5) = 4 Gi."""
    request, limit = sz.memory_sizing(2.1 * GIB)
    assert (request, limit) == (2061, 2473) and request / 1024 != 4


def test_thanos_peak_is_rss_never_the_working_set(sz):
    from unittest.mock import patch
    with patch.object(sz._m_cluster, 'thanos_query', return_value=[]) as query:
        sz.thanos_peak_mem('ns', 'job', 'c', sz._m_state.now() - 3600)
        assert 'container_memory_rss' in query.call_args.args[0] and 'working_set' not in query.call_args.args[0]


def test_resize_advice_never_applies_a_multiplier_to_the_flag_line(monitor):
    advice = monitor.resize_advice('LOW p cpu 0.1/1 (10%) mem 2.1/5Gi (42%, max 2.1)')
    assert 'limit = max(1.15 x P, P + 300 MiB)' in advice and 'request = limit / 1.2' in advice
    assert 'smallest whole number of cores' in advice and '4Gi' not in advice and '3Gi' not in advice
    assert "never lowers CPU below the manifest's request" in advice


RETIRED = [re.compile(p) for p in (r'(?:x|×|\*)\s?1\.5\b(?!\s*[,;)\]])', r'\b1\.5\s?(?:x|×|\*)\s', r'working-set peak', r'ceil\(\s*(?:need|peak)\b[^)]*1\.5',
                                   r'50% headroom')]


def test_no_prompt_template_or_doc_still_teaches_the_retired_rule():
    files = [p for p in [*(SCRIPTS / 'nrp_monitor').rglob('*.py'), *(SCRIPTS / 'templates').glob('*'), *(SKILLS / 'nrp-monitor' / 'references').glob('*.md'),
                         *(SKILLS / 'nrp-monitor' / 'agents').glob('*'), SKILLS / 'nrp-monitor' / 'SKILL.md', SKILLS / 'nrp-cluster' / 'SKILL.md',
                         *(SKILLS / 'nrp-cluster' / 'references').glob('*.md'), SCRIPTS / 'nrp-util-check']
             if p.is_file() and p.suffix != '.pyc' and 'vendor' not in p.parts]
    hits = [f'{p.relative_to(SKILLS)}:{n}: {line.strip()[:90]}' for p in files for n, line in enumerate(p.read_text().splitlines(), 1)
            if any(r.search(line) for r in RETIRED) and 'memory_band' not in line and 'cpu_band' not in line]
    assert not hits, hits
