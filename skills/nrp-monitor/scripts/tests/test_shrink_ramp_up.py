"""Hunter 2026-12-11: no automatic memory shrink while the flagged pod is still in ramp-up or some pods have no peak yet; the
coordinator is woken with the numbers instead (the stop at the end of the grace still happens). Growth and settled shrinks are unchanged."""
from test_escalation_costs import monitor  # noqa: F401
from test_problem19 import act, canary_stage, outbox

SMALL = {'right_gi': 1.0, 'right_limit_gi': 1.2, 'need_gi': .8, 'peaks_gi': {'work-17-abc': .8}}


def test_shrink_refused_during_ramp_up(monitor):
    m = monitor
    canary_stage(m, canary=False)
    rs, kc, push = act(m, dict(SMALL, ramp_up=True, missing_peak_pods=[]))
    assert not rs.called and not kc.called
    assert 'automatic memory shrink refused (the pod is still in ramp-up)' in outbox(m)


def test_shrink_refused_while_pods_have_no_peak(monitor):
    m = monitor
    canary_stage(m, canary=False)
    rs, kc, push = act(m, dict(SMALL, ramp_up=False, missing_peak_pods=['work-18-def']))
    assert not rs.called
    assert 'pods without a peak yet: work-18-def' in outbox(m)


def test_settled_shrink_still_restarts(monitor):
    m = monitor
    canary_stage(m, canary=False)
    rs, kc, push = act(m, dict(SMALL, ramp_up=False, missing_peak_pods=[]))
    assert rs.called


def test_growth_during_ramp_up_still_restarts(monitor):
    m = monitor
    canary_stage(m, canary=False)
    rs, kc, push = act(m, {'right_gi': 6.0, 'right_limit_gi': 7.2, 'need_gi': 5.0, 'peaks_gi': {'work-17-abc': 5.0},
                           'ramp_up': True, 'missing_peak_pods': ['work-18-def']})
    assert rs.called


def test_stop_after_grace_still_happens_during_ramp_up(monitor):
    m = monitor
    canary_stage(m, canary=False)
    rs, kc, push = act(m, dict(SMALL, ramp_up=True, missing_peak_pods=[]), elapsed=3600)
    assert kc.called and not rs.called


def test_restart_shrinks_memory_compares_requests_and_limits(monitor):
    m = monitor._modules['util']
    live = {'w': {'requests': {'memory': '4Gi'}, 'limits': {'memory': '4Gi'}}}
    assert m.restart_shrinks_memory(live, {'w': {'requests': {'memory': '1Gi'}, 'limits': {'memory': '5Gi'}}})
    assert not m.restart_shrinks_memory(live, {'w': {'requests': {'memory': '4Gi'}, 'limits': {'memory': '5Gi'}}})
    assert not m.restart_shrinks_memory(live, {'w': {'requests': {'cpu': '1'}, 'limits': {}}})
