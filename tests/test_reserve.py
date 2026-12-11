"""The global reserve: a ceiling on every window, in every folder
(reserve-plan.md, design decision 26), and the per-account `global` switch
with its third state, `reserve-only`.

The shared computation is _shared.reserve_scan, folded into hook.decide's
verdict; `run` gives a folder nothing paces a refresh rule of its own (R5).
"""

import json
import time

import pytest

from niceclaude import cli, hook
from niceclaude._shared import (DEFAULT_RESERVE, RESERVE_MAX, global_state,
                                norm_path, reserve_of)

WORK = norm_path("/work")
FREE = norm_path("/elsewhere")


def write(path, obj):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)


def bucket(pct, now, span, ahead):
    return {"pct": pct, "resets_epoch": now + ahead, "window_seconds": span}


def snapshot(now, session=1, week=1, fable=None, age=0):
    """The session a fifth of the way in, the week most of the way through."""
    b = {"session": bucket(session, now, 18000, 14400),
         "week:all models": bucket(week, now, 604800, 120000)}
    if fable is not None:
        b["week:Fable"] = bucket(fable, now, 604800, 50000)
    return {"ts_epoch": int(now - age), "ts": "x", "ok": True, "buckets": b}


def policy(reserve=None, rule=None, enabled=True, **defaults):
    pol = {"global": {"enabled": enabled},
           "defaults": dict({"chunk": 1}, **defaults),
           "paths": {WORK: rule} if rule is not None else {}}
    if reserve is not None:
        pol["global"]["reserve"] = reserve
    return pol


# --- the setting ---------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    (None, DEFAULT_RESERVE), (0, 0), (10, 10), ("7", 7), (-3, 0),
    (100, RESERVE_MAX), (1e9, RESERVE_MAX), ("lots", DEFAULT_RESERVE),
])
def test_reserve_of(value, expected):
    pol = {} if value is None else {"global": {"reserve": value}}
    assert reserve_of(pol) == expected


def test_the_default_is_four_when_the_key_is_missing():
    assert DEFAULT_RESERVE == 4 and reserve_of({"global": {}}) == 4


def test_the_clamp_cannot_freeze_a_fresh_window():
    now = time.time()
    d = hook.decide(policy(reserve=500), snapshot(now, session=0, week=0),
                    FREE, now)
    assert d == {"paced": False}


# --- the rule --------------------------------------------------------------------

def test_holds_at_exactly_the_line_and_not_one_below():
    now = time.time()
    line = 100 - DEFAULT_RESERVE
    under = hook.decide(policy(), snapshot(now, week=line - 1), FREE, now)
    assert under == {"paced": False}
    at = hook.decide(policy(), snapshot(now, week=line), FREE, now)
    assert at["braked"] and at["reserve"] and not at["paced"]
    assert at["hold"] == "hard" and not at["blind"]
    assert at["wake_at"] == now + 120000          # the week's reset
    assert at["reason"] == f"reserve week:all models {line}% >= {line}"


def test_zero_turns_it_off():
    now = time.time()
    assert hook.decide(policy(reserve=0), snapshot(now, week=99), FREE,
                       now) == {"paced": False}


def test_an_unpaced_verdict_has_every_key_the_hold_loop_reads():
    now = time.time()
    d = hook.decide(policy(), snapshot(now, session=99), FREE, now)
    for key in ("chunk", "max_delay", "band_delay", "blind_delay", "region",
                "blind", "expired", "latch", "wake_at", "reason", "hold"):
        assert key in d


def test_several_at_once_hold_until_the_last_resets():
    now = time.time()
    d = hook.decide(policy(), snapshot(now, session=99, week=97), FREE, now)
    assert d["wake_at"] == now + 120000


def test_a_paced_folder_holds_on_a_window_its_enforce_omits():
    now = time.time()
    rule = {"paced": True, "enforce": "session", "max_delay": 60}
    d = hook.decide(policy(rule=rule), snapshot(now, week=97), WORK, now)
    assert d["paced"] and d["braked"] and d["reserve"]
    assert d["wake_at"] == now + 120000
    assert d["max_delay"] is None      # the reserve is not cut short


def test_one_hold_takes_the_later_wake():
    """Session over its pace line, week at the reserve: one verdict."""
    now = time.time()
    d = hook.decide(policy(rule={"paced": True}),
                    snapshot(now, session=90, week=97), WORK, now)
    assert d["reason"].startswith("session 90% over line")
    assert d["reason"].endswith("reserve week:all models 97% >= 96")
    assert d["wake_at"] == now + 120000


