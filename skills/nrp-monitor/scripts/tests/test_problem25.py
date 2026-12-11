"""Problem 25: `task cancel` only flipped the status and left the task's live Jobs running (an NRP CPU-band offender stayed up tonight;
agents may not kubectl-delete Jobs). Now it deletes every stage Job that still exists, through stage_jobs.delete_stage_job (logs and evidence
saved first, owner and UID checked, refusal when the saved record is missing), inside the cancel's own task_txn, under the pass lock and the
submit slot. A refusal or error never undoes the cancel: exit 1 with the reason. `--keep-jobs` is the old behaviour. Fake kubectl only."""
import copy
import fcntl
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from test_escalation_costs import monitor, task  # noqa: F401


def job_doc(word='running'):
    status = {'running': {'active': 1}, 'failed': {'failed': 1, 'conditions': [{'type': 'Failed', 'status': 'True'}]},
              'complete': {'succeeded': 1, 'conditions': [{'type': 'Complete', 'status': 'True'}]}}[word]
    return {'metadata': {'name': 'work-17', 'uid': 'u-1'}, 'status': status}


def cancel(m, keep=False):
    return m.cmd_task_cancel(SimpleNamespace(name='sample', keep_jobs=keep))


class Cluster:
    """Fake cluster: Job objects by name, the order of saves and deletes, and what the delete answers."""
    def __init__(self, m, jobs, delete_result=None, save_file=True):
        self.m, self.jobs, self.order, self.save_file = m, jobs, [], save_file
        self.delete_result = delete_result or subprocess.CompletedProcess([], 0, '', '')
        self.stack = [patch.object(m, 'job_object', self.job_object), patch.object(m, 'save_task_logs', self.save),
                      patch.object(m, 'delete_owned_job', self.delete)]

    def job_object(self, name, ns):
        return self.jobs.get(name), ''

    def save(self, t, s, reason, attempt=None):
        path = self.m.task_dir(t['name']) / 'logs' / ('%s-a%d.txt' % (s['job'], attempt))
        self.order.append(('save', s['job'], reason))
        if self.save_file:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('saved logs\n' * 30)
        return str(path), 'saved logs'

    def delete(self, ns, name, wait=False):
        self.order.append(('delete', name))
        return self.delete_result

    def __enter__(self):
        for p in self.stack:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.stack):
            p.stop()


def events(m):
    return '\n'.join(str(e) for e in m.task_load('sample')['events'])


def test_a_running_job_is_deleted_with_its_logs_saved_first(monitor, capsys):
    m = monitor
    task(m)
    with Cluster(m, {'work-17': job_doc('running')}) as c:
        assert cancel(m) == 0
    assert [o[:2] for o in c.order] == [('save', 'work-17'), ('delete', 'work-17')]
    assert c.order[0][2] == 'task cancelled by a person'
    assert m.task_load('sample')['status'] == 'cancelled'
    out = capsys.readouterr().out
    assert 'DELETED Job work-17' in out and 'running Job' in out and 'work-17-a1.txt' in out
    assert 'cancel: deleted running Job work-17' in events(m) and 'cancelled by a person' in events(m)
    assert (m.task_dir('sample') / 'logs' / 'work-17-a1.txt').exists()


def test_a_failed_job_is_deleted(monitor, capsys):
    m = monitor
    task(m)
    with Cluster(m, {'work-17': job_doc('failed')}) as c:
        assert cancel(m) == 0
    assert ('delete', 'work-17') in c.order
    assert 'failed Job of stage a' in capsys.readouterr().out and m.task_load('sample')['status'] == 'cancelled'


def test_a_missing_job_is_skipped_and_only_the_live_one_is_deleted(monitor, capsys):
    m = monitor
    t = task(m)
    second = copy.deepcopy(t['stages'][0])
    second.update(id='b', job='work-18')
    m.task_txn('sample', lambda v: v['stages'].append(second))
    with Cluster(m, {'work-18': job_doc('running')}) as c:
        assert cancel(m) == 0
    assert c.order == [('save', 'work-18', 'task cancelled by a person'), ('delete', 'work-18')]
    out = capsys.readouterr().out
    assert 'work-17' not in out and 'DELETED Job work-18' in out and '1 Job(s) deleted' in out
    with Cluster(m, {}) as c:
        assert cancel(m) == 0                                      # cancelling again with nothing left is a no-op
    assert c.order == [] and 'no live Job to delete' in capsys.readouterr().out


