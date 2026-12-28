"""CPU sizing from the measured peak; offline."""
import json
import re

import pytest
from test_escalation_costs import monitor  # noqa: F401


@pytest.fixture
def sz(monitor):  # noqa: F811
    return monitor._modules["sizing"]


MEANS = (0.93828, 0.91, 0.88)
RECORD = {"version": 1, "samples": [{"container": "worker", "input": str(i), "mean_cpu_cores": m} for i, m in enumerate(MEANS)]}


def test_replay_peak_304_gives_3000m(sz):
    old, new = sz.replay_cpu(RECORD, peak=3.04)["worker"]
    assert old == "939m" and (new["request"], new["limit"], new["needs_coordinator"]) == ("3000m", "3600m", False)
    resources, verdict = sz.measured_resources(2**30, 2**29, max(MEANS), 10, peak_cpu=3.04, manifest_cpu=("1000m", "1200m"))
    assert verdict == "pass"
    assert (resources["requests"]["cpu"], resources["limits"]["cpu"]) == ("3000m", "3600m")
    assert sz.measured_resources(2**30, 2**29, max(MEANS), 100, peak_cpu=3.04)[0]["limits"]["cpu"] == "4000m"


@pytest.mark.parametrize("mean,peak,pods,request_,limit", [
    (.5, 3.0, 1, "3000m", "3600m"), (.5, 3.3, 1, "4000m", "4800m"),      # 3.3 x 1.1 = 3.63 is over 3600m
    (.5, 2.0, 100, "3000m", "3000m"), (2.21, 2.0, 1, "2300m", "2760m")])  # the mean, to 0.1 core, is the floor
def test_limit_reaches_peak_times_1_1(sz, mean, peak, pods, request_, limit):
    got = sz.cpu_sizing(mean, peak, None, pods)
    assert (got["request"], got["limit"]) == (request_, limit)


def test_old_mean_request_cannot_occur(sz):
    for peak in (None, 3.04, max(MEANS)):
        assert sz.cpu_sizing(max(MEANS), peak, ("4000m", "4800m"))["request"] != "939m"
    with pytest.raises(sz.SizingHold, match="no measured CPU peak"):
        sz.measured_resources(2**30, 2**29, max(MEANS), 10)


def test_no_peak_keeps_manifest_exactly_and_over_cap_is_not_lowered(sz):
    kept = sz.cpu_sizing(max(MEANS), None, ("4", "7"), 200)
    assert (kept["request"], kept["limit"], kept["needs_coordinator"]) == ("4", "7", False)
    for peak, manifest, request in ((None, ("6", "6"), "6"), (5.0, ("4", "4"), "5000m")):
        held = sz.cpu_sizing(max(MEANS), peak, manifest)
        assert held["request"] == request and held["needs_coordinator"]


def test_replay_command(sz, tmp_path, capsys):
    path = tmp_path / "record.json"
    path.write_text(json.dumps(RECORD))
    sz.replay_main([str(path), "--peak", "3.04"])
    assert "old request 939m; new CPU request 3000m limit 3600m" in capsys.readouterr().out


def test_record_gets_the_canary_peak_and_an_over_cap_request_holds_the_fan_out(monitor, sz, monkeypatch):  # noqa: F811
    from test_sizing_rollout import good_record, prod_doc, stage_
    canary = {"id": "probe", "job": "probe-1", "submitted": 1}
    monkeypatch.setattr(sz, "resolve_canary", lambda task, sizing: (task, canary))
    monkeypatch.setattr(sz, "sizing_identity", lambda *a: good_record()["identity"])
    monkeypatch.setattr(sz, "thanos_peak_cpu", lambda *a: 3.04)
    doc = prod_doc(cpu="1000m")
    built = sz.build_sizing_record({"namespace": "x"}, stage_(), doc, [{"nrp_sizing": good_record()["samples"]}])
    assert all(r["peak_cpu_cores"] == 3.04 for r in built["samples"])
    assert built["cpu"]["worker"]["request"] == "3000m" and built["cpu"]["worker"]["mean"] == 1.0
    applied = sz.apply_sizing_record({}, stage_(), doc, built, 21)
    assert applied["verdict"] == "pass" and applied["cpu"]["worker"]["peak"] == 3.04
    for row in built["samples"]:
        row["peak_cpu_cores"] = 7.0
    with pytest.raises(sz.SizingHold, match=r"needs the coordinator: CPU request 7000m limit 8400m \(peak 7, mean 1, cap 5 "):
        sz.apply_sizing_record({}, stage_(), prod_doc(), built, 21)


