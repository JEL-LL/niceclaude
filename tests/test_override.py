"""`override-on` / `override-off`: windows forced on or off in every paced
folder, per account, without editing a rule (override-plan.md, design
decision 25).

The pure part -- which windows end up enforced -- is enforce_sets, shared by
the hook and `status`. The rest is where the override is read (only after a
paced rule matched), what it cannot do (pace an unpaced folder, beat `global
off`), and what the CLI writes and prints.
"""

import json
import os
import subprocess
import sys
import time

import pytest

from niceclaude import cli, hook
from niceclaude._shared import (DEFAULT_ENFORCE, account_paths, enforce_sets,
                                norm_path, override_sets)

WORK = norm_path("/work")
FREE = norm_path("/elsewhere")
SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "src")


def write(path, obj):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)


def bucket(pct, now, span, ahead):
    return {"pct": pct, "resets_epoch": now + ahead, "window_seconds": span,
            "label": None}


def snapshot(now, session=1, week=1, fable=None):
    """A fresh snapshot. The session is a fifth of the way into its window
    and the week most of the way through, so a high percentage is over each
    line and a 1% reading is under it."""
    b = {"session": bucket(session, now, 18000, 14400),
         "week:all models": bucket(week, now, 604800, 120000)}
    if fable is not None:
        b["week:Fable"] = bucket(fable, now, 604800, 120000)
    return {"ts_epoch": int(now), "ts": "x", "ok": True, "buckets": b}


def policy(enforce=None, model="fable", paced=True, enabled=True):
    entry = {"paced": paced, "model": model}
    if enforce is not None:
        entry["enforce"] = enforce
    return {"global": {"enabled": enabled}, "defaults": {"chunk": 1},
            "paths": {WORK: entry}}


def ov(off=(), on=()):
    return {"off": list(off), "on": list(on)}


# --- override_sets / enforce_sets --------------------------------------------

def test_no_file_is_no_override():
    assert override_sets(None) == (frozenset(), frozenset())


@pytest.mark.parametrize("raw", [
    [], "week", 3, {"off": "week"}, {"off": ["weak"]}, {"on": [None]},
    {"off": ["week"], "on": "model"},
])
def test_a_malformed_override_is_rejected(raw):
    assert override_sets(raw) is None


@pytest.mark.parametrize("window", DEFAULT_ENFORCE)
@pytest.mark.parametrize("in_rule", [True, False])
@pytest.mark.parametrize("state", ["forced off", "forced on", "follow rule"])
def test_the_three_states_per_window(window, in_rule, state):
    """D1: forced off is ignored even where the rule enforces it, forced on is
    enforced even where it does not, and follow-rule is the rule's answer."""
    others = [w for w in DEFAULT_ENFORCE if w != window]
    # Never an empty rule list: normalize_enforce reads [] as "everything".
    rule = others + ([window] if in_rule else [])
    override = {"forced off": ov(off=[window]), "forced on": ov(on=[window]),
                "follow rule": ov()}[state]
    _rule, effective = enforce_sets({"enforce": rule}, {}, override)
    expected = {"forced off": False, "forced on": True,
                "follow rule": in_rule}[state]
    assert (window in effective) is expected
    # The other windows always follow the rule.
    assert set(others) <= effective


def test_the_override_applies_after_normalization():
    """A rule with no `enforce` is all three, from the defaults; the override
    subtracts from that, rather than the raw missing value."""
    rule, effective = enforce_sets({}, {}, ov(off=["week", "model"]))
    assert rule == set(DEFAULT_ENFORCE)
    assert effective == {"session"}


def test_an_override_may_empty_the_set():
    """Not normalize_enforce's "nothing recognizable, enforce everything":
    an emptied set is a deliberate choice."""
    assert enforce_sets({"enforce": "session"}, {},
                        ov(off=["session"]))[1] == set()


def test_a_malformed_override_leaves_the_rule_in_force():
    assert enforce_sets({"enforce": "session"}, {},
                        {"off": ["session", "bogus"]}) == ({"session"},
                                                           {"session"})


