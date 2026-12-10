"""NRP preflight is never skipped silently (lookup order env > config > plugins, refusal, --no-preflight), and
`task handoff NAME FILE --replace` updates the Registrar of an attached handoff. Offline."""
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from nrp_monitor import state  # noqa: E402
from nrp_monitor.task import registry  # noqa: E402
from test_handoff import Base, REGISTRAR, handoff_text, sections, sha  # noqa: E402


def script(path, text="print('RESULT=ok')\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path / 'home'))
    monkeypatch.delenv('NRP_PREFLIGHT_PATH', raising=False)
    monkeypatch.setattr(state, 'OWNER', {})
    return tmp_path


# ---- a: lookup order -----------------------------------------------------------------------------------------------

def test_lookup_order_is_env_then_config_then_official_skill_then_plugins_then_bundled(home, monkeypatch):
    assert registry.preflight_script() == registry.BUNDLED_PREFLIGHT         # nothing else installed: the pinned copy ships in the package
    plugin = script(home / 'home/.claude/plugins/cache/nrp/scripts/nrp_preflight.py')
    assert registry.preflight_script() == plugin
    skill = script(home / 'home/.claude/skills/nrp/scripts/nrp_preflight.py')
    assert registry.preflight_script() == skill
    configured = script(home / 'configured.py')
    from_env = script(home / 'env.py')
    monkeypatch.setattr(state, 'OWNER', {'preflight_path': str(configured)})
    assert registry.preflight_script() == configured
    monkeypatch.setenv('NRP_PREFLIGHT_PATH', str(from_env))
    assert registry.preflight_script() == from_env


def test_the_bundled_copy_is_the_pinned_upstream_file():
    """UPSTREAM.md records the sha256 of the unmodified upstream script; the copy must still match it."""
    import hashlib
    vendor = registry.BUNDLED_PREFLIGHT.parent
    sha = hashlib.sha256(registry.BUNDLED_PREFLIGHT.read_bytes()).hexdigest()
    assert sha in (vendor / 'UPSTREAM.md').read_text()
    assert (vendor / 'LICENSE').read_text().startswith('Apache License')
    assert not any(p.is_symlink() for p in vendor.rglob('*'))                # Braingeneers One's suite.py refuses symlinks


def test_the_bundled_copy_runs_and_checks_a_manifest(home, tmp_path):
    manifest = tmp_path / 'job.json'
    manifest.write_text('{"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "x"}, "spec": {"template": {"spec": {"containers": []}}}}')
    out = subprocess.run([sys.executable, str(registry.preflight_script()), str(manifest)], capture_output=True, text=True, timeout=60)
    assert 'RESULT=' in out.stdout, out.stdout + out.stderr


def test_nothing_configured_installed_or_bundled_finds_nothing(home, monkeypatch):
    monkeypatch.setattr(registry, 'BUNDLED_PREFLIGHT', home / 'gone/nrp_preflight.py')
    assert registry.preflight_script() is None
    with pytest.raises(state.ChainError, match='preflight unavailable: set preflight_path'):
        registry.run_preflight(TASK, [])


def test_a_configured_path_expands_the_home_marker(home, monkeypatch):
    monkeypatch.setenv('HOME', str(home / 'home'))
    monkeypatch.setattr(state, 'OWNER', {'preflight_path': '~/x/nrp_preflight.py'})
    assert registry.preflight_script() == home / 'home/x/nrp_preflight.py'


def test_the_config_key_is_read_from_config_json(tmp_path, monkeypatch):
    """OWNER comes from config.json: the key reaches the lookup without any environment variable."""
    import json
    cfg = tmp_path / 'config.json'
    cfg.write_text(json.dumps({'nrp_username': 'alice', 'preflight_path': str(script(tmp_path / 'nrp_preflight.py'))}))
    code = ("import sys; sys.path.insert(0, %r); from nrp_monitor import state; from nrp_monitor.task import registry; "
            "print(registry.preflight_script())" % str(Path(registry.__file__).resolve().parents[2]))
    env = {'HOME': str(tmp_path), 'PATH': '/usr/bin:/bin', 'NRP_MONITOR_STATE': str(tmp_path)}
    out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=env, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == str(tmp_path / 'nrp_preflight.py')


# ---- b: refuse instead of skipping -------------------------------------------------------------------------------------

TASK = {'stages': [{'manifest': 'a.yaml'}, {'manifest': 'b.yaml'}]}


def test_task_add_refuses_when_no_preflight_script_is_found(home, monkeypatch):
    monkeypatch.setattr(registry, 'BUNDLED_PREFLIGHT', home / 'gone/nrp_preflight.py')
    with pytest.raises(state.ChainError, match='preflight unavailable: set preflight_path'):
        registry.run_preflight(TASK, [])


def test_a_configured_path_that_is_not_a_file_also_refuses_and_says_which(home, monkeypatch):
    monkeypatch.setattr(state, 'OWNER', {'preflight_path': str(home / 'gone.py')})
    with pytest.raises(state.ChainError, match=r'preflight unavailable: set preflight_path.*gone\.py is not a file'):
        registry.run_preflight(TASK, [])


def test_a_task_without_manifests_needs_no_preflight(home):
    registry.run_preflight({'stages': [{'manifest': None}, {}]}, [])


def test_no_preflight_skips_it_only_when_asked_and_says_so(home):
    warnings = []
    registry.run_preflight(TASK, warnings, enabled=False)
    assert warnings == ['NRP preflight SKIPPED by --no-preflight (tests only)']


def test_the_script_runs_for_each_manifest_and_a_block_refuses(home, monkeypatch):
    stub = script(home / 'p.py', "import sys\nprint('BLOCK [x] bad' if sys.argv[1] == 'b.yaml' else 'RESULT=ok')\nsys.exit(2 if sys.argv[1] == 'b.yaml' else 0)\n")
    monkeypatch.setenv('NRP_PREFLIGHT_PATH', str(stub))
    with pytest.raises(state.ChainError, match='preflight failed for b.yaml'):
        registry.run_preflight(TASK, [])


def test_task_add_cli_takes_no_preflight_and_passes_it_on():
    seen = {}

    def fake(raw, src, by='session', parent=None, preflight=True):
        seen['preflight'] = preflight
        return 0
    for flag, expected in ((['--no-preflight'], False), ([], True)):
        with patch.object(registry, 'task_add_raw', fake), patch.object(registry, 'load_chain_file', lambda p: [{}]), \
                patch('nrp_monitor.wake.origin_overlay', lambda o, a: o):
            registry.cmd_task_add(SimpleNamespace(file='TASK.json', no_preflight=bool(flag)))
        assert seen['preflight'] is expected


def test_cmd_task_add_refuses_end_to_end_without_a_script(home, monkeypatch):
    monkeypatch.setattr(registry, 'BUNDLED_PREFLIGHT', home / 'gone/nrp_preflight.py')
    with patch.object(registry, 'load_chain_file', lambda p: [{}]), patch('nrp_monitor.wake.origin_overlay', lambda o, a: o), \
            patch.object(registry, 'validate_task', lambda raw, warn, plan_gpu=None: dict(
                name='alice-t', stages=[{'job': 'alice-j', 'manifest': 'a.yaml'}], code=None)), \
            patch.object(state, 'nrp_username', lambda: 'alice'):
        with pytest.raises(SystemExit, match='task refused: preflight unavailable: set preflight_path'):
            registry.cmd_task_add(SimpleNamespace(file='TASK.json', no_preflight=False))


# ---- c: task handoff --replace -----------------------------------------------------------------------------------------

NEW = ("Sam fixed the qc code (commit 4f2d) and re-registered nothing: stage a now builds the per-recording summary with the new "
       "empty-unit filter. A good result still has one row per recording. If it fails, check the filter first; do NOT drop recordings. "
       "Outputs stay under s3://braingeneersdev/sam/qc/. Failures go to the monitor's subagents first, this chat as a last resort, "
       "and the owner only after that.")


class Replace(Base):
    def attach_and_log(self):
        self.assertEqual(self.add()[0], 0)
        path = self.tdir() / 'handoff.md'
        path.write_text(path.read_text().replace('## Fix log\n\n', '## Fix log\n\n### 2026-12-10 12:00 UTC | fix agent | attempt 1\nTried the log.\n', 1))
        self.new = self.h.tmp / 'new.md'
        self.new.write_text(handoff_text(NEW))

    def test_replace_swaps_the_registrar_and_keeps_what_the_agents_wrote(self):
        self.attach_and_log()
        rc, out, err = self.h.wd('task', 'handoff', 'alice-t1', str(self.new), '--replace')
        self.assertEqual(rc, 0, err)
        self.assertIn('Registrar replaced', out)
        s = self.hand()
        self.assertEqual(s['Registrar'], NEW)
        self.assertIn('Tried the log.', s['Fix log'])
        self.assertEqual(sections((self.tdir() / 'handoff.orig.md').read_text())['Registrar'], NEW)   # the restore source follows
        self.assertEqual(self.h.task()['handoff']['registrar_sha256'], sha(NEW))
        self.assertTrue(self.h.task()['handoff']['replaced'])
        rc, shown, _ = self.h.wd('task', 'show', 'alice-t1')
        self.assertIn('Registrar intact', shown)
        self.assertTrue(any('Registrar replaced by a person' in e['msg'] if isinstance(e, dict) else 'Registrar replaced by a person' in str(e)
                            for e in self.h.task()['events']))
        digest = (self.h.state / 'digest.log').read_text()
        self.assertIn('"kind": "handoff-replaced"', digest)

    def test_without_replace_the_registrar_is_still_written_once_and_the_error_names_the_option(self):
        self.attach_and_log()
        rc, _, err = self.h.wd('task', 'handoff', 'alice-t1', str(self.new))
        self.assertNotEqual(rc, 0)
        self.assertIn('already has a handoff', err)
        self.assertIn('--replace', err)
        self.assertEqual(self.hand()['Registrar'], REGISTRAR)

    def test_replace_on_a_task_without_a_handoff_just_attaches(self):
        self.assertEqual(self.add(handoff=None)[0], 0)
        self.new = self.h.tmp / 'new.md'
        self.new.write_text(handoff_text(NEW))
        rc, out, err = self.h.wd('task', 'handoff', 'alice-t1', str(self.new), '--replace')
        self.assertEqual(rc, 0, err)
        self.assertIn('handoff attached', out)
        self.assertEqual(self.hand()['Registrar'], NEW)

    def test_a_bad_replacement_file_is_refused_and_changes_nothing(self):
        self.attach_and_log()
        (self.h.tmp / 'bad.md').write_text('no headings here\n')
        rc, _, err = self.h.wd('task', 'handoff', 'alice-t1', str(self.h.tmp / 'bad.md'), '--replace')
        self.assertNotEqual(rc, 0)
        self.assertIn('Registrar', err)
        self.assertEqual(self.hand()['Registrar'], REGISTRAR)

    def test_a_thin_replacement_warns(self):
        self.attach_and_log()
        (self.h.tmp / 'thin.md').write_text(handoff_text('short'))
        rc, _, err = self.h.wd('task', 'handoff', 'alice-t1', str(self.h.tmp / 'thin.md'), '--replace')
        self.assertEqual(rc, 0)
        self.assertIn('warning', err)
