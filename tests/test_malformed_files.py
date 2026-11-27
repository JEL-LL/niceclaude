"""Sighting 24: valid JSON in the wrong shape must not fail the hook open.

hook.main catches every exception and lets the call through, so a raise
anywhere in `run` turns into a call that is neither paced nor held by the
global reserve. Each shape below used to raise AttributeError.
"""

import json
import time

import pytest

from niceclaude import cli, hook
from niceclaude._shared import as_dict, bucket_pace, norm_path

WORK = norm_path("/work")


def write(path, obj):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)


def snapshot(now, pct):
    return {"ts_epoch": int(now), "ts": "x", "ok": True,
            "buckets": {"session": {"pct": pct, "resets_epoch": now + 3600,
                                    "window_seconds": 18000}}}


class Held(Exception):
    """Raised by the stubbed sleep: the hook chose to hold."""


@pytest.fixture
def hk(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "POLICY_PATH", str(tmp_path / "policy.json"))
    monkeypatch.setattr(hook, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(hook, "HOOK_LOG_PATH", str(tmp_path / "hook.log"))
    monkeypatch.setattr(hook, "refresh_snapshot", lambda: False)

    def sleep(_secs):
        raise Held
    monkeypatch.setattr(hook.time, "sleep", sleep)
    return tmp_path


@pytest.mark.parametrize("value", [None, [], [1], "x", 3, {"a": 1}])
def test_as_dict(value):
    assert as_dict(value) == (value if isinstance(value, dict) else {})


@pytest.mark.parametrize("policy", [[], [1], "x", {"paths": [1]},
                                    {"paths": "x"}])
def test_resolve_reads_a_mis_shaped_policy_as_no_rules(policy):
    assert hook.resolve(policy, WORK) is None


def test_a_bucket_that_is_not_a_dict_is_unusable_not_a_crash():
    assert bucket_pace([1], time.time(), 5, 5) is None


def test_a_paced_folder_with_a_non_dict_bucket_brakes_blind():
    """The documented meaning of a bucket with no usable percentage: no
    reading, so the hold is blind -- not an exception that lets it through."""
    now = time.time()
    pol = {"global": {"reserve": 0}, "paths": {WORK: {"paced": True}}}
    state = {"ts_epoch": now, "buckets": {"session": [1]}}
    d = hook.decide(pol, state, WORK, now)
    assert d["paced"] and d["braked"] and d["blind"]


def test_a_non_dict_defaults_block_is_read_as_empty():
    now = time.time()
    pol = {"defaults": [1], "global": {"reserve": 0},
           "paths": {WORK: {"paced": True}}}
    d = hook.decide(pol, snapshot(now, 1), WORK, now)
    assert d["paced"] and not d["braked"]


@pytest.mark.parametrize("bad", [[], [1], "policy"])
def test_a_list_policy_still_holds_on_the_default_reserve(hk, bad):
    """Read as {}, the policy has no rules, so the folder is unpaced -- but the
    reserve's default still applies, so a window at the line holds."""
    write(hk / "policy.json", bad)
    write(hk / "state.json", snapshot(time.time(), 99))
    with pytest.raises(Held):
        hook.run(WORK)


def test_a_list_policy_lets_an_ordinary_call_through(hk):
    write(hk / "policy.json", [])
    write(hk / "state.json", snapshot(time.time(), 10))
    _brake_start, why = hook.run(WORK)
    assert why == "unpaced"


def test_cli_load_policy_reads_a_list_as_the_default(tmp_path, monkeypatch):
    path = tmp_path / "policy.json"
    write(path, [1, 2])
    monkeypatch.setattr(cli, "POLICY_PATH", str(path))
    pol = cli.load_policy()
    assert isinstance(pol, dict) and isinstance(pol.get("paths"), dict)


@pytest.mark.parametrize("model", [[1], {"a": 1}, 3, True])
def test_a_non_string_model_declares_no_model(model):
    now = time.time()
    pol = {"global": {"reserve": 0},
           "paths": {WORK: {"paced": True, "model": model}}}
    d = hook.decide(pol, snapshot(now, 1), WORK, now)
    assert d["paced"] and not d["braked"]


@pytest.mark.parametrize("ts", ["x", [1], {"a": 1}, 10 ** 400, 1e309])
def test_a_degraded_snapshot_with_a_bad_timestamp_brakes_blind(ts):
    """snapshot_age reads such a ts_epoch as unknown, so the pass is degraded;
    with the refresh failing, the paced folder must hold blind, not raise."""
    now = time.time()
    pol = {"global": {"reserve": 0}, "paths": {WORK: {"paced": True}}}
    state = snapshot(now, 1)
    state["ts_epoch"] = ts
    d = hook.decide(pol, state, WORK, now, degraded=True)
    assert d["braked"] and d["blind"]
    assert "unknown age" in d["reason"]


HUGE = 10 ** 400   # json parses it to an int no float can hold


@pytest.mark.parametrize("field", ["pct", "resets_epoch", "window_seconds"])
def test_a_huge_int_in_a_bucket_is_no_usable_reading(field):
    now = time.time()
    b = snapshot(now, 1)["buckets"]["session"]
    b[field] = HUGE
    bucket_pace(b, now, 5, 5)   # must not raise
    pol = {"global": {"reserve": 0}, "paths": {WORK: {"paced": True}}}
    state = {"ts_epoch": now, "buckets": {"session": b}}
    hook.decide(pol, state, WORK, now)


@pytest.mark.parametrize("knob", ["m0", "m1", "band", "band_delay",
                                  "blind_delay", "max_delay", "chunk",
                                  "fanout_reserve"])
def test_a_huge_int_knob_falls_back(knob):
    now = time.time()
    pol = {"global": {"reserve": 0},
           "paths": {WORK: {"paced": True, knob: HUGE}},
           "defaults": {knob: -HUGE}}
    hook.decide(pol, snapshot(now, 1), WORK, now, event="SubagentStart")


def test_a_huge_reserve_falls_back_to_the_default():
    from niceclaude._shared import DEFAULT_RESERVE, reserve_of
    assert reserve_of({"global": {"reserve": HUGE}}) == DEFAULT_RESERVE


@pytest.mark.parametrize("ts", [HUGE, -HUGE])
def test_a_huge_ts_epoch_reads_as_unknown_age(hk, ts):
    assert hook.snapshot_age({"ts_epoch": ts}, time.time()) is None
