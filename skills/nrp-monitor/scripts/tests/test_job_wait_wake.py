"""A stage that waits on a same-name Job still standing wakes the coordinator once after two hours (it never waited visibly before)."""
from unittest.mock import patch

from test_blocked_submit import Blocked
from test_escalation_costs import monitor  # noqa: F401  (fixture)


def test_a_same_name_job_wait_past_two_hours_wakes_the_coordinator_once(monitor):
    with Blocked(monitor) as b:
        with patch.object(b.m, 'job_state', return_value='running'):
            ok, msg = b.submit()
            assert not ok and msg.startswith('waiting: Job ') and 'still exists (running)' in msg
            stage = b.t['stages'][0]
            assert stage['state'] == 'pending' and stage['job_wait_since'] == b.clock[0] and not b.wakes
            b.clock[0] += 3600
            b.submit()
            assert not b.wakes and not b.t['stages'][0].get('job_wait_woken')           # one hour: still just waiting
            b.clock[0] += 3600
            b.submit()
            assert len(b.wakes) == 1                                                    # two hours: the existing coordinator wake
            summary = b.wakes[0]['summary']
            assert 'same-name Job' in summary and 'still exists (running)' in summary and '2.0h' in summary
            assert b.t['stages'][0]['job_wait_woken'] and b.t['status'] == 'WITH_COORDINATOR'
            b.clock[0] += 7200
            b.submit()
            assert len(b.wakes) == 1                                                    # once, not once per pass


def test_the_wait_clock_survives_a_change_of_the_blocking_jobs_state_and_resets_when_it_clears(monitor):
    with Blocked(monitor) as b:
        with patch.object(b.m, 'job_state', return_value='pending'):
            b.submit()
        since = b.t['stages'][0]['job_wait_since']
        b.clock[0] += 5000
        with patch.object(b.m, 'job_state', return_value='running'):
            b.submit()
        stage = b.t['stages'][0]
        assert 'running' in stage['job_wait'] and stage['job_wait_since'] == since       # the state word changed, the wait did not restart
        b.blocked = False
        b.submit()                                                                      # the Job is gone (job_state: missing): submitted
        stage = b.t['stages'][0]
        assert stage['state'] == 'running' and not any(k in stage for k in ('job_wait', 'job_wait_since', 'job_wait_woken'))
        assert not b.wakes