def test_a_refusal_when_the_saved_record_is_missing_still_cancels_and_exits_1(monitor, capsys):
    m = monitor
    task(m)
    with Cluster(m, {'work-17': job_doc('running')}, save_file=False) as c:
        assert cancel(m) == 1
    assert [o[0] for o in c.order] == ['save']                      # delete_stage_job refused before touching the Job
    t = m.task_load('sample')
    assert t['status'] == 'cancelled'
    cap = capsys.readouterr()
    assert 'REFUSED Job work-17' in cap.out and 'refused to delete Job work-17: its logs and evidence were not saved' in cap.err
    assert 'NOT deleted' in events(m) and 'refused to delete Job work-17' in events(m)


def test_an_owner_refusal_from_the_cluster_layer_leaves_the_task_cancelled(monitor, capsys):
    m = monitor
    task(m)
    refusal = subprocess.CompletedProcess([], 1, '', 'refused to delete Job work-17: nrp.ai/username does not match the configured NRP identity')
    with Cluster(m, {'work-17': job_doc('running')}, delete_result=refusal):
        assert cancel(m) == 1
    assert m.task_load('sample')['status'] == 'cancelled'
    assert 'nrp.ai/username does not match' in capsys.readouterr().err


def test_an_exception_while_deleting_does_not_undo_the_cancel(monitor, capsys):
    m = monitor
    task(m)
    with Cluster(m, {'work-17': job_doc('running')}) as c:
        c.delete = lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired('kubectl', 240))
        with patch.object(m, 'delete_owned_job', c.delete):
            assert cancel(m) == 1
    assert m.task_load('sample')['status'] == 'cancelled'
    assert 'TimeoutExpired' in capsys.readouterr().err


def test_keep_jobs_deletes_nothing_and_asks_the_cluster_nothing(monitor, capsys):
    m = monitor
    task(m)
    with Cluster(m, {'work-17': job_doc('running')}) as c, patch.object(m, 'job_object', side_effect=AssertionError('cluster read')):
        assert cancel(m, keep=True) == 0
    assert c.order == [] and m.task_load('sample')['status'] == 'cancelled'
    assert '--keep-jobs' in capsys.readouterr().out and 'Jobs left running' in events(m)


def test_a_running_pass_still_gets_the_cancel_but_the_jobs_wait_for_a_second_run(monitor, capsys):
    m = monitor
    task(m)
    with open(m.LOCK, 'a') as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)                   # a monitor pass holds the pass lock
        with Cluster(m, {'work-17': job_doc('running')}) as c:
            assert cancel(m) == 1
    assert c.order == [] and m.task_load('sample')['status'] == 'cancelled'
    assert 'a monitor pass is running' in capsys.readouterr().out
    with Cluster(m, {'work-17': job_doc('running')}) as c:           # the pass is over: the same command finishes the job
        assert cancel(m) == 0
    assert ('delete', 'work-17') in c.order


def test_a_later_pass_never_resubmits_a_cancelled_task(monitor):
    m = monitor
    task(m)
    m.task_txn('sample', lambda t: t['stages'][0].update(state='pending', after=[]) or t.update(failure=None, status='running'))
    with Cluster(m, {}):
        assert cancel(m) == 0
    with patch.object(m, 'do_submit', side_effect=AssertionError('submitted for a cancelled task')), \
         patch.object(m, 'apply_manifest', side_effect=AssertionError('applied for a cancelled task')):
        m.process_tasks(SimpleNamespace(dry_run=False), {})
    t = m.task_load('sample')
    assert t['status'] == 'cancelled' and t['stages'][0]['state'] == 'pending'


def test_do_submit_itself_refuses_a_cancelled_task(monitor):
    m = monitor
    task(m)
    m.task_txn('sample', lambda t: t['stages'][0].update(state='pending') or t.update(failure=None))
    with Cluster(m, {}):
        cancel(m)
    assert m.do_submit('sample', 'a', 'stage ready', 'monitor') == (False, 'task is terminal')
