"""code.dirs must be plain folders (checked at task add and task code, not only at reship); a stage whose NRP_CODE_* pins are
empty waits for reship instead of failing; the handoff warning says how to attach a handoff later. Offline."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from test_blocked_submit import Blocked
from test_clone_cleanup import add, env, sh  # noqa: F401  (fixture)
from test_escalation_costs import monitor  # noqa: F401  (fixture)
from test_sizing_rollout import CODE, DIGEST, mod, prod_doc

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nrp_monitor import code_shipping, state, task_commands  # noqa: E402
from nrp_monitor.task import registry  # noqa: E402

REFUSAL = 'code directory %s must be a folder inside the clone without symlinks'
HINT = 'to ship a file, list its parent folder in code.dirs'


def commit_all(env, message='more'):
    sh(env.repo, 'add', '-A')
    sh(env.repo, 'commit', '-qm', message)


# ---- 7: code.dirs ----------------------------------------------------------------------------------------------------

def test_task_add_refuses_a_file_in_code_dirs_with_the_reship_message_and_a_hint(env):
    with pytest.raises(state.ChainError) as err:
        registry.clone_code('f1', {'repo': str(env.repo), 'subdir': 'job', 'dirs': ['job/run.py']}, [])
    text = str(err.value)
    assert (REFUSAL % 'job/run.py') in text and HINT in text


def test_task_add_accepts_the_parent_folder_of_that_file(env):
    code = registry.clone_code('f2', {'repo': str(env.repo), 'subdir': 'job', 'dirs': ['job']}, [])
    assert code['dirs'] == ['job']
    assert code_shipping.code_dirs(dict(code, dirs=code['dirs']))[1] == [Path('job')]       # and reship would take it


def test_task_add_refuses_a_symlinked_folder_and_a_missing_one(env):
    (env.repo / 'link').symlink_to(env.repo / 'other')
    commit_all(env)
    for bad in ('link', 'nope'):
        with pytest.raises(state.ChainError, match='must be a folder inside the clone without symlinks'):
            registry.clone_code('f3-' + bad, {'repo': str(env.repo), 'subdir': 'job', 'dirs': [bad]}, [])


def test_task_code_refuses_a_file_before_it_is_declared(env, monkeypatch):
    t = add(env, 'f4', status='running', stages=[{'id': 'a', 'manifest': None, 'state': 'pending'}])
    args = SimpleNamespace(name='f4', dir=['job/run.py'], replace=True, pkg_dir=None, extra_pkg_dir=None, bundle_prefix=None)
    with pytest.raises(SystemExit) as err:
        task_commands.cmd_task_code(args)
    assert (REFUSAL % 'job/run.py') in str(err.value) and HINT in str(err.value)
    assert 'dirs' not in (state.task_load('f4')['code'])                                      # nothing was recorded
    ok = SimpleNamespace(name='f4', dir=['job'], replace=True, pkg_dir=None, extra_pkg_dir=None, bundle_prefix=None)
    assert task_commands.cmd_task_code(ok) == 0
    assert state.task_load('f4')['code']['dirs'] == ['job']


# ---- 8a: empty code pins ---------------------------------------------------------------------------------------------

FAKE_CODE = {'repo': '/x', 'clone': '/y', 'base': 'a' * 40, 'branch': 'monitor/t', 'snapshot': 'a' * 40, 'subdir': ''}
PINS = {'NRP_CODE_URI': 's3://braingeneerscache/nrp-monitor/code/x/' + CODE + '.tgz', 'NRP_CODE_SHA256': CODE,
        'NRP_CODE_COMMIT': 'c' * 40}


def pin_doc(**empty):
    doc = prod_doc(parallelism=1, env=False)
    doc['spec']['template']['spec']['containers'][0]['env'] = [
        {'name': k, 'value': '' if k in empty else v} for k, v in PINS.items()]
    return doc


def pinned(b, **empty):
    Path(b.t['stages'][0]['manifest']).write_text(json.dumps(pin_doc(**empty)))
    b.m.task_txn(b.name, lambda t: t.update(code=FAKE_CODE))


@pytest.mark.parametrize('empty', [('NRP_CODE_COMMIT',), ('NRP_CODE_SHA256',), ('NRP_CODE_URI',),
                                    ('NRP_CODE_COMMIT', 'NRP_CODE_SHA256', 'NRP_CODE_URI')])
def test_submit_refuses_a_stage_whose_code_pins_are_empty_and_applies_nothing(monitor, empty):
    with Blocked(monitor) as b:
        b.blocked = False
        pinned(b, **{k: True for k in empty})
        ok, msg = b.submit()
        assert not ok and msg.startswith('WAITING FOR RESHIP:') and 'nrp-task reship work-17' in msg
        assert all(k in msg for k in empty)
        assert b.applies == 0 and b.t['stages'][0]['state'] == 'pending'


def test_a_stage_with_empty_pins_waits_for_reship_without_a_failure_or_a_wake(monitor, capsys):
    with Blocked(monitor) as b:
        b.blocked = False
        b.m.task_txn(b.name, lambda t: t.update(failure=None))
        pinned(b, NRP_CODE_COMMIT=True)
        b.pass_()
        b.pass_()
        t = b.t
        stage = t['stages'][0]
        assert stage['state'] == 'pending' and stage['reship_wait'].startswith('WAITING FOR RESHIP:')
        assert t.get('failure') is None and t['status'] == 'running' and b.applies == 0 and not b.wakes
        log = (b.m.STATE / 'digest.log').read_text()
        assert log.count('"kind": "waiting-reship"') == 1                                      # one row, not one per pass
        monitor.cmd_task_list(SimpleNamespace())
        assert 'a=waiting for reship' in capsys.readouterr().out
        monitor.cmd_task_show(SimpleNamespace(name=b.name))
        assert 'waiting for reship' in capsys.readouterr().out


def test_status_counts_stages_waiting_for_reship(monitor, capsys):
    with Blocked(monitor) as b:
        b.m.task_txn(b.name, lambda t: t['stages'][0].update(state='pending', reship_wait='WAITING FOR RESHIP: x'))
        monitor.cmd_status(SimpleNamespace(quiet=False))
        assert '1 stage(s) waiting for reship' in capsys.readouterr().out


def test_after_reship_the_same_stage_is_submitted_and_the_marker_is_cleared(monitor):
    with Blocked(monitor) as b:
        b.blocked = False
        b.m.task_txn(b.name, lambda t: t.update(failure=None))
        pinned(b, NRP_CODE_COMMIT=True)
        b.pass_()
        assert b.t['stages'][0]['reship_wait']
        Path(b.t['stages'][0]['manifest']).write_text(json.dumps(pin_doc()))                   # nrp-task reship fills the pins
        with patch.object(mod(monitor, 'code_shipping'), 'ensure_bundle', return_value=None):
            b.pass_()
        stage = b.t['stages'][0]
        assert b.applies == 1 and stage['state'] == 'running' and 'reship_wait' not in stage


def test_a_manifest_that_ships_no_code_is_not_held(monitor):
    with Blocked(monitor) as b:
        b.blocked = False
        Path(b.t['stages'][0]['manifest']).write_text(json.dumps(prod_doc(parallelism=1, env=False)))
        b.m.task_txn(b.name, lambda t: t.update(code={'repo': '/x', 'clone': '/y', 'base': 'a' * 40}))
        ok, msg = b.submit()
        assert ok and b.applies == 1


# ---- 8b: handoff warning ---------------------------------------------------------------------------------------------

def test_the_no_handoff_warning_says_to_register_first_and_attach_later():
    text = registry.handoff_warning('handoff file h.md has no `## Registrar` heading')
    assert 'has no `## Registrar` heading' in text
    assert text.endswith('register first, then attach with `nrp-monitor task handoff NAME FILE`.')
