"""Sizing follow-ups: draft previews (--stage-json), automatic records and the combined task flow, cross-task canaries,
many one-pod Jobs sharing one record, small GPU stages, short-run canaries and the canary-stage messages. Offline."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from test_blocked_submit import Blocked
from test_escalation_costs import monitor  # noqa: F401  (fixture)
from test_sizing_rollout import CODE, DIGEST, GIB, IDENT, good_record, ledger, mod, prod_doc, sample, sz  # noqa: F401

CANARY_URIS = ['s3://b/m1', 's3://b/m2', 's3://b/m3']
RECORD = 's3://b/rec.json'


def gpu_doc(parallelism=1):
    doc = prod_doc(parallelism=parallelism)
    for kind in ('requests', 'limits'):
        doc['spec']['template']['spec']['containers'][0]['resources'][kind]['nvidia.com/gpu'] = '1'
    return doc


class World:
    """A Blocked task with a done measuring Job `probe` (3 pods) and a production stage `a` after it, plus a fake S3."""

    def __init__(self, b, parallelism=20, rows=None, sizing=None):
        self.b, self.m = b, b.m
        self.sizing = mod(b.m, 'sizing')
        self.store = {}
        d = Path(b.t['stages'][0]['manifest']).parent
        self.canary_manifest = d / 'canary.json'
        self.canary_manifest.write_text(json.dumps(prod_doc(parallelism=3)))
        Path(b.t['stages'][0]['manifest']).write_text(json.dumps(prod_doc(parallelism=parallelism)))
        rows = rows or good_record()['samples']
        for uri, row in zip(CANARY_URIS, rows):
            self.store[uri] = {'ok': True, 'nrp_sizing': [row]}
        block = {'canary': 'probe', 'record': RECORD, 'input_tier': 't', 'process_count': 1}
        block.update(sizing or {})

        def edit(t):
            t['stages'][0].update(after=['probe'], state='pending', sizing=block, done_s3=['s3://b/out'])
            t['stages'].insert(0, dict(id='probe', job='work-probe', state='done', attempt=1, manifest=str(self.canary_manifest),
                                       sizing_canary=True, done_s3=list(CANARY_URIS), done_ts=500, after=[], resource_group='workers'))
        b.m.task_txn(b.name, edit)
        self.patches = [patch.object(self.sizing, 'read_s3_json', lambda uri: self.store.get(uri)),
                        patch.object(self.sizing, 'write_sizing_record', self.write),
                        patch.object(self.sizing, 'account_ledger', lambda *a, **k: ledger()),
                        patch.object(mod(b.m, 'code_shipping'), 'ensure_bundle', return_value=None)]
        self.wakes = []
        self.patches.append(patch.object(mod(b.m, 'ladder'), 'to_coordinator', lambda n, text, *a, **k: self.wakes.append(text)))

    def write(self, uri, record):
        self.store[uri] = record
        return True, ''

    def __enter__(self):
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()

    def digest(self):
        path = self.m.STATE / 'digest.log'
        return path.read_text() if path.exists() else ''


# ---- 4a: the combined task flows on its own ----------------------------------------------------------------------------

def test_a_combined_task_flows_from_the_finished_canary_to_a_submitted_production_stage_and_wakes_nobody(monitor):
    with Blocked(monitor) as b:
        b.blocked = False
        with World(b) as w:
            b.pass_()
            assert RECORD in w.store and w.store[RECORD]['identity']['stage'] == 'a'
            stage = b.t['stages'][1]
            assert b.applies == 1 and stage['state'] == 'running' and stage['sizing_applied']['verdict'] == 'pass'
            assert stage['wave']['requested'] == 20 and stage['sizing_auto']['verdict'] == 'pass'
            assert w.wakes == []
            assert '"kind": "sizing-record"' in w.digest()


def test_a_refused_verdict_wakes_the_owner_once_and_the_stage_stays_held(monitor):
    rows = good_record()['samples']
    for row in rows:
        row['lowest_10m_anon_shmem_bytes'] = int(.3 * GIB)          # under 20% of the request: NRP-infeasible
    with Blocked(monitor) as b:
        b.blocked = False
        with World(b, rows=rows) as w:
            b.pass_()
            b.pass_()
            assert b.applies == 0 and b.t['stages'][1]['state'] == 'pending'
            assert len(w.wakes) == 1 and 'REFUSED' in w.wakes[0] and 'infeasible' in w.wakes[0]
            assert RECORD in w.store                                  # the evidence is still written, so sizing-gate shows the same refusal
            assert b.t['stages'][1]['sizing_auto']['verdict'] == 'refused'


def test_a_warmup_over_fifteen_minutes_is_a_refusal_wake(monitor):
    rows = good_record()['samples']
    rows[0]['time_to_band_seconds'] = 1000
    with Blocked(monitor) as b:
        b.blocked = False
        with World(b, rows=rows) as w:
            b.pass_()
            assert len(w.wakes) == 1 and '15-minute' in w.wakes[0]


def test_markers_without_nrp_sizing_rows_wake_the_owner_as_not_buildable(monitor):
    with Blocked(monitor) as b:
        b.blocked = False
        with World(b) as w:
            for uri in CANARY_URIS:
                w.store[uri] = {'ok': True}
            b.pass_()
            assert len(w.wakes) == 1 and 'could not be built' in w.wakes[0] and 'NRP_SIZING' in w.wakes[0]
            assert RECORD not in w.store


def test_unreadable_markers_are_retried_and_wake_only_after_three_passes(monitor):
    with Blocked(monitor) as b:
        b.blocked = False
        with World(b) as w:
            saved = dict(w.store)
            w.store.clear()
            b.pass_()
            b.pass_()
            assert w.wakes == []
            b.pass_()
            assert len(w.wakes) == 1 and 'after 3 passes' in w.wakes[0]
            w.store.update(saved)
            b.pass_()
            assert w.wakes and len(w.wakes) == 1                       # final: the stamp keys on the canary's finish, no repeat


def test_a_rerun_canary_is_judged_again_and_the_manual_command_still_works(monitor, capsys):
    with Blocked(monitor) as b:
        b.blocked = True
        with World(b) as w:
            b.pass_()
            first = b.t['stages'][1].get('sizing_auto', {})
            assert first.get('canary_done') == 500
            args = SimpleNamespace(name=b.name, stage='a', dry_run=False)
            assert w.sizing.cmd_sizing_record(args) == 0
            assert 'wrote ' + RECORD in capsys.readouterr().out


# ---- 1 + 5: draft previews and the canary messages --------------------------------------------------------------------

def draft_file(tmp_path, w, **over):
    stage = {'id': 'draft', 'manifest': str(Path(w.b.t['stages'][1]['manifest'])), 'sizing': dict(w.b.t['stages'][1]['sizing'])}
    stage.update(over)
    path = tmp_path / 'draft.json'
    path.write_text(json.dumps(stage))
    return str(path)


def test_identity_and_gate_preview_a_draft_stage_without_registering_anything(monitor, tmp_path, capsys):
    with Blocked(monitor) as b:
        with World(b) as w:
            before = json.dumps(b.t, sort_keys=True)
            draft_uri = 's3://b/draft-rec.json'
            path = draft_file(tmp_path, w, sizing=dict(w.b.t['stages'][1]['sizing'], record=draft_uri))
            args = SimpleNamespace(name=b.name, stage=None, stage_json=path, manifest=None)
            assert w.sizing.cmd_sizing_identity(args) == 0
            printed = json.loads(capsys.readouterr().out)
            assert printed['stage'] == 'draft' and printed['commit'] == CODE and printed['input_tier'] == 't'
            w.store[draft_uri] = dict(good_record(), identity=dict(printed))
            assert w.sizing.cmd_sizing_gate(args) == 0
            assert capsys.readouterr().out.startswith('PASS:')
            assert json.dumps(b.t, sort_keys=True) == before and not (b.m.STATE / 'digest.log').exists()


def test_the_preview_shows_the_refusal_the_real_gate_would_give(monitor, tmp_path, capsys):
    with Blocked(monitor) as b:
        with World(b) as w:
            args = SimpleNamespace(name=b.name, stage=None, stage_json=draft_file(tmp_path, w), manifest=None)
            assert w.sizing.cmd_sizing_gate(args) == 1                 # no record exists yet
            assert 'HELD: sizing record is missing' in capsys.readouterr().out
            w.b.m.task_txn(b.name, lambda t: t['stages'][0].update(state='running'))
            assert w.sizing.cmd_sizing_gate(args) == 1
            assert 'completed measuring Job' in capsys.readouterr().out


def test_a_draft_needs_a_manifest_and_valid_json(monitor, tmp_path, capsys):
    with Blocked(monitor) as b:
        with World(b) as w:
            bad = tmp_path / 'bad.json'
            bad.write_text('{nope')
            assert w.sizing.cmd_sizing_gate(SimpleNamespace(name=b.name, stage=None, stage_json=str(bad), manifest=None)) == 1
            assert 'cannot read' in capsys.readouterr().out
            bare = tmp_path / 'bare.json'
            bare.write_text(json.dumps({'sizing': {}}))
            assert w.sizing.cmd_sizing_identity(SimpleNamespace(name=b.name, stage=None, stage_json=str(bare), manifest=None)) == 1
            assert 'needs a manifest' in capsys.readouterr().out
            args = SimpleNamespace(name=b.name, stage=None, stage_json=str(bare), manifest=w.b.t['stages'][1]['manifest'])
            assert w.sizing.cmd_sizing_identity(args) == 1             # manifest given, but still no sizing block
            assert capsys.readouterr().out.strip() == 'no sizing block on this stage: run on the production stage, or use --stage-json'


def test_sizing_identity_on_a_canary_says_there_is_no_sizing_block_not_a_pinning_problem(monitor, capsys):
    with Blocked(monitor) as b:
        with World(b) as w:
            assert w.sizing.cmd_sizing_identity(SimpleNamespace(name=b.name, stage='probe', stage_json=None, manifest=None)) == 1
            out = capsys.readouterr().out.strip()
            assert out == 'no sizing block on this stage: run on the production stage, or use --stage-json'
            assert 'pinned' not in out


def test_sizing_gate_on_a_canary_says_it_is_exempt(monitor, capsys):
    with Blocked(monitor) as b:
        with World(b) as w:
            assert w.sizing.cmd_sizing_gate(SimpleNamespace(name=b.name, stage='probe', stage_json=None, manifest=None)) == 0
            assert capsys.readouterr().out.strip() == 'canary: exempt (measuring Job), no record needed'


# ---- 4b: a canary registered alone, in another task ------------------------------------------------------------------

def other_task(w, **over):
    other = copy.deepcopy(w.b.t)
    other['name'] = 'other-canary'
    other['stages'] = [dict(copy.deepcopy(w.b.t['stages'][0]), **over)]
    w.m.task_write(other)
    return other


def cross(w, **sizing):
    block = {'canary': 'other-canary/probe'}
    block.update(sizing)
    w.b.m.task_txn(w.b.name, lambda t: t['stages'][1].update(after=[], sizing=dict(t['stages'][1]['sizing'], **block)) or
                   t['stages'].remove(t['stages'][0]))


def test_a_cross_task_canary_must_declare_what_it_measured_and_it_must_match(monitor, capsys):
    with Blocked(monitor) as b:
        with World(b) as w:
            other_task(w)
            cross(w)
            stage = b.t['stages'][0]
            doc = prod_doc(parallelism=20)
            with pytest.raises(w.sizing.SizingHold, match='sizing-declare'):
                w.sizing.check_canary(b.t, stage, doc)
            declare = lambda tier, count: w.sizing.cmd_sizing_declare(
                SimpleNamespace(name='other-canary', stage='probe', input_tier=tier, process_count=count))
            assert declare('t', 1) == 0
            owner, canary, identity = w.sizing.check_canary(b.t, stage, doc)
            assert owner['name'] == 'other-canary' and canary['id'] == 'probe'
            declare('other-tier', 1)
            with pytest.raises(w.sizing.SizingHold, match='input tier'):
                w.sizing.check_canary(b.t, stage, doc)
            declare('t', 4)
            with pytest.raises(w.sizing.SizingHold, match='process count'):
                w.sizing.check_canary(b.t, stage, doc)


def test_a_cross_task_canary_with_other_code_or_images_is_refused(monitor):
    with Blocked(monitor) as b:
        with World(b) as w:
            other = other_task(w)
            other['stages'][0]['sizing_identity'] = {'input_tier': 't', 'process_count': 1}
            w.m.task_write(other)
            cross(w)
            changed = prod_doc(parallelism=3)
            changed['spec']['template']['spec']['containers'][0]['env'] = [{'name': 'NRP_CODE_SHA256', 'value': 'c' * 64}]
            Path(other['stages'][0]['manifest']).write_text(json.dumps(changed))
            with pytest.raises(w.sizing.SizingHold, match='code/image differs'):
                w.sizing.check_canary(b.t, b.t['stages'][0], prod_doc(parallelism=20))
            changed['spec']['template']['spec']['containers'][0]['env'] = [{'name': 'NRP_CODE_SHA256', 'value': CODE}]
            changed['spec']['template']['spec']['containers'][0]['image'] = 'img@sha256:' + 'd' * 64
            Path(other['stages'][0]['manifest']).write_text(json.dumps(changed))
            with pytest.raises(w.sizing.SizingHold, match='code/image differs'):
                w.sizing.check_canary(b.t, b.t['stages'][0], prod_doc(parallelism=20))


def test_a_cross_task_canary_that_is_not_done_or_not_a_canary_or_in_another_namespace_is_refused(monitor):
    with Blocked(monitor) as b:
        with World(b) as w:
            other = other_task(w, state='running')
            other['stages'][0]['sizing_identity'] = {'input_tier': 't', 'process_count': 1}
            w.m.task_write(other)
            cross(w)
            stage, doc = b.t['stages'][0], prod_doc(parallelism=20)
            with pytest.raises(w.sizing.SizingHold, match='completed measuring Job'):
                w.sizing.check_canary(b.t, stage, doc)
            other['stages'][0].update(state='done', sizing_canary=False)
            w.m.task_write(other)
            with pytest.raises(w.sizing.SizingHold, match='completed measuring Job'):
                w.sizing.check_canary(b.t, stage, doc)
            other['stages'][0].update(sizing_canary=True)
            other['namespace'] = 'elsewhere'
            w.m.task_write(other)
            with pytest.raises(w.sizing.SizingHold, match='completed measuring Job'):
                w.sizing.check_canary(b.t, stage, doc)


def test_a_cross_task_canary_flows_through_the_automatic_record_to_a_submit(monitor):
    with Blocked(monitor) as b:
        b.blocked = False
        with World(b) as w:
            other = other_task(w)
            other['stages'][0]['sizing_identity'] = {'input_tier': 't', 'process_count': 1}
            w.m.task_write(other)
            cross(w)
            b.pass_()
            assert w.wakes == [] and b.applies == 1 and RECORD in w.store
            assert 'other-canary/probe' in w.digest()


# ---- 4c: many one-pod Jobs share one record --------------------------------------------------------------------------

def shared_group(w, count, state='pending'):
    """`count` one-pod stages (a plus siblings) that declare the same record; no fanout flag anywhere."""
    base = Path(w.b.t['stages'][1]['manifest'])
    base.write_text(json.dumps(prod_doc(parallelism=1)))

    def edit(t):
        first = t['stages'][1]
        first['sizing'].pop('fanout', None)
        for i in range(count - 1):
            sibling = copy.deepcopy(first)
            sibling.update(id=f's{i}', job=f'work-s{i}', state=state, done_s3=[f's3://b/out{i}'])
            sibling.pop('submitted', None)
            t['stages'].append(sibling)
    w.m.task_txn(w.b.name, edit)


def test_stages_sharing_a_record_are_one_fanout_without_a_fanout_flag(monitor):
    with Blocked(monitor) as b:
        with World(b, parallelism=1) as w:
            doc = prod_doc(parallelism=1)
            stage = b.t['stages'][1]
            assert w.sizing.is_fanout(stage, doc, b.t)                 # a stage that declares a record is part of a fan-out, alone or not
            assert not w.sizing.is_fanout({'id': 'x'}, doc, b.t)       # a lone one-pod Job with no sizing block is not
            shared_group(w, 3)
            task = b.t
            assert w.sizing.is_fanout(task['stages'][1], doc, task) and len(w.sizing.group_stages(task, task['stages'][1])) == 3
            assert w.sizing.sizing_identity(task, task['stages'][1], doc)['stage'] == 'record:' + RECORD
            with pytest.raises(w.sizing.SizingHold, match='record'):    # gated like any fan-out: no record, no submit
                w.sizing.prepare_submission(task, task['stages'][1], doc, ledger())


def test_the_whole_group_counts_toward_the_equal_resources_threshold(sz):
    doc = prod_doc(parallelism=1)
    out = sz.apply_sizing_record({}, {'id': 'full', 'sizing': {'canary': 'probe', 'record': RECORD, 'input_tier': 't', 'process_count': 1}},
                                 doc, good_record(), 1, extra_pods=99)
    res = doc['spec']['template']['spec']['containers'][0]['resources']
    assert res['requests']['memory'] == res['limits']['memory'] and out['verdict'] == 'pass'
    alone = prod_doc(parallelism=1)
    sz.apply_sizing_record({}, {'id': 'full', 'sizing': {'canary': 'probe', 'record': RECORD, 'input_tier': 't', 'process_count': 1}},
                           alone, good_record(), 1, extra_pods=0)
    assert alone['spec']['template']['spec']['containers'][0]['resources']['requests']['memory'] != res['requests']['memory']


def test_a_shared_record_passes_and_opens_at_most_three_non_exempt_pods_per_ramp_window(monitor):
    with Blocked(monitor) as b:
        b.blocked = False
        with World(b, parallelism=1) as w:
            shared_group(w, 6)
            w.b.m.task_txn(b.name, lambda t: t['stages'].__setitem__(slice(0, 1), t['stages'][:1]))
            b.pass_()
            states = [s['state'] for s in b.t['stages'][1:]]
            assert states.count('running') == 3 and states.count('pending') == 3     # three per ramp window, never all at once
            assert 'ramp window' in w.digest()
            hold = b.t['stages'][1:]
            pending = next(s for s in hold if s['state'] == 'pending')
            assert pending.get('sizing_hold') and 'ramp window' in pending['sizing_hold']
            b.pass_(minutes=20)                                         # past the stage's ramp window: the next three open
            assert [s['state'] for s in b.t['stages'][1:]].count('running') == 6


def test_after_the_first_ten_pods_the_rest_wait_for_a_clean_measured_account(monitor):
    with Blocked(monitor) as b:
        with World(b, parallelism=1) as w:
            shared_group(w, 14)
            now = b.clock[0]

            def sent(t):
                for s in t['stages'][2:12]:
                    s.update(state='running', submitted=now - 3600)       # ten pods out, long past their ramp window
            b.m.task_txn(b.name, sent)
            task = b.t
            stage = task['stages'][1]
            doc = prod_doc(parallelism=1)
            why = w.sizing.group_hold(task, stage, doc, ledger(starting=1), False, 900, now)
            assert 'not been measured clean' in why
            assert 'not been measured clean' in w.sizing.group_hold(task, stage, doc, ledger(nrp=[{'pod': 'x'}]), False, 900, now)
            assert w.sizing.group_hold(task, stage, doc, ledger(), False, 900, now) == ''


def test_the_job_cap_counts_every_job_of_the_shared_record(monitor):
    with Blocked(monitor) as b:
        with World(b, parallelism=1) as w:
            shared_group(w, 5)
            task, doc = b.t, prod_doc(parallelism=1)
            w.store[RECORD] = dict(good_record(), identity=w.sizing.sizing_identity(task, task['stages'][1], doc))
            cap = monitor.max_jobs()
            with pytest.raises(w.sizing.SizingHold, match='no room'):
                w.sizing.prepare_submission(task, task['stages'][1], copy.deepcopy(doc), ledger(jobs=cap - 3))
            assert w.sizing.prepare_submission(task, task['stages'][1], copy.deepcopy(doc), ledger(jobs=cap - 6))['sizing']


def test_members_of_a_shared_record_must_agree_on_canary_tier_and_process_count(monitor):
    with Blocked(monitor) as b:
        with World(b, parallelism=1) as w:
            shared_group(w, 2)
            w.b.m.task_txn(b.name, lambda t: t['stages'][2]['sizing'].update(input_tier='other'))
            task = b.t
            w.store[RECORD] = good_record()
            with pytest.raises(w.sizing.SizingHold, match='different canary, input tier, process count or work unit'):
                w.sizing.prepare_submission(task, task['stages'][1], prod_doc(parallelism=1), ledger())


def test_the_record_is_judged_for_every_stage_of_the_group_when_it_is_written(monitor):
    with Blocked(monitor) as b:
        with World(b, parallelism=1) as w:
            shared_group(w, 3)
            task = b.t
            doc = prod_doc(parallelism=1)
            record = dict(good_record(), identity=w.sizing.sizing_identity(task, task['stages'][1], doc))
            w.sizing.evaluate_record(task, task['stages'][1], record)
            Path(task['stages'][2]['manifest']).write_text(json.dumps(prod_doc(parallelism=1)))
            task['stages'][2]['manifest'] = str(Path(task['stages'][1]['manifest']).parent / 'missing.json')
            with pytest.raises(w.sizing.SizingHold, match='manifest cannot be read'):
                w.sizing.evaluate_record(task, task['stages'][1], record)


# ---- 3: small GPU stages ----------------------------------------------------------------------------------------------

def small(minutes=12, **over):
    stage = {'id': 'embed', 'small_gpu_stage': True, 'gpu_minutes': minutes}
    stage.update(over)
    return stage


def test_a_small_gpu_stage_is_one_pod_with_no_canary_and_no_record(monitor):
    sizing = mod(monitor, 'sizing')
    out = sizing.prepare_submission({'stages': []}, small(), gpu_doc(), ledger())
    assert out == {'sizing': None, 'wave': None}
    assert sizing.prepare_submission({'stages': []}, small(30), gpu_doc(), ledger()) == out      # 30 GPU-minutes is still small


def test_a_fanout_of_a_small_gpu_stage_says_merge_into_one_pod(monitor):
    sizing = mod(monitor, 'sizing')
    with pytest.raises(sizing.SizingHold, match='merge into one pod'):
        sizing.prepare_submission({'stages': []}, small(), gpu_doc(parallelism=8), ledger())
    with pytest.raises(sizing.SizingHold, match='merge into one pod'):
        sizing.prepare_submission({'stages': []}, small(fanout=True), gpu_doc(), ledger())


def test_a_gpu_stage_over_thirty_gpu_minutes_takes_the_canary_path(monitor):
    sizing = mod(monitor, 'sizing')
    with pytest.raises(sizing.SizingHold, match='over 30.*canary path'):
        sizing.prepare_submission({'stages': []}, small(31), gpu_doc(), ledger())


def test_a_small_gpu_stage_needs_a_gpu_an_estimate_and_cannot_be_a_canary(monitor):
    sizing = mod(monitor, 'sizing')
    with pytest.raises(sizing.SizingHold, match='requests no GPU'):
        sizing.prepare_submission({'stages': []}, small(), prod_doc(parallelism=1), ledger())
    with pytest.raises(sizing.SizingHold, match='needs gpu_minutes'):
        sizing.prepare_submission({'stages': []}, small(None), gpu_doc(), ledger())
    with pytest.raises(sizing.SizingHold, match='measuring Job'):
        sizing.prepare_submission({'stages': []}, small(sizing_canary=True), gpu_doc(), ledger())


def test_account_holds_still_apply_to_a_small_gpu_stage(monitor):
    sizing = mod(monitor, 'sizing')
    with pytest.raises(sizing.SizingHold, match='two NRP band offenders'):
        sizing.prepare_submission({'stages': []}, small(), gpu_doc(), ledger(nrp=[1, 2]))



def test_band_offender_hold_names_the_offending_pods(monitor):
    sizing = mod(monitor, 'sizing')
    with pytest.raises(sizing.SizingHold, match='two NRP band offenders: pod-a, pod-b'):
        sizing.prepare_submission({'stages': []}, small(), gpu_doc(),
                                  ledger(nrp=[{'pod': 'pod-a', 'created': 'x'}, {'pod': 'pod-b', 'created': 'y'}]))

# ---- 6: short canary runs and optional phase keys ---------------------------------------------------------------------

def short_record(items=40):
    record = good_record()
    for row in record['samples']:
        row.update(short_run=True, items=items, runtime_seconds=420, phases_seconds=None)
    return record


STAGE = {'id': 'full', 'sizing': {'canary': 'probe', 'record': RECORD, 'input_tier': 't', 'process_count': 1}}


def apply_short(sz, items_per_pod, record=None):
    stage = copy.deepcopy(STAGE)
    if items_per_pod is not None:
        stage['sizing']['items_per_pod'] = items_per_pod
    return sz.apply_sizing_record({}, stage, prod_doc(), record or short_record(), 21)


def test_a_short_run_record_passes_when_production_pods_run_the_same_batch(sz):
    assert apply_short(sz, 40)['verdict'] == 'pass'
    assert apply_short(sz, 25)['verdict'] == 'pass'                    # a smaller production batch is also shorter than a window


def test_production_pods_longer_than_the_canary_batch_are_refused(sz):
    with pytest.raises(sz.SizingHold, match='canary batch shorter than production'):
        apply_short(sz, 41)


def test_a_short_run_needs_the_production_batch_size_and_its_own_item_count(sz):
    with pytest.raises(sz.SizingHold, match='items_per_pod'):
        apply_short(sz, None)
    record = short_record()
    record['samples'][0]['items'] = None
    with pytest.raises(sz.SizingHold, match='item count'):
        apply_short(sz, 40, record)


def test_a_full_window_record_ignores_items_per_pod(sz):
    assert apply_short(sz, 5000, good_record())['verdict'] == 'pass'


def test_short_run_uses_the_whole_run_mean_like_any_record(sz):
    record = short_record()
    for row in record['samples']:
        row['lowest_10m_anon_shmem_bytes'] = int(.3 * GIB)
    with pytest.raises(sz.SizingHold, match='infeasible'):
        apply_short(sz, 40, record)


def test_an_untimed_canary_record_sizes_a_cpu_stage_as_all_compute(sz):
    record = good_record()
    for row in record['samples']:
        row['phases_seconds'] = None
    assert sz.apply_sizing_record({}, copy.deepcopy(STAGE), prod_doc(), record, 21)['verdict'] == 'pass'


# ---- registration of the new stage fields ----------------------------------------------------------------------------

def register(monitor, tmp_path, stages, **top):
    reg = monitor
    manifest = tmp_path / 'job.json'
    manifest.write_text(json.dumps(prod_doc(parallelism=1)))
    gpu_manifest = tmp_path / 'gpu.json'
    gpu_manifest.write_text(json.dumps(gpu_doc()))
    fan_manifest = tmp_path / 'gpufan.json'
    fan_manifest.write_text(json.dumps(gpu_doc(parallelism=4)))
    built = []
    for i, s in enumerate(stages):
        s = dict(s)
        s.setdefault('id', f's{i}')
        s.setdefault('job', f'tester-job-{i}')
        s.setdefault('done_s3', [f's3://b/done{i}'])
        key = s.pop('use', 'cpu')
        s.setdefault('manifest', str({'cpu': manifest, 'gpu': gpu_manifest, 'gpufan': fan_manifest}[key]))
        built.append(s)
    raw = dict(name='tester-task', goal='Measure then run the job', approved='Owner approved 2026-12-10', mode='auto', stages=built)
    raw.update(top)
    problems = []
    with patch.object(reg, 's3_bucket_ok', return_value=True), patch.object(reg, 'manifest_check', return_value=[]):
        try:
            return reg.validate_task(raw, problems, plan_gpu=True), None
        except monitor.ChainError as exc:
            return None, str(exc)


def test_registration_accepts_a_small_gpu_stage_and_refuses_the_bad_forms(monitor, tmp_path):
    ok, err = register(monitor, tmp_path, [{'use': 'gpu', 'small_gpu_stage': True, 'gpu_minutes': 12}])
    assert err is None and ok['stages'][0]['small_gpu_stage'] is True and ok['stages'][0]['gpu_minutes'] == 12
    _, err = register(monitor, tmp_path, [{'use': 'gpufan', 'small_gpu_stage': True, 'gpu_minutes': 12}])
    assert 'merge into one pod' in err
    _, err = register(monitor, tmp_path, [{'use': 'gpu', 'small_gpu_stage': True, 'gpu_minutes': 45}])
    assert 'at most 30' in err and 'canary path' in err
    _, err = register(monitor, tmp_path, [{'use': 'gpu', 'small_gpu_stage': True}])
    assert 'needs gpu_minutes' in err
    _, err = register(monitor, tmp_path, [{'use': 'cpu', 'small_gpu_stage': True, 'gpu_minutes': 5}])
    assert 'requests no GPU' in err
    _, err = register(monitor, tmp_path, [{'use': 'gpu', 'gpu_minutes': 5}])
    assert 'only goes with small_gpu_stage' in err


def prod_block(**over):
    block = {'canary': 'probe', 'record': RECORD, 'input_tier': 't', 'process_count': 1}
    block.update(over)
    return block


def test_registration_keeps_items_per_pod_and_validates_it(monitor, tmp_path):
    canary = {'id': 'probe', 'sizing_canary': True, 'job': 'tester-probe'}
    ok, err = register(monitor, tmp_path, [canary, {'after': ['probe'], 'sizing': prod_block(items_per_pod=40)}])
    assert err is None and ok['stages'][1]['sizing']['items_per_pod'] == 40
    _, err = register(monitor, tmp_path, [canary, {'after': ['probe'], 'sizing': prod_block(items_per_pod=0)}])
    assert 'items_per_pod' in err


def test_registration_lets_stages_share_a_record_only_when_they_agree(monitor, tmp_path):
    canary = {'id': 'probe', 'sizing_canary': True, 'job': 'tester-probe'}
    one = {'after': ['probe'], 'sizing': prod_block()}
    ok, err = register(monitor, tmp_path, [canary, dict(one), dict(one)])
    assert err is None and ok['stages'][1]['sizing']['record'] == ok['stages'][2]['sizing']['record']
    _, err = register(monitor, tmp_path, [canary, dict(one), {'after': ['probe'], 'sizing': prod_block(input_tier='other')}])
    assert 'must declare the same canary, input tier and process count' in err


def test_registration_checks_a_cross_task_canary_exists_and_is_a_canary(monitor, tmp_path):
    reg_task = dict(name='tester-canary', namespace=monitor.NS, stages=[{'id': 'probe', 'sizing_canary': True, 'done_s3': ['s3://b/x']},
                                                                       {'id': 'plain', 'done_s3': ['s3://b/y']}])
    stage = {'sizing': prod_block(canary='tester-canary/probe')}
    with patch.object(monitor, 'task_load', lambda n: reg_task if n == 'tester-canary' else None):
        ok, err = register(monitor, tmp_path, [stage])
        assert err is None
        _, err = register(monitor, tmp_path, [{'sizing': prod_block(canary='tester-canary/plain')}])
        assert 'must name a measuring Job' in err
        _, err = register(monitor, tmp_path, [{'sizing': prod_block(canary='nobody/probe')}])
        assert 'must name a measuring Job' in err
        _, err = register(monitor, tmp_path, [{'sizing': prod_block(canary='tester-canary/probe', record='s3://b/x')}])
        assert 'own success markers' in err


def test_a_canary_may_declare_what_it_measured(monitor, tmp_path):
    ok, err = register(monitor, tmp_path, [{'sizing_canary': True, 'sizing_identity': {'input_tier': 't', 'process_count': 2}}])
    assert err is None and ok['stages'][0]['sizing_identity'] == {'input_tier': 't', 'process_count': 2}
    _, err = register(monitor, tmp_path, [{'sizing_canary': True, 'sizing_identity': {'input_tier': 't'}}])
    assert 'sizing_identity' in err


# ---- problem 12: the preview reaches the registered gate's verdict, for new tasks and whole tasks ---------------------------

def shape_of_the_tester_task(w, count):
    """The tester's task: `count` one-pod stages sharing one record, each naming a canary in another task that is still running
    (so the registered gate says HELD: a completed measuring Job with a sizing record is required). Returns the stage ids."""
    shared_group(w, count)
    other_task(w, state='running')

    def edit(t):
        t['stages'].remove(t['stages'][0])
        for stage in t['stages']:
            stage['sizing']['canary'] = 'other-canary/probe'
            stage['after'] = []
    w.m.task_txn(w.b.name, edit)
    return [x['id'] for x in w.b.t['stages']]


def gate_text(w, capsys, **kw):
    code = w.sizing.cmd_sizing_gate(SimpleNamespace(**dict(dict(name='brand-new', stage=None, stage_json=None, manifest=None), **kw)))
    return code, capsys.readouterr().out


def test_preview_and_registered_verdicts_agree_on_n_one_pod_stages_sharing_a_record(monitor, tmp_path, capsys):
    with Blocked(monitor) as b:
        with World(b, parallelism=1) as w:
            ids = shape_of_the_tester_task(w, 4)
            registered = {}
            for sid in ids:
                code, text = gate_text(w, capsys, name=b.name, stage=sid)
                assert code == 1 and text.startswith('HELD: a completed measuring Job with a sizing record is required')
                registered[sid] = text.strip()
            stages = {x['id']: dict(x) for x in b.t['stages']}
            # (a) the same stages as separate draft files, previewed under a task name that does not exist yet
            files = []
            for sid in ids:
                path = tmp_path / f'{sid}.json'
                path.write_text(json.dumps(stages[sid]))
                files.append(str(path))
            code, text = gate_text(w, capsys, stage_json=files)
            assert code == 1
            assert {line.split(': ', 1)[0]: line.split(': ', 1)[1] for line in text.splitlines()[:len(ids)]} == registered
            assert text.splitlines()[-1] == f'{len(ids)} stages previewed: 0 pass, {len(ids)} held'
            # (b) a whole TASK.json
            whole = tmp_path / 'TASK.json'
            whole.write_text(json.dumps({'name': 'brand-new', 'namespace': b.t['namespace'], 'stages': [stages[i] for i in ids]}))
            assert gate_text(w, capsys, stage_json=[str(whole)]) == (1, text)
            # (c) the false PASS: ONE draft stage of the group, previewed alone, must still be HELD like the registered stage
            for sid, path in zip(ids, files):
                code, text = gate_text(w, capsys, stage_json=[path])
                assert (code, text.strip()) == (1, registered[sid])
            # (d) a draft with a record or a canary but one pod and no siblings counts as part of a fan-out
            lone = tmp_path / 'lone.json'
            lone.write_text(json.dumps({'id': 'solo', 'manifest': stages[ids[0]]['manifest'],
                                        'sizing': dict(stages[ids[0]]['sizing'], record='s3://b/solo.json')}))
            code, text = gate_text(w, capsys, stage_json=[str(lone)])
            assert code == 1 and text.startswith('HELD: a completed measuring Job')
            lone.write_text(json.dumps({'id': 'solo', 'manifest': stages[ids[0]]['manifest'], 'sizing': {'canary': 'other-canary/probe'}}))
            assert gate_text(w, capsys, stage_json=[str(lone)])[0] == 1


def test_a_preview_of_a_task_that_does_not_exist_yet_needs_stage_json_and_registers_nothing(monitor, tmp_path, capsys):
    with Blocked(monitor) as b:
        with World(b, parallelism=1) as w:
            names = set(monitor.task_names())
            assert gate_text(w, capsys) == (1, 'Unknown task brand-new\n')              # no --stage-json: still an unknown task
            path = draft_file(tmp_path, w, id='x')
            code, text = gate_text(w, capsys, stage_json=[path])
            assert code == 1 and text.startswith('HELD:')                               # judged with the account ledger and gates, no task state
            assert set(monitor.task_names()) == names and not (b.m.STATE / 'digest.log').exists()
            w.store[RECORD] = dict(good_record(), identity=w.sizing.sizing_identity(
                {'name': 'brand-new', 'namespace': 'ns', 'stages': [], 'created': 1}, json.loads(Path(path).read_text()),
                prod_doc(parallelism=20)))
            two = tmp_path / 'two.json'                                                 # two files, one id twice: refused, not guessed
            two.write_text(Path(path).read_text())
            code, text = gate_text(w, capsys, stage_json=[path, str(two)])
            assert code == 1 and 'distinct ids' in text
            code, text = gate_text(w, capsys, stage_json=[path], stage='nope')
            assert code == 1 and 'no draft stage nope' in text


def test_identity_previews_several_drafts_in_one_call(monitor, tmp_path, capsys):
    with Blocked(monitor) as b:
        with World(b, parallelism=1) as w:
            ids = shape_of_the_tester_task(w, 3)
            files = []
            for x in b.t['stages']:
                path = tmp_path / f"{x['id']}.json"
                path.write_text(json.dumps(x))
                files.append(str(path))
            args = SimpleNamespace(name='brand-new', stage=None, stage_json=files, manifest=None)
            code = w.sizing.cmd_sizing_identity(args)
            out = json.loads(capsys.readouterr().out)
            assert code == 0 and sorted(out) == sorted(ids)
            assert {v['stage'] for v in out.values()} == {'record:' + RECORD}
