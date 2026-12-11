"""Operator commands that set the batch-size declarations of stages of an already-registered task: `input_bytes` / `input_gb` (the bytes
each pod reads) and `sizing.work_unit` ("items" or "bytes"), one stage at a time or many from a TASK.json (`task stage --from-task`).
Each change is one task_txn with one task event. A running or done stage refuses changes to its own fields; a done measuring Job (canary)
may take its bytes declaration, which is metadata about what it measured. Identity fields (input tier, process count, code, images) are
never touched here (`task sizing-declare` owns the canary's)."""
import json
import sys
from pathlib import Path

from . import state as _m_state

INPUT_KEYS = ("input_bytes", "input_gb")
WORK_UNITS = ("items", "bytes")


def parse_input(text, scale):
    """`50e9` or `49970060223,49999919164` (bytes; scale 1) / `49.97,50` (GB; scale 1e9) -> bytes: an int, or a list of ints (one per pod index)."""
    parts = [x.strip() for x in str(text).split(",")]
    try:
        values = [float(x) for x in parts]
    except ValueError:
        raise ValueError(f"not a number or comma-separated list of numbers: {text!r}")
    if not values or any(not v > 0 or v != v or v == float("inf") for v in values):
        raise ValueError(f"every value must be a positive number: {text!r}")
    out = [int(round(v * scale)) for v in values]
    return out if len(parts) > 1 else out[0]


def normalize_input(value, key):
    """The bytes of a TASK.json `input_bytes` / `input_gb` value (number, or list of numbers); ValueError when it is not positive numbers."""
    items = value if isinstance(value, list) else [value]
    if not items or not all(type(x) in (int, float) and x > 0 for x in items):
        raise ValueError(f"{key} must be a positive number or a list of them, one per pod index")
    scale = 10**9 if key == "input_gb" else 1
    out = [int(round(x * scale)) for x in items]
    return out if isinstance(value, list) else out[0]


def pod_count_of(stage):
    """The pod count of the stage's manifest, or None when it cannot be read."""
    from . import sizing
    try:
        return sizing.pod_count(sizing.registry_doc(stage))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def check_pods(stage, value):
    """A canary's per-index list must have one entry per pod of its Job."""
    if isinstance(value, list) and stage.get("sizing_canary"):
        count = pod_count_of(stage)
        if count is not None and count != len(value):
            raise ValueError(f"stage {stage['id']} is a measuring Job of {count} pod(s) but {len(value)} values were given: "
                             "give one number for every pod, or one entry per pod index")


def plan_stage(stage, inputs=None, work_unit=None):
    """The changes {field: new value} of `stage` (fields equal to the stored value are left out), or raises ValueError with the reason.
    inputs: bytes (int, or list); work_unit: "items" | "bytes"."""
    sid = stage["id"]
    changes = {}
    if inputs is not None:
        check_pods(stage, inputs)
        if stage.get("input_bytes") != inputs or "input_gb" in stage:
            changes["input_bytes"] = inputs
    if work_unit is not None:
        if work_unit not in WORK_UNITS:
            raise ValueError(f"work_unit must be \"items\" or \"bytes\", not {work_unit!r}")
        if not isinstance(stage.get("sizing"), dict):
            raise ValueError(f"stage {sid} has no sizing block (work_unit belongs to a production stage that sizes from a record, not to the measuring Job)")
        if stage["sizing"].get("work_unit", "items") != work_unit:
            changes["work_unit"] = work_unit
    if changes:
        state = stage.get("state", "pending")
        done_canary_bytes = bool(stage.get("sizing_canary")) and state == "done" and set(changes) == {"input_bytes"}
        if state in ("running", "done") and not done_canary_bytes:
            raise ValueError(f"stage {sid} is {state}: its own sizing fields cannot change "
                             "(only a done measuring Job may take input_bytes / input_gb, the bytes it measured)")
    return changes


def apply_changes(stage, changes):
    if "input_bytes" in changes:
        stage["input_bytes"] = changes["input_bytes"]
        stage.pop("input_gb", None)
    if "work_unit" in changes:
        stage["sizing"]["work_unit"] = changes["work_unit"]
    if changes and stage.get("state", "pending") == "pending":
        stage.pop("sizing_hold", None)             # the gate re-evaluates the stage on the next pass; a stale hold text must not outlive the change


def describe(changes):
    parts = []
    if "input_bytes" in changes:
        v = changes["input_bytes"]
        parts.append("input_bytes " + (f"{v / 1e9:.1f} GB" if not isinstance(v, list) else
                                       f"{len(v)} pods, {min(v) / 1e9:.1f}-{max(v) / 1e9:.1f} GB"))
    if "work_unit" in changes:
        parts.append(f"sizing.work_unit {changes['work_unit']}")
    return ", ".join(parts)


def group_notes(task, changed):
    """After work_unit changes, from the FINAL state of the task (every change already applied): one note per record whose stages still
    declare different work_units, naming the stages that disagree with the unit just set. Records whose stages now all agree get no note.
    `changed`: {stage id: changes} of this command."""
    notes, seen = [], set()
    for sid, changes in changed.items():
        if "work_unit" not in changes:
            continue
        stage = next((x for x in task["stages"] if x["id"] == sid), None)
        record = ((stage or {}).get("sizing") or {}).get("record")
        if not record or record in seen:
            continue
        seen.add(record)
        members = [x for x in task["stages"] if (x.get("sizing") or {}).get("record") == record]
        units = {x["sizing"].get("work_unit", "items") for x in members}
        if len(units) < 2:
            continue
        unit = changes["work_unit"]
        unlike = [x["id"] for x in members if x["sizing"].get("work_unit", "items") != unit]
        notes.append(f"{len(unlike)} other stage(s) sharing this record still declare another work_unit than {unit} "
                     f"({', '.join(unlike[:5])}{'...' if len(unlike) > 5 else ''}) and the gate holds until every stage of a record agrees")
    return notes


