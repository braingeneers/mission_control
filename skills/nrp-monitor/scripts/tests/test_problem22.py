"""Problem 22 (hschweig-nup-p3-waveforms, 2026-12-10), three small issues a tester found with 8c863c5. Under test: the work_unit note of
`task stage --from-task` reads the final state (it named stages the same command had just changed); a --stage-json draft with a registered
id keeps the registered (pinned) manifest unless its own manifest has the same content; a 65-stage preview reads each manifest and the
sizing record once. Offline."""
import copy
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

from test_blocked_submit import Blocked
from test_escalation_costs import monitor  # noqa: F401  (fixture)
from test_problem21 import GB, many_prods, run, stage_of, task_file
from test_sizing_followups import CANARY_URIS, RECORD, World
from test_sizing_rollout import mod, prod_doc


def unpinned_doc():
    doc = prod_doc()
    doc['spec']['template']['spec']['containers'][0]['image'] = 'worker:latest'          # a repo manifest: no digest, no code pin
    doc['spec']['template']['spec']['containers'][0].pop('env')
    return doc


# ---- 1: the work_unit note reads the final state ---------------------------------------------------------------------------

def test_the_work_unit_note_does_not_name_stages_the_same_command_just_changed(monitor, tmp_path, capsys):
    with Blocked(monitor) as b, World(b) as w:
        many_prods(w, b, 6)                                                       # a, p1 .. p5 share the record
        path = task_file(tmp_path, [{'id': s['id'], 'sizing': {'work_unit': 'bytes'}} for s in b.t['stages'][1:]])
        assert run(w, b, from_task=path) == 0
        out = capsys.readouterr().out
        assert '6 stage(s) changed' in out and 'note:' not in out, out             # every stage of the record agrees now


def test_the_note_names_only_the_stages_that_still_disagree_after_all_changes(monitor, tmp_path, capsys):
    with Blocked(monitor) as b, World(b) as w:
        many_prods(w, b, 6)
        path = task_file(tmp_path, [{'id': s['id'], 'sizing': {'work_unit': 'bytes'}} for s in b.t['stages'][1:5]])    # a, p1, p2, p3
        assert run(w, b, from_task=path) == 0
        out = capsys.readouterr().out
        assert 'note: 2 other stage(s) sharing this record still declare another work_unit than bytes (p4, p5)' in out, out
        assert 'p1' not in out.split('note:')[1] and 'p3' not in out.split('note:')[1]


def test_a_single_stage_change_still_notes_the_rest_of_its_record(monitor, capsys):
    with Blocked(monitor) as b, World(b) as w:
        many_prods(w, b, 3)
        assert run(w, b, 'a', work_unit='bytes') == 0
        assert 'note: 2 other stage(s) sharing this record still declare another work_unit than bytes (p1, p2)' in capsys.readouterr().out


# ---- 2: draft manifests ----------------------------------------------------------------------------------------------

def drafts_file(tmp_path, items, name='draft.json'):
    path = tmp_path / name
    path.write_text(json.dumps({'stages': items}))
    return str(path)


def gate_args(b, path, **kw):
    return SimpleNamespace(name=b.name, stage=kw.pop('stage', None), stage_json=path, manifest=None, **kw)


def test_a_same_id_draft_with_an_unpinned_manifest_keeps_the_registered_manifest_and_says_so(monitor, tmp_path, capsys):
    with Blocked(monitor) as b, World(b) as w:
        many_prods(w, b, 4)
        unpinned = tmp_path / 'repo-manifest.json'
        unpinned.write_text(json.dumps(unpinned_doc()))
        items = [{'id': s['id'], 'input_bytes': 50 * GB, 'manifest': str(unpinned), 'sizing': dict(s['sizing'])} for s in b.t['stages'][1:]]
        args = gate_args(b, drafts_file(tmp_path, items))
        view, stages, err = w.sizing.preview_target(args)
        assert err is None
        assert [x['manifest'] for x in stages] == [stage_of(b, x['id'])['manifest'] for x in stages]    # the monitor's pinned copy
        assert all('manifest_kept' not in x for x in stages)
        err_text = capsys.readouterr().err
        assert err_text.count('note: kept the registered (pinned) manifest of 4 stage(s)') == 1 and err_text.count('\n') == 1
        # the whole preview now judges the pinned manifest, not "requires pinned images"
        w.store[RECORD] = None
        assert w.sizing.cmd_sizing_gate(args) == 1
        out = capsys.readouterr().out
        assert 'requires pinned images' not in out and 'sizing record is missing' in out