def test_override_off_does_not_exempt():
    now = time.time()
    d = hook.decide(policy(rule={"paced": True}), snapshot(now, week=97),
                    WORK, now, override={"off": ["week"], "on": []})
    assert d["braked"] and d["reserve"]


@pytest.mark.parametrize("rule", [
    None, {"paced": True}, {"paced": True, "model": "opus"},
    {"paced": True, "model": "fable"}, {"paced": True, "model": "detect"},
    {"paced": True, "model": "fable", "enforce": "session"},
])
def test_a_per_model_bucket_holds_only_a_matching_caller(rule):
    now = time.time()
    st = snapshot(now, fable=97)
    pol = policy(rule=rule)
    cwd = WORK if rule else FREE
    held = hook.decide(pol, st, cwd, now, caller_model="fable")
    assert held["braked"] and "reserve week:Fable 97%" in held["reason"]
    for other in ("opus", None):       # another model, or unknown
        d = hook.decide(pol, st, cwd, now, caller_model=other)
        # A rule declaring fable still paces on week:Fable; the reserve does
        # not add itself to that.
        assert not d.get("reserve")


@pytest.mark.parametrize("ago", [3600, 100])    # void; inside the slack
def test_void_and_unusable_buckets_are_not_readings(ago):
    now = time.time()
    st = snapshot(now, week=97, age=ago + 60)   # sampled before the reset
    st["buckets"]["week:all models"]["resets_epoch"] = now - ago   # rolled
    st["buckets"]["session"]["pct"] = None                        # unusable
    # Unpaced: a rolled window is not seeing, so nothing holds (2026-12-11).
    for degraded in (False, True):
        assert hook.decide(policy(), st, FREE, now,
                           degraded=degraded) == {"paced": False}
    # Paced: unchanged. At the line and rolled: blind (R2), never a hold
    # until a reset now passed.
    st["buckets"]["session"]["pct"] = 1      # pacing itself holds nothing
    d = hook.decide(policy(rule={"paced": True, "enforce": "session"}), st,
                    WORK, now)
    assert d["paced"] and d["braked"] and d["blind"] and d["reserve"]
    assert d["wake_at"] == now + 1
    assert d["expired"] is (ago == 3600)


def test_an_unpaced_reading_taken_after_its_reset_still_holds():
    """Sampled at or after its own printed reset, inside the RESET_JITTER
    slack: the window has not rolled since the reading and may still be
    live, so it is a reading at the line with no reset ahead -- a blind
    hold, which blind_delay bounds. With no timestamp it cannot be placed
    after the reset, and counts as rolled."""
    now = time.time()
    st = snapshot(now, week=99)                 # taken now
    st["buckets"]["week:all models"]["resets_epoch"] = now - 30
    d = hook.decide(policy(), st, FREE, now)
    assert d["braked"] and d["reserve"] and d["blind"] and not d["paced"]
    assert d["reason"].endswith("no reset ahead to wait for")
    del st["ts_epoch"]
    assert hook.decide(policy(), st, FREE, now,
                       degraded=True) == {"paced": False}


def test_run_holds_an_unpaced_reading_taken_after_its_reset(hk,
                                                             monkeypatch):
    now = time.time()
    write(hk / "policy.json", policy(blind_delay=30))
    st = snapshot(now, week=99)
    st["buckets"]["week:all models"]["resets_epoch"] = now - 30
    write(hk / "state.json", st)
    calls = refreshes(monkeypatch)
    clock = fake_clock(monkeypatch)
    start = clock["t"]
    brake_start, why = hook.run(FREE)
    assert brake_start is not None and why == "blind-release"
    assert clock["t"] - start == pytest.approx(30)
    assert calls == []          # a fresh reading taken after its reset


