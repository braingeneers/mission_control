"""Problem 21 (hschweig-nup-p3-waveforms, 2026-12-10): bytes mode worked, but a registered task had no command to declare `input_bytes` /
`input_gb` / `sizing.work_unit` on its stages, and a --stage-json draft with the id of a registered completed canary replaced it (its record
was ignored). Under test: `task stage NAME STAGE --input-bytes|--input-gb|--work-unit`, `task stage NAME --from-task TASK.json`, their
validation, the refusal on running/done stages (a done canary may take its bytes), and the preview overlay of same-id drafts. Offline."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_blocked_submit import Blocked
from test_escalation_costs import monitor  # noqa: F401  (fixture)
from test_sizing_followups import CANARY_URIS, RECORD, World, short_record
from test_sizing_rollout import GIB, ledger, prod_doc, sz  # noqa: F401

GB = 10**9
TESTER_CANARY = [49970060223, 49999919164, 49975754068]
HEAVIEST = 49999844160


def stage_args(name, stage=None, **kw):
    base = dict(name=name, stage=stage, resumable=False, done_s3=None, exclude_node=None,
                input_bytes=None, input_gb=None, work_unit=None, from_task=None)
    return SimpleNamespace(**dict(base, **kw))


def run(w, b, stage=None, **kw):
    return w.m.cmd_task_stage(stage_args(b.name, stage, **kw))


def refused(w, b, match, stage=None, **kw):
    with pytest.raises(SystemExit, match=match):
        run(w, b, stage, **kw)


def many_prods(w, b, n=4):
    """The combined World task with `n` production stages sharing the record: a, p1 .. p{n-1}."""
    def add(t):
        template = t['stages'][1]
        for i in range(1, n):
            t['stages'].append(dict(copy.deepcopy(template), id=f'p{i}', job=f'work-p{i}', done_s3=[f's3://b/out{i}']))
    b.m.task_txn(b.name, add)


def task_file(tmp_path, stages, name='TASK.json'):
    path = tmp_path / name
    path.write_text(json.dumps({'name': 'x', 'stages': stages}))
    return str(path)


def stage_of(b, sid):
    return next(s for s in b.t['stages'] if s['id'] == sid)


def test_input_bytes_and_gb_set_the_registered_stage_and_log_an_event(monitor):
    with Blocked(monitor) as b, World(b) as w:
        assert run(w, b, 'a', input_gb='49.9') == 0
        assert stage_of(b, 'a')['input_bytes'] == int(49.9 * GB)
        assert run(w, b, 'a', input_bytes='50000000000') == 0
        assert stage_of(b, 'a')['input_bytes'] == 50 * GB and 'input_gb' not in stage_of(b, 'a')
        assert any('stage a: input_bytes 50.0 GB set by operator' in e for e in b.t['events'])
        before = list(b.t['events'])
        assert run(w, b, 'a', input_bytes='50000000000') == 0                      # unchanged: no event
        assert b.t['events'] == before


def test_a_canary_takes_one_number_or_one_entry_per_pod(monitor):
    with Blocked(monitor) as b, World(b) as w:                                      # probe runs 3 pods
        assert run(w, b, 'probe', input_bytes=','.join(map(str, TESTER_CANARY))) == 0
        assert stage_of(b, 'probe')['input_bytes'] == TESTER_CANARY                 # a done canary may take its bytes
        assert run(w, b, 'probe', input_gb='50,50,20') == 0
        assert stage_of(b, 'probe')['input_bytes'] == [50 * GB, 50 * GB, 20 * GB]
        assert run(w, b, 'probe', input_gb='50') == 0 and stage_of(b, 'probe')['input_bytes'] == 50 * GB
        refused(w, b, 'measuring Job of 3 pod.*2 values', 'probe', input_gb='50,50')
        assert stage_of(b, 'probe')['input_bytes'] == 50 * GB


def test_validation_is_the_registration_rule(monitor):
    with Blocked(monitor) as b, World(b) as w:
        for bad in ('abc', '0', '-5', '1,,2', '50,0', ''):
            if bad == '':
                continue                                                            # argparse never passes an empty value to us as set
            refused(w, b, 'stage sizing refused', 'a', input_gb=bad)
        refused(w, b, 'not both', 'a', input_gb='1', input_bytes='1')
        refused(w, b, 'has no stage nope', 'nope', input_gb='1')
        refused(w, b, 'no sizing block', 'probe', work_unit='bytes')                # the measuring Job has no sizing block
        refused(w, b, 'work_unit must be', 'a', work_unit='files')
        refused(w, b, 'own command', 'a', input_gb='1', resumable=True)
        assert 'input_bytes' not in stage_of(b, 'a')


def test_work_unit_is_set_on_a_production_stage_and_clears_its_stale_hold(monitor):
    with Blocked(monitor) as b, World(b) as w:
        many_prods(w, b, 3)
        b.m.task_txn(b.name, lambda t: stage_of_in(t, 'a').update(sizing_hold='SIZING HOLD: canary batch shorter than production'))
        assert run(w, b, 'a', work_unit='bytes') == 0
        assert stage_of(b, 'a')['sizing']['work_unit'] == 'bytes' and 'sizing_hold' not in stage_of(b, 'a')
        assert stage_of(b, 'a')['sizing']['input_tier'] == 't' and stage_of(b, 'a')['sizing']['process_count'] == 1     # identity untouched
        assert any('stage a: sizing.work_unit bytes set by operator' in e for e in b.t['events'])
        assert 'work_unit' not in stage_of(b, 'p1')['sizing']


def stage_of_in(t, sid):
    return next(s for s in t['stages'] if s['id'] == sid)


def test_a_running_or_done_stage_refuses_changes_to_its_own_fields(monitor):
    with Blocked(monitor) as b, World(b) as w:
        for state in ('running', 'done'):
            b.m.task_txn(b.name, lambda t, state=state: stage_of_in(t, 'a').update(state=state))
            refused(w, b, f'stage a is {state}', 'a', input_gb='1')
            refused(w, b, f'stage a is {state}', 'a', work_unit='bytes')
        assert 'input_bytes' not in stage_of(b, 'a') and 'work_unit' not in stage_of(b, 'a')['sizing']
        b.m.task_txn(b.name, lambda t: stage_of_in(t, 'probe').update(state='running'))
        refused(w, b, 'stage probe is running', 'probe', input_gb='1')
        assert not any('input_bytes' in s for s in b.t['stages'])


def test_from_task_copies_only_the_sizing_fields_of_matching_stages(monitor, tmp_path):
    with Blocked(monitor) as b, World(b) as w:
        many_prods(w, b, 3)
        before = copy.deepcopy(b.t)
        path = task_file(tmp_path, [
            {'id': 'probe', 'input_bytes': TESTER_CANARY, 'job': 'other-job', 'state': 'pending', 'sizing_canary': False},
            {'id': 'a', 'input_gb': 49.99, 'sizing': {'work_unit': 'bytes', 'process_count': 9, 'input_tier': 'zzz', 'items_per_pod': 99, 'record': 's3://x/y'}},
            {'id': 'p1', 'input_bytes': HEAVIEST, 'sizing': {'work_unit': 'bytes'}},
            {'id': 'p2', 'purpose': 'nothing about sizing here'}])
        assert run(w, b, from_task=path) == 0
        after = b.t
        assert stage_of(b, 'probe')['input_bytes'] == TESTER_CANARY
        assert stage_of(b, 'a')['input_bytes'] == int(49.99 * GB) and stage_of(b, 'a')['sizing']['work_unit'] == 'bytes'
        assert stage_of(b, 'p1')['input_bytes'] == HEAVIEST and stage_of(b, 'p1')['sizing']['work_unit'] == 'bytes'
        assert 'input_bytes' not in stage_of(b, 'p2') and 'work_unit' not in stage_of(b, 'p2')['sizing']
        # nothing else moved: same jobs, states, sizing identity and items_per_pod
        for sid in ('probe', 'a', 'p1', 'p2'):
            x, y = copy.deepcopy(stage_of(b, sid)), copy.deepcopy(stage_of_in(before, sid))
            for k in ('input_bytes', 'input_gb'):
                x.pop(k, None), y.pop(k, None)
            x.get('sizing', {}).pop('work_unit', None)
            assert x == y, sid
        assert sum('stages: sizing fields' in e for e in after['events']) == 1       # one event for the batch


def test_from_task_refuses_unknown_ids_and_applies_nothing_on_any_error(monitor, tmp_path):
    with Blocked(monitor) as b, World(b) as w:
        many_prods(w, b, 2)
        before = json.dumps(b.t, sort_keys=True)
        refused(w, b, 'does not have: ghost', from_task=task_file(tmp_path, [{'id': 'a', 'input_gb': 50}, {'id': 'ghost', 'input_gb': 50}]))
        refused(w, b, 'does not have: ghost', from_task=task_file(tmp_path, [{'id': 'ghost'}]))
        refused(w, b, 'input_gb must be a positive', from_task=task_file(tmp_path, [{'id': 'a', 'input_gb': 50}, {'id': 'p1', 'input_gb': [50, 0]}]))
        refused(w, b, 'work_unit must be', from_task=task_file(tmp_path, [{'id': 'a', 'sizing': {'work_unit': 'files'}}]))
        refused(w, b, 'measuring Job of 3 pod', from_task=task_file(tmp_path, [{'id': 'probe', 'input_gb': [50, 50]}]))
        refused(w, b, 'no sizing block', from_task=task_file(tmp_path, [{'id': 'probe', 'sizing': {'work_unit': 'bytes'}}]))
        refused(w, b, 'cannot read', from_task=str(tmp_path / 'missing.json'))
        refused(w, b, 'takes no STAGE', 'a', from_task=task_file(tmp_path, [{'id': 'a', 'input_gb': 50}]))
        refused(w, b, 'do not combine', from_task=task_file(tmp_path, [{'id': 'a', 'input_gb': 50}]), input_gb='1')
        assert json.dumps(b.t, sort_keys=True) == before


def test_from_task_refuses_all_when_one_stage_is_running_but_skips_unchanged_ones(monitor, tmp_path):
    with Blocked(monitor) as b, World(b) as w:
        many_prods(w, b, 3)
        assert run(w, b, 'p1', input_gb='50') == 0
        b.m.task_txn(b.name, lambda t: stage_of_in(t, 'p1').update(state='running'))
        path = task_file(tmp_path, [{'id': 'p1', 'input_gb': 50}, {'id': 'a', 'input_gb': 50}])
        assert run(w, b, from_task=path) == 0                                       # p1 already has 50 GB: unchanged, so not a change to a running stage
        assert stage_of(b, 'a')['input_bytes'] == 50 * GB
        refused(w, b, 'stage p1 is running', from_task=task_file(tmp_path, [{'id': 'p1', 'input_gb': 40}, {'id': 'p2', 'input_gb': 40}], 'T2.json'))
        assert 'input_bytes' not in stage_of(b, 'p2')


# ---- the preview overlay -----------------------------------------------------------------------------------------

def draft_stages_file(tmp_path, w, stages):
    manifest = str(Path(w.b.t['stages'][1]['manifest']))
    items = [dict(s, manifest=s.get('manifest', manifest)) for s in stages]
    path = tmp_path / 'draft-task.json'
    path.write_text(json.dumps({'stages': items}))
    return str(path)


def preview_gate(w, b, tmp_path, stages, stage=None, **kw):
    path = draft_stages_file(tmp_path, w, stages)
    return SimpleNamespace(name=b.name, stage=stage, stage_json=path, manifest=None, **kw)


def test_a_draft_with_a_registered_id_keeps_its_state_and_record_and_overlays_only_sizing(monitor, tmp_path):
    with Blocked(monitor) as b, World(b) as w:
        canary = stage_of(b, 'probe')
        draft_canary = {'id': 'probe', 'input_gb': 50, 'state': 'pending', 'done_s3': ['s3://zzz/other'], 'sizing_canary': False, 'job': 'zzz'}
        draft_prod = {'id': 'a', 'input_bytes': 50 * GB, 'state': 'running', 'sizing': {'work_unit': 'bytes', 'items_per_pod': 7}}
        args = preview_gate(w, b, tmp_path, [draft_canary, draft_prod])
        drafts, _, err = w.sizing.draft_stages(args)
        merged, err = w.sizing.overlay_drafts(b.t, drafts)
        assert err is None
        probe, a = merged
        assert probe['state'] == 'done' and probe['sizing_canary'] is True and probe['done_s3'] == canary['done_s3'] and probe['job'] == canary['job']
        assert probe['input_gb'] == 50 and 'input_bytes' not in probe               # the draft's declaration wins whatever key it uses
        assert a['state'] == 'pending' and a['done_s3'] == ['s3://b/out'] and a['input_bytes'] == 50 * GB
        assert a['sizing']['work_unit'] == 'bytes' and a['sizing']['items_per_pod'] == 7
        assert a['sizing']['record'] == RECORD and a['sizing']['canary'] == 'probe'
        assert w.b.t == b.t and 'input_gb' not in stage_of(b, 'probe')                # nothing registered or written


def test_a_same_id_draft_with_other_identity_sizing_is_refused_not_silently_overridden(monitor, tmp_path):
    with Blocked(monitor) as b, World(b) as w:
        sizing = dict(stage_of(b, 'a')['sizing'], input_tier='other')
        args = preview_gate(w, b, tmp_path, [{'id': 'a', 'sizing': sizing}])
        out = w.sizing.preview_target(args)
        assert out[0] is None and "different sizing.input_tier ('other', registered 't')" in out[2]
        assert 'use another id' in out[2]


def test_the_preview_of_a_same_id_canary_draft_still_sees_the_registered_record(monitor, tmp_path, capsys):
    rows = short_record(items=5)['samples']
    with Blocked(monitor) as b, World(b, rows=rows, sizing={'work_unit': 'bytes'}) as w:
        draft = [{'id': 'probe', 'input_bytes': TESTER_CANARY, 'manifest': stage_of(b, 'probe')['manifest']},
                 {'id': 'a', 'input_bytes': HEAVIEST, 'sizing': dict(stage_of(b, 'a')['sizing'])}]
        args = preview_gate(w, b, tmp_path, draft, stage='a')
        assert w.sizing.cmd_sizing_identity(args) == 0
        ident = json.loads(capsys.readouterr().out)
        w.store[RECORD] = dict(w.sizing.build_sizing_record(b.t, stage_of(b, 'a'), w.sizing.stage_doc(stage_of(b, 'a')),
                                                           [w.store[u] for u in CANARY_URIS]), identity=ident)
        assert w.sizing.cmd_sizing_gate(args) == 0, capsys.readouterr().out
        capsys.readouterr()
        # the same draft without the canary overlay is judged on the registered canary, which declares no bytes: held, never "no record"
        no_canary = preview_gate(w, b, tmp_path, draft[1:], stage='a')
        assert w.sizing.cmd_sizing_gate(no_canary) == 1
        out = capsys.readouterr().out
        assert 'declares no input_bytes' in out and 'completed measuring Job' not in out


# ---- the tester's shape, end to end --------------------------------------------------------------------------------

def test_the_testers_shape_a_three_pod_canary_and_many_bytes_prods_pass_at_95_percent_of_the_heaviest(monitor, tmp_path, capsys):
    rows = short_record(items=5)['samples']                                           # 5 items per canary pod; production would say 20
    with Blocked(monitor) as b, World(b, rows=rows) as w:
        many_prods(w, b, 5)
        prods = [dict(id=s['id'], input_bytes=HEAVIEST - 1000 * i, process_count=1, sizing=dict(work_unit='bytes'))
                 for i, s in enumerate(b.t['stages'][1:])]
        prods[0]['input_bytes'] = HEAVIEST
        path = task_file(tmp_path, [{'id': 'probe', 'input_bytes': TESTER_CANARY}] + prods)

        def gate():
            ident_args = SimpleNamespace(name=b.name, stage='a', stage_json=None, manifest=None)
            assert w.sizing.cmd_sizing_identity(ident_args) == 0
            ident = json.loads(capsys.readouterr().out)
            w.store[RECORD] = dict(w.sizing.build_sizing_record(b.t, stage_of(b, 'a'), w.sizing.stage_doc(stage_of(b, 'a')),
                                                               [w.store[u] for u in CANARY_URIS]), identity=ident)
            code = w.sizing.cmd_sizing_gate(ident_args)
            return code, capsys.readouterr().out

        code, out = gate()                                                            # before: the item rule, 5 measured against the default
        assert run(w, b, from_task=path) == 0
        capsys.readouterr()
        assert [stage_of(b, s['id'])['sizing']['work_unit'] for s in prods] == ['bytes'] * len(prods)
        assert stage_of(b, 'probe')['input_bytes'] == TESTER_CANARY
        assert max(TESTER_CANARY) >= 0.95 * max(stage_of(b, s['id'])['input_bytes'] for s in prods)
        code, out = gate()
        assert code == 0 and out.startswith('PASS:'), out
        run(w, b, 'probe', input_bytes='40000000000,40000000000,40000000000')        # a canary under 95% of the heaviest production pod
        capsys.readouterr()
        code, out = gate()
        assert code == 1 and 'canary batch smaller than production in bytes' in out, out
        run(w, b, 'probe', input_bytes=','.join(map(str, TESTER_CANARY)))
        run(w, b, 'p3', input_gb='80')                                                # one heavier production stage of the record
        capsys.readouterr()
        code, out = gate()
        assert code == 1 and '80.0 GB per production pod' in out, out