def test_the_same_draft_with_a_new_id_keeps_its_own_manifest_and_is_still_held_for_pins(monitor, tmp_path, capsys):
    with Blocked(monitor) as b, World(b) as w:
        unpinned = tmp_path / 'repo-manifest.json'
        unpinned.write_text(json.dumps(unpinned_doc()))
        items = [{'id': 'brand-new', 'input_bytes': 50 * GB, 'manifest': str(unpinned), 'sizing': dict(stage_of(b, 'a')['sizing'])}]
        assert w.sizing.cmd_sizing_gate(gate_args(b, drafts_file(tmp_path, items))) == 1
        captured = capsys.readouterr()
        assert 'requires pinned images' in captured.out and 'kept the registered' not in captured.err


def test_a_draft_manifest_with_the_registered_content_is_used_without_a_note(monitor, tmp_path, capsys):
    with Blocked(monitor) as b, World(b) as w:
        copy_path = tmp_path / 'same.json'
        shutil.copy(stage_of(b, 'a')['manifest'], copy_path)
        args = gate_args(b, drafts_file(tmp_path, [{'id': 'a', 'input_bytes': 50 * GB, 'manifest': str(copy_path)}]))
        view, stages, err = w.sizing.preview_target(args)
        assert err is None and stages[0]['manifest'] == str(copy_path)
        assert capsys.readouterr().err == ''


def test_a_same_id_draft_that_changes_identity_is_still_refused_whatever_its_manifest(monitor, tmp_path):
    with Blocked(monitor) as b, World(b) as w:
        unpinned = tmp_path / 'repo-manifest.json'
        unpinned.write_text(json.dumps(unpinned_doc()))
        sizing = dict(stage_of(b, 'a')['sizing'], process_count=4)
        args = gate_args(b, drafts_file(tmp_path, [{'id': 'a', 'manifest': str(unpinned), 'sizing': sizing}]))
        out = w.sizing.preview_target(args)
        assert out[0] is None and "different sizing.process_count (4, registered 1)" in out[2]


# ---- 3: a many-stage preview does each read once ------------------------------------------------------------------

def test_a_65_stage_preview_parses_each_manifest_and_reads_the_record_once(monitor, tmp_path, capsys):
    with Blocked(monitor) as b, World(b) as w:
        many_prods(w, b, 65)
        d = tmp_path / 'm'
        d.mkdir()

        def own(t):
            for s in t['stages'][1:]:
                p = d / (s['id'] + '.json')
                p.write_text(json.dumps(prod_doc(parallelism=1)))
                s['manifest'] = str(p)
        b.m.task_txn(b.name, own)
        ident_args = SimpleNamespace(name=b.name, stage='a', stage_json=None, manifest=None)
        assert w.sizing.cmd_sizing_identity(ident_args) == 0
        ident = json.loads(capsys.readouterr().out)
        w.store[RECORD] = dict(w.sizing.build_sizing_record(b.t, stage_of(b, 'a'), w.sizing.stage_doc(stage_of(b, 'a')),
                                                           [w.store[u] for u in CANARY_URIS]), identity=ident)
        reads, parses = [], []
        registry = mod(b.m, 'task.registry')
        real_doc, real_s3 = registry.manifest_doc, w.sizing.read_s3_json
        registry.manifest_doc = lambda path: parses.append(path) or real_doc(path)
        w.sizing.read_s3_json = lambda uri: reads.append(uri) or real_s3(uri)
        try:
            drafts = [{'id': s['id'], 'input_bytes': 50 * GB, 'manifest': s['manifest'], 'sizing': dict(s['sizing'])} for s in b.t['stages'][1:]]
            args = gate_args(b, drafts_file(tmp_path, drafts))
            assert w.sizing.cmd_sizing_gate(args) == 0
            out = capsys.readouterr().out
        finally:
            registry.manifest_doc, w.sizing.read_s3_json = real_doc, real_s3
        assert '65 stages previewed: 65 pass, 0 held' in out
        assert reads == [RECORD]                                                   # one S3 read for 65 stages sharing the record
        assert len(parses) == len(set(parses)) <= 66                              # every manifest (65 stages + the canary) parsed once, not once per sibling
        # outside a preview nothing is cached: the monitor's passes always read the current file
        assert w.sizing.PREVIEW is None
        first = w.sizing.stage_doc(stage_of(b, 'a'))
        Path(stage_of(b, 'a')['manifest']).write_text(json.dumps(prod_doc(parallelism=7)))
        assert w.sizing.stage_doc(stage_of(b, 'a'))['spec']['parallelism'] == 7 != first['spec']['parallelism']