# --- decide -------------------------------------------------------------------

def test_an_emptied_set_runs_free_not_blind():
    """Trap 1. With nothing enforced, the no-usable-buckets branch would brake
    blind on every call. Shown first without the override, so the test
    cannot pass by the snapshot happening to be readable. With the global
    reserve off: it reads the snapshot whatever the override does, and holds
    blind on an empty one (tests/test_reserve.py)."""
    now = time.time()
    pol = policy(enforce="session")
    pol["global"]["reserve"] = 0
    blind = hook.decide(pol, {}, WORK, now)
    assert blind["braked"] and blind["blind"]
    d = hook.decide(pol, {}, WORK, now, override=ov(off=["session"]))
    assert d["paced"] and not d["braked"] and not d["blind"]
    assert d["region"] == "free" and d["latch"] == [] and not d["expired"]


def test_model_alone_by_override_runs_free_without_a_model_bucket():
    """Trap 1's second half: the `enforce == {"model"}` special case tests the
    EFFECTIVE set. Opus has no per-model bucket here."""
    now = time.time()
    pol = policy(model="opus")
    d = hook.decide(pol, snapshot(now, session=90, week=90), WORK, now,
                    override=ov(off=["session", "week"]))
    assert not d["braked"] and not d["blind"]


def test_forcing_a_hot_window_off_releases_it():
    now = time.time()
    pol = policy(enforce="session,week")
    st = snapshot(now, session=90)
    assert hook.decide(pol, st, WORK, now)["braked"]
    assert not hook.decide(pol, st, WORK, now,
                           override=ov(off=["session"]))["braked"]


def test_forcing_a_hot_window_on_brakes_where_the_rule_ignores_it():
    now = time.time()
    pol = policy(enforce="week")
    st = snapshot(now, session=90)
    assert not hook.decide(pol, st, WORK, now)["braked"]
    d = hook.decide(pol, st, WORK, now, override=ov(on=["session"]))
    assert d["braked"] and "session" in d["reason"]


def test_global_off_beats_a_forced_on_window():
    now = time.time()
    d = hook.decide(policy(enforce="week", enabled=False),
                    snapshot(now, session=90), WORK, now,
                    override=ov(on=list(DEFAULT_ENFORCE)))
    assert d == {"paced": False}


@pytest.mark.parametrize("pol,cwd", [
    (policy(), FREE),                 # no rule matches
    (policy(paced=False), WORK),      # an `off` rule
])
def test_override_on_never_paces_an_unpaced_folder(pol, cwd):
    now = time.time()
    d = hook.decide(pol, snapshot(now, session=90), cwd, now,
                    override=ov(on=list(DEFAULT_ENFORCE)))
    assert d == {"paced": False}


def test_a_malformed_override_is_no_override_in_decide():
    """Fails toward pacing: a damaged forced-off set does not release."""
    now = time.time()
    d = hook.decide(policy(enforce="session"), snapshot(now, session=90),
                    WORK, now, override={"off": "session"})
    assert d["braked"]


def test_detection_and_the_log_tag_follow_the_effective_set():
    pol = policy(model="detect", enforce="session")
    entry = pol["paths"][WORK]
    assert not hook.wants_detection(pol, entry)
    assert hook.wants_detection(pol, entry, ov(on=["model"]))
    assert hook.model_tag(pol, entry, "fable") == "model=none"
    assert hook.model_tag(pol, entry, "fable",
                          ov(on=["model"])) == "model=fable(detected)"
    full = policy(model="detect")
    assert not hook.wants_detection(full, full["paths"][WORK],
                                    ov(off=["model"]))


# --- run: where the override is read ------------------------------------------