@pytest.mark.parametrize("after", ["fails", "still-at-line", "under"])
def test_an_aged_out_unpaced_hold_looks_again_before_letting_go(
        hk, monkeypatch, after):
    """A reading taken after its printed reset holds blind until it ages
    past RESET_JITTER; then, at the DEFAULT blind_delay, the hook refreshes
    once before it lets go, and judges what that refresh brings."""
    clock = fake_clock(monkeypatch)
    t0 = clock["t"]
    st = snapshot(t0, session=99, age=10)          # taken at t0 - 10
    st["buckets"]["session"]["resets_epoch"] = t0 - 30
    write(hk / "policy.json", policy())
    write(hk / "state.json", st)
    calls = []

    def refresh():
        calls.append(clock["t"] - t0)
        if after == "fails":
            return False
        pct = 99 if after == "still-at-line" else 10
        write(hk / "state.json", snapshot(clock["t"], session=pct))
        return True
    monkeypatch.setattr(hook, "refresh_snapshot", refresh)
    if after == "still-at-line":
        real_sleep = hook.time.sleep

        def sleep(s):
            if calls and clock["t"] - t0 > calls[0] + 5:
                write(hk / "policy.json", policy(reserve=0))
            real_sleep(s)
        monkeypatch.setattr(hook.time, "sleep", sleep)
    brake_start, why = hook.run(FREE)
    assert brake_start is not None
    # Held blind until past reset + RESET_JITTER, then exactly one look.
    assert len(calls) == 1 and calls[0] > 90
    if after == "fails":
        assert why == "reserve-no-reading"
        assert clock["t"] - t0 == pytest.approx(calls[0])
    elif after == "still-at-line":
        assert why == "reserve-off"               # it held on past the look
        assert clock["t"] - t0 > calls[0] + 5
    else:
        assert why == "reserve-cleared"


def test_an_unpaced_reading_at_the_line_with_no_reset_still_holds():
    """A fresh reading with no reset clause IS seeing: it holds, blind,
    and blind_delay bounds it."""
    now = time.time()
    st = snapshot(now, week=97)
    st["buckets"]["week:all models"]["resets_epoch"] = None
    d = hook.decide(policy(), st, FREE, now)
    assert d["braked"] and d["reserve"] and d["blind"] and not d["paced"]


def test_a_reading_with_no_reset_clause_holds_blind():
    now = time.time()
    st = snapshot(now, session=99)
    st["buckets"]["session"]["resets_epoch"] = None
    d = hook.decide(policy(), st, FREE, now)
    assert d["braked"] and d["blind"]
    assert d["reason"].endswith("no reset ahead to wait for")


# --- the global switch -------------------------------------------------------------

@pytest.mark.parametrize("enabled,acct,expected", [
    (True, None, ("on", "account")),
    (True, {"global": "reserve-only"}, ("reserve-only", "account")),
    (True, {"global": "off"}, ("off", "account")),
    (False, {"global": "on"}, ("off", "shared")),
    (True, {"global": "bogus"}, ("on", "account")),
    (True, {"off": "week", "global": "off"}, ("on", "account")),  # malformed
])
def test_global_state(enabled, acct, expected):
    assert global_state({"global": {"enabled": enabled}}, acct) == expected


@pytest.mark.parametrize("enabled,acct", [(False, None), (True, {"global": "off"})])
def test_global_off_disables_the_reserve(enabled, acct):
    now = time.time()
    d = hook.decide(policy(enabled=enabled, rule={"paced": True}),
                    snapshot(now, session=90, week=99), WORK, now,
                    override=acct)
    assert d == {"paced": False}


def test_reserve_only_keeps_the_reserve_and_drops_pacing():
    now = time.time()
    pol = policy(rule={"paced": True})
    acct = {"global": "reserve-only"}
    paced_hot = snapshot(now, session=90)
    assert hook.decide(pol, paced_hot, WORK, now)["braked"]
    assert hook.decide(pol, paced_hot, WORK, now,
                       override=acct) == {"paced": False}
    d = hook.decide(pol, snapshot(now, session=90, week=97), WORK, now,
                    override=acct)
    assert d["braked"] and not d["paced"]
    assert d["reason"] == "reserve week:all models 97% >= 96"


# --- run -----------------------------------------------------------------------------

