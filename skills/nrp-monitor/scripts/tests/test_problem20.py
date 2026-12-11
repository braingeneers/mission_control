"""Problem 20 (hschweig-nup-p3-waveforms, 2026-12-10): pods packed by bytes (about 50 GB of NWB, 5-20 recordings each) were held by the
batch-size rule ("5 items per pod measured, 20 per production pod") although every pod, canary and production, reads the same bytes.
Under test: `sizing.work_unit: "bytes"` compares input_bytes (production: heaviest stage of the record's group; canary: the most any
measuring pod covered, 5% tolerance), one-sided declarations hold with a message that names the missing side, the registry and the
--stage-json preview accept the fields, and the default items rule is unchanged. Offline."""
import copy

import pytest
from test_escalation_costs import monitor  # noqa: F401  (fixture)
from test_sizing_followups import RECORD, short_record
from test_sizing_rollout import GIB, ledger, prod_doc, sz  # noqa: F401

GB = 10**9
CANARY = {'id': 'probe', 'sizing_canary': True, 'state': 'done'}


def prod(work_unit='bytes', input_bytes=50 * GB, items_per_pod=None, **extra):
    sizing = {'canary': 'probe', 'record': RECORD, 'input_tier': 't', 'process_count': 1}
    if work_unit:
        sizing['work_unit'] = work_unit
    if items_per_pod:
        sizing['items_per_pod'] = items_per_pod
    stage = {'id': 'full', 'sizing': sizing}
    if input_bytes is not None:
        stage['input_bytes'] = input_bytes
    return dict(stage, **extra)


def apply(sz, stage, canary=None, record=None):
    task = {'stages': [dict(CANARY, **(canary or {})), stage]}
    return sz.apply_sizing_record(task, stage, prod_doc(), record or short_record(items=5), 21)


def test_bytes_pass_when_the_canary_covered_the_production_pod_whatever_the_item_count(sz):
    # 5 items per canary pod against 20 per production pod: the item rule would hold, the bytes rule passes
    assert apply(sz, prod(), {'input_bytes': [51 * GB, 50 * GB, 20 * GB]})['verdict'] == 'pass'
    assert apply(sz, prod(), {'input_gb': 50})['verdict'] == 'pass'                       # one number: every pod
    assert apply(sz, prod(items_per_pod=20), {'input_bytes': 50 * GB})['verdict'] == 'pass'     # items_per_pod is ignored


def test_bytes_tolerance_is_five_percent(sz):
    assert sz.BYTES_TOLERANCE == 0.05
    assert apply(sz, prod(), {'input_bytes': 47.5 * GB})['verdict'] == 'pass'              # exactly 95%
    with pytest.raises(sz.SizingHold, match='smaller than production in bytes'):
        apply(sz, prod(), {'input_bytes': 47.4 * GB})


def test_bytes_fail_when_the_canary_covered_fewer_bytes(sz):
    with pytest.raises(sz.SizingHold, match=r'canary batch smaller than production in bytes \(20\.0 GB at most per measuring pod, 50\.0 GB per production pod'):
        apply(sz, prod(), {'input_bytes': [20 * GB, 10 * GB, 5 * GB]})


def test_the_heaviest_production_pod_of_the_record_group_is_compared(sz):
    light, heavy = prod(), dict(prod(input_bytes=70 * GB), id='full2')
    task = {'stages': [dict(CANARY, input_bytes=60 * GB), light, heavy]}
    with pytest.raises(sz.SizingHold, match=r'60\.0 GB at most per measuring pod, 70\.0 GB per production pod'):
        sz.apply_sizing_record(task, light, prod_doc(), short_record(items=5), 21)


def test_the_record_rows_supply_the_canary_bytes_when_the_stage_declares_none(sz):
    record = short_record(items=5)
    for row in record['samples']:
        row['input_bytes'] = 50 * GB
    assert apply(sz, prod(), None, record)['verdict'] == 'pass'
    for row in record['samples']:
        row['input_bytes'] = 10 * GB
    with pytest.raises(sz.SizingHold, match='smaller than production in bytes'):
        apply(sz, prod(), None, record)


def test_bytes_on_one_side_only_hold_and_name_the_missing_side(sz):
    with pytest.raises(sz.SizingHold, match=r'work_unit is bytes but the canary stage probe declares no input_bytes / input_gb and the sizing record carries no input_bytes'):
        apply(sz, prod())
    with pytest.raises(sz.SizingHold, match=r'work_unit is bytes but production stage\(s\) full declare no input_bytes / input_gb'):
        apply(sz, prod(input_bytes=None), {'input_bytes': 50 * GB})
    sibling = dict(prod(input_bytes=None), id='full2')
    task = {'stages': [dict(CANARY, input_bytes=50 * GB), prod(), sibling]}
    with pytest.raises(sz.SizingHold, match=r'production stage\(s\) full2 declare no input_bytes'):
        sz.apply_sizing_record(task, task['stages'][1], prod_doc(), short_record(items=5), 21)