@pytest.fixture
def hk(tmp_path, monkeypatch):
    """The hook's paths under tmp_path. OVERRIDE_PATH is already pinned there
    by conftest; it is returned so a test can write to it."""
    monkeypatch.setattr(hook, "POLICY_PATH", str(tmp_path / "policy.json"))
    monkeypatch.setattr(hook, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(hook, "HOOK_LOG_PATH", str(tmp_path / "hook.log"))
    return tmp_path


def opened(monkeypatch):
    """Record every path the hook's load_json is asked for."""
    seen = []
    real = hook.load_json

    def spy(path, fallback):
        seen.append(path)
        return real(path, fallback)
    monkeypatch.setattr(hook, "load_json", spy)
    return seen


def test_an_unpaced_folder_never_reads_the_override(hk, monkeypatch):
    """Trap 3: the hot path for an unpaced folder is unchanged -- policy.json
    and nothing else -- while the global reserve is off. With it on, the
    account's switch in this file is read too (tests/test_reserve.py)."""
    pol = policy()
    pol["global"]["reserve"] = 0
    write(hk / "policy.json", pol)
    write(hook.OVERRIDE_PATH, ov(off=["session"]))
    seen = opened(monkeypatch)
    assert hook.run(FREE) == (None, "unpaced")
    assert seen == [hook.POLICY_PATH]


def test_a_paced_folder_reads_it_after_the_policy(hk, monkeypatch):
    write(hk / "policy.json", policy())
    write(hk / "state.json", snapshot(time.time()))
    seen = opened(monkeypatch)
    assert hook.run(WORK) == (None, "line-caught-up")
    assert seen[:2] == [hook.POLICY_PATH, hook.OVERRIDE_PATH]


def test_an_emptied_set_returns_before_the_snapshot(hk, monkeypatch):
    """No snapshot at all, which would otherwise mean a refresh: an override
    that leaves nothing enforced must not pay for one it would ignore -- with
    the global reserve off, which would otherwise still need a reading."""
    pol = policy(enforce="session")
    pol["global"]["reserve"] = 0
    write(hk / "policy.json", pol)
    write(hook.OVERRIDE_PATH, ov(off=["session"]))

    def no_refresh():
        raise AssertionError("refreshed for a folder that enforces nothing")
    monkeypatch.setattr(hook, "refresh_snapshot", no_refresh)
    assert hook.run(WORK) == (None, "override")


def test_an_override_set_mid_hold_frees_the_agent(hk, monkeypatch):
    """Re-read every pass, like the policy: the frozen agent is released at
    its next chunk, and the release names the override."""
    write(hk / "policy.json", policy(enforce="session"))
    write(hk / "state.json", snapshot(time.time(), session=90))
    naps = []

    def sleep(seconds):
        naps.append(seconds)
        write(hook.OVERRIDE_PATH, ov(off=["session"]))
    monkeypatch.setattr(hook.time, "sleep", sleep)
    brake_start, why = hook.run(WORK)
    assert brake_start is not None and why == "override"
    assert len(naps) == 1


# --- the CLI ------------------------------------------------------------------

def run_cli(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def stored():
    with open(cli.OVERRIDE_PATH, encoding="utf-8") as fh:
        return json.load(fh)


@pytest.fixture
def log(tmp_path, monkeypatch):
    path = tmp_path / "hook.log"
    monkeypatch.setattr(hook, "HOOK_LOG_PATH", str(path))
    return path


def test_a_list_replaces_its_own_set(capsys, log):
    run_cli(capsys, "override-off", "session,week,model")
    run_cli(capsys, "override-off", "model")
    assert stored()["off"] == ["model"]


def test_a_window_named_in_one_direction_leaves_the_other(capsys, log):
    """The plan's own example: off all three, then on week."""
    run_cli(capsys, "override-off", "session,week,model")
    code, out, _ = run_cli(capsys, "override-on", "week")
    assert code == 0
    assert "week: was forced off, now forced on" in out
    rec = stored()
    assert rec["on"] == ["week"] and rec["off"] == ["session", "model"]


@pytest.mark.parametrize("argv", [("override-off-clear",),
                                  ("override-off", "clear"),
                                  ("override-off", " Clear ")])
def test_each_clear_empties_only_its_own_direction(capsys, log, argv):
    run_cli(capsys, "override-off", "week")
    run_cli(capsys, "override-on", "session")
    assert run_cli(capsys, *argv)[0] == 0
    rec = stored()
    assert rec["off"] == [] and rec["off_since"] is None
    assert rec["on"] == ["session"] and rec["on_since"] is not None


def test_each_direction_keeps_its_own_since(capsys, log, monkeypatch):
    clock = iter([1000.0, 2000.0])
    monkeypatch.setattr(cli.time, "time", lambda: next(clock))
    run_cli(capsys, "override-off", "week,model")
    run_cli(capsys, "override-on", "model")
    rec = stored()
    # The move shrank forced-off without re-setting it.
    assert (rec["off_since"], rec["on_since"]) == (1000.0, 2000.0)


@pytest.mark.parametrize("arg", ["weak", "clear,week", "week,", ""])
def test_a_bad_window_list_is_refused_and_writes_nothing(capsys, log, arg):
    code, _, err = run_cli(capsys, "override-on", arg)
    assert code == 2 and err.startswith("error: ")
    assert not os.path.exists(cli.OVERRIDE_PATH)


def test_with_no_argument_it_prints_the_override(capsys, log):
    code, out, _ = run_cli(capsys, "override-on")
    assert code == 0 and out.startswith("no override")
    run_cli(capsys, "override-off", "week")
    out = run_cli(capsys, "override-on")[1]
    assert out.startswith("OVERRIDE:       this account ignores week")
    assert stored()["on"] == []


def test_every_change_is_logged_under_its_own_verb(capsys, log):
    run_cli(capsys, "override-off", "week,model")
    run_cli(capsys, "override-off-clear")
    lines = log.read_text(encoding="utf-8").splitlines()
    assert [ln.split(" ", 1)[1] for ln in lines] == [
        "override off=week,model on=- (was off=- on=-)",
        "override off=- on=- (was off=week,model on=-)"]
    assert not any(" brake " in ln for ln in lines)


def test_a_corrupt_file_is_replaced_with_a_note(capsys, log):
    with open(cli.OVERRIDE_PATH, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    code, out, _ = run_cli(capsys, "override-off", "week")
    assert code == 0 and "replacing an unreadable" in out
    assert stored()["off"] == ["week"]


# --- status and list ----------------------------------------------------------

@pytest.fixture
def st(tmp_path, monkeypatch, capsys):
    """`status` against a scratch policy and snapshot, with `proj` paced on
    fable. Returns a function taking the snapshot's percentages and the rule's
    enforce, and giving status's output for `proj`."""
    proj = tmp_path / "proj"
    proj.mkdir()
    state, pol = tmp_path / "state.json", tmp_path / "policy.json"
    for mod in (cli, hook):
        monkeypatch.setattr(mod, "POLICY_PATH", str(pol))
        monkeypatch.setattr(mod, "STATE_PATH", str(state))
    now = time.time()
    monkeypatch.setattr(cli.time, "time", lambda: now)

    def status(enforce=None, model="fable", path=proj, **pcts):
        p = policy(enforce=enforce, model=model)
        p["paths"] = {norm_path(str(proj)): p["paths"][WORK]}
        write(pol, p)
        write(state, snapshot(now, **pcts))
        cli.cmd_status(str(path))
        return capsys.readouterr().out
    status.proj = proj
    status.now = now
    return status


def rows(out):
    return {ln.split()[0]: ln for ln in out.splitlines()
            if ln.startswith("  ") and "% used" in ln}


def test_status_shows_the_banner_in_an_unpaced_folder(st, tmp_path):
    write(cli.OVERRIDE_PATH, {"off": ["week", "model"],
                              "off_since": st.now - 3 * 3600, "on": []})
    other = tmp_path / "other"
    other.mkdir()
    out = st(path=other)
    assert "NOT paced" in out
    lines = out.splitlines()
    assert lines[0] == ("OVERRIDE:       this account ignores week, model in "
                        "every paced folder")
    assert lines[1].endswith(" local, 3h00m ago)")
    assert lines[2] == "                undo: niceclaude override-off-clear"


def test_status_has_no_banner_without_an_override(st):
    assert "OVERRIDE" not in st()


def test_forced_off_rows_are_still_priced(st):
    write(cli.OVERRIDE_PATH, ov(off=["week", "model"]))
    out = st(session=1, week=90, fable=90)
    r = rows(out)
    assert "| ENFORCED   | clear" in r["session"]
    for k in ("week:all", "week:Fable"):
        assert "| forced off | would hold " in r[k]
    assert "  enforces      session  (rule says session, week, model;" in out
    assert "                override forces week, model off)" in out
    assert "right now:      running" in out


def test_a_forced_on_row_is_enforced(st):
    write(cli.OVERRIDE_PATH, ov(on=["session"]))
    out = st(enforce="week", session=90)
    assert "| forced on  | HOLDS " in rows(out)["session"]
    assert "override forces session on)" in out
    assert "right now:      BRAKED" in out


def test_an_emptied_set_reads_as_running_because_of_the_override(st):
    write(cli.OVERRIDE_PATH, ov(off=["session"]))
    out = st(enforce="session", session=90)
    assert "  enforces      none  (rule says session;" in out
    assert ("right now:      running -- override forces every enforced "
            "window off") in out


def test_forcing_model_on_with_no_declared_model_says_it_matches_nothing(st):
    write(cli.OVERRIDE_PATH, ov(on=["model"]))
    out = st(enforce="session", model=None, fable=90)
    assert "matches no per-model bucket" in out
    assert "| ignored  " in rows(out)["week:Fable"]


def test_status_names_an_unreadable_override(st):
    with open(cli.OVERRIDE_PATH, "w", encoding="utf-8") as fh:
        fh.write("[]")
    out = st(enforce="session", session=90)
    assert out.startswith("OVERRIDE:       the override file is unreadable")
    # And, like the hook, enforces what the rule says.
    assert "  enforces      session\n" in out
    assert "right now:      BRAKED" in out


def test_list_shows_the_banner_first(capsys):
    write(cli.OVERRIDE_PATH, ov(on=["session"]))
    cli.cmd_list()
    out = capsys.readouterr().out
    assert out.startswith("OVERRIDE:       this account forces session on in "
                          "every paced folder")


def test_uninstall_keeps_the_override_and_says_so(tmp_path, monkeypatch,
                                                  capsys):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    write(cli.OVERRIDE_PATH, ov(off=["week"]))
    assert cli.cmd_uninstall() == 0
    assert "window override is kept too" in capsys.readouterr().out
    assert os.path.exists(cli.OVERRIDE_PATH)


# --- per account ---------------------------------------------------------------

def home_env(tmp_path, **extra):
    """A redirected home with no NICECLAUDE_DIR, so each account gets its own
    data directory, as it does on a real machine."""
    env = dict(os.environ)
    env.pop("NICECLAUDE_DIR", None)
    env.pop("CLAUDE_CONFIG_DIR", None)
    home = str(tmp_path / "home")
    env.update(HOME=home, USERPROFILE=home,
               LOCALAPPDATA=str(tmp_path / "localappdata"),
               PYTHONPATH=SRC + os.pathsep + env.get("PYTHONPATH", ""))
    env.update(extra)
    return env


def override_path(env):
    """Where a process in `env` keeps its override: its own data dir, as
    _shared.OVERRIDE_PATH is built at import."""
    return os.path.join(
        account_paths(env.get("CLAUDE_CONFIG_DIR"), env)["data_dir"],
        "override.json")


def niceclaude(env, *argv):
    return subprocess.run([sys.executable, "-m", "niceclaude.cli", *argv],
                          env=env, capture_output=True, text=True, check=True,
                          ).stdout


@pytest.mark.real_account_key
def test_an_override_belongs_to_the_account_that_set_it(tmp_path):
    """D3: two CLAUDE_CONFIG_DIRs, two override files. Forcing the week off
    in one leaves the other's untouched, and its `status` shows no banner."""
    a = home_env(tmp_path, CLAUDE_CONFIG_DIR=str(tmp_path / "claude-a"))
    b = home_env(tmp_path, CLAUDE_CONFIG_DIR=str(tmp_path / "claude-b"))
    niceclaude(a, "override-off", "week")
    path_a = override_path(a)
    path_b = override_path(b)
    assert path_a != path_b
    assert os.path.exists(path_a) and not os.path.exists(path_b)
    assert "OVERRIDE" in niceclaude(a, "status", str(tmp_path))
    assert "OVERRIDE" not in niceclaude(b, "status", str(tmp_path))


def test_under_niceclaude_dir_every_account_shares_one(tmp_path):
    """Documented, not worked around: NICECLAUDE_DIR is one directory for
    every account, and the override lives in it. Real processes, so what is
    tested is the path the shipped _shared.OVERRIDE_PATH resolves to."""
    shared = tmp_path / "shared"
    a = home_env(tmp_path, NICECLAUDE_DIR=str(shared),
                 CLAUDE_CONFIG_DIR=str(tmp_path / "claude-a"))
    b = home_env(tmp_path, NICECLAUDE_DIR=str(shared),
                 CLAUDE_CONFIG_DIR=str(tmp_path / "claude-b"))
    niceclaude(a, "override-off", "week")
    assert os.path.exists(shared / "override.json")
    assert "OVERRIDE" in niceclaude(b, "status", str(tmp_path))


def test_a_forced_on_model_under_detect_reads_per_call(st):
    write(cli.OVERRIDE_PATH, ov(on=["model"]))
    out = st(enforce="session", model="detect", fable=90)
    assert "| per call   |" in rows(out)["week:Fable"]


def test_a_forced_off_model_under_detect_reads_forced_off(st):
    write(cli.OVERRIDE_PATH, ov(off=["model"]))
    out = st(model="detect", fable=90)
    assert "| forced off | would hold " in rows(out)["week:Fable"]


def test_under_niceclaude_dir_the_command_says_every_account_shares_it(
        tmp_path):
    shared = tmp_path / "shared"
    env = home_env(tmp_path, NICECLAUDE_DIR=str(shared),
                   CLAUDE_CONFIG_DIR=str(tmp_path / "claude-a"))
    out = niceclaude(env, "override-off", "week")
    assert (f"applies to every paced folder under every account sharing "
            f"{shared} (NICECLAUDE_DIR)") in out
    own = home_env(tmp_path, CLAUDE_CONFIG_DIR=str(tmp_path / "claude-a"))
    out = niceclaude(own, "override-off", "week")
    assert "applies to every paced folder under account " in out
    assert "NICECLAUDE_DIR" not in out


def test_dropping_only_the_binding_window_mid_hold_releases_as_override(
        hk, monkeypatch):
    """Week holds, session is under its line. Forcing the week off frees the
    agent with session still enforced, and the line did not catch up."""
    write(hk / "policy.json", policy(enforce="session,week"))
    write(hk / "state.json", snapshot(time.time(), session=5, week=95))

    def sleep(seconds):
        write(hook.OVERRIDE_PATH, ov(off=["week"]))
    monkeypatch.setattr(hook.time, "sleep", sleep)
    brake_start, why = hook.run(WORK)
    assert brake_start is not None and why == "override"


def test_a_real_catch_up_with_an_override_set_is_still_line_caught_up(
        hk, monkeypatch):
    """The re-ask without the override must not claim a release the line
    earned: here the override changes nothing about the binding window."""
    write(hk / "policy.json", policy(enforce="session,week"))
    write(hook.OVERRIDE_PATH, ov(on=["model"]))
    now = time.time()
    write(hk / "state.json", snapshot(now, week=95))

    def sleep(seconds):
        write(hk / "state.json", snapshot(now, week=1))
    monkeypatch.setattr(hook.time, "sleep", sleep)
    brake_start, why = hook.run(WORK)
    assert brake_start is not None and why == "line-caught-up"


def test_an_override_drops_the_latch_of_the_window_it_drops(hk, monkeypatch):
    """The week crosses its line and latches; the override then drops the
    week while the session sits in its band. The real decide from then on
    no longer sees the week's latch; the counterfactual -- this hold under
    the override it began with -- still does, and labels the release."""
    pol = policy(enforce="session,week")
    pol["defaults"]["band_delay"] = 1
    write(hk / "policy.json", pol)
    now = time.time()
    # Session 18%: between its throttle (15.4%) and brake (22.4%) lines.
    write(hk / "state.json", snapshot(now, session=18, week=95))
    seen = []
    real = hook.decide

    def spy(*a, **k):
        # Every decide, with its override: the counterfactual is the one
        # passed the override the hold began with (None here).
        d = real(*a, **k)
        seen.append((k.get("override"), set(k.get("latched") or ())))
        return d
    monkeypatch.setattr(hook, "decide", spy)

    def sleep(seconds):
        write(hook.OVERRIDE_PATH, ov(off=["week"]))
    monkeypatch.setattr(hook.time, "sleep", sleep)
    brake_start, why = hook.run(WORK)
    assert brake_start is not None
    # The week was holding hard when the override dropped it, so the
    # override ended the hold (override_ended), not the session's band cap.
    assert why == "override"
    # The real decide after the change was not handed the dropped window's
    # latch; the counterfactual, under the original (no) override, was.
    real_after = [lat for o, lat in seen if o == ov(off=["week"])]
    assert real_after and "week:all models" not in real_after[-1]
    counterfactual = [lat for o, lat in seen if o is None]
    assert "week:all models" in counterfactual[-1]


def test_a_catch_up_under_a_standing_override_is_line_caught_up(
        hk, monkeypatch):
    """The free-reset case: week forced off before the hold began, and over
    its line throughout. The session hold ends because the session caught
    up, not because of the override, which did not change."""
    write(hk / "policy.json", policy(enforce="session,week"))
    write(hook.OVERRIDE_PATH, ov(off=["week"]))
    now = time.time()
    write(hk / "state.json", snapshot(now, session=90, week=95))

    def sleep(seconds):
        write(hk / "state.json", snapshot(now, session=1, week=95))
    monkeypatch.setattr(hook.time, "sleep", sleep)
    brake_start, why = hook.run(WORK)
    assert brake_start is not None and why == "line-caught-up"


def fake_clock(monkeypatch, on_sleep):
    """hook.time.time from a counter that only `sleep` advances, calling
    on_sleep(slept_so_far) after each nap, so a test sets exactly how long
    the hold has run when the next pass decides."""
    clock = {"t": time.time(), "slept": 0.0}
    monkeypatch.setattr(hook.time, "time", lambda: clock["t"])

    def sleep(seconds):
        clock["t"] += seconds
        clock["slept"] += seconds
        on_sleep(clock["slept"])
    monkeypatch.setattr(hook.time, "sleep", sleep)
    return clock


def test_a_soft_counterfactual_does_not_make_the_release_an_override(
        hk, monkeypatch):
    """Session over its line holds hard, the week sits in its band (70%,
    between its 67.7% throttle and 74.7% brake lines). Then, in one pass,
    the session falls to 1% and the week is forced off. Without the change
    the week's band would be a soft hold that band_delay releases; that is
    no hard hold, so the override ended nothing, and the release is the
    normal path's: nothing enforced is braked, so `line-caught-up`."""
    pol = policy(enforce="session,week")
    pol["defaults"]["band_delay"] = 1
    write(hk / "policy.json", pol)
    now = time.time()
    write(hk / "state.json", snapshot(now, session=90, week=70))

    def on_sleep(slept):
        write(hk / "state.json", snapshot(now, session=1, week=70))
        write(hook.OVERRIDE_PATH, ov(off=["week"]))
    fake_clock(monkeypatch, on_sleep)
    brake_start, why = hook.run(WORK)
    assert brake_start is not None and why == "line-caught-up"


def test_dropping_the_hard_window_releases_at_the_soft_cap_as_override(
        hk, monkeypatch):
    """The week over its line holds hard, the session in its band. Dropping
    the week leaves only the session's band hold, whose cap has run out:
    the soft-cap exit, which says `override`, because the week would have
    kept holding hard."""
    pol = policy(enforce="session,week")
    pol["defaults"]["band_delay"] = 1
    write(hk / "policy.json", pol)
    write(hk / "state.json", snapshot(time.time(), session=18, week=95))

    def on_sleep(slept):
        if slept >= 2:
            write(hook.OVERRIDE_PATH, ov(off=["week"]))
    fake_clock(monkeypatch, on_sleep)
    brake_start, why = hook.run(WORK)
    assert brake_start is not None and why == "override"


def test_an_override_that_ends_a_latched_descent_is_an_override(
        hk, monkeypatch):
    """The week crosses its line (95%) and latches, then falls into its band
    (70%): a descent, still held hard by the latch. Forcing the week off ends
    it. The counterfactual must see the week's latch, or it reads the band as
    soft and the release as `line-caught-up`."""
    write(hk / "policy.json", policy(enforce="session,week"))
    now = time.time()
    write(hk / "state.json", snapshot(now, session=1, week=95))

    def on_sleep(slept):
        if slept >= 1:
            write(hk / "state.json", snapshot(now, session=1, week=70))
        if slept >= 3:
            write(hook.OVERRIDE_PATH, ov(off=["week"]))
    fake_clock(monkeypatch, on_sleep)
    brake_start, why = hook.run(WORK)
    assert brake_start is not None and why == "override"


@pytest.mark.parametrize("since", [1e30, float("nan"), float("inf"), True,
                                   "yesterday", 10 ** 400])
def test_a_damaged_since_drops_the_since_line_and_nothing_else(
        capsys, tmp_path, since):
    """1e30 is finite but no platform's datetime can show it; NaN, infinity
    and a bool are no time at all. Every command that prints the banner
    still runs, and the banner still names the override."""
    write(cli.OVERRIDE_PATH, {"off": ["week"], "on": [], "off_since": since})
    for run in (cli.cmd_list, lambda: cli.cmd_override("on", None),
                lambda: cli.cmd_status(str(tmp_path))):
        assert run() == 0
        out = capsys.readouterr().out
        assert ("OVERRIDE:       this account ignores week in every paced "
                "folder\n                undo: niceclaude override-off-clear"
                ) in out
        assert "(forced off since" not in out


def test_a_since_in_the_future_says_so(capsys):
    write(cli.OVERRIDE_PATH, {"off": ["week"], "on": [],
                              "off_since": time.time() + 3 * 86400})
    cli.cmd_list()
    out = capsys.readouterr().out
    assert "local, which is in the future: clock changed?)" in out
    assert " ago)" not in out


def test_a_damaged_since_is_not_carried_into_the_next_write(capsys, log):
    write(cli.OVERRIDE_PATH, {"off": ["week"], "on": [],
                              "off_since": float("nan")})
    cli.cmd_override("on", "session")
    assert stored()["off_since"] is None


def test_a_deeply_nested_override_file_reads_as_unreadable(tmp_path,
                                                           monkeypatch):
    """Valid JSON nested past the parser's stack raises RecursionError, which
    is not a ValueError. Uncaught, the hook would fail open on every paced
    call and `status` would die with a traceback."""
    path = tmp_path / "deep.json"
    path.write_text('{"off": ' + "[" * 100000 + "]" * 100000 + "}")
    assert hook.load_json(str(path), "fallback") == "fallback"
    monkeypatch.setattr(cli, "OVERRIDE_PATH", str(path))
    raw, unreadable = cli.read_override()
    assert unreadable