def test_lab_floor_does_not_flag_a_rule_sized_cpu(monitor):  # noqa: F811
    from unittest.mock import patch
    from test_util_actions import running
    m, util = monitor, monitor._modules["util"]
    running(m)
    m.task_txn("sample", lambda t: t["stages"][0].update(sizing_applied={"cpu": {"worker": {}}}))
    st = {"strikes": {"p": {}}}
    with patch.object(util, "shadow_utilization") as seen:
        util.task_pod_flag(st, "sample", "a", "p", "LOW", "LOW p age 60m, 10m mean: cpu 0.30/2.00 (15%) [lab 40% rule] rule=lab")
    assert not seen.called and st["strikes"] == {}
    with patch.object(util, "shadow_utilization") as seen, patch.object(util, "active_waiver", return_value={}) as memory_path:
        memory_path.return_value = {"job": "x"}
        util.task_pod_flag(st, "sample", "a", "p", "LOW",
                           "LOW p age 60m, 10m mean: cpu 0.30/2.00 (15%), mem 1.0/4.0Gi (25%, max 1.0) [lab 40% rule] rule=lab")
    assert " cpu " not in seen.call_args.args[3] and "mem 1.0/4.0Gi" in seen.call_args.args[3]


def test_mean_under_a_fifth_of_a_core_sizes_to_one_core_and_passes(sz):
    one = sz.cpu_sizing(0.05, 0.4, ("1", "1"))
    assert (one["request"], one["limit"], one["cap"], one["needs_coordinator"]) == ("1000m", "1200m", 1, False)
    doc_verdict = sz.measured_resources(3 * 2**30, 2**31, 0.05, 10, peak_cpu=0.4)[1]
    assert doc_verdict == "pass"


def test_one_light_input_under_the_band_floor_holds_and_is_not_trimmed(sz):
    from test_sizing_rollout import good_record, prod_doc, stage_
    rec = good_record()
    for row, mean in zip(rec["samples"], (3.0, 3.0, 0.5)):
        row.update(mean_cpu_cores=mean, peak_cpu_cores=3.0)
    with pytest.raises(sz.SizingHold, match=r"CPU request 3000m .*mean 3, lowest input 0.5, cap 2.5 "):
        sz.apply_sizing_record({}, stage_(), prod_doc(), rec, 21)
    held = sz.record_cpu([dict(r, container="worker") for r in rec["samples"]], prod_doc())["worker"]
    assert held["needs_coordinator"] and held["request"] == "3000m"
    assert not sz.cpu_sizing(0.1, 0.5, None, 1, 0.01)["needs_coordinator"]      # 1 core is exempt


def test_peak_query_matches_only_this_jobs_pods(monitor, sz, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(monitor, "thanos_query", lambda q: seen.append(q) or [])

    def pattern(*pods):
        sz.thanos_peak_cpu("ns", "x", "worker", 0, *pods)
        return re.compile(json.loads(re.search(r'pod=~("(?:[^"\\]|\\.)*")', seen[-1]).group(1)))
    found = pattern()
    assert found.fullmatch("x-abcde") and found.fullmatch("x-3-abcde")
    assert not found.fullmatch("x-full-abcde") and not found.fullmatch("x-full-3-abcde")
    exact = pattern(("x-abcde", "x-fghij"))
    assert exact.fullmatch("x-fghij") and not exact.fullmatch("x-zzzzz")


@pytest.mark.parametrize("manifest,peak,request_,limit,held", [
    ("3000m", 2.1, "3000m", "3600m", False), ("1000m", 3.04, "3000m", "3600m", False),
    ("4000m", 3.04, "4000m", "4800m", False), ("8000m", 3.04, "8000m", "9600m", True)])
def test_replay_never_below_the_manifest_request(sz, manifest, peak, request_, limit, held):
    record = {"samples": [dict(r, mean_cpu_cores=m) for r, m in zip(RECORD["samples"], (.938, .91, .866))]}
    new = sz.replay_cpu(record, peak=peak, manifest=(manifest, manifest))["worker"][1]
    assert (new["request"], new["limit"], new["needs_coordinator"]) == (request_, limit, held)
    assert ("kept the manifest's request" in sz.cpu_text(new)) == (manifest != "1000m")
    if manifest == "4000m":
        assert new["cap"] == 4.33
    assert sz.cpu_sizing(.938, peak, (manifest, manifest), 100)["limit"] == sz.cpu_sizing(.938, peak, (manifest, manifest), 100)["request"]