def test_a_canary_that_declares_bytes_alone_changes_nothing_under_the_default_unit(sz):
    stage = prod(work_unit=None, input_bytes=None, items_per_pod=20)
    with pytest.raises(sz.SizingHold, match='canary batch shorter than production'):       # items rule, as before
        apply(sz, stage, {'input_bytes': 50 * GB})
    assert apply(sz, dict(stage, sizing=dict(stage['sizing'], items_per_pod=5)), {'input_bytes': 1 * GB})['verdict'] == 'pass'


def test_an_explicit_items_unit_is_the_default_and_an_unknown_unit_holds(sz):
    with pytest.raises(sz.SizingHold, match='canary batch shorter than production'):
        apply(sz, prod(work_unit='items', items_per_pod=20), {'input_bytes': 50 * GB})
    with pytest.raises(sz.SizingHold, match='work_unit must be'):
        apply(sz, prod(work_unit='files'))


def test_a_full_window_record_ignores_the_work_unit(sz):
    from test_sizing_rollout import good_record
    assert apply(sz, prod(), None, good_record())['verdict'] == 'pass'


def test_a_per_index_list_must_match_the_canary_pod_count(sz, tmp_path):
    import json
    manifest = tmp_path / 'canary.json'
    manifest.write_text(json.dumps(prod_doc(parallelism=3)))
    with pytest.raises(sz.SizingHold, match='declares input_bytes for 2 pods but runs 3'):
        apply(sz, prod(), {'input_bytes': [50 * GB, 50 * GB], 'manifest': str(manifest)})
    assert apply(sz, prod(), {'input_bytes': [50 * GB, 50 * GB, 20 * GB], 'manifest': str(manifest)})['verdict'] == 'pass'


def test_a_group_must_share_one_work_unit(sz):
    stages = [prod(), dict(prod(work_unit=None), id='full2')]
    task = {'stages': [dict(CANARY, input_bytes=50 * GB)] + stages, 'name': 't'}
    with pytest.raises(sz.SizingHold, match='different canary, input tier, process count or work unit'):
        with __import__('unittest.mock', fromlist=['patch']).patch.object(sz, 'is_fanout', return_value=True), \
             __import__('unittest.mock', fromlist=['patch']).patch.object(sz, 'gate_applies', return_value=True):
            sz.prepare_submission(task, stages[0], prod_doc(), ledger())


def test_declared_bytes_accept_a_list_and_gb(sz):
    assert sz.declared_input_bytes({'input_bytes': [1e9, 3e9]}) == 3e9
    assert sz.declared_input_bytes({'input_gb': 2}) == 2e9
    assert sz.declared_input_bytes({'input_bytes': []}) is None
    assert sz.declared_input_bytes({'input_bytes': [1e9, -1]}) is None
    assert sz.declared_input_bytes({'input_bytes': True}) is None


def test_the_stage_json_preview_uses_the_same_bytes_rule(monitor, tmp_path, capsys):
    import json
    from types import SimpleNamespace
    from pathlib import Path
    from test_blocked_submit import Blocked
    from test_sizing_followups import World, draft_file, CANARY_URIS
    rows = short_record(items=5)['samples']
    with Blocked(monitor) as b:
        with World(b, rows=rows) as w:
            def preview(canary_bytes, **over):
                w.b.m.task_txn(b.name, lambda t: t['stages'][0].update(input_bytes=canary_bytes) if canary_bytes else t['stages'][0].pop('input_bytes', None))
                sizing = dict(w.b.t['stages'][1]['sizing'], record='s3://b/p20.json', work_unit='bytes')
                path = draft_file(tmp_path, w, sizing=sizing, **over)
                args = SimpleNamespace(name=b.name, stage=None, stage_json=path, manifest=None)
                assert w.sizing.cmd_sizing_identity(args) == 0
                ident = json.loads(capsys.readouterr().out)
                w.store['s3://b/p20.json'] = dict(w.sizing.build_sizing_record(w.b.t, w.b.t['stages'][1], w.sizing.stage_doc(w.b.t['stages'][1]),
                                                                              [w.store[u] for u in CANARY_URIS]), identity=ident)
                code = w.sizing.cmd_sizing_gate(args)
                return code, capsys.readouterr().out
            code, out = preview(50 * GB, input_bytes=50 * GB)
            assert code == 0 and out.startswith('PASS:'), out
            code, out = preview(20 * GB, input_bytes=50 * GB)
            assert code == 1 and 'smaller than production in bytes' in out, out
            code, out = preview(None, input_bytes=50 * GB)
            assert code == 1 and 'declares no input_bytes / input_gb' in out and 'canary stage probe' in out, out
            code, out = preview(50 * GB)
            assert code == 1 and 'production stage(s) draft declare no input_bytes' in out, out