@pytest.fixture
def hk(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "POLICY_PATH", str(tmp_path / "policy.json"))
    monkeypatch.setattr(hook, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(hook, "HOOK_LOG_PATH", str(tmp_path / "hook.log"))
    return tmp_path


def refreshes(monkeypatch, ok=False):
    calls = []
    monkeypatch.setattr(hook, "refresh_snapshot",
                        lambda: calls.append(1) or ok)
    return calls


def opened(monkeypatch):
    seen = []
    real = hook.load_json

    def spy(path, fallback):
        seen.append(path)
        return real(path, fallback)
    monkeypatch.setattr(hook, "load_json", spy)
    return seen


@pytest.mark.parametrize("pol,acct,expected", [
    (policy(reserve=0), None, ["policy"]),
    (policy(enabled=False), None, ["policy"]),
    (policy(), {"global": "off"}, ["policy", "override"]),
])
def test_no_snapshot_read_when_the_reserve_is_off_or_global_is(
        hk, monkeypatch, pol, acct, expected):
    write(hk / "policy.json", pol)
    if acct:
        write(hook.OVERRIDE_PATH, acct)
    calls = refreshes(monkeypatch)
    seen = opened(monkeypatch)
    assert hook.run(FREE) == (None, "unpaced")
    names = {hook.POLICY_PATH: "policy", hook.OVERRIDE_PATH: "override"}
    assert [names.get(p, p) for p in seen] == expected and calls == []


def test_with_the_reserve_on_an_unpaced_folder_reads_the_switch_then_state(
        hk, monkeypatch):
    write(hk / "policy.json", policy())
    write(hk / "state.json", snapshot(time.time()))
    seen = opened(monkeypatch)
    assert hook.run(FREE) == (None, "unpaced")
    assert seen == [hook.POLICY_PATH, hook.OVERRIDE_PATH, hook.STATE_PATH]


def test_an_unpaced_folder_holds_and_logs_a_reserve_brake(hk, monkeypatch):
    write(hk / "policy.json", policy())
    write(hk / "state.json", snapshot(time.time(), week=97))

    def sleep(seconds):
        write(hk / "policy.json", policy(reserve=0))   # released mid-hold
    monkeypatch.setattr(hook.time, "sleep", sleep)
    brake_start, why = hook.run(FREE)
    assert brake_start is not None and why == "reserve-off"
    log = (hk / "hook.log").read_text(encoding="utf-8")
    assert " brake   cwd=" in log
    assert "reserve week:all models 97% >= 96 model=none" in log


def test_a_paced_hold_on_the_reserve_releases_when_it_is_set_to_zero(
        hk, monkeypatch):
    write(hk / "policy.json", policy(rule={"paced": True,
                                           "enforce": "session"}))
    write(hk / "state.json", snapshot(time.time(), week=97))

    def sleep(seconds):
        pol = policy(reserve=0, rule={"paced": True, "enforce": "session"})
        write(hk / "policy.json", pol)
    monkeypatch.setattr(hook.time, "sleep", sleep)
    assert hook.run(WORK)[1] == "reserve-off"


@pytest.mark.parametrize("age,pct,refresh", [
    (0, 80, False),       # fresh: never
    (600, 75, False),     # stale, 21 points under the line: used as it is
    (600, 76, True),      # stale, within 20 points: refreshed
])
def test_unpaced_refresh_only_when_stale_and_near(hk, monkeypatch, age, pct,
                                                  refresh):
    now = time.time()
    write(hk / "policy.json", policy())
    write(hk / "state.json", snapshot(now, week=pct, age=age))
    calls = refreshes(monkeypatch)
    assert hook.run(FREE) == (None, "unpaced")
    assert bool(calls) is refresh


def test_a_stale_reading_at_the_line_holds_without_a_refresh(hk, monkeypatch):
    now = time.time()
    assert not hook.reserve_refresh_due(snapshot(now, week=97), 600, now, 4,
                                        True)


def test_a_per_model_bucket_near_the_line_counts_without_detection(
        hk, monkeypatch):
    now = time.time()
    st = snapshot(now, fable=80)
    assert hook.reserve_refresh_due(st, 600, now, 4, True)


def fake_clock(monkeypatch):
    clock = {"t": time.time()}
    monkeypatch.setattr(hook.time, "time", lambda: clock["t"])
    monkeypatch.setattr(hook.time, "sleep",
                        lambda s: clock.__setitem__("t", clock["t"] + s))
    return clock


# The user, 2026-12-11: "If a folder is not paced, blind should not hold.
# However blind in a paced folder should still hold. The global reserve should
# work regardless: if you can see and you are over the global reserve you need
# to hold."
@pytest.mark.parametrize("state", [
    None,                                    # missing
    {"config_key": "/other/account"},        # another account's
    {"buckets": {}},                         # empty
])
def test_missing_or_foreign_refreshes_then_lets_an_unpaced_call_through(
        hk, monkeypatch, state):
    write(hk / "policy.json", policy(blind_delay=30))
    if state is not None:
        st = snapshot(time.time(), week=1)
        st.update(state)
        write(hk / "state.json", st)
    calls = refreshes(monkeypatch)
    clock = fake_clock(monkeypatch)
    start = clock["t"]
    assert hook.run(FREE) == (None, "unpaced")
    assert calls                             # R5: no reading is refreshed
    assert clock["t"] == start               # and nothing was slept
    log = hk / "hook.log"                    # a foreign one is logged once
    log = log.read_text(encoding="utf-8") if log.exists() else ""
    assert " brake " not in log and hook.NO_READING[0] not in log


@pytest.mark.parametrize("cwd,acct,paced", [
    (FREE, None, True),                      # no rule
    (WORK, None, False),                     # an `off` rule
    (FREE, {"global": "reserve-only"}, True),
    (WORK, {"global": "reserve-only"}, True),  # a rule, suspended
])
def test_an_unpaced_verdict_with_no_reading_does_not_hold(cwd, acct, paced):
    now = time.time()
    pol = policy(rule={"paced": paced})
    for st in ({}, {"ts_epoch": int(now), "buckets": {}}):
        assert hook.decide(pol, st, cwd, now, degraded=True,
                           override=acct) == {"paced": False}


def test_an_unpaced_folder_that_can_see_still_holds_over_the_reserve():
    now = time.time()
    line = 100 - DEFAULT_RESERVE
    over = hook.decide(policy(), snapshot(now, week=line + 1), FREE, now)
    assert over["braked"] and over["reserve"] and not over["blind"]
    under = hook.decide(policy(), snapshot(now, week=line - 1), FREE, now)
    assert under == {"paced": False}
    # Stale but at the line: stale data may justify braking (R5).
    stale = hook.decide(policy(), snapshot(now, week=line, age=600), FREE,
                        now, degraded=True)
    assert stale["braked"] and stale["reserve"]


@pytest.mark.parametrize("pct,held", [(100 - DEFAULT_RESERVE + 1, True),
                                      (100 - DEFAULT_RESERVE - 1, False)])
def test_run_in_an_unpaced_folder_holds_only_over_the_reserve(
        hk, monkeypatch, pct, held):
    write(hk / "policy.json", policy())
    write(hk / "state.json", snapshot(time.time(), week=pct))
    calls = refreshes(monkeypatch)

    def sleep(seconds):
        write(hk / "policy.json", policy(reserve=0))   # released mid-hold
    monkeypatch.setattr(hook.time, "sleep", sleep)
    brake_start, why = hook.run(FREE)
    assert (brake_start is not None) is held and calls == []
    assert why == ("reserve-off" if held else "unpaced")


@pytest.mark.parametrize("change", ["delete", "foreign", "roll"])
def test_an_unpaced_reserve_hold_that_loses_its_reading_says_so(
        hk, monkeypatch, change):
    """Held on a real reading, then the reading goes (or its window rolls)
    with the refresh failing: released, but not as `reserve-cleared`, which
    means the window was seen to clear."""
    now = time.time()
    write(hk / "policy.json", policy())
    write(hk / "state.json", snapshot(now, week=99))
    calls = refreshes(monkeypatch)

    def sleep(seconds):
        if change == "delete":
            (hk / "state.json").unlink()
        elif change == "foreign":
            st = snapshot(now, week=99)
            st["config_key"] = "/other/account"
            write(hk / "state.json", st)
        else:
            st = snapshot(now, week=99, age=60)   # sampled before the reset
            st["buckets"]["week:all models"]["resets_epoch"] = time.time() - 1
            write(hk / "state.json", st)
    monkeypatch.setattr(hook.time, "sleep", sleep)
    brake_start, why = hook.run(FREE)
    assert brake_start is not None and why == "reserve-no-reading"
    assert calls                             # R5/R2 looked first


@pytest.mark.parametrize("acct", [None, {"off": ["session", "week"],
                                          "on": []}])
def test_a_paced_folder_with_no_reading_still_holds_blind(
        hk, monkeypatch, acct):
    """Pacing that brakes blind on its own, and pacing an override emptied
    (where the reserve's NO_READING is what holds): blind_delay ends both."""
    rule = {"paced": True, "enforce": "session,week"}
    write(hk / "policy.json", policy(rule=rule, blind_delay=30))
    if acct is not None:
        write(hook.OVERRIDE_PATH, acct)
        d = hook.decide(policy(rule=rule), {}, WORK, time.time(),
                        degraded=True, override=acct)
        assert d["braked"] and d["blind"] and d["reserve"]
        assert d["reason"] == hook.NO_READING[0]
    calls = refreshes(monkeypatch)
    clock = fake_clock(monkeypatch)
    start = clock["t"]
    brake_start, why = hook.run(WORK)
    assert calls and why == "blind-release"
    assert clock["t"] - start == pytest.approx(30)


def test_detection_runs_only_when_a_per_model_bucket_is_at_the_line(
        hk, monkeypatch):
    asked = []
    monkeypatch.setattr(hook, "detect_model",
                        lambda payload: asked.append(1) or "claude-opus-5")
    write(hook.POLICY_PATH, policy())
    write(hk / "state.json", snapshot(time.time(), week=50, fable=90))
    assert hook.run(FREE, payload={}) == (None, "unpaced")
    assert asked == []
    write(hk / "state.json", snapshot(time.time(), week=50, fable=97))
    assert hook.run(FREE, payload={}) == (None, "unpaced")   # opus: free
    assert asked == [1]


# --- the CLI ----------------------------------------------------------------------------

@pytest.fixture
def clitmp(tmp_path, monkeypatch):
    for mod in (cli, hook):
        monkeypatch.setattr(mod, "POLICY_PATH", str(tmp_path / "policy.json"))
        monkeypatch.setattr(mod, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(hook, "HOOK_LOG_PATH", str(tmp_path / "hook.log"))
    return tmp_path


def run_cli(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_the_reserve_verb(clitmp, capsys):
    code, out, _ = run_cli(capsys, "reserve")
    assert code == 0 and out.startswith(
        "reserve: 4 (any window at >= 96% used holds until it resets)")
    assert run_cli(capsys, "reserve", "10")[0] == 0
    assert cli.load_policy()["global"]["reserve"] == 10
    for bad in ("100", "-1", "x"):
        code, _, err = run_cli(capsys, "reserve", bad)
        assert code == 2 and err.startswith("error: ")
    assert run_cli(capsys, "reserve", "0")[1] == "reserve: off (0)\n"


def test_global_off_and_reserve_only_write_only_the_account(clitmp, capsys):
    write(clitmp / "policy.json", policy())
    for state in ("off", "reserve-only"):
        assert run_cli(capsys, "global", state)[0] == 0
        with open(cli.OVERRIDE_PATH, encoding="utf-8") as fh:
            assert json.load(fh)["global"] == state
        assert cli.load_policy()["global"]["enabled"] is True


def test_global_on_clears_the_shared_flag_and_says_so(clitmp, capsys):
    write(clitmp / "policy.json", policy(enabled=False))
    out = run_cli(capsys, "global", "on")[1]
    assert "every account whose own switch is on is on again" in out
    assert "enabled" not in cli.load_policy()["global"]


def test_an_override_change_keeps_the_switch(clitmp, capsys):
    run_cli(capsys, "global", "reserve-only")
    run_cli(capsys, "override-off", "week")
    with open(cli.OVERRIDE_PATH, encoding="utf-8") as fh:
        rec = json.load(fh)
    assert rec["global"] == "reserve-only" and rec["off"] == ["week"]


def test_status_in_an_unpaced_folder_shows_the_reserve(clitmp, capsys,
                                                       monkeypatch):
    now = time.time()
    monkeypatch.setattr(cli.time, "time", lambda: now)
    write(clitmp / "policy.json", policy())
    write(clitmp / "state.json", snapshot(now, session=10, week=97,
                                          fable=96))
    assert cli.cmd_status(str(clitmp)) == 0
    out = capsys.readouterr().out
    assert "reserve:        4 (any window at >= 96% used holds until it " \
           "resets)" in out
    assert "no pacing here, so only the reserve can hold" in out
    assert "| RESERVE  | holds until reset, 1d10h" in out
    assert "| RESERVE  | holds Fable calls until reset, 13h54m" in out
    assert "right now:      HELD by the reserve -- reserve week:all models " \
           "97% >= 96" in out


def test_status_in_an_unpaced_folder_with_no_snapshot_says_it_runs(
        clitmp, capsys):
    write(clitmp / "policy.json", policy())
    assert cli.cmd_status(str(clitmp)) == 0
    out = capsys.readouterr().out
    assert "no usable snapshot yet. The hook refreshes on the next tool " \
           "call; if that fails it\n  lets the call through: with no rule " \
           "here it does not hold blind." in out
    assert "blind_delay" not in out


@pytest.mark.parametrize("key,ago", [
    ("session", 600),                # void: past the RESET_JITTER slack
    ("week:all models", 60),         # inside the slack
])
def test_status_in_an_unpaced_folder_reads_a_rolled_row_as_clear(
        clitmp, capsys, monkeypatch, key, ago):
    now = time.time()
    monkeypatch.setattr(cli.time, "time", lambda: now)
    write(clitmp / "policy.json", policy())
    st = snapshot(now, session=10, week=10, age=ago + 60)
    st["buckets"][key]["pct"] = 98
    st["buckets"][key]["resets_epoch"] = now - ago
    write(clitmp / "state.json", st)
    assert cli.cmd_status(str(clitmp)) == 0
    out = capsys.readouterr().out
    assert f"{key:22}  98% used | clear    | window reset since this " \
           "reading; no rule here, so it does not hold" in out
    assert "RESERVE" not in out.split("it watches:")[1]
    assert "right now:      running -- the windows this caller answers to " \
           "at 96% or over\n                have reset since their reading, " \
           "and with no rule here the hook does not hold on them" in out
    assert "no window this caller answers to" not in out


@pytest.mark.parametrize("ago", [600, 60])    # void; inside the slack
@pytest.mark.parametrize("paced,acct,why", [
    (False, None, "with pacing off here"),
    (True, {"global": "reserve-only"},
     "with pacing suspended by global reserve-only"),
])
def test_status_under_a_rule_not_in_force_reads_a_rolled_row_as_running(
        clitmp, capsys, monkeypatch, ago, paced, acct, why):
    now = time.time()
    monkeypatch.setattr(cli.time, "time", lambda: now)
    pol = policy()
    pol["paths"][norm_path(str(clitmp))] = {"paced": paced}
    write(clitmp / "policy.json", pol)
    if acct is not None:
        write(cli.OVERRIDE_PATH, acct)
    st = snapshot(now, session=10, week=98, fable=98, age=ago + 60)
    for key in ("week:all models", "week:Fable"):
        st["buckets"][key]["resets_epoch"] = now - ago
    write(clitmp / "state.json", st)
    assert hook.decide(pol, st, norm_path(str(clitmp)), now,
                       override=acct) == {"paced": False}
    assert cli.cmd_status(str(clitmp)) == 0
    out = capsys.readouterr().out
    assert "right now:      running -- the windows this caller answers to " \
           f"at 96% or over\n                have reset since their reading, " \
           f"and {why} the hook does not hold on them" in out
    assert "nothing is at" not in out
    assert "a per-model RESERVE row" not in out


def test_status_rolled_verdict_is_limited_to_this_caller(clitmp, capsys,
                                                          monkeypatch):
    """A rolled shared window beside a live per-model one at the line: the
    verdict speaks only for this caller, since the Fable row still holds."""
    now = time.time()
    monkeypatch.setattr(cli.time, "time", lambda: now)
    pol = policy()
    pol["paths"][norm_path(str(clitmp))] = {"paced": False}
    write(clitmp / "policy.json", pol)
    st = snapshot(now, session=10, week=98, fable=98, age=660)
    st["buckets"]["week:all models"]["resets_epoch"] = now - 600
    write(clitmp / "state.json", st)
    assert hook.decide(pol, st, norm_path(str(clitmp)), now) == {"paced": False}
    assert cli.cmd_status(str(clitmp)) == 0
    out = capsys.readouterr().out
    assert "RESERVE  | holds Fable calls" in out
    assert "running -- the windows this caller answers to at 96% or over" in out
    assert "running -- the windows at 96%" not in out


def test_status_names_a_shared_global_off(clitmp, capsys):
    write(clitmp / "policy.json", policy(enabled=False))
    cli.cmd_status(str(clitmp))
    out = capsys.readouterr().out
    assert "suspended for every account by the shared switch" in out
    assert "reserve:        4, suspended by global off" in out


def test_the_banner_says_the_reserve_still_guards_a_forced_off_window(
        clitmp, capsys):
    write(clitmp / "policy.json", policy())
    run_cli(capsys, "override-off", "week")
    cli.cmd_list()
    assert ("the reserve still holds week at >= 96% used (`niceclaude "
            "reserve 0` lifts it)") in capsys.readouterr().out


def test_emptying_the_set_mid_soft_hold_is_an_override_release(hk,
                                                               monkeypatch):
    """At the default reserve an emptied set still reads the snapshot (the
    reserve needs it), so `decide` returns pacing's run-free verdict rather
    than `{"paced": False}`. The release must still name the override, not
    the line: the week (70%, in its band) did not catch up."""
    pol = policy(rule={"paced": True, "enforce": "week"})
    pol["defaults"]["band_delay"] = 60
    write(hk / "policy.json", pol)
    write(hk / "state.json", snapshot(time.time(), week=70))
    clock = {"t": time.time()}
    monkeypatch.setattr(hook.time, "time", lambda: clock["t"])

    def sleep(seconds):
        clock["t"] += seconds
        write(hook.OVERRIDE_PATH, {"off": ["week"], "on": []})
    monkeypatch.setattr(hook.time, "sleep", sleep)
    brake_start, why = hook.run(WORK)
    assert brake_start is not None and why == "override"


def test_a_hold_is_refreshed_as_soon_as_its_window_resets(hk, monkeypatch):
    """R2: past its printed reset the reading says nothing about the window
    now running. Inside the RESET_JITTER slack it is not yet void, but the
    snapshot predates the reset, so a refresh is due then, not once the file
    goes stale. Here the snapshot is 100s old, the session resets in 20s and
    the refresh returns the rolled window at 1%."""
    clock = {"t": time.time()}
    start = clock["t"]
    st = snapshot(start, session=97, age=100)
    st["buckets"]["session"]["resets_epoch"] = start + 20
    write(hk / "policy.json", policy())
    write(hk / "state.json", st)
    calls = []

    def refresh():
        calls.append(clock["t"] - start)
        write(hk / "state.json", snapshot(clock["t"], session=1))
        return True
    monkeypatch.setattr(hook, "refresh_snapshot", refresh)
    monkeypatch.setattr(hook.time, "time", lambda: clock["t"])
    monkeypatch.setattr(hook.time, "sleep",
                        lambda s: clock.__setitem__("t", clock["t"] + s))
    brake_start, why = hook.run(FREE)
    assert why == "reserve-cleared"
    assert calls == [pytest.approx(20)]          # the first pass past reset
    assert clock["t"] - start == pytest.approx(20)


def test_a_rolled_window_with_a_low_reading_is_not_refreshed(hk,
                                                             monkeypatch):
    """The unpaced hot-path guarantee: a void reading far under the line
    (50%, below `100 - reserve - RESERVE_NEAR`) in a stale snapshot costs
    no refresh."""
    now = time.time()
    st = snapshot(now, week=50, age=600)
    st["buckets"]["week:all models"]["resets_epoch"] = now - 3600
    write(hk / "policy.json", policy())
    write(hk / "state.json", st)
    calls = refreshes(monkeypatch)
    assert hook.run(FREE) == (None, "unpaced")
    assert calls == []


def test_a_paced_folders_reserve_hold_is_refreshed_at_its_reset(
        hk, monkeypatch):
    """The reset trigger applies wherever the reserve holds. The rule here
    enforces only the session, which is far under its line. The snapshot is
    10s old, inside NEAR_STALE, so pacing's first-pass look does not fire,
    and later passes would not look again until it is MAX_STALE old; the
    week, at the reserve, resets in 20s."""
    clock = {"t": time.time()}
    start = clock["t"]
    rule = {"paced": True, "enforce": "session"}
    st = snapshot(start, week=97, age=10)
    st["buckets"]["week:all models"]["resets_epoch"] = start + 20
    write(hk / "policy.json", policy(rule=rule))
    write(hk / "state.json", st)
    calls = []

    def refresh():
        calls.append(clock["t"] - start)
        write(hk / "state.json", snapshot(clock["t"], week=1))
        return True
    monkeypatch.setattr(hook, "refresh_snapshot", refresh)
    monkeypatch.setattr(hook.time, "time", lambda: clock["t"])
    monkeypatch.setattr(hook.time, "sleep",
                        lambda s: clock.__setitem__("t", clock["t"] + s))
    brake_start, why = hook.run(WORK)
    assert why == "reserve-cleared"
    assert calls == [pytest.approx(20)]
    assert clock["t"] - start == pytest.approx(20)
