"""Task status machine: every status change goes through `transition`, checked against TRANSITIONS."""

from .. import state as _m_state

LIVE, HELD = _m_state.TASK_LIVE, _m_state.TASK_HELD
TERMINAL = ("done", "failed", "cancelled")       # "failed" is never entered; older task files may still hold it

_MOVES = {                                        # event: (statuses it may leave, status it enters)
    "submit": (LIVE + HELD, "running"),           # a Job was applied (retrying stays retrying, below)
    "resubmit": (LIVE + HELD, "retrying"),        # a failed stage was applied again
    "block": (LIVE + HELD, "blocked"),            # the submit was refused or held (quota, utilization, RED ALERT)
    "release": (LIVE + HELD, "running"),          # a hold is answered or cleared; queued escalation wakes are dropped
    "escalate": (LIVE + ("WITH_COORDINATOR", "failed"), "NEEDS_OWNER"),
    "coordinate": (LIVE + ("failed",), "WITH_COORDINATOR"),
    "finish": (LIVE, "done"),
    "cancel": (LIVE + HELD + TERMINAL, "cancelled"),
}
TRANSITIONS = {s: {e: to for e, (src, to) in _MOVES.items() if s in src} for s in LIVE + HELD + TERMINAL}
TRANSITIONS["retrying"]["submit"] = "retrying"


class IllegalTransition(Exception):
    pass


def can(t, event):
    return event in TRANSITIONS.get(t.get("status"), {})


def transition(t, event, why=None, **fields):
    """Move task `t` by `event`, set `fields`, and record `why` as a task event. Raises IllegalTransition."""
    nxt = TRANSITIONS.get(t.get("status"), {}).get(event)
    if nxt is None:
        raise IllegalTransition("task %s: %s is not allowed from %s" % (t.get("name"), event, t.get("status")))
    t["status"] = nxt
    t.update(fields)
    if event == "release":
        t["webhook_outbox"] = [e for e in t.get("webhook_outbox") or [] if e.get("event_type") != "escalation"]
    if why:
        _m_state.tev(t, why)
    return nxt


def resize_advice(line):
    """Advice for a flagged pod. Memory is never sized from the flag line (its max is the working set, which counts page cache):
    it points at the sizing rule. CPU follows the same rule: request = measured mean cores (at least 0.1)."""
    from .. import sizing as _m_sizing
    out = []
    for kind, use, req, pct, mx in _m_state.FLAG_RES.findall(line):
        use, req = float(use), float(req)
        if kind == "mem":
            out.append("memory %gGi: resize from the pod's peak program memory P (RSS, anon + shmem): limit = max(1.15 x P, P + 300 MiB), "
                       "request = limit / 1.2" % req)
        elif kind == "cpu":
            millicores = _m_sizing.cpu_millicores(use)[0]
            if millicores < req * 1000:                                       # no advice when it would not shrink
                out.append("cpu %g -> %gm (measured mean %.2f)" % (req, millicores, use))
        else:
            out.append("gpu at %s%% of %g GPU: run on CPU or bundle more work per GPU" % (pct, req))
    return "; ".join(out) or "see the flag line"