def stage_ids_of(data):
    items = data.get("stages") if isinstance(data, dict) else data
    if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
        raise ValueError("a TASK.json with a `stages` list (or a list of stage objects) is required")
    return [(x.get("id") or x.get("job"), x) for x in items]


def plan_from_task(task, path):
    """{stage id: changes} from the sizing fields of a TASK.json, or raises ValueError (nothing is applied on any error): unknown stage ids
    are refused, and only input_bytes / input_gb and sizing.work_unit are read."""
    try:
        data = json.loads(Path(path).expanduser().read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read {path}: {exc}")
    pairs = stage_ids_of(data)
    registered = {x["id"]: x for x in task["stages"]}
    unknown = [sid for sid, _ in pairs if sid not in registered]
    if unknown:
        raise ValueError(f"{path} names stage(s) the task does not have: {', '.join(str(x) for x in unknown[:10])}"
                         f"{'...' if len(unknown) > 10 else ''} (task stages: {', '.join(registered)[:300]})")
    plans, errors, seen = {}, [], set()
    for sid, entry in pairs:
        if sid in seen:
            errors.append(f"stage {sid} appears twice in {path}")
            continue
        seen.add(sid)
        inputs = work_unit = None
        try:
            key = next((k for k in INPUT_KEYS if k in entry), None)
            if key:
                inputs = normalize_input(entry[key], key)
            if isinstance(entry.get("sizing"), dict) and "work_unit" in entry["sizing"]:
                work_unit = entry["sizing"]["work_unit"]
            if inputs is None and work_unit is None:
                continue
            changes = plan_stage(registered[sid], inputs, work_unit)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if changes:
            plans[sid] = changes
    if errors:
        raise ValueError("; ".join(errors[:6]) + (f"; and {len(errors) - 6} more" if len(errors) > 6 else ""))
    return plans


def cmd_stage_sizing(a):
    """`task stage NAME STAGE --input-bytes|--input-gb|--work-unit` or `task stage NAME --from-task TASK.json`."""
    task = _m_state.task_load(a.name)
    if not task:
        sys.exit("no task %s" % a.name)
    source = getattr(a, "from_task", None)
    try:
        if source:
            if a.stage:
                raise ValueError("--from-task takes no STAGE: it matches the stage ids of the file")
            if any(getattr(a, k, None) for k in ("input_bytes", "input_gb", "work_unit")):
                raise ValueError("--from-task copies the sizing fields from the file; do not combine it with --input-bytes / --input-gb / --work-unit")
            plans = plan_from_task(task, source)
            what = f"from {source}"
        else:
            stage = next((s for s in task["stages"] if s["id"] == a.stage), None)
            if not a.stage:
                raise ValueError("give a STAGE, or --from-task FILE for many stages")
            if not stage:
                raise ValueError("task %s has no stage %s (stages: %s)" % (a.name, a.stage, ", ".join(s["id"] for s in task["stages"])))
            if getattr(a, "input_bytes", None) and getattr(a, "input_gb", None):
                raise ValueError("give --input-bytes or --input-gb, not both")
            inputs = None
            if getattr(a, "input_bytes", None):
                inputs = parse_input(a.input_bytes, 1)
            elif getattr(a, "input_gb", None):
                inputs = parse_input(a.input_gb, 10**9)
            plans = {a.stage: c for c in [plan_stage(stage, inputs, getattr(a, "work_unit", None))] if c}
            what = "by operator"
    except ValueError as exc:
        sys.exit("stage sizing refused: %s" % exc)
    if not plans:
        print("task %s: nothing to change (the declared sizing fields already match)" % a.name)
        return 0
    refused, notes = [], []

    def change(t):
        for sid, changes in plans.items():                   # re-checked under the task lock: nothing is applied unless every stage still passes
            try:
                plan_stage(_m_state.tstage(t, sid), changes.get("input_bytes"), changes.get("work_unit"))
            except ValueError as exc:
                refused.append(str(exc))
        if refused:
            return False
        for sid, changes in plans.items():
            stage = _m_state.tstage(t, sid)
            apply_changes(stage, changes)
        notes.extend(group_notes(t, plans))                  # after every change is applied: the final state, not a half-applied one
        if len(plans) == 1:
            sid, changes = next(iter(plans.items()))
            _m_state.tev(t, f"stage {sid}: {describe(changes)} set {what}")
        else:
            _m_state.tev(t, f"{len(plans)} stages: sizing fields (input_bytes / sizing.work_unit) set {what}: {', '.join(list(plans)[:8])}"
                            f"{'...' if len(plans) > 8 else ''}")
    if not _m_state.task_txn(a.name, change):
        sys.exit("stage sizing refused: %s" % ("; ".join(refused) if refused else "no task %s" % a.name))
    for sid, changes in list(plans.items())[:5]:
        print("task %s: stage %s: %s" % (a.name, sid, describe(changes)))
    if len(plans) > 5:
        print("task %s: ... and %d more stage(s)" % (a.name, len(plans) - 5))
    print("task %s: %d stage(s) changed; the sizing gate re-evaluates on the next pass%s" % (a.name, len(plans), "".join("; note: " + n for n in notes[:3])))
    return 0
