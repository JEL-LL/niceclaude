"""niceclaude -- pace Claude Code background work against its own usage windows.

The control law
---------------
Each usage window has a start, an end, and a percentage consumed. If we are
f_t of the way through the window's *time*, we should be at most f_t of the
way through its *budget*. That diagonal is the pace line:

    allowed(f_t) = m0 + f_t * (100 - m0 - m1)

m0 is a starting grubstake, without which nothing could ever begin (the pure
diagonal permits 0% at 0% elapsed). m1 is an end-of-window reserve, so we come
in under the wire rather than exactly on it.

Above the line means braking. Usage never falls, so the wake time is solvable
in closed form -- but it is not a commitment: the foreground session and
sibling agents draw on the same account-global budget, so it is recomputed from
fresh data on every poll and can move later while we wait.

A second line, `band` points lower, is what the brake actually runs down to:

    low(f_t) = max(m0, allowed(f_t) - band)

Between the two is a lower gear rather than a stop -- held `band_delay` per
tool call, or crossed at full speed when that is unset. The brake line keeps
its meaning untouched, so everything the band does happens below the
guarantee. `band` defaults to 7 points and `band_delay` to 3 minutes, so the
lower gear is the out-of-the-box behaviour; `band` 0 puts the two lines back
on top of each other, which is the controller as it was before the band.

Quantization
------------
`/usage` reports whole percentages. That 1% quantum floors how finely we can
act: 1% of the 5h session window is 3 minutes, 1% of the weekly window is 100
minutes. It also means a reported P% could be anything up to (P+1)%, so the
hook rounds against itself.

The quantum supplies a deadband on the way *in* to a brake, which is why none
is configured. It supplies none on the way out: releasing when the line reaches
pct+1 leaves under one quantum of headroom, so the next tick crosses again.
That asymmetry is what `band` exists to correct -- see harness/design-decisions
section 4a.

The global reserve
------------------
Whatever the rules say, a window at or above `100 - reserve` percent used
holds every call it applies to until it resets, in every folder, paced or
not (`niceclaude reserve`; design decision 26).

Architecture
------------
This process is tier 2: it polls, logs, and publishes a raw usage snapshot to
state.json. It does not decide. Decisions are per-folder, and the hot path
(hook.py, reached via the niceclaude-hook entry point) computes them itself from
the snapshot -- so one snapshot serves many folders under different policies.
"""

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from . import hook
from ._shared import (  # noqa: E402
    ACCOUNT_KEY, CLAUDE_SETTINGS_MARKER_PATH, CONFIG_DIR, DATA_DIR,
    DEFAULT_BAND, DEFAULT_BAND_DELAY, DEFAULT_CHUNK, DEFAULT_ENFORCE,
    DEFAULT_FANOUT_RESERVE, DEFAULT_M0, DEFAULT_M1, DEFAULT_MAX_DELAY,
    DEFAULT_POLICY, HOME, HOOK_LOG_PATH, HOOK_TIMEOUT,
    LOG_PATH, OVERRIDE_PATH, POLICY_PATH, REGISTRY_PATH, RESET_JITTER,
    ROOT_DIR, VALID_ENFORCE,
    SETTINGS_PATH,
    MAX_STALE, STALL_MARKER_PATH, STATE_PATH, WINDOW_SECONDS, account_paths,
    account_slug, account_switch, blind_delay_of, bucket_pace, coerce_num,
    enforce_sets, finite, global_state, model_matches,
    norm_path, normalize_enforce, off_or_num, override_sets, path_within,
    RESERVE_MAX, reserve_applies, reserve_of, reserve_scan, shared_enabled,
)

# "Current session: 11% used · resets Aug 14, 8:10pm (UTC)"
# "Current week (all models): 14% used · resets Aug 16, 12am (UTC)"
# "Current session: 0% used"                 <- seen right after a window rolls
#
# The reset clause is OPTIONAL: immediately after a window resets, the server
# emits the bucket with no reset time at all. Requiring it turned a perfectly
# healthy 0%-used window into an unparsed line.
# Separator is U+00B7; tolerate ASCII variants in case the rendering changes.
#
# In the pattern below that separator is written as a regex escape, NOT as the
# character itself, and must stay that way. A literal is a live hazard here:
# anything that reads this file as cp1252 and writes it back as UTF-8 -- a
# PowerShell `Get-Content | Set-Content` round-trip does exactly that --
# double-encodes it silently, and the pattern then stops matching real
# `/usage` output in precisely the way the encoding bug already did once.
# The escape keeps the pattern pure ASCII, so no such round-trip can touch it.
# tests/test_source_encoding.py enforces this.
LINE_RE = re.compile(
    r"^Current\s+(?P<window>session|week)"
    r"(?:\s*\((?P<label>[^)]*)\))?"
    r"\s*:\s*"
    r"(?P<pct>[<>]?\s*[\d.]+)\s*%\s*used"
    # Progress fields the renderer may insert between "used" and "resets":
    # "1h 37m of 5h" on the session line, "day 6 of 7" on the weekly one
    # (first seen 2026-12). Without this the whole line failed to match and
    # session + week:all-models vanished, leaving only week:<model>. Any
    # separator-delimited field is skipped, as long as it is not itself the
    # resets clause, so the next field the renderer adds does not do it again.
    r"(?:\s*[\u00b7*|]\s*(?!resets\b)[^\u00b7*|]+?)*?"
    # The timezone is whatever the renderer prints in parentheses. [A-Z]{2,5}
    # only ever matched a box set to UTC; a normal workstation reports an IANA
    # name ("America/New_York"), which failed the class, failed the optional
    # group, and so failed the whole line -- losing the session and
    # week:all-models buckets entirely. Accept anything up to the closing
    # paren, the same way the bucket label above already does.
    r"(?:\s*[\u00b7*|-]\s*resets\s+(?P<resets>.+?)"
    r"\s*\((?P<tz>[^)]+)\))?"
    r"\s*$",
    re.IGNORECASE,
)

# `/usage` also prints an advisory block ("What's contributing to your limits
# usage?", request counts, top subagents) that appears only once there is
# something to report. It is not bucket data and must not be treated as a parse
# failure -- but neither can every unrecognised line be waved through, or the
# over-limit rendering we have never seen would be silently ignored. So: lines
# starting with "Current" MUST parse, and anything carrying limit-ish vocabulary
# is surfaced loudly. Everything else is advisory.
SUSPICIOUS = ("resets", "limit reached", "rate limit", "exceeded",
              "unavailable", "try again", "out of")

# Preambles the renderer is known to emit. The overage variant mentions "rate
# limits", which would otherwise trip the SUSPICIOUS check and report a false
# anomaly for the entire time an account is on overage billing.
KNOWN_PREAMBLES = ("you are currently using your",)


def classify(line):
    low = line.lower()
    if low.startswith("current "):
        return "bucket"
    if any(low.startswith(p) for p in KNOWN_PREAMBLES):
        return "info"
    return "suspicious" if any(s in low for s in SUSPICIOUS) else "info"


# Reported usage is very nearly monotonic within a window, but not exactly.
# The renderer floors a float, so a small backend recalculation that crosses
# an integer boundary shows up as a 1-point drop (4.02 -> 3.98 renders 4 -> 3).
# Measured once in 4015 session samples, never in a weekly bucket. Flagging it
# would make `check` cry wolf over the only anomaly in the whole corpus, and a
# checker that is routinely wrong stops being read. Larger drops are still
# reported: those cannot be rounding.
PCT_JITTER = 1

HOOK_EVENTS = ["PreToolUse", "SubagentStart"]


def utcnow():
    return datetime.now(timezone.utc)


# --- parsing -----------------------------------------------------------------

def resolve_tz(label):
    """tzinfo for a `/usage` timezone label, or None if it cannot be resolved.

    On a machine set to UTC the renderer prints "UTC"; on an ordinary
    workstation it prints an IANA name -- "America/New_York" -- and the time
    beside it is local, not UTC.

    zoneinfo resolves IANA names wherever a tz database exists, which covers
    Linux and macOS. Windows ships none, so `tzdata` is declared as a dependency
    there (see pyproject.toml) and resolution works on every platform.

    The None fallback below is therefore not the normal path any more, only a
    backstop for an installation missing tzdata (`--no-deps`, a vendored copy).
    It reads the time as machine-local, which is right if the renderer prints
    the machine's own zone -- an inference that held on both machines observed,
    but is not a documented contract. That inference is exactly what declaring
    tzdata buys out, because when it is wrong the error is a whole UTC offset
    and its direction depends on the sign.
    """
    if not label:
        return None
    key = label.strip()
    if key.upper() in ("UTC", "GMT", "Z"):
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(key)
    except Exception:
        return None


def parse_reset(text, now, tz_label=None):
    """'Aug 14, 8:10pm' -> aware UTC datetime, or None. Never raises.

    The year is absent from the output. Supply it explicitly rather than
    patching it in afterwards: year-less strptime is deprecated in 3.14+ and
    mishandles Feb 29. Reset times are always ahead of now, so try this year
    then next and keep whichever lands in the future.

    The time is expressed in the zone named beside it, NOT in UTC. Stamping it
    UTC was correct only because the machine this was written on was set to
    UTC. On a workstation in America/New_York it placed every reset four hours
    early, which inflates the elapsed fraction f_t, which raises the pace line,
    which permits spending that should have been braked -- an error in the
    fail-OPEN direction, the one direction this tool must never fail in.
    """
    text = text.strip().rstrip(".")
    tz = resolve_tz(tz_label) if tz_label else timezone.utc
    for fmt in ("%b %d, %I:%M%p", "%b %d, %I%p", "%b %d %I:%M%p", "%b %d %I%p"):
        for year in (now.year, now.year + 1):
            try:
                dt = datetime.strptime(f"{year} {text}", f"%Y {fmt}")
            except ValueError:
                continue
            if tz is not None:
                dt = dt.replace(tzinfo=tz).astimezone(timezone.utc)
            else:
                # Label named a zone we cannot resolve, so read it as local
                # time. astimezone() on a naive datetime assumes the system
                # zone and applies that zone's DST rules for the date in
                # question, which is exactly right when the label is the
                # machine's own zone -- which is what the renderer emits.
                dt = dt.astimezone(timezone.utc)
            if dt >= now - timedelta(days=1):  # a day of slop
                return dt
    return None


def parse_pct(text):
    text = text.strip()
    approx = text[:1] in "<>"
    if approx:
        text = text[1:].strip()
    try:
        val = float(text)
    except ValueError:
        return None, approx
    if approx and val > 0:
        val = val / 2.0
    return val, approx


def parse_usage(raw, now):
    """Return (buckets, unparsed_lines).

    Keyed on the bucket label, never on position: per-model weekly lines appear
    only for models actually used, so the line count varies between samples.
    """
    buckets, unparsed, info = {}, [], []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        m = LINE_RE.match(line)
        if not m:
            kind = classify(line)
            if kind == "info":
                info.append(line)
            else:
                unparsed.append(line)
            continue
        window = m.group("window").lower()
        label = (m.group("label") or "").strip()
        key = f"{window}:{label}" if label else window
        pct, approx = parse_pct(m.group("pct"))
        resets_raw = m.group("resets")
        resets = parse_reset(resets_raw, now, m.group("tz")) if resets_raw else None
        buckets[key] = {
            "window": window,
            "label": label or None,
            "pct": pct,
            "pct_approx": approx,
            "resets_raw": resets_raw.strip() if resets_raw else None,
            "resets_epoch": int(resets.timestamp()) if resets else None,
            "tz": m.group("tz"),
            "window_seconds": WINDOW_SECONDS.get(window),
            "line": line,
        }
    return buckets, unparsed, info


def sample_once():
    now = utcnow()
    started = time.monotonic()
    try:
        # encoding is explicit: text=True alone decodes with locale.getencoding(),
        # which on Windows is the ANSI code page (cp1252 on a US install), not
        # UTF-8. `/usage` separates its fields with U+00B7, emitted as the UTF-8
        # bytes C2 B7 -- read as cp1252 those become "Â·", LINE_RE stops
        # matching, and the session and week:all-models buckets vanish from the
        # snapshot while week:Fable (which carries no separator) still parses.
        # The hook then finds no enforceable bucket and brakes blind on every
        # call, until blind_delay lets each one through (forever, before it).
        # errors="replace" keeps a partial read surfacing as an unparsed line
        # rather than an exception that would discard the whole sample.
        proc = subprocess.run(["claude", "-p", "/usage"],
                              capture_output=True, text=True, timeout=120,
                              encoding="utf-8", errors="replace")
        raw, err, rc = proc.stdout, proc.stderr, proc.returncode
    except Exception as exc:
        raw, err, rc = "", f"{type(exc).__name__}: {exc}", -1
    elapsed_ms = int((time.monotonic() - started) * 1000)
    buckets, unparsed, info = parse_usage(raw, now)
    return {
        "ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ts_epoch": int(now.timestamp()),
        # Which account sampled, so load_log can drop another account's records
        # from a log two accounts share under one NICECLAUDE_DIR (plan D11).
        "config_key": ACCOUNT_KEY,
        # Which login that config dir held when it sampled (plan D8), or None
        # when it cannot be told. Diagnostic: `check` reads it, nothing paces
        # on it.
        "account": read_account(),
        "elapsed_ms": elapsed_ms,
        "exit_code": rc,
        "raw": raw,                       # verbatim: the parser stays re-runnable
        "stderr": err.strip() or None,
        "buckets": buckets,
        "unparsed_lines": unparsed,
        "info_lines": info,
        "parse_ok": bool(buckets) and not unparsed and rc == 0,
    }


# --- io ----------------------------------------------------------------------

# How long write_atomic keeps retrying a replace Windows refuses. A hook holds
# state.json open only for the length of one read, so this is ample; it is a
# bound on a genuinely stuck file, not the expected wait.
REPLACE_RETRY_SECONDS = 1.0
REPLACE_RETRY_STEP = 0.02


def _replace(tmp, path):
    """os.replace, retried while Windows refuses it.

    On Windows a rename onto a file that any process has open fails with
    PermissionError (WinError 5), and a hook reading state.json is exactly
    such a process, so a publish now and then lands in that window. POSIX
    never refuses for that reason; there a PermissionError is real, and costs
    only the bounded wait before it is raised.
    """
    deadline = time.monotonic() + REPLACE_RETRY_SECONDS
    while True:
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(REPLACE_RETRY_STEP)


# A temp file this old is abandoned: a write takes well under the replace
# retry window. Age, not pid liveness, decides, because a data dir can be
# shared across containers or hosts whose pids mean nothing here.
STALE_TMP_SECONDS = 600


def _sweep_stale_tmps(path):
    """Remove `<path>.tmp.<digits>` files older than STALE_TMP_SECONDS.

    Left by any write that failed before write_atomic cleaned up after itself
    -- every release before it did, on Windows about once an hour. Best
    effort: nothing here may turn a write that succeeded into an error.
    Called for state.json only, the one file seen leaking, so it never runs
    in a directory niceclaude does not own, such as Claude's settings dir.
    """
    try:
        d, prefix = os.path.split(path)
        prefix += ".tmp."
        cutoff = time.time() - STALE_TMP_SECONDS
        for name in os.listdir(d):
            suffix = name[len(prefix):]
            if not (name.startswith(prefix) and suffix.isascii()
                    and suffix.isdigit()):
                continue
            full = os.path.join(d, name)
            try:
                if os.stat(full).st_mtime < cutoff:
                    os.remove(full)
            except OSError:
                pass
    except Exception:
        pass


def write_atomic(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        _replace(tmp, path)  # atomic: the hook never sees a half-written file
    except BaseException:
        # Never leave the temp file behind: a failed write is the caller's to
        # report, and the stray file is otherwise permanent.
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def append_log(record):
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def publish_state(rec):
    """Publish the snapshot the hook reads.

    Deliberately carries no decision: those depend on per-folder policy, and
    computing them here would mean one state file per folder.

    Stamped with this process's account key. The path alone cannot keep
    accounts apart -- a shared NICECLAUDE_DIR is one directory for all of them
    -- so the hook and `status` check the stamp (hook.load_state) and ignore a
    snapshot another account wrote.

    The `account` identity is copied from the record rather than read again,
    so the snapshot and the log line it came from cannot disagree. `check`
    compares it across account directories; the hook ignores it.
    """
    write_atomic(STATE_PATH, json.dumps({
        "ts_epoch": rec["ts_epoch"],
        "ts": rec["ts"],
        "config_key": ACCOUNT_KEY,
        "account": account_pair(rec.get("account")),
        "ok": rec["exit_code"] == 0 and bool(rec["buckets"]),
        "buckets": {
            k: {"pct": b["pct"], "resets_epoch": b["resets_epoch"],
                "window_seconds": b["window_seconds"], "label": b["label"]}
            for k, b in rec["buckets"].items()
        },
    }, indent=2))
    _sweep_stale_tmps(STATE_PATH)


def load_policy():
    if not os.path.exists(POLICY_PATH):
        return json.loads(json.dumps(DEFAULT_POLICY))
    try:
        with open(POLICY_PATH, encoding="utf-8") as fh:
            pol = json.load(fh)
    except (json.JSONDecodeError, OSError):
        return json.loads(json.dumps(DEFAULT_POLICY))
    if not isinstance(pol, dict):
        # Valid JSON but not a policy (sighting 24): treat it like an
        # unparseable file rather than raising on `setdefault`.
        return json.loads(json.dumps(DEFAULT_POLICY))
    for k, v in DEFAULT_POLICY.items():
        pol.setdefault(k, v)
    return pol


def save_policy(pol):
    write_atomic(POLICY_PATH, json.dumps(pol, indent=2))


def resolve(pol, path):
    """Longest matching path prefix wins, so subfolders inherit and a deeper
    rule can override a shallower one.

    Matching is on path components, not raw string prefix -- otherwise
    /foo/bar would match /foo/barbaz and silently pace the wrong tree. A rule
    on the filesystem root is a legitimate catch-all and matches everything
    below it.
    """
    target = norm_path(path)
    best = None
    for raw_key in pol.get("paths", {}):
        key = norm_path(raw_key)
        if path_within(target, key):
            if best is None or len(key) > len(best[0]):
                best = (key, raw_key)
    if best is None:
        return None, None
    return best[1], pol["paths"][best[1]]


def line_geometry(pol, entry):
    """The (m0, m1, band) a rule is actually paced against.

    The rule's own value, else the policy defaults, else the built-in. Read in
    one place because `plot` now draws this line by default, and a chart drawn
    against different numbers than `status` prices is the same failure as a
    plot carrying its own copy of the pace algebra: a budget chart that
    disagrees with the controller is worse than no chart.
    """
    dflt = pol.get("defaults", {})
    entry = entry or {}
    return (entry.get("m0", dflt.get("m0", DEFAULT_M0)),
            entry.get("m1", dflt.get("m1", DEFAULT_M1)),
            # Normalized here rather than at each caller: a hand-written null
            # means the same thing to every reader of this line as 0 does, and
            # render() clamps it that way regardless.
            entry.get("band", dflt.get("band", DEFAULT_BAND)) or 0)


def geometry_for(path):
    """The line in force for a folder: (matched rule or None, m0, m1, band).

    matched is None when no rule covers the folder, which means it is not
    paced at all. The geometry returned is still the policy defaults rather
    than the built-in constants, because those are the numbers a rule written
    here would inherit -- and a log recorded on this machine was recorded
    under them.
    """
    pol = load_policy()
    matched, entry = resolve(pol, norm_path(path))
    return (matched,) + line_geometry(pol, entry)


# --- assertions --------------------------------------------------------------

def load_log():
    """This account's records from usage.jsonl.

    A record stamped by another account is skipped and counted, because a
    NICECLAUDE_DIR shared by two accounts is one log for both, and `check`
    would flag false decreases while `burn` and `plot` differenced across
    accounts. An unstamped record is kept under EVERY key, which is looser
    than the snapshot rule on purpose: a snapshot is transient, and wrongly
    trusting one mis-paces, but history is permanent, and wrongly hiding it
    cannot be undone. Unstamped records predate the stamp, so this keeps a
    migrated account's history, and a pre-upgrade mix stays mixed, as it was.

    A bad line costs that line and nothing else. Two appends that collide
    can leave a fragment behind (open-questions 14), and no lock prevents
    that; so the reader is what holds the invariant. Bytes are decoded with
    replacement, because a fragment can split a multi-byte character, and a
    strict decode would raise out of the loop and lose the whole log. A
    line that parses to anything but an object is skipped too: `true` or a
    bare number is valid JSON, and every caller indexes records as dicts.
    """
    if not os.path.exists(LOG_PATH):
        return []
    out = []
    skipped = 0
    with open(LOG_PATH, encoding="utf-8", errors="replace") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                print(f"  corrupt JSON at log line {n}", file=sys.stderr)
                continue
            if not isinstance(rec, dict):
                print(f"  corrupt JSON at log line {n} (not a record)",
                      file=sys.stderr)
                continue
            if ("config_key" in rec
                    and rec["config_key"] != ACCOUNT_KEY):
                skipped += 1
                continue
            out.append(rec)
    if skipped:
        print(f"  skipped {skipped} records from other accounts",
              file=sys.stderr)
    return out


def account_changes(records):
    """Lines naming each point where this log's login changed (plan D8).

    A `/login` to a different account inside one config dir shows up here and
    nowhere else: the config key stays the same, so load_log keeps both sides.
    A record with no `account`, or with None, is unknown and is skipped rather
    than compared. Records from before Phase 3 carry none, and neither does a
    sample taken while `.claude.json` had no `oauthAccount`, as under a
    set-to-default CLAUDE_CONFIG_DIR; calling either a change would cry wolf.
    The UUIDs themselves are not printed: the timestamps are what a person
    needs to find the switch, and the log already holds the rest.
    """
    out, last = [], None
    for rec in records:
        acct = account_pair(rec.get("account")) if isinstance(rec, dict) else None
        if acct is None:
            continue
        if last is not None and acct != last[0]:
            out.append(f"{rec.get('ts')}  the login changed (the previous one "
                       f"was last seen {last[1]}); usage on either side is a "
                       f"different account's")
        last = (acct, rec.get("ts"))
    return out


def shared_account_dirs():
    """Lines naming account directories whose snapshots carry one login.

    Two config dirs logged in to the same account and organization are one
    budget sampled twice -- usually a stray `/login` -- which neither account's
    own log can show. So this reads `account` from ROOT_DIR/state.json and from
    each ROOT_DIR/accounts/*/state.json. Those are small files; another
    account's usage.jsonl is never opened, since load_log would filter it
    anyway. A snapshot with no usable `account` is unknown, never a match.
    The paths are built here, from ROOT_DIR, so tests can pin them.
    """
    dirs = [ROOT_DIR]
    accounts = os.path.join(ROOT_DIR, "accounts")
    try:
        names = sorted(os.listdir(accounts))
    except OSError:
        names = []
    dirs += [os.path.join(accounts, n) for n in names]
    seen = {}
    for d in dirs:
        # RecursionError as well: one pathologically nested sibling snapshot
        # must cost its own note, not the whole of `check`. Caught here rather
        # than in hook.load_json, which is on the hook's hot path.
        try:
            st = hook.load_json(os.path.join(d, "state.json"), None)
        except RecursionError:
            st = None
        acct = account_pair(st.get("account")) if isinstance(st, dict) else None
        if acct is not None:
            pair = (acct["accountUuid"], acct["organizationUuid"])
            # With its age: a stopped account's last snapshot stays on disk
            # indefinitely, and a note about the present needs to show when
            # each side was last true.
            ts = st.get("ts")
            seen.setdefault(pair, []).append(
                f"{d} (last sampled {ts})" if ts else d)
    return [f"one login in {len(ds)} account directories: {', '.join(ds)}"
            for ds in seen.values() if len(ds) > 1]


def print_account_notes(lines):
    """Identity findings are notes, not PROBLEMs: they say whose usage the
    history is, not that the parser misread it, so they leave the exit code
    alone. A login change usually explains a `usage DECREASED` beside it."""
    for line in lines:
        print(f"note: {line}")


def cmd_check():
    """Misparse detector. Runs over the whole history, so a parser fix can be
    re-validated against every sample ever taken."""
    records = load_log()
    # Asked even with no log of our own: it reads only the snapshots.
    shared = shared_account_dirs()
    if not records:
        print("no records")
        print_account_notes(shared)
        return 1
    problems, prev = [], {}
    for rec in records:
        ts = rec["ts"]
        if rec["exit_code"] != 0:
            problems.append(f"{ts}  nonzero exit {rec['exit_code']}: {rec['stderr']}")
            continue
        # Re-parse from the stored raw with the CURRENT parser rather than
        # trusting what was parsed at capture time. That makes this a
        # regression test of today's parser against every sample ever taken.
        when = datetime.fromtimestamp(rec["ts_epoch"], timezone.utc)
        buckets, unparsed, _info = parse_usage(rec["raw"], when)
        for line in unparsed:
            problems.append(f"{ts}  UNPARSED LINE: {line!r}")
        if not buckets:
            problems.append(f"{ts}  no buckets from raw: {rec['raw']!r}")
            continue
        rec["buckets"] = buckets  # so the bucket-key survey below sees reality
        for key, b in buckets.items():
            if b["pct"] is None:
                problems.append(f"{ts}  {key}: unparseable percent")
            # A missing reset clause is legitimate just after a roll; only a
            # clause that was present and unreadable is a problem.
            if b["resets_raw"] is not None and b["resets_epoch"] is None:
                problems.append(f"{ts}  {key}: unparseable reset {b['resets_raw']!r}")
            if key in prev:
                ppct, preset, pts = prev[key]   # ppct is the window's running max
                rolled = (
                    (b["resets_epoch"] is not None and preset is not None
                     and abs(b["resets_epoch"] - preset) > RESET_JITTER)
                    or b["resets_epoch"] is None   # post-roll, no clause yet
                    or b["pct"] == 0               # usage is only 0 at a window start
                )
                # Usage cannot fall inside a window. If it did and the window
                # did not roll, the parser is wrong.
                if (not rolled and None not in (b["pct"], ppct)
                        and b["pct"] < ppct - PCT_JITTER):
                    problems.append(
                        f"{ts}  {key}: usage DECREASED {ppct}% -> {b['pct']}% with no "
                        f"window roll (peak seen {pts}) -- likely misparse")
                # Compare against the window's running MAX, not the previous
                # sample. Against the previous sample a run of 1-point drops is
                # tolerated indefinitely, so a steady slide -- which rounding
                # cannot produce -- would slip through one point at a time.
                if b["pct"] is None:
                    peak, when = ppct, pts
                elif rolled or ppct is None or b["pct"] >= ppct:
                    peak, when = b["pct"], ts
                else:
                    peak, when = ppct, pts
                prev[key] = (peak, b["resets_epoch"], when)
            else:
                prev[key] = (b["pct"], b["resets_epoch"], ts)

    all_keys = set().union(*(set(r.get("buckets", {})) for r in records))
    late = all_keys - set(records[0].get("buckets", {}))
    if late:
        print(f"note: buckets appeared after the first sample: {sorted(late)}")
    span_h = (records[-1]["ts_epoch"] - records[0]["ts_epoch"]) / 3600
    print(f"{len(records)} samples over {span_h:.1f}h; buckets: {sorted(all_keys)}")
    print_account_notes(account_changes(records) + shared)
    if problems:
        print(f"\n{len(problems)} PROBLEM(S):")
        for p in problems:
            print(f"  {p}")
        return 1
    print("no anomalies")
    return 0


# --- install -----------------------------------------------------------------

def find_hook_exe():
    """Locate the niceclaude-hook console script.

    Installers put it beside the main entry point, so look there first: PATH
    lookup can miss it when the tool venv's bin directory is not on the PATH of
    whatever shell Claude Code uses to run hooks.
    """
    found = shutil.which("niceclaude-hook")
    if found:
        return os.path.abspath(found)
    here = os.path.dirname(os.path.abspath(sys.argv[0] or ""))
    for name in ("niceclaude-hook.exe", "niceclaude-hook"):
        cand = os.path.join(here, name)
        if os.path.exists(cand):
            return cand
    return None


def hook_command():
    """The shell command string to register, or None if the hook is missing.

    Hook commands are run through a shell, so a path containing spaces
    (C:\\Users\\...\\Program Files\\...) has to be quoted or it parses as two
    arguments and the hook silently never fires.

    On Windows that shell is a POSIX one -- Claude Code runs hooks through Git
    Bash, verified by a hook command of `echo x > /c/tmp/marker` landing at
    C:\\tmp\\marker. There, backslash is an ESCAPE character, so a native path
    like C:\\Users\\me\\.local\\bin\\niceclaude-hook.exe loses every separator
    and becomes C:Usersme.localbinniceclaude-hook.exe, no such file exists, and
    the hook never runs. Nothing reports this: the folder looks paced while
    being completely ungoverned, the worst failure mode this tool has.

    Forward slashes avoid the escaping entirely and are accepted by the Windows
    API, so the command works whether the shell is sh or cmd.exe.
    """
    hook_exe = find_hook_exe()
    if not hook_exe:
        return None
    if os.name == "nt":
        hook_exe = hook_exe.replace("\\", "/")
    return f'"{hook_exe}"' if " " in hook_exe else hook_exe


def claude_settings_path():
    """Claude Code's user settings file -- the file `install` writes into.

    Honours CLAUDE_CONFIG_DIR, which is how Claude Code itself relocates the
    directory. Resolved on each call rather than at import, because the test
    suite must be able to redirect it and because a daemon outliving an
    environment change should not keep writing to a stale path.
    """
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
    return os.path.join(base, "settings.json")


def claude_global_config_path():
    """Claude Code's global config, the file that carries `oauthAccount`.

    `<CLAUDE_CONFIG_DIR>/.claude.json` when the variable is set, else
    `~/.claude.json` -- note the file sits BESIDE the default config dir, not in
    it. Phase 0 showed Claude reads the first whenever the variable is set,
    even when it names the default dir (platform-findings section 15). Resolved
    on each call, like claude_settings_path(), and never derived from
    ACCOUNT_KEY: the key is normalized for comparison, and is not a spelling
    Claude itself opens. The call-time lookup also keeps every in-process test
    on conftest's redirected CLAUDE_CONFIG_DIR, off the developer's real file.
    """
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    if base:
        return os.path.join(base, ".claude.json")
    return os.path.join(HOME, ".claude.json")


# Claude writes both as 36-character UUIDs. Checking the shape is what keeps
# the "only the two UUIDs" promise structural: whatever else a hand-edited or
# future file puts under those names, nothing that is not UUID-shaped is ever
# stamped into a record, so an address or a name cannot ride along.
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
                      r"[0-9a-f]{12}", re.IGNORECASE)


def account_pair(obj):
    """`obj` as an account identity, or None if it is not one.

    Takes `oauthAccount` from the global config, or an `account` read back
    from a record or a snapshot, and keeps exactly two fields. The pair, not
    `accountUuid` alone: limits attach to an organization seat, so one person
    in a personal org and a team org is two budgets.
    """
    if not isinstance(obj, dict):
        return None
    pair = {}
    for name in ("accountUuid", "organizationUuid"):
        value = obj.get(name)
        if not isinstance(value, str) or not _UUID_RE.fullmatch(value):
            return None
        # Lowercased: the regex accepts either case, and both consumers
        # compare strings, so a case change in Claude's file would otherwise
        # read as a new login. Applied on read-back too, so old records agree.
        pair[name] = value.lower()
    return pair


def read_account():
    """This config dir's account identity, or None when it cannot be told.

    Diagnostic only (plan D8): read once per sample by the CLI, never by the
    hook, because the file is tens of KB and grows with project history --
    fine once per poll, wrong once per tool call. None covers a missing or
    unreadable file, malformed JSON, and a file with no `oauthAccount`, which
    is both the API-key user and a set-to-default CLAUDE_CONFIG_DIR whose fresh
    `.claude.json` has not been logged into yet. None means unknown, and
    `check` never reads it as a change.

    The plain json parser is the right one here. `projects` keys that differ
    only by drive-letter case are distinct keys to it, and a duplicated
    `oauthAccount` resolves to the last, so neither raises. Nothing but the
    two UUIDs leaves this function: the email and names in the same object are
    dropped with the parsed file.
    """
    try:
        with open(claude_global_config_path(), encoding="utf-8") as fh:
            config = json.load(fh)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(config, dict):
        return None
    return account_pair(config.get("oauthAccount"))


def is_our_hook(entry):
    """Is this hook entry one of ours?

    Matched on the executable's basename rather than the full command, so a
    reinstall after the tool venv moves *updates* the existing entry instead of
    appending a second one. Two registrations would double the per-call latency;
    worse, after a path change one of them is dead and the file looks correct.
    """
    if not isinstance(entry, dict):
        return False
    cmd = entry.get("command")
    if not isinstance(cmd, str):
        return False
    return os.path.basename(cmd.strip().strip('"')).startswith("niceclaude-hook")


def load_settings(path):
    """Read a settings file for editing. Returns (dict, error-message).

    A file we cannot parse is never overwritten -- it is someone's real
    configuration, and clobbering `model`, `permissions` or their own hooks to
    install ours would be a far worse bug than refusing to install.
    """
    if not os.path.exists(path):
        return {}, None
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError) as exc:
        return None, f"could not read {path}: {exc}"
    if not isinstance(cfg, dict):
        return None, f"{path} does not contain a JSON object"
    return cfg, None


def splice_hook(cfg, command):
    """Register `command` on every hook event in `cfg`, in place.

    Creates only the structure that is missing and touches only the keys it
    owns: other top-level settings, other events, other people's hooks on the
    same event, and a matcher the user has deliberately narrowed all survive.

    Returns (changed, error-message).
    """
    hooks = cfg.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        return False, 'the "hooks" key is not an object'

    changed = False
    for event in HOOK_EVENTS:
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            return False, f'hooks.{event} is not an array'

        existing = None
        for group in groups:
            if not isinstance(group, dict):
                continue
            for entry in group.get("hooks") or []:
                if is_our_hook(entry):
                    existing = entry
                    break
            if existing:
                break

        if existing is None:
            groups.append({"matcher": "*", "hooks": [
                {"type": "command", "command": command,
                 "timeout": HOOK_TIMEOUT}]})
            changed = True
        else:
            if existing.get("command") != command:
                existing["command"] = command
                changed = True
            # Checked independently of the command, and that matters: raising
            # the ceiling is a timeout-only change, and while this was an
            # `elif` on the command it could never reach an existing
            # registration. `install` would find the command already correct,
            # print "(already registered)", and leave the old ceiling in force
            # -- so the one fix you most need to land would silently not land.
            if existing.get("timeout") != HOOK_TIMEOUT:
                existing["timeout"] = HOOK_TIMEOUT
                changed = True

    return changed, None


def unsplice_hook(cfg):
    """Remove our hook entries from `cfg`, in place. Returns True if changed.

    Prunes the containers it empties: a matcher group with no hooks left, an
    event with no groups left, and `hooks` itself. It cannot tell a container it
    emptied from one that was already empty, so pruning is decided on emptiness
    -- but only for events we actually removed from, so an empty event the user
    put there themselves survives. Nothing is lost either way: an empty hook
    list and an absent key mean the same thing to Claude Code.
    """
    hooks = cfg.get("hooks")
    if not isinstance(hooks, dict):
        return False

    changed = False
    for event in list(hooks):
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        removed_here = False
        for group in list(groups):
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                continue
            kept = [e for e in group["hooks"] if not is_our_hook(e)]
            if len(kept) == len(group["hooks"]):
                continue
            removed_here = changed = True
            if kept:
                group["hooks"] = kept
            else:
                groups.remove(group)
        # Only prune what we emptied. Tracked per event, not with `changed`:
        # an event the user left as an empty list must survive a removal that
        # happened under some *other* event.
        if removed_here and not groups:
            del hooks[event]
    if changed and not hooks:
        del cfg["hooks"]
    return changed


def registered_in(path):
    """Whether our hook is registered in `path`, for reporting."""
    cfg, err = load_settings(path)
    if err or not cfg:
        return False
    hooks = cfg.get("hooks")
    if not isinstance(hooks, dict):
        return False
    return any(is_our_hook(entry)
               for groups in hooks.values() if isinstance(groups, list)
               for group in groups if isinstance(group, dict)
               for entry in (group.get("hooks") or []))


# --- the subagent prompt-cache TTL -------------------------------------------
#
# Subagents (and workflows, teammates, compaction) get a 5-minute prompt cache
# by default, even on a subscription; since Claude Code v2.1.242 the
# subagentPromptCacheTtl setting can raise it to 1h. That interacts with
# holding: a hold longer than the
# cache's life means the subagent's next step re-reads its context cold. So
# `install` and `on` can set the key, opt-in only, because 1h cache writes bill
# 2x base input against 1.25x for 5m -- whether that pays depends on the
# workload, and a default here would be a guess made on the user's bill.

SUBAGENT_TTL_KEY = "subagentPromptCacheTtl"
SUBAGENT_TTLS = ("5m", "1h")

# Where `on` records, in the folder's policy rule, the value it wrote to that
# folder's settings.local.json -- so `off` removes only its own work.
SUBAGENT_TTL_RECORD = "subagent_cache_ttl_written"

# Where those records wait when `install --force` resets the rules: a
# top-level map of folder -> value, read only by `on` and `off`. See
# cmd_install for why this is not a stub rule.
SUBAGENT_TTL_ORPHANS = "subagent_ttl_orphans"


def ttl_orphans(pol):
    """The policy's orphaned TTL records, as {norm_path(folder): value}."""
    raw = pol.get(SUBAGENT_TTL_ORPHANS)
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if v in SUBAGENT_TTLS}


def adopt_ttl_orphan(pol, key, entry):
    """Move an orphaned record for `key` back into its rule, in place.

    Once the folder has a rule again the record belongs there, where every
    other path through `on` and `off` already looks for it.
    """
    raw = pol.get(SUBAGENT_TTL_ORPHANS)
    if not isinstance(raw, dict) or key not in raw:
        return
    value = raw.pop(key)
    if value in SUBAGENT_TTLS and SUBAGENT_TTL_RECORD not in entry:
        entry[SUBAGENT_TTL_RECORD] = value
    if not raw:
        del pol[SUBAGENT_TTL_ORPHANS]


# The longest max_delay under which a hold still lands inside a 5-minute cache.
# Not 300: the TTL is measured from the cached request's start, not from when
# the hook begins holding, so the model's own response and the tool call that
# fired PreToolUse have already spent part of it. 30s is that margin.
SUBAGENT_5M_SAFE_HOLD = 270

# The environment variables that beat every settings file, so a flag that only
# writes a settings file cannot change what they decide.
TTL_ENV_OVERRIDES = ("FORCE_PROMPT_CACHING_5M",
                     "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL")


def _env_on(value):
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def folder_settings_paths(folder):
    """The project-scope settings files under `folder`, in precedence order:
    settings.local.json (the one `on` writes), then settings.json."""
    base = os.path.join(folder, ".claude")
    return (os.path.join(base, "settings.local.json"),
            os.path.join(base, "settings.json"))


def _local_settings_follow_repo():
    """Whether Claude Code moves settings.local.json to the repository root on
    this platform. It does not on Windows. A function, not a constant, so a
    test can take either branch on any host."""
    return os.name != "nt"


def _main_checkout_of(gitfile):
    """The work tree a `.git` FILE belongs to, for repo_local_settings_root.

    A linked worktree's `.git` file says `gitdir: <main>/.git/worktrees/<n>`,
    and that directory's `commondir` names the shared `<main>/.git`, whose
    parent is the main checkout -- where Claude Code keeps the file for every
    worktree. Anything else with a `.git` file (a submodule, whose gitdir has
    no `commondir`) or a shape we cannot follow is taken as its own root: the
    file's own directory, which is at least where that checkout begins.
    """
    here = os.path.dirname(gitfile)
    try:
        with open(gitfile, encoding="utf-8") as fh:
            line = fh.readline().strip()
        if not line.startswith("gitdir:"):
            return here
        gitdir = os.path.join(here, line[len("gitdir:"):].strip())
        with open(os.path.join(gitdir, "commondir"), encoding="utf-8") as fh:
            common = os.path.normpath(os.path.join(gitdir, fh.read().strip()))
    except OSError:
        return here
    if os.path.basename(common) != ".git":
        return here
    return os.path.dirname(common)


def repo_local_settings_root(folder):
    """The repository root whose .claude/settings.local.json Claude Code uses
    for a session started in `folder`, or None when it keeps that file in the
    starting directory itself.

    Claude Code moves settings.local.json up to the git root for a session
    started anywhere in a repository -- and, in a worktree, to the main
    checkout's root -- except on Windows, outside a repository, and when the
    root is the home directory. It also skips the move when the root, or its
    .git or .claude entry, is not owned by the user; that check is NOT made
    here, so on a shared checkout this can name a root Claude Code would not
    use. It only steers advice, which can afford that.
    """
    if not _local_settings_follow_repo():
        return None
    here = os.path.realpath(folder)
    while True:
        dotgit = os.path.join(here, ".git")
        if os.path.isdir(dotgit):
            root = here
            break
        if os.path.isfile(dotgit):
            root = _main_checkout_of(dotgit)
            break
        parent = os.path.dirname(here)
        if parent == here:
            return None
        here = parent
    if norm_path(root) == norm_path(HOME):
        return None
    return root


def git_ignores(folder, path):
    """Does git ignore `path`? True, False, or None when it cannot say.

    Asked of git itself rather than guessed from .gitignore files, because
    ignores also come from .git/info/exclude and the global excludes file --
    which is exactly where Claude Code puts its own rule for this file. None
    covers "not a repository" (128) and "no git on PATH", neither of which
    leaves anything to warn about.
    """
    try:
        rc = subprocess.run(["git", "-C", folder, "check-ignore", "-q", path],
                            capture_output=True).returncode
    except (FileNotFoundError, OSError):
        return None
    return {0: True, 1: False}.get(rc)


def subagent_ttl_scope_note(key, ttl):
    """Which sessions the key `on` just wrote into `key` will reach.

    The pacing rule covers the whole subtree; the setting does not, and where
    it does reach depends on whether Claude Code moves settings.local.json up
    to a repository root (repo_local_settings_root). Inside a repository the
    folder's own file is still read, but a value at the root wins.
    """
    root = repo_local_settings_root(key)
    cover = (f"      use `install --subagent-cache-{ttl}` to cover every "
             f"folder.")
    if root is not None and norm_path(root) != norm_path(key):
        local = folder_settings_paths(root)[0]
        return (f"note: reaches sessions started in {key}; a value set in "
                f"{local} takes precedence there;\n{cover}")
    where = (", and anywhere in the repository and its worktrees"
             if root is not None else "")
    return f"note: reaches sessions started in {key}{where};\n{cover}"


def effective_subagent_ttl(folder, env=None):
    """The subagent prompt-cache TTL a session in `folder` would get, and why.

    Returns (ttl, source), where source names the variable or file that
    decided it, or "default". Mirrors Claude Code's own precedence: the force
    switch, then the specific variable, then the settings files from most to
    least local, then the general 1h switch. A value other than "5m" or "1h" is
    ignored by Claude Code and so is skipped here too, as is a file that cannot
    be read -- this only feeds advice, and advice must never make `on` fail.

    It judges a session started AT `folder`. Inside a repository Claude Code
    reads settings.local.json at the root (see repo_local_settings_root) and
    still reads one in the starting directory, the root's value winning where
    both set the key -- so the root's file is consulted first. A session
    started in a subfolder the pacing rule also covers may see other files.

    Only the sources niceclaude can see are read: not managed settings,
    `--settings`, `env` blocks inside settings files, or a subagent's own
    `cacheTtl` frontmatter, any of which can change the answer.
    """
    env = os.environ if env is None else env
    if _env_on(env.get("FORCE_PROMPT_CACHING_5M")):
        return "5m", "FORCE_PROMPT_CACHING_5M"
    value = env.get("CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL")
    if value in SUBAGENT_TTLS:
        return value, "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL"
    paths = [*folder_settings_paths(folder), claude_settings_path()]
    root = repo_local_settings_root(folder)
    if root is not None and norm_path(root) != norm_path(folder):
        paths.insert(0, folder_settings_paths(root)[0])
    for path in paths:
        cfg, err = load_settings(path)
        if err is None and cfg.get(SUBAGENT_TTL_KEY) in SUBAGENT_TTLS:
            return cfg[SUBAGENT_TTL_KEY], path
    if _env_on(env.get("ENABLE_PROMPT_CACHING_1H")):
        return "1h", "ENABLE_PROMPT_CACHING_1H"
    return "5m", "default"


def recommended_subagent_ttl(max_delay):
    """"1h" when a hold can outlast a 5-minute cache, else "5m"."""
    if max_delay is None or max_delay > SUBAGENT_5M_SAFE_HOLD:
        return "1h"
    return "5m"


def subagent_ttl_advice(max_delay, ttl, source):
    """The note `on` prints when the folder's TTL looks mismatched to its holds.

    Returns a list of lines, empty when there is nothing worth saying. Hedged
    on purpose: whether 1h pays depends on how many steps run between long
    holds against how big the context is -- sprinting to the line and waking
    cold once can be the cheaper trade -- and a wider band changes how many
    steps each hold buys. So it suggests and says how to find out, rather than
    asserting a break-even it cannot see.
    """
    cap = "no limit" if max_delay is None else human_delta(max_delay)
    test = ("      test it on your workload (`niceclaude burn` / `status` "
            "over a window).")
    want = recommended_subagent_ttl(max_delay)
    if want == ttl:
        return []
    if source in TTL_ENV_OVERRIDES:
        fix = f"Changing {source} (it beats settings files)"
    else:
        fix = f"--subagent-cache-{want}"
    if want == "1h":
        return [f"note: with max_delay {cap}, a hold here can outlast the "
                f"5-minute subagent",
                f"      prompt cache. {fix} may pay off, but 1h writes bill "
                f"2x vs 1.25x,",
                "      and steps per wake and --band move the break-even. "
                "Your mileage may vary:",
                test]
    return [f"note: max_delay {cap} keeps holds under the 5-minute cache, so "
            f"the 1h subagent",
            f"      TTL from {source} is likely extra cost (1h writes bill 2x "
            f"vs 1.25x).",
            f"      {fix} may be cheaper, though steps per wake and --band "
            f"move the",
            "      break-even. Your mileage may vary:",
            test]


def subagent_ttl_flag_note(max_delay, written, env=None):
    """At most one line for `on` when a TTL flag WAS given.

    The flag is always obeyed -- the user asked -- so this never argues at
    length. It speaks up only when an environment variable will overrule the
    file just written, or when the choice cuts against the holds this folder
    takes.
    """
    env = os.environ if env is None else env
    # The force switch beats the specific variable, so when it is on it alone
    # decides: checking the variable too would warn about an override that
    # the force switch has itself already overruled.
    if _env_on(env.get("FORCE_PROMPT_CACHING_5M")):
        if written != "5m":
            return ("note: FORCE_PROMPT_CACHING_5M is set in this shell and "
                    "overrides this setting.")
    else:
        value = env.get("CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL")
        if value in SUBAGENT_TTLS and value != written:
            return ("note: CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL is set in "
                    "this shell and overrides this setting.")
    if recommended_subagent_ttl(max_delay) != written:
        cap = "no limit" if max_delay is None else human_delta(max_delay)
        return (f"note: set {written} as asked; with max_delay {cap} that may "
                f"cost more than it saves -- worth testing.")
    return None


def release_subagent_ttl(cfg, written, where):
    """Remove the TTL key from `cfg` if it is still the value niceclaude wrote.

    Returns (changed, message-or-None). `written` None means niceclaude has no
    record of setting it, so a key present is the user's and stays. A value
    that differs from the record is also the user's -- they changed it after
    us -- and stays too; only an exact match is ours to take back.
    """
    present = SUBAGENT_TTL_KEY in cfg
    current = cfg.get(SUBAGENT_TTL_KEY)
    if written is not None and present and current == written:
        del cfg[SUBAGENT_TTL_KEY]
        return True, f"removed {SUBAGENT_TTL_KEY} ({written}) from {where}"
    if not present:
        return False, None
    if written is None:
        return False, (f"left {SUBAGENT_TTL_KEY} ({json.dumps(current)}) in "
                       f"{where}: niceclaude did not set it")
    return False, (f"left {SUBAGENT_TTL_KEY} in {where}: it is now "
                   f"{json.dumps(current)}, not the {written} niceclaude wrote")


def _marker_key(path):
    return os.path.normcase(os.path.abspath(path))


def load_ttl_marker():
    """The install marker as a map of settings file -> the TTL written there.

    A map, not one record, because `install` can run under more than one
    CLAUDE_CONFIG_DIR: a single record would let the second install erase the
    first one's, and the first `uninstall` would then leave its key behind.
    The earlier single-record shape ({"settings": path, key: value}) is still
    read, so a marker written by it is not orphaned.
    """
    try:
        with open(CLAUDE_SETTINGS_MARKER_PATH, encoding="utf-8") as fh:
            marker = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(marker, dict):
        return {}
    if isinstance(marker.get("settings"), str):
        marker = {marker["settings"]: marker.get(SUBAGENT_TTL_KEY)}
    return {_marker_key(k): v for k, v in marker.items()
            if isinstance(k, str) and v in SUBAGENT_TTLS}


def save_ttl_marker(marker):
    """Write the marker map, or remove the file once nothing is recorded."""
    if marker:
        write_atomic(CLAUDE_SETTINGS_MARKER_PATH, json.dumps(marker, indent=2))
    else:
        try:
            os.remove(CLAUDE_SETTINGS_MARKER_PATH)
        except OSError:
            pass


def read_ttl_marker(target):
    """The TTL `install` wrote into `target`, per its marker, or None.

    Only this file's entry counts: one recorded for another settings file --
    CLAUDE_CONFIG_DIR pointed elsewhere then -- says nothing about this one.
    """
    return load_ttl_marker().get(_marker_key(target))


# --- the subagent stall watchdog ---------------------------------------------
#
# Claude Code aborts a background subagent that makes no progress for
# CLAUDE_ASYNC_AGENT_STALL_TIMEOUT_MS, 10 minutes by default, and a hold in the
# SubagentStart hook is not progress. Seen in hook.log: a Fable subagent braked
# at SubagentStart at 02:12:43Z, and its transcript ends 02:22:43Z with
# "Agent stalled: no progress for 600s" -- to the second. Any hold there past
# 10 minutes is a dead agent, not a paced one. So unlike the TTL, `install`
# sets this by default: without it, pacing a subagent does not work.
#
# The value is the longest hold the hook can take (HOOK_TIMEOUT) plus the
# default allowance, so even after that hold the model still gets the usual 10
# minutes to its first chunk. The price: a subagent genuinely stalled on the
# API is noticed after ~8 days instead of 10 minutes.

STALL_ENV_KEY = "CLAUDE_ASYNC_AGENT_STALL_TIMEOUT_MS"
STALL_DEFAULT_MS = 600000
# A string: settings `env` values are copied into the environment as written.
STALL_TIMEOUT_MS = str(HOOK_TIMEOUT * 1000 + STALL_DEFAULT_MS)


def _ms(value):
    """A stall timeout as an int, or None when it is not a whole number."""
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def splice_stall_timeout(cfg, ours):
    """Set STALL_ENV_KEY in `cfg`'s env block, in place, where that is ours.

    Returns (changed, claim, line). `ours` is the value the marker says
    niceclaude wrote into this file, or None. `claim` says whether the value
    now there is niceclaude's, for the marker; `line` is what install prints.

    A value the user set is never replaced, even a short one: it is warned
    about instead. A value that matches our record is replaced, which is how a
    later release moves its own setting.
    """
    env = cfg.get("env")
    if env is not None and not isinstance(env, dict):
        return False, False, (f"warning: `env` is not an object, so "
                              f"{STALL_ENV_KEY} was not set")
    current = (env or {}).get(STALL_ENV_KEY)
    if current == STALL_TIMEOUT_MS:
        return False, ours == STALL_TIMEOUT_MS, (
            f"{STALL_ENV_KEY} = {STALL_TIMEOUT_MS}  (already set)")
    if current is None or current == ours:
        was = "unset" if current is None else json.dumps(current)
        cfg.setdefault("env", {})[STALL_ENV_KEY] = STALL_TIMEOUT_MS
        return True, True, f"{STALL_ENV_KEY} = {STALL_TIMEOUT_MS}  (was {was})"
    ms = _ms(current)
    if ms is not None and ms >= HOOK_TIMEOUT * 1000:
        return False, False, (f"{STALL_ENV_KEY} = {current}  (yours; outlasts "
                              f"any hold, left alone)")
    return False, False, (
        f"warning: {STALL_ENV_KEY} is {json.dumps(current)}, set by you, not "
        f"niceclaude.\n          A subagent held longer than that is killed "
        f"as stalled. Remove it\n          and rerun install, or raise it to "
        f"{STALL_TIMEOUT_MS}.")


def release_stall_timeout(cfg, written, where):
    """Remove STALL_ENV_KEY from `cfg` if it is still the value niceclaude
    wrote, and the env block with it if that leaves it empty. Returns
    (changed, message-or-None), as release_subagent_ttl does."""
    env = cfg.get("env")
    if not isinstance(env, dict) or STALL_ENV_KEY not in env:
        return False, None
    current = env[STALL_ENV_KEY]
    if written is not None and current == written:
        del env[STALL_ENV_KEY]
        if not env:
            del cfg["env"]
        return True, f"removed {STALL_ENV_KEY} ({written}) from {where}"
    if written is None:
        return False, (f"left {STALL_ENV_KEY} ({json.dumps(current)}) in "
                       f"{where}: niceclaude did not set it")
    return False, (f"left {STALL_ENV_KEY} in {where}: it is now "
                   f"{json.dumps(current)}, not the {written} niceclaude wrote")


def load_stall_marker():
    """The stall marker as a map of settings file -> the value written there."""
    marker = hook.load_json(STALL_MARKER_PATH, {})
    if not isinstance(marker, dict):
        return {}
    return {_marker_key(k): v for k, v in marker.items()
            if isinstance(k, str) and isinstance(v, str)}


def save_stall_marker(marker):
    """Write the marker map, or remove the file once nothing is recorded."""
    if marker:
        write_atomic(STALL_MARKER_PATH, json.dumps(marker, indent=2))
    else:
        try:
            os.remove(STALL_MARKER_PATH)
        except OSError:
            pass


def stall_timeout_problem(target, env=None):
    """Why subagents in this account would be killed mid-hold, or None.

    The settings `env` block beats the shell, so it is read first. Only this
    account's user settings and the shell are seen; a project or managed
    settings file can still change the answer.
    """
    env = os.environ if env is None else env
    cfg, err = load_settings(target)
    block = (cfg or {}).get("env") if err is None else None
    if isinstance(block, dict) and STALL_ENV_KEY in block:
        value, source = block[STALL_ENV_KEY], target
    elif STALL_ENV_KEY in env:
        value, source = env[STALL_ENV_KEY], "this shell"
    else:
        return (f"{STALL_ENV_KEY} is unset, so a subagent held over 10 "
                f"minutes\n                is killed as stalled. Run: "
                f"niceclaude install")
    ms = _ms(value)
    if ms is not None and ms >= HOOK_TIMEOUT * 1000:
        return None
    return (f"{STALL_ENV_KEY} is {json.dumps(value)} (from {source}),\n"
            f"                so a subagent held longer than that is killed "
            f"as stalled")


# --- the account registry ----------------------------------------------------
#
# Which config dirs `install` has been run against, so `status` in any one
# account can list them all. The registry is the only place a config dir is
# known from: a slug is a one-way hash, so `accounts/<slug>` alone cannot say
# whose directory it is. An entry records what install and uninstall did and
# nothing more. A hook can also come from project settings or the --settings
# fragment, so a missing entry never means "not installed", and `status`
# checks the hook live rather than trusting the stored flag.

def load_registry():
    """{config_key: entry} from REGISTRY_PATH; {} if it is missing or not one.

    Each entry is {"config_dir", "slug", "hook", "ts"}. Anything else in the
    file is dropped here, so a hand-edited registry cannot crash `status`.
    """
    # RecursionError as well, as in shared_account_dirs: json raises it on a
    # pathologically nested file, and hook.load_json, being on the hook's hot
    # path, catches only what a sane file can raise.
    try:
        reg = hook.load_json(REGISTRY_PATH, {})
    except RecursionError:
        reg = {}
    if not isinstance(reg, dict):
        return {}
    return {k: v for k, v in reg.items()
            if isinstance(k, str) and isinstance(v, dict)}


def record_account(hooked):
    """Record this shell's account in the registry, with its hook state.

    The key is computed from os.environ now, exactly as claude_settings_path()
    picks its file, and never taken from the import-time ACCOUNT_KEY. The two
    agree in ordinary use, but the suite pins ACCOUNT_KEY to the default for
    every test, and test_subagent_cache_ttl changes CLAUDE_CONFIG_DIR between
    two installs in one process: keyed from the import, every install would
    land on the default account's entry.

    Last writer wins, through write_atomic. Two installs racing in different
    accounts can lose one entry, and the next install or uninstall in that
    account puts it back; a lock is not worth it on a file nothing paces from.
    A failed write is reported and swallowed, because the hook is already in
    or out of Claude's settings, and that is the part that matters. The key is
    returned either way: it names this account whether or not the entry was
    saved, and `install --force` uses it to leave this account out of the
    list of others.
    """
    acct = account_paths(os.environ.get("CLAUDE_CONFIG_DIR"))
    reg = load_registry()
    reg[acct["config_key"]] = {
        # The directory claude_settings_path() wrote into, absolute so that a
        # `status` run from another cwd still finds the same settings.json.
        "config_dir": os.path.abspath(
            os.path.dirname(claude_settings_path())),
        "slug": acct["slug"],
        "hook": hooked,
        "ts": utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    try:
        write_atomic(REGISTRY_PATH, json.dumps(reg, indent=2, sort_keys=True))
    except OSError as exc:
        print(f"warning: could not record this account in {REGISTRY_PATH}: "
              f"{exc}", file=sys.stderr)
    return acct["config_key"]


def account_label(key, entry=None):
    """An account as a person reads it: the config dir as it was installed
    when the registry knows it, since the key is normcased; <default> for the
    default account."""
    if not key:
        return "<default>"
    cdir = (entry or {}).get("config_dir")
    return cdir if isinstance(cdir, str) and cdir else key


def cmd_install(force, subagent_ttl=None):
    """Register the hook in Claude Code's user settings.

    This writes into ~/.claude/settings.json, so `niceclaude on <folder>` is all
    it takes afterwards -- no special launch. That is a reversal of the original
    design, which wrote only a --settings fragment on the grounds that hooks
    merge additively across scopes and a narrower scope cannot un-register a
    broader one, so a global install could not be exempted.

    The constraint is real; the conclusion was not. The hook already answers
    "is this folder paced?" from policy.json alone -- no snapshot, no
    subprocess -- so it is a genuine no-op everywhere no rule matches. And the
    one gap settings scope cannot close (two sessions in the *same* folder, one
    paced and one not) is closed by NICECLAUDE_OFF instead, which is per-process
    and therefore finer-grained than any settings file.

    The fragment is still written, for anyone who wants foreground sessions to
    be not merely exempt but hook-free.

    `subagent_ttl` ("5m"/"1h", from --subagent-cache-*) also sets Claude Code's
    subagentPromptCacheTtl, in the same write as the hook. Only when asked:
    None leaves the key exactly as found. The fragment never carries it -- it
    is a user preference, not part of the hook's registration.
    """
    command = hook_command()
    if not command:
        print("error: could not find the niceclaude-hook executable. Install the "
              "package first (uv tool install niceclaude).", file=sys.stderr)
        return 1

    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(CONFIG_DIR, exist_ok=True)

    if not os.path.exists(POLICY_PATH) or force:
        fresh = json.loads(json.dumps(DEFAULT_POLICY))
        # A reset forgets every rule, but a rule's TTL record is the only
        # thing that lets `off` take back what `on --subagent-cache-*` wrote
        # into that folder. The records survive in a top-level map rather
        # than as unpaced stub rules: a stub is NOT inert, because the longest
        # matching rule wins whether or not it is paced, so a stub under a
        # later `on` of its parent would silently carve that subtree out.
        if force and os.path.exists(POLICY_PATH):
            # Best-effort. --force is how a mangled policy gets repaired, so
            # a policy.json that parses but has the wrong shape must not stop
            # it; losing the records then is the lesser harm.
            kept = {}
            try:
                old = load_policy()
                kept.update(ttl_orphans(old))
                for k, rule in (old.get("paths") or {}).items():
                    if isinstance(rule, dict) and \
                            rule.get(SUBAGENT_TTL_RECORD) in SUBAGENT_TTLS:
                        kept[norm_path(k)] = rule[SUBAGENT_TTL_RECORD]
            except (AttributeError, TypeError, ValueError, OSError):
                kept = {}
            if kept:
                fresh[SUBAGENT_TTL_ORPHANS] = kept
        save_policy(fresh)

    fragment = {"hooks": {
        ev: [{"matcher": "*", "hooks": [
            {"type": "command", "command": command, "timeout": HOOK_TIMEOUT}]}]
        for ev in HOOK_EVENTS
    }}
    write_atomic(SETTINGS_PATH, json.dumps(fragment, indent=2))

    target = claude_settings_path()
    cfg, err = load_settings(target)
    if err:
        print(f"error: {err}\n"
              f"       Refusing to overwrite it. Fix or move the file and rerun,\n"
              f"       or launch with: claude --settings {SETTINGS_PATH}",
              file=sys.stderr)
        return 1

    changed, err = splice_hook(cfg, command)
    if err:
        print(f"error: {target}: {err}\n"
              f"       Refusing to rewrite a shape we do not understand.",
              file=sys.stderr)
        return 1

    ttl_line = None
    ttl_changed = False
    if subagent_ttl is not None:
        had = SUBAGENT_TTL_KEY in cfg
        before = cfg.get(SUBAGENT_TTL_KEY)
        ttl_changed = not had or before != subagent_ttl
        ours = read_ttl_marker(target) == subagent_ttl
        cfg[SUBAGENT_TTL_KEY] = subagent_ttl
        if ttl_changed:
            was = json.dumps(before) if had else "unset"
            ttl_line = f"{SUBAGENT_TTL_KEY} = {subagent_ttl}  (was {was})"
        else:
            ttl_line = f"{SUBAGENT_TTL_KEY} = {subagent_ttl}  (already set)"

    stall_changed, stall_claim, stall_line = splice_stall_timeout(
        cfg, load_stall_marker().get(_marker_key(target)))

    if changed or ttl_changed or stall_changed:
        write_atomic(target, json.dumps(cfg, indent=2) + "\n")
    # Recorded after the write, like the TTL marker; and dropped when the
    # value there is not ours, since a stale record would let uninstall take
    # a value the user has since put back by hand.
    stall_marker = load_stall_marker()
    if stall_claim:
        stall_marker[_marker_key(target)] = STALL_TIMEOUT_MS
    else:
        stall_marker.pop(_marker_key(target), None)
    save_stall_marker(stall_marker)
    # After the settings write, so a failure between the two leaves no marker
    # claiming a value that never landed. A value that was already there and
    # not ours is NOT claimed: uninstall would then take back the user's own
    # setting. A marker is written only for what this command put in the file.
    if ttl_changed or (subagent_ttl is not None and ours):
        marker = load_ttl_marker()
        marker[_marker_key(target)] = subagent_ttl
        save_ttl_marker(marker)
    this_key = record_account(True)

    print(f"hook:     {command}")
    print(f"settings: {target}"
          f"{'' if changed else '  (already registered)'}")
    if ttl_line:
        print(f"          {ttl_line}")
    print(f"          {stall_line}")
    print(f"fragment: {SETTINGS_PATH}  (optional, for --settings)")
    print(f"policy:   {POLICY_PATH}")
    if force:
        # policy.json is shared (plan D1), so --force just reset the rules of
        # every account on this machine, not only this shell's. Name them, or
        # someone repairing one account silently unpaces the others.
        others = [account_label(k, e) for k, e in sorted(
            load_registry().items()) if k != this_key]
        print("          reset to the defaults for every account; "
              "the policy is shared")
        for label in others:
            print(f"          also used by: {label}")
    print("\nnext:")
    print("  niceclaude on <folder> --model opus")
    print("  niceclaude watch")
    print("\nEvery session now consults the policy; folders with no rule are\n"
          "untouched. NICECLAUDE_OFF=1 exempts a single session.")
    return 0


def cmd_uninstall():
    """Un-register the hook, leaving everything else in the file intact.

    The counterpart to a merging install: once `install` edits a file it does
    not own, there has to be a way back out that does not involve hand-editing
    JSON. Policy and logs are left alone -- this stops pacing, it does not
    forget your configuration.
    """
    target = claude_settings_path()
    cfg, err = load_settings(target)
    if err:
        print(f"error: {err}", file=sys.stderr)
        return 1

    unhooked = unsplice_hook(cfg)
    # The subagent TTL comes out only if `install` put it there and nobody has
    # changed it since; either way the marker is spent, since what it recorded
    # no longer stands once this file is rewritten or found edited.
    written = read_ttl_marker(target)
    ttl_changed, ttl_msg = release_subagent_ttl(cfg, written, target)
    stall_marker = load_stall_marker()
    stall_written = stall_marker.get(_marker_key(target))
    stall_changed, stall_msg = release_stall_timeout(cfg, stall_written,
                                                     target)
    if unhooked or ttl_changed or stall_changed:
        write_atomic(target, json.dumps(cfg, indent=2) + "\n")
    if written is not None:
        # This file's entry only: another config dir's record still stands.
        marker = load_ttl_marker()
        marker.pop(_marker_key(target), None)
        save_ttl_marker(marker)
    if stall_written is not None:
        stall_marker.pop(_marker_key(target), None)
        save_stall_marker(stall_marker)

    if unhooked:
        print(f"removed the hook from {target}")
    else:
        print(f"no niceclaude hook registered in {target}")
    if ttl_msg:
        print(ttl_msg)
    if stall_msg:
        print(stall_msg)
    # Kept, with hook false, rather than dropped: the entry is the only record
    # of this config dir, and `status` then shows the account as uninstalled
    # on purpose instead of nagging about a hook that is meant to be gone.
    record_account(False)

    if os.path.exists(SETTINGS_PATH):
        os.remove(SETTINGS_PATH)
        print(f"removed the fragment {SETTINGS_PATH}")
    # Two directories once accounts exist: the policy is shared at the root,
    # while this account's logs and snapshot live in its own directory. They
    # are the same directory for the default account, so name it once there.
    if DATA_DIR == ROOT_DIR:
        print(f"policy and logs left alone ({DATA_DIR})")
    else:
        print(f"policy left alone ({ROOT_DIR}), and this account's logs "
              f"({DATA_DIR})")
    # Kept like the policy, being configuration; but named, because it is
    # account-wide and comes back into force on the next install.
    if override_banner():
        print(f"this account's window override is kept too ({OVERRIDE_PATH}); "
              f"`niceclaude override-off` with no argument shows it")
    switch = account_switch(read_override()[0])
    if switch != "on":
        print(f"this account's global switch ({switch}) is kept too "
              f"({OVERRIDE_PATH}); `niceclaude global on` clears it")
    return 0


# --- commands ----------------------------------------------------------------

PID_PATH = os.path.join(DATA_DIR, "daemon.pid")


def pid_alive(pid):
    """Cross-platform liveness check, without pulling in a dependency."""
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return False
    try:
        os.kill(pid, 0)
    except (OSError, ProcessLookupError):
        return False
    return True


def pid_at(path):
    """The live pid recorded in the pidfile at `path`, or None.

    Separate from read_pid so `status` can ask about any account's pidfile,
    and the legacy root one, with the same liveness rule `watch` and `stop`
    use for this account's.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            pid = int(fh.read().strip())
    except (OSError, ValueError):
        return None
    return pid if pid_alive(pid) else None


def read_pid():
    return pid_at(PID_PATH)


def cmd_stop():
    pid = read_pid()
    if pid is None:
        print("no daemon running")
        return 0
    if os.name == "nt":
        r = subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           capture_output=True)
        # taskkill /F gives the daemon no chance to run cmd_watch's cleanup,
        # so the pidfile is removed here. Left behind, it outlives the daemon,
        # and once Windows reuses the pid, `status` reports the stopped
        # account's daemon as running and its next `watch` refuses to start.
        if r.returncode == 0:
            try:
                os.remove(PID_PATH)
            except OSError:
                pass
    else:
        import signal
        os.kill(pid, signal.SIGTERM)
    print(f"stopped daemon (pid {pid})")
    return 0


def cmd_watch(interval):
    # A pidfile, rather than matching on the process name. Name matching is
    # treacherous: any shell whose command line merely *mentions* the daemon
    # matches too, so a stop command can kill its own wrapper.
    existing = read_pid()
    if existing:
        print(f"error: daemon already running (pid {existing}); "
              f"`niceclaude stop` first", file=sys.stderr)
        return 1
    os.makedirs(DATA_DIR, exist_ok=True)

    # Python's default SIGTERM handler terminates without unwinding, so the
    # `finally` below would never run and every `stop`/`systemctl stop`/
    # `docker stop` would leave a stale pidfile. read_pid() liveness-checks so
    # that is usually harmless -- but a recycled PID (likely in a fresh
    # container PID namespace with a bind-mounted data dir) would make the next
    # `watch` refuse to start. Raising SystemExit instead lets cleanup happen.
    import signal

    def _terminate(_signum, _frame):
        raise SystemExit(0)

    for sig in ("SIGTERM", "SIGINT", "SIGHUP"):
        handler = getattr(signal, sig, None)
        if handler is not None:
            try:
                signal.signal(handler, _terminate)
            except (ValueError, OSError, AttributeError):
                pass  # not on the main thread, or unsupported on this platform

    write_atomic(PID_PATH, str(os.getpid()))
    try:
        return _watch_loop(interval)
    except (KeyboardInterrupt, SystemExit):
        return 0
    finally:
        try:
            os.remove(PID_PATH)
        except OSError:
            pass


def _watch_loop(interval):
    print(f"niceclaude: polling every {interval}s -> {LOG_PATH} / {STATE_PATH}",
          file=sys.stderr)
    while True:
        rec = sample_once()
        append_log(rec)
        if rec["exit_code"] == 0 and rec["buckets"]:
            try:
                publish_state(rec)
            except OSError as exc:
                # One unpublished snapshot is a stale one, which the hook
                # already handles; a daemon dead from it is a stale snapshot
                # forever. The sample is in the log either way.
                print(f"{rec['ts']} publish failed: {exc}", file=sys.stderr)
        else:
            # Leave the old snapshot alone and let it age out. The hook treats a
            # stale snapshot as unknown and refreshes synchronously rather than
            # trusting it.
            print(f"{rec['ts']} poll failed rc={rec['exit_code']} "
                  f"unparsed={rec['unparsed_lines']}", file=sys.stderr)
        time.sleep(max(1, interval - rec["elapsed_ms"] / 1000))


def cmd_on(path, model, m0, m1, fanout_reserve, enforce, max_delay,
           no_max_delay=False, band=None, band_delay=None,
           no_band_delay=False, subagent_ttl=None, blind_delay=None,
           no_blind_delay=False):
    pol = load_policy()
    key = norm_path(path)
    # Checked before anything is written, so a settings file we refuse to
    # touch leaves the policy unchanged too rather than half-applying `on`.
    if subagent_ttl is not None:
        local_path = folder_settings_paths(key)[0]
        if not os.path.isdir(key):
            print(f"error: {key} is not a directory; not writing "
                  f"{local_path}", file=sys.stderr)
            return 1
        local_cfg, err = load_settings(local_path)
        if err:
            print(f"error: {err}\n"
                  f"       Refusing to overwrite it. Fix or move the file and "
                  f"rerun.", file=sys.stderr)
            return 1
    entry = pol["paths"].get(key, {})
    adopt_ttl_orphan(pol, key, entry)
    entry["paced"] = True
    if model:
        entry["model"] = model
    elif not entry.get("model"):
        # `detect` is the default, written into the rule rather than assumed
        # by the hook. Every rule on disk then says what it does, and a rule
        # written before this default existed keeps its meaning until `on`
        # is next run against it. A declared model is never replaced.
        entry["model"] = hook.DETECT
    if m0 is not None:
        entry["m0"] = m0
    if m1 is not None:
        entry["m1"] = m1
    if fanout_reserve is not None:
        entry["fanout_reserve"] = fanout_reserve
    if enforce is not None:
        entry["enforce"] = sorted(normalize_enforce(enforce))
    if band is not None:
        entry["band"] = band
    if no_max_delay:
        # An explicit null, not a pop. Popping would fall back to a
        # defaults-level cap, so "turn it off" would silently leave one on
        # wherever a default is configured. dict.get only fires its fallback on
        # a MISSING key, so a stored null reads back as "no cap" -- the same
        # missing-key-vs-falsy distinction the pace-line code depends on.
        entry["max_delay"] = None
    elif max_delay is not None:
        entry["max_delay"] = max_delay
    if no_band_delay:
        # An explicit null for the same reason as above, and it matters more
        # here: a defaults-level band_delay is the setting most likely to be
        # configured once and inherited everywhere, so a pop would leave this
        # folder in the lower gear it was just told to leave.
        entry["band_delay"] = None
    elif band_delay is not None:
        entry["band_delay"] = band_delay
    if no_blind_delay:
        # An explicit null, as above, and here it is the only way to say it:
        # blind_delay ships set, so a pop would inherit the 240s default and
        # "hold until you can see" would quietly become "for four minutes".
        entry["blind_delay"] = None
    elif blind_delay is not None:
        entry["blind_delay"] = blind_delay

    ttl_line = None
    ttl_notes = []
    if subagent_ttl is not None:
        before = local_cfg.get(SUBAGENT_TTL_KEY)
        if SUBAGENT_TTL_KEY not in local_cfg or before != subagent_ttl:
            was = (json.dumps(before) if SUBAGENT_TTL_KEY in local_cfg
                   else "unset")
            local_cfg[SUBAGENT_TTL_KEY] = subagent_ttl
            # The settings file first, then the policy that records it: a
            # failure between them then leaves no record claiming a write
            # that never happened.
            write_atomic(local_path, json.dumps(local_cfg, indent=2) + "\n")
            entry[SUBAGENT_TTL_RECORD] = subagent_ttl
            ttl_line = (f"{SUBAGENT_TTL_KEY} = {subagent_ttl} in "
                        f"{local_path}  (was {was})")
            ttl_notes.append(subagent_ttl_scope_note(key, subagent_ttl))
            # Claude Code adds its own global-excludes rule for this file only
            # the first time it writes the file itself, so one we wrote can be
            # committed. Ask git rather than guess, and stay quiet when it is
            # ignored or there is no repository to commit it to.
            if git_ignores(key, local_path) is False:
                ttl_notes.append(
                    f"note: {local_path} is not ignored by git; Claude Code "
                    f"adds **/.claude/settings.local.json to your global git "
                    f"excludes only the first time it writes the file itself, "
                    f"so add it to .gitignore.")
        else:
            # Already this value. Ours only if the record says so; otherwise
            # it is the user's, and claiming it would let `off` take it away.
            if entry.get(SUBAGENT_TTL_RECORD) != subagent_ttl:
                entry.pop(SUBAGENT_TTL_RECORD, None)
            ttl_line = (f"{SUBAGENT_TTL_KEY} = {subagent_ttl} in "
                        f"{local_path}  (already set)")

    pol["paths"][key] = entry
    save_policy(pol)
    print(f"paced: {key} -> {json.dumps(entry)}")

    # The max_delay the hook will actually apply here, resolved the way the
    # hook resolves it -- a rule's null means no cap, not "inherit".
    eff_delay = off_or_num(entry, pol.get("defaults") or {}, "max_delay",
                           DEFAULT_MAX_DELAY)
    if eff_delay is not None and eff_delay < 0:
        eff_delay = 0
    if ttl_line:
        print(ttl_line)
        for line in ttl_notes:
            print(line)
        note = subagent_ttl_flag_note(eff_delay, subagent_ttl)
        if note:
            print(note)
    else:
        ttl, source = effective_subagent_ttl(key)
        for line in subagent_ttl_advice(eff_delay, ttl, source):
            print(line)
    return 0


def cmd_off(path):
    pol = load_policy()
    key = norm_path(path)
    entry = pol["paths"].get(key, {})
    adopt_ttl_orphan(pol, key, entry)
    entry["paced"] = False

    # Undo `on --subagent-cache-*`, but only its own write. With no record
    # there is nothing of ours in that file and it is not even opened.
    ttl_msg = None
    written = entry.get(SUBAGENT_TTL_RECORD)
    if written is not None:
        local_path = folder_settings_paths(key)[0]
        local_cfg, err = load_settings(local_path)
        if err:
            # The record is kept, so a later `off` can finish the job once
            # the file is readable again. Unpacing itself must not wait on it.
            ttl_msg = f"left {SUBAGENT_TTL_KEY} alone: {err}"
        else:
            changed, ttl_msg = release_subagent_ttl(local_cfg, written,
                                                    local_path)
            if changed:
                # The key only: an emptied file and its .claude/ stay, since
                # either may have existed before `on` and neither costs a thing.
                write_atomic(local_path,
                             json.dumps(local_cfg, indent=2) + "\n")
            entry.pop(SUBAGENT_TTL_RECORD, None)

    pol["paths"][key] = entry
    save_policy(pol)
    print(f"unpaced: {key}")
    if ttl_msg:
        print(ttl_msg)
    return 0


def write_override_key(raw, key, value, now):
    """Rewrite override.json with `key` set to `value` (and `<key>_since` to
    `now`), keeping everything else a readable file held. An unreadable one
    is replaced, as `override-*` replaces it."""
    record = dict(raw) if isinstance(raw, dict) else {"off": [], "on": []}
    record[key] = value
    record[f"{key}_since"] = now
    write_atomic(OVERRIDE_PATH, json.dumps(record, indent=2))


def cmd_global(state):
    """`global on|off|reserve-only`, for this account (design decision 26).

    `off` and `reserve-only` write only this account's switch, in its
    override.json. `on` writes it `on` and also clears the legacy shared
    flag in policy.json, which turns every account it had suspended back on;
    the command says so when it does.
    """
    raw, unreadable = read_override()
    if unreadable:
        print(f"note: replacing an unreadable {OVERRIDE_PATH}")
    write_override_key(raw, "global", state, time.time())
    pol = load_policy()
    block = pol.get("global")
    shared_was_off = not shared_enabled(pol)
    if state == "on" and isinstance(block, dict) and "enabled" in block:
        # Removed rather than set true: missing means on, and nothing writes
        # it false any more.
        del block["enabled"]
        save_policy(pol)
    what = {"on": "pacing and the reserve are on",
            "off": "pacing and the reserve are suspended",
            "reserve-only": "pacing is suspended; the reserve still holds"}
    who = (f"every account sharing {DATA_DIR} (NICECLAUDE_DIR)"
           if os.environ.get("NICECLAUDE_DIR")
           else f"account {hook.describe_key(ACCOUNT_KEY)}")
    print(f"global = {state} for {who}: {what[state]}")
    if shared_was_off and state == "on":
        print("the shared switch in policy.json was off, suspending every "
              "account; it is cleared, so every account whose own switch is "
              "on is on again")
    elif shared_was_off:
        print("note: the shared switch in policy.json is off, so every "
              "account stays off until `niceclaude global on` clears it")
    return 0


def reserve_meaning(pol, override):
    """`reserve`'s line in `status` and `list`, after the label."""
    reserve = reserve_of(pol)
    if not reserve:
        return "off (0)"
    state, _level = global_state(pol, override)
    if state == "off":
        return f"{reserve:g}, suspended by global off"
    return (f"{reserve:g} (any window at >= {100 - reserve:g}% used holds "
            f"until it resets)")


def global_meaning(pol, raw):
    """`global`'s lines in `status` and `list`: the effective state, and
    which level set it."""
    state, level = global_state(pol, raw)
    if level == "shared":
        return [f"{'global:':<16}off -- suspended for every account by the "
                f"shared switch in",
                f"{'':16}policy.json (`niceclaude global on` clears it)"]
    if state == "on":
        return [f"{'global:':<16}on"]
    since = _since(raw, "global")
    text = {"off": "off for this account: pacing and the reserve suspended",
            "reserve-only": "reserve-only for this account: pacing "
                            "suspended, the reserve holds"}[state]
    lines = [f"{'global:':<16}{text}"]
    if since is not None and since <= time.time():
        lines.append(f"{'':16}(since {human_delta(time.time() - since)} ago; "
                     f"undo: niceclaude global on)")
    else:
        lines.append(f"{'':16}(undo: niceclaude global on)")
    return lines


def cmd_reserve(value):
    """`reserve [PERCENT]`: print the reserve, or set it in policy.json."""
    pol = load_policy()
    raw, _ = read_override()
    if value is None:
        print(f"reserve: {reserve_meaning(pol, raw)}")
        print("shared by every account, in every folder, paced or not; "
              "`niceclaude reserve 0` turns it off")
        return 0
    n = coerce_num(value, None)
    if n is None or not 0 <= n <= RESERVE_MAX:
        print(f"error: the reserve is a percentage from 0 to {RESERVE_MAX} "
              f"(100 would hold a window nobody has used), got {value!r}",
              file=sys.stderr)
        return 2
    block = pol.get("global")
    if not isinstance(block, dict):
        block = pol["global"] = {}
    block["reserve"] = int(n) if n == int(n) else n
    save_policy(pol)
    print(f"reserve: {reserve_meaning(pol, raw)}")
    return 0


# --- override-on / override-off ----------------------------------------------
#
# One account-wide switch per direction, forcing windows off (or on) in every
# paced folder without editing a rule. Stored per account in override.json,
# read by the hook through enforce_sets; design decision 25.

def window_list(names):
    """Window names in the order --enforce documents them, comma-separated."""
    return ", ".join(w for w in DEFAULT_ENFORCE if w in names) or "none"


def parse_windows(text):
    """`override-on` / `override-off`'s argument: a set of window names, or
    the string "clear". Raises ValueError with the message to print.

    Strict, unlike normalize_enforce: a typed command that names a window
    that does not exist is a typo, and falling back to "every window" there
    would force on, or off, what nobody asked for.
    """
    names = [n.strip().lower() for n in text.split(",")]
    if "clear" in names:
        if len(names) == 1:
            return "clear"
        raise ValueError("`clear` takes no window names; run the command "
                         "again with only the windows that should remain")
    unknown = [n for n in names if n not in VALID_ENFORCE]
    if unknown:
        raise ValueError(f"unknown window {unknown[0]!r}: choose from "
                         f"{', '.join(DEFAULT_ENFORCE)}, comma-separated")
    return set(names)


def read_override():
    """(raw, unreadable): this account's override.json, as the hook sees it.

    raw is the parsed file when override_sets accepts it, else None. A missing
    file is (None, False); one that cannot be read or parsed, or that
    override_sets rejects, is (None, True) -- which the hook also treats as no
    override, and which `status` must not keep quiet about, because it may
    have lost a forced-on window.
    """
    try:
        with open(OVERRIDE_PATH, encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return None, False
    except (OSError, ValueError, RecursionError):
        return None, True
    if raw is None or override_sets(raw) is None:
        return None, True
    return raw, False


def _since(raw, side):
    """When `side` was last set, or None. Only a finite int or float counts:
    the file may be damaged, and a bool, NaN or infinity is no time at all.
    json parses an integer of any size to an int, and `math.isfinite` raises
    OverflowError on one too large for a float, so that is caught too."""
    value = raw.get(f"{side}_since") if raw else None
    try:
        if type(value) in (int, float) and math.isfinite(value):
            return value
    except OverflowError:
        pass
    return None


def override_banner(now=None, pol=None):
    """The OVERRIDE lines at the top of `status` and `list`, or [] when there
    is no override. Every output, paced folder or not, so a forgotten
    override is the first thing read. A forced-off set the global reserve
    still guards says so: the override never narrows the reserve (decision
    26), and a free-reset burn stops at its line."""
    raw, unreadable = read_override()
    if unreadable:
        return [f"{'OVERRIDE:':<16}the override file is unreadable, so every "
                f"rule enforces",
                f"{'':16}what it says (a forced-on window is lost): "
                f"{OVERRIDE_PATH}",
                f"{'':16}rewrite it: niceclaude override-off-clear"]
    if raw is None:
        return []
    now = time.time() if now is None else now
    off, on = override_sets(raw)
    lines = []
    for side, names in (("off", off), ("on", on)):
        if not names:
            continue
        what = (f"ignores {window_list(names)}" if side == "off"
                else f"forces {window_list(names)} on")
        lines.append(f"{'OVERRIDE:':<16}this account {what} in every paced "
                     f"folder")
        since = _since(raw, side)
        try:
            when = (None if since is None else
                    datetime.fromtimestamp(since).strftime("%a %m-%d %H:%M"))
        except (OverflowError, OSError, ValueError):
            when = None  # finite, but no date the platform can show
        if when is not None and since > now:
            lines.append(f"{'':16}(forced {side} since {when} local, which "
                         f"is in the future: clock changed?)")
        elif when is not None:
            lines.append(f"{'':16}(forced {side} since {when} local, "
                         f"{human_delta(now - since)} ago)")
        lines.append(f"{'':16}undo: niceclaude override-{side}-clear")
    if off:
        pol = load_policy() if pol is None else pol
        reserve = reserve_of(pol)
        if reserve and global_state(pol, raw)[0] != "off":
            lines.append(f"{'':16}the reserve still holds "
                         f"{window_list(off)} at >= {100 - reserve:g}% used "
                         f"(`niceclaude reserve 0` lifts it)")
    return lines


def cmd_override(side, windows):
    """`override-off` / `override-on`, and their `-clear` forms.

    `side` is "off" or "on". `windows` is None (print the current state),
    "clear", or the comma-separated text to parse. A list REPLACES that
    side's set, and every window it names leaves the other side: a window is
    never in both, so nothing downstream resolves a conflict. A clear empties
    its own side only.
    """
    other = "on" if side == "off" else "off"
    raw, unreadable = read_override()
    if windows is None:
        lines = override_banner()
        print("\n".join(lines) if lines else
              "no override: every paced folder enforces what its rule says")
        return 0
    try:
        chosen = parse_windows(windows)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if unreadable:
        print(f"note: replacing an unreadable {OVERRIDE_PATH}")
    sets = override_sets(raw)  # (empty, empty) for no file or a bad one
    cur = {"off": set(sets[0]), "on": set(sets[1])}
    since = {s: _since(raw, s) for s in ("off", "on")}
    before = {s: set(v) for s, v in cur.items()}
    now = time.time()
    if chosen == "clear":
        cur[side] = set()
    else:
        cur[side] = chosen
        for w in chosen & cur[other]:
            print(f"{w}: was forced {other}, now forced {side}")
        cur[other] -= chosen
    # Each side remembers when it was last set by its own command, which is
    # what makes an override left over from last week look stale in `status`.
    # A side emptied by a clear or by moves has no since at all.
    since[side] = now if cur[side] else None
    if not cur[other]:
        since[other] = None
    # This account's `global` switch lives in the same file (decision 26)
    # and is carried over untouched.
    record = {k: raw[k] for k in ("global", "global_since")
              if raw and k in raw}
    for s in ("off", "on"):
        record[s] = [w for w in DEFAULT_ENFORCE if w in cur[s]]
        record[f"{s}_since"] = since[s]
    write_atomic(OVERRIDE_PATH, json.dumps(record, indent=2))
    # A verb of its own, never brake/release/throttle, so `grep ' brake '` and
    # "an unmatched brake means the harness killed the hook" still hold.
    def csv(names):
        return ",".join(w for w in DEFAULT_ENFORCE if w in names) or "-"
    hook.log(f"override off={csv(cur['off'])} on={csv(cur['on'])} "
             f"(was off={csv(before['off'])} on={csv(before['on'])})")
    print(f"forced off:     {window_list(cur['off'])}")
    print(f"forced on:      {window_list(cur['on'])}")
    if not cur["off"] and not cur["on"]:
        print("every paced folder now enforces what its rule says")
    elif os.environ.get("NICECLAUDE_DIR"):
        # One data dir for every account (decision 25), so one override too.
        print(f"applies to every paced folder under every account sharing "
              f"{DATA_DIR} (NICECLAUDE_DIR)")
    else:
        print(f"applies to every paced folder under account "
              f"{hook.describe_key(ACCOUNT_KEY)}")
    return 0


def describe_installation():
    """One line on whether anything is actually positioned to pace this folder.

    `status` printing `paced True` while no hook is registered anywhere is the
    exact failure this tool most needs to never commit: the folder looks
    governed and every tool call sails through. Policy and plumbing are separate
    facts, so status reports both.
    """
    if os.environ.get("NICECLAUDE_OFF"):
        return ("EXEMPT -- NICECLAUDE_OFF is set in this shell, so a session\n"
                "                started from here is not paced at all")
    target = claude_settings_path()
    if registered_in(target):
        problem = stall_timeout_problem(target)
        if problem:
            return f"registered in {target}\n  WARNING:      {problem}"
        return f"registered in {target}"
    if registered_in(SETTINGS_PATH):
        return (f"fragment only -- reaches only sessions started with\n"
                f"                --settings {SETTINGS_PATH}\n"
                f"                Run `niceclaude install` to pace every session.")
    return ("NOT REGISTERED -- nothing is pacing anything. Run: niceclaude install")


LEGACY_DAEMON_WARNING = (
    "a daemon holding the legacy pidfile has not published a stamped "
    "snapshot; if it predates this version, stop it from a shell with "
    "CLAUDE_CONFIG_DIR unset and restart `watch`")


def legacy_daemon_suspected():
    """True when a pre-upgrade daemon may still be writing into the root.

    A daemon started under a non-default CLAUDE_CONFIG_DIR before accounts
    existed wrote its pidfile to the root, and still publishes unstamped
    snapshots there -- which the default account's hooks trust, because an
    unstamped snapshot is the default account's by the legacy rule. That is
    the original bug, silent, so only `status` can surface it.

    Asked only from a non-default data dir, since the root is this account's
    own otherwise. Two signs, either enough: (a) a root snapshot with no stamp
    that is still fresh, so something is writing it; (b) a live root pid while
    the root snapshot has no `config_key` at all. A stamp of "" does not count:
    that is the default account's own new daemon, which owns the root pidfile
    in ordinary two-account use, and telling a work account to kill it would
    be wrong. The wording stays conditional because (b) also fires for that
    new daemon before its first publish, and nothing here can tell them apart.

    The paths are built here, from ROOT_DIR, so tests can pin them.
    """
    if DATA_DIR == ROOT_DIR:
        return False
    root_state = hook.load_json(os.path.join(ROOT_DIR, "state.json"), None)
    if not isinstance(root_state, dict) or "config_key" in root_state:
        return False
    ts = root_state.get("ts_epoch")
    if isinstance(ts, (int, float)) and time.time() - ts < MAX_STALE:
        return True
    return pid_at(os.path.join(ROOT_DIR, "daemon.pid")) is not None


HISTORY_CAVEAT = ("only if that history was recorded by this account alone; "
                  "a mixed log cannot be split")


def legacy_history_moves():
    """[(src, dst)] for the history this account left at the root, or [].

    Someone who ran a single non-default CLAUDE_CONFIG_DIR before accounts
    existed has their history in the root, and their account's own directory
    starts empty, so `burn` and `plot` lose it. Nothing moves it for them:
    whether the root's log is theirs alone, or two accounts' interleaved,
    is something only they know, and a mixed log can never be split again
    (plan D9). So `status` prints the exact moves and leaves the choice.

    Offered only when all four hold: a non-default account; no NICECLAUDE_DIR,
    which already names one directory for every account (D3); history at the
    root; and none yet in this account's directory, so the hint stops once it
    has been taken, or once this account has a log of its own. Only the two
    history files ever move. state.json is rewritten by the next poll, and
    policy.json, the TTL marker and the registry are shared by every account.

    NICECLAUDE_DIR is read at call time, like the paths, so tests can pin it.
    """
    if not ACCOUNT_KEY or os.environ.get("NICECLAUDE_DIR"):
        return []
    if DATA_DIR == ROOT_DIR or os.path.exists(
            os.path.join(DATA_DIR, "usage.jsonl")):
        return []
    return [(os.path.abspath(os.path.join(ROOT_DIR, name)),
             os.path.abspath(os.path.join(DATA_DIR, name)))
            for name in ("usage.jsonl", "hook.log")
            if os.path.exists(os.path.join(ROOT_DIR, name))]


def relative_config_dir():
    """CLAUDE_CONFIG_DIR, when it is set to a relative path; else None.

    Claude resolves a relative value against the directory each session
    starts in, and does not expand a leading `~` (plan D4), so such a value
    names a different directory -- and a different account here -- from every
    cwd. It is almost always a quoting slip, so `status` says so.
    """
    value = os.environ.get("CLAUDE_CONFIG_DIR")
    if value and not os.path.isabs(value):
        return value
    return None


def account_dir(slug):
    """Where the account with `slug` keeps its files, built from ROOT_DIR.

    The default account, and every account under a set NICECLAUDE_DIR (D3),
    use the root itself. Read at call time so tests can pin ROOT_DIR.
    """
    if not slug or os.environ.get("NICECLAUDE_DIR"):
        return ROOT_DIR
    return os.path.join(ROOT_DIR, "accounts", slug)


def known_accounts():
    """One line per account `status` knows of, the current one marked `*`.

    The union of the registry and the `accounts/*` directories. A registered
    account's hook is checked live in its own settings.json, because a hook
    added or removed by hand since is what actually paces; a stored
    `hook: false` explains a missing one. A directory with no entry was made
    by a `watch` or a hook in an account nobody ran `install` from since the
    registry existed, so all that can be said of it is its slug.
    """
    reg = load_registry()
    here = account_slug(ACCOUNT_KEY)

    def daemon(slug):
        pid = pid_at(os.path.join(account_dir(slug), "daemon.pid"))
        if pid is None:
            return "no daemon"
        # Under a set NICECLAUDE_DIR every account shares the root, and so one
        # pidfile (D3): the daemon is whichever account started first, and
        # nothing on disk reliably says which -- a hook's refresh in any of
        # them also publishes the root snapshot. Say so rather than claim it
        # for every account.
        if os.environ.get("NICECLAUDE_DIR"):
            return (f"daemon running (pid {pid}; one pidfile shared by every "
                    f"account in NICECLAUDE_DIR, so it may be another's)")
        return f"daemon running (pid {pid})"

    lines, seen = [], set()
    for key, entry in sorted(reg.items(), key=lambda kv: (kv[0] != "", kv[0])):
        slug = entry.get("slug") if isinstance(entry.get("slug"), str) \
            else account_slug(key)
        seen.add(slug)
        cdir = entry.get("config_dir")
        if isinstance(cdir, str) and registered_in(
                os.path.join(cdir, "settings.json")):
            hooked = "hook registered"
        elif entry.get("hook") is False:
            hooked = "(uninstalled on purpose)"
        else:
            hooked = "hook NOT registered"
        mark = "*" if key == ACCOUNT_KEY else " "
        lines.append(f"{mark} {account_label(key, entry)}: {hooked}; "
                     f"{daemon(slug)}")
    try:
        names = sorted(os.listdir(os.path.join(ROOT_DIR, "accounts")))
    except OSError:
        names = []
    for slug in names:
        if slug in seen or not os.path.isdir(
                os.path.join(ROOT_DIR, "accounts", slug)):
            continue
        mark = "*" if slug == here else " "
        lines.append(f"{mark} no install recorded for {slug}; {daemon(slug)}")
    return lines


def _header(label, text):
    """One wrapped header line, the label in status's 16-column gutter."""
    import textwrap
    print(f"{label:<16}" + "\n                ".join(textwrap.wrap(text, 63)))


def print_account_header():
    """The account-level part of `status`'s header.

    Printed before the `matched is None` return, because none of it is about
    the folder: a pre-upgrade daemon misleads the default account's hooks,
    and a stranded history or a relative config dir is wrong, whatever this
    folder's policy is.
    """
    print(f"account:        {hook.describe_key(ACCOUNT_KEY)}")
    print(f"                data in {DATA_DIR}")
    rel = relative_config_dir()
    if rel is not None:
        _header("WARNING:", f"CLAUDE_CONFIG_DIR is relative ({rel}). Claude "
                f"resolves it against the directory each session starts in, "
                f"and does not expand ~, so from here it names "
                f"{os.path.abspath(rel)} and the account changes with the "
                f"directory. Make it an absolute path.")
    if legacy_daemon_suspected():
        _header("WARNING:", LEGACY_DAEMON_WARNING)
    moves = legacy_history_moves()
    if moves:
        _header("history:", "the data root holds history from before "
                "accounts were kept apart. Move it to this account "
                + HISTORY_CAVEAT + ":")
        if not os.path.isdir(DATA_DIR):
            print(f'                  mkdir -p "{DATA_DIR}"')
        for src, dst in moves:
            print(f'                  mv "{src}" "{dst}"')
            if os.path.exists(dst):
                print("                  (this account already has one; "
                      "mv would replace it, so merge by hand)")
    lines = known_accounts()
    for i, line in enumerate(lines):
        print(("accounts:       " if i == 0 else " " * 16) + line)


def human_delta(seconds):
    """Compact duration: 5d00h, 4h12m, 12m03s, 42s.

    Rounded up at every scale. A wait that reads as shorter than it is would be
    the one rounding error a person actually notices, because they will sit and
    watch for it. Weekly-line waits run to days, hence the top unit: 119h is a
    number you have to stop and divide.
    """
    s = max(0, int(seconds + 0.999))
    if s >= 86400:
        h = -(-s // 3600)
        return f"{h // 24}d{h % 24:02d}h"
    if s >= 3600:
        m = -(-s // 60)
        return f"{m // 60}h{m % 60:02d}m"
    if s >= 60:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s}s"


def describe_hold(p, enforced, chunk, band_hold=None, blind=False,
                  blind_hold=None, now=None):
    """How long this one line would hold work, in the row's last column.

    An ignored bucket still gets its wait computed, but phrased as the
    hypothetical it is: "would hold" is a line you could switch on with
    `--enforce`, "HOLDS" is one stopping you now.

    Three regions, not two. Between the lines the wait in `p` is still the
    solved release, but it is not what happens: the hook takes one band hold
    and lets a step through, so printing the solve there would report hours
    for something that costs seconds. `band_hold` is that cost after
    max_delay has had its say, not the raw band_delay -- this column reports
    what the hook does, and the tighter of the two caps is what it does.
    None means no band hold is configured, and saying so is the only way a
    reader can tell the knob is unset rather than the line uncrossed.

    `blind` says the hook's whole hold is blind -- every hot line wake-less --
    so an unsolvable row does not hold until it can be solved: `blind_hold`,
    the tighter of blind_delay and max_delay, lets the call through first, or
    None says nothing will. Not set when another line has a real wake, since
    then that line, not this one, says when the hold ends.

    `now` lets a row whose wake has already passed -- the window reset since
    the reading -- read as unsolvable too, which is how the hook treats it,
    rather than as "HOLDS 0s" for a hold that re-checks on the chunk.

    That guard is kept now that bucket_pace voids an expired reading outright,
    because it is not redundant: what still reaches it is the jitter zone, a
    reading within RESET_JITTER of its own printed reset, whose elapsed is
    clamped to 1.0 and whose wake therefore solves at or before the reset it
    is clamped to. An expired reading arrives here with `wait` None instead
    and takes the same unsolvable branch by the first test. It is also the
    guard that would catch a future regression in that boundary, and it costs
    one comparison.
    """
    if p["region"] == "band":
        if band_hold is None:
            return "clear -- in band, no band_delay"
        return (f"{'THROTTLES' if enforced else 'would throttle'} "
                f"{human_delta(band_hold)}/call")
    if not p["over"]:
        return "clear"
    if p["wait"] is None or (now is not None and p["wake"] is not None
                             and p["wake"] <= now):
        # Over the m0 floor with no reset clause to solve against, or over a
        # line whose window has reset since. The hook cannot compute a
        # release, so it just re-checks on the chunk.
        text = (f"{'HOLDS' if enforced else 'would hold'} "
                f"-- unsolvable, re-checks every {human_delta(chunk)}")
        if blind and enforced:
            text += (f", through after {human_delta(blind_hold)}"
                     if blind_hold is not None else ", no blind_delay")
        return text
    return f"{'HOLDS' if enforced else 'would hold'} {human_delta(p['wait'])}"


def reserve_hold_text(row, now, chunk):
    """The hold column for a reserve_scan row at the reserve: what the hook
    does to a caller it binds. A per-model row binds only that model's
    callers, and says so."""
    who = (f"{row['key'].split(':', 1)[1].strip()} calls "
           if row["per_model"] else "")
    if row["wake"] is not None:
        return f"holds {who}until reset, {human_delta(row['wake'] - now)}"
    if row["expired"]:
        return f"holds {who}blind -- window reset since; refreshes first"
    return (f"holds {who}-- no reset ahead, re-checks every "
            f"{human_delta(chunk)}")


def print_reserve_verdict(d, now):
    """`right now:` for a verdict the reserve is part of (d['reserve'])."""
    reason = d.get("reason", "")
    # A blind hold ends at the tighter of the verdict's own caps; with_reserve
    # leaves max_delay in force on a blind one.
    blind_hold = d.get("blind_delay")
    if d.get("max_delay") is not None:
        blind_hold = (d["max_delay"] if blind_hold is None
                      else min(blind_hold, d["max_delay"]))
    if d.get("blind"):
        print(f"right now:      HELD by the reserve, blind -- {reason}")
        print(f"                No reset ahead to wait for; it re-checks "
              f"every {human_delta(d.get('chunk', DEFAULT_CHUNK))}.")
        if blind_hold is not None:
            print(f"                It lets the call through after "
                  f"{human_delta(blind_hold)}, and the next")
            print("                tool call looks again.")
        else:
            print("                blind_delay is off: it holds until a "
                  "usable reading appears.")
        return
    wake_at = d.get("wake_at", now)
    when = datetime.fromtimestamp(wake_at).strftime("%a %H:%M")
    print(f"right now:      HELD by the reserve -- {reason}")
    print(f"                releases in {human_delta(wake_at - now)} ({when} "
          f"local), when the window resets;")
    print("                max_delay does not cut it short. `niceclaude "
          "reserve 0` lifts it.")


def rolled_reserve_rows(rows, now, state):
    """The reserve_scan rows at the line whose window has passed its reset
    since the reading (hook.reserve_rolled, against `state`'s own
    ts_epoch). Where no rule is in force the hook does not hold on them
    (hook.reserve_entries, `unpaced`), so both `status` paths for such a
    folder read them as clear."""
    taken = finite(state.get("ts_epoch"))
    return [r for r in rows
            if r["at"] and hook.reserve_rolled(r, now, taken)]


def print_rolled_running(reserve, why):
    """The `right now:` lines for a folder with no rule in force whose only
    windows at the line have rolled since their reading; `why` says why no
    rule is in force there."""
    # "this caller answers to": a live per-model row at the line may sit in
    # the table above, holding only callers of that model.
    print(f"right now:      running -- the windows this caller answers to at "
          f"{100 - reserve:g}% or over")
    print(f"                have reset since their reading, and {why} the "
          f"hook does not hold on them")


def print_reserve_watch(pol, override, key, now):
    """In a folder nothing paces, the windows the reserve watches and
    whether any holds, from the hook's own verdict."""
    reserve = reserve_of(pol)
    if not reserve or global_state(pol, override)[0] == "off":
        return
    st, foreign = hook.load_state(STATE_PATH, ACCOUNT_KEY)
    rows = reserve_scan(st.get("buckets"), now, reserve)
    print("\nno pacing here, so only the reserve can hold; it watches:")
    if not rows:
        what = (f"written by another account ({hook.describe_key(foreign)})"
                if foreign is not None else "no usable snapshot yet")
        print(f"  {what}. The hook refreshes on the next tool call; if that "
              f"fails it")
        print("  lets the call through: with no rule here it does not hold "
              "blind.")
        return
    dflt = pol.get("defaults")
    dflt = dflt if isinstance(dflt, dict) else {}
    chunk = max(1.0, coerce_num(dflt.get("chunk", DEFAULT_CHUNK),
                                DEFAULT_CHUNK))
    # A row at the line whose window has passed its reset since the reading
    # says nothing about the window now running, and with no rule here the
    # hook does not hold on it (hook.reserve_entries, `unpaced`).
    rolled = rolled_reserve_rows(rows, now, st)
    for row in rows:
        if row in rolled:
            tail = ("clear    | window reset since this reading; no rule "
                    "here, so it does not hold")
        elif row["at"]:
            tail = f"RESERVE  | {reserve_hold_text(row, now, chunk)}"
        elif row["expired"]:
            tail = "clear    | window reset since this reading"
        else:
            tail = "clear"
        print(f"  {row['key']:22} {row['pct']:>3.0f}% used | {tail}")
    if any(r["at"] and r["per_model"] and r not in rolled for r in rows):
        print("  (a per-model RESERVE row holds only callers of that model; "
              "the verdict below")
        print("   is for a caller of any other model)")
    print()
    d = hook.decide(pol, st, key, now, override=override)
    if d.get("reserve"):
        print_reserve_verdict(d, now)
    elif any(reserve_applies(r, None) for r in rolled):
        print_rolled_running(reserve, "with no rule here")
    else:
        print(f"right now:      running -- no window this caller answers to "
              f"is at {100 - reserve:g}%")


def cmd_status(path):
    pol = load_policy()
    key = norm_path(path)
    matched, entry = resolve(pol, key)
    # First, and before the unpaced return: an override is about the account,
    # and one left on since last week has to be the first thing read.
    for line in override_banner(pol=pol):
        print(line)
    override, _ = read_override()
    gstate, glevel = global_state(pol, override)
    print(f"folder:         {key}")
    print(f"hook:           {describe_installation()}")
    for line in global_meaning(pol, override):
        print(line)
    print(f"reserve:        {reserve_meaning(pol, override)}")
    # Before the unpaced return: nothing in it is about this folder.
    print_account_header()
    if matched is None:
        print("matched rule:   <none>  -> NOT paced")
        print_reserve_watch(pol, override, key, time.time())
        return 0
    dflt = pol.get("defaults", {})
    m0, m1, band = line_geometry(pol, entry)
    chunk = entry.get("chunk", dflt.get("chunk", DEFAULT_CHUNK))
    # Resolved as the hook resolves it, not read raw: a quoted "300" the hook
    # coerces would otherwise crash the min() below, and a negative one (which
    # the hook clamps to 0) would print a release time in the past.
    max_delay = off_or_num(entry, dflt, "max_delay", DEFAULT_MAX_DELAY)
    if max_delay is not None and max_delay < 0:
        max_delay = 0
    band_delay = entry.get("band_delay",
                           dflt.get("band_delay", DEFAULT_BAND_DELAY))
    # One hold inside the band costs band_delay, except where max_delay is
    # smaller: the two caps are not alternatives, the tighter one wins. Derived
    # once, here, because both the table and the verdict below have to quote
    # the hold the hook will actually take rather than the knob it came from.
    band_hold = band_delay
    if band_hold is not None and max_delay is not None:
        band_hold = min(band_hold, max_delay)
    # The same derivation for a blind hold: blind_delay and max_delay are both
    # ceilings on it, and the tighter one is what the reader will see. The
    # two clocks differ slightly in the hook (blind_delay counts from the
    # start of the call), which is too fine to print. Resolved by the hook's
    # own helper, so a garbage or negative value reads here as it acts there.
    blind_delay = blind_delay_of(entry, dflt)
    blind_hold = blind_delay
    if max_delay is not None:
        blind_hold = (max_delay if blind_hold is None
                      else min(blind_hold, max_delay))
    model = (entry.get("model") or "").lower()
    # The hook's own computation (enforce_sets), so ENFORCED here is what the
    # hook acts on. `rule` is printed beside it when the override changes it.
    rule, enforce = enforce_sets(entry, dflt, override)
    forced_off, forced_on = override_sets(override)
    print(f"matched rule:   {matched}")
    print(f"  paced         {entry.get('paced', False)}")
    print(f"  model         {entry.get('model') or '<undeclared>'}")
    print(f"  m0 / m1       {m0} / {m1}")
    print(f"  max_delay     "
          f"{human_delta(max_delay) if max_delay is not None else 'no limit'}")
    # Printed next to max_delay because that is the knob they are read
    # against: max_delay buys cache warmth by spending the ceiling, the band
    # buys it below the ceiling, and which one is set decides what a hold here
    # actually costs.
    if band:
        geometry = f"{band:g}% under the brake line"
    else:
        geometry = "0 -- brake line only, the old behaviour"
    print(f"  band          {geometry}")
    if band_delay is not None:
        gear = f"{human_delta(band_delay)} per tool call"
    elif band:
        gear = "none -- the band is release hysteresis only"
    else:
        gear = "none"
    print(f"  band_delay    {gear}")
    # Beside band_delay because both end a hold that max_delay would not, and
    # the difference is the point: band_delay is a lower gear taken in sight
    # of the line, blind_delay the limit on a hold with no line in sight.
    if blind_delay is None:
        # "Until it can see" is only the whole story with no max_delay: that
        # one still ends a blind hold, and says so in the verdict below.
        sight = "none -- a blind hold waits until it can see"
        if max_delay is not None:
            sight += f" (or max_delay, {human_delta(max_delay)})"
    elif blind_delay == 0:
        sight = "0 -- never holds blind"
    else:
        sight = (f"{human_delta(blind_delay)}, then a blind hold lets the "
                 f"call through")
    print(f"  blind_delay   {sight}")
    if enforce == rule:
        print(f"  enforces      {', '.join(sorted(enforce))}")
    else:
        moved = []
        if rule & forced_off:
            moved.append(f"{window_list(rule & forced_off)} off")
        if forced_on - rule:
            moved.append(f"{window_list(forced_on - rule)} on")
        print(f"  enforces      {window_list(enforce)}  (rule says "
              f"{window_list(rule)};")
        print(f"{'':16}override forces {', '.join(moved)})")
        if "model" in forced_on - rule and not model:
            print(f"{'':16}(no model declared here, so the forced-on model "
                  f"window matches no per-model bucket)")

    # The hook's own check, so `status` cannot judge buckets the hook ignores.
    # Every {} stops here: the table below indexes st["ts_epoch"].
    st, foreign = hook.load_state(STATE_PATH, ACCOUNT_KEY)
    if not st:
        if foreign is not None:
            print(f"\nsnapshot: written by another account "
                  f"({hook.describe_key(foreign)}) -- ignored")
        elif os.path.exists(STATE_PATH):
            print("\nsnapshot: unreadable -- delete it or restart "
                  "niceclaude watch")
        else:
            print("\nno snapshot yet -- is `niceclaude watch` running?")
        return 0
    now = time.time()
    age = int(now) - st["ts_epoch"]
    print(f"\nsnapshot age:   {age}s")
    if age > MAX_STALE:
        print(f"  WARNING: older than {MAX_STALE}s. The daemon is probably not "
              f"running.\n"
              f"           Paced folders still self-heal (the hook refreshes on\n"
              f"           demand, costing ~2s on that tool call), but nothing is\n"
              f"           sampling while you are idle, so `burn` and `plot` will\n"
              f"           be biased. Start it with: niceclaude watch")
    # Every bucket is judged, including the ones this folder ignores. Which
    # line is the painful one is not obvious in advance -- the weekly line
    # rises at 0.60 %/h against the session line's 20 %/h, so the two produce
    # waits that differ by orders of magnitude -- and seeing all three is how
    # you decide whether the `--enforce` set is the one you want.
    #
    # "ENFORCED" has to mean acted on, not merely listed in `--enforce`. A
    # folder switched off with `niceclaude off`, or a `global off`, still has
    # its rule and its enforce set on file -- so reading the set alone printed
    # ENFORCED/HOLDS for a folder the hook returns from immediately. The verdict
    # line below said "not paced" while the table above it said the opposite,
    # and the table is the part that gets scanned.
    active = gstate == "on" and entry.get("paced", False)
    # The reserve's own view of every row, from the helper the hook uses.
    reserve = reserve_of(pol) if gstate != "off" else 0
    scanned = reserve_scan(st["buckets"], now, reserve)
    at_reserve = {r["key"]: r for r in scanned if r["at"]}
    # With no rule in force here (an `off` rule, `global reserve-only`) the
    # hook holds nothing on a rolled row; a paced folder still holds blind.
    rolled = [] if active else rolled_reserve_rows(scanned, now, st)
    if not active:
        # Otherwise the rule block says `enforces session` two lines up while
        # every row reads `ignored`, which looks like a bug rather than the
        # switch being off.
        why = ("paced false" if gstate == "on"
               else "global.enabled false" if glevel == "shared"
               else f"global {gstate} for this account")
        print(f"  ({why} -- pacing acts on nothing below; shown as it would "
              f"be judged)")
    # What the hook itself would decide, from this same snapshot -- asked of
    # the hook rather than recomputed, so `status` cannot claim a folder is
    # running while the hook is holding it. Asked before the table, because
    # whether an unsolvable row is held blind depends on the whole verdict.
    d = hook.decide(pol, st, key, now, degraded=age > MAX_STALE,
                    override=override)
    blind = bool(active and d.get("blind"))
    # The latest throttle-line crossing among the rows the verdict below was
    # actually asked about, or None if nothing is in the band. Read only by
    # that verdict, to tell a crossing it can promise from one it cannot --
    # see the band branch. Taken from the same bucket_pace dicts the rows are
    # printed from, never recomputed, so `status` cannot drift from the hook.
    band_wake = None
    # Overridden rows say so, wider than the usual marks, so every mark is
    # padded to that width while an override is set and the columns line up.
    width = 10 if forced_off or forced_on else 8

    def binds(windows, k):
        # Under `detect` every per-model row may bind some caller, so a
        # forced-off one is marked as forced off rather than as ignored; the
        # `per call` mark below still takes over while the window is enforced.
        per_model = (k.lower().startswith("week:")
                     and k.lower() != "week:all models")
        return ((k == "session" and "session" in windows)
                or (k == "week:all models" and "week" in windows)
                or ("model" in windows and (
                    model_matches(k, model)
                    or (model == hook.DETECT and per_model))))

    for k, b in st["buckets"].items():
        enforced = active and binds(enforce, k)
        by_rule = active and binds(rule, k)
        if enforced and not by_rule:
            mark = "forced on"
        elif by_rule and not enforced:
            # Still priced below, as the hypothetical it is ("would hold"),
            # so the reader knows how hard this line bites once the override
            # is cleared.
            mark = "forced off"
        else:
            mark = "ENFORCED" if enforced else "ignored"
        # Under `detect` a model bucket binds some calls and not others, and
        # `status` has no caller to read a model from. Saying ENFORCED or
        # ignored would each be wrong for half of them. Same width as both.
        if (active and model == hook.DETECT and "model" in enforce
                and k.lower().startswith("week:")
                and k.lower() != "week:all models"):
            mark = "per call"
            # The hold column reports what happens to a caller on this model,
            # and that caller IS held; "would hold" would read as switched off.
            enforced = True
        row_blind = blind
        if mark == "per call":
            # The verdict `d` was asked with no caller, so it never saw this
            # row, and its blind flag says nothing about a caller who answers
            # to it. Ask again as that caller: a Fable call held only by a
            # wake-less week:Fable is blind, and the hook lets it through at
            # blind_delay, which an unbounded "unsolvable" would hide.
            family = k.split(":", 1)[1].strip().lower()
            row_blind = bool(hook.decide(pol, st, key, now,
                                         degraded=age > MAX_STALE,
                                         caller_model=family,
                                         override=override).get("blind"))
        p = bucket_pace(b, now, m0, m1, band)
        if p is None:
            print(f"  {k:22} unusable (no percentage)")
            continue
        if p["expired"]:
            # The window rolled since this reading was taken, so there is no
            # position to report at all: the reading is neither a lower bound
            # on current usage (the window was zeroed) nor evidence of
            # headroom (the window now running has never been observed). This
            # is the row that used to read `lines 839.9/853.9% | 1055.5%
            # elapsed` on a 52h-old session snapshot.
            #
            # Branched FIRST, ahead of the floor case below, which it would
            # otherwise fall into on its None elapsed and be reported as a
            # merely missing reset clause -- a milder and quite different
            # thing, and one that says nothing about a rolled window. Neither
            # `allowed` nor `low` is printed here on purpose: bucket_pace
            # parks both on the m0 floor as a crash guard, and showing either
            # would present a line that was never in force.
            where = (f"window reset {human_delta(now - b['resets_epoch'])} "
                     f"ago -- reading is void")
        elif p["elapsed"] is None:
            # Two different buckets arrive here, both judged against the m0
            # floor because f_t is unknown and neither can be solved for a
            # wake time, but they are not the same fact and must not read as
            # one.
            #
            # The first carries no reset clause at all, which is what a
            # freshly rolled window looks like. The second carries one, but so
            # far out that the window it implies has not STARTED -- clock
            # skew, or a reparse landing the reset hours ahead -- and for that
            # one "window start unknown" would be the single most misleading
            # thing to print: the clause gives a start, it is simply in the
            # future. Saying when turns an unreadable row into a diagnosis.
            begins = None
            span_s = b.get("window_seconds")
            resets = b.get("resets_epoch")
            # Type-tested before the comparison, not merely checked against
            # None. Both fields come back out of state.json unvalidated, and a
            # quoted "18000" made `span_s > 0` a str-vs-int compare that threw
            # TypeError out of the middle of the table -- so the one command
            # you would run to diagnose a corrupt snapshot was the one that
            # could not survive it. `bucket_pace` guards its own arithmetic
            # the same way; this is the last consumer that did not.
            if (isinstance(resets, (int, float))
                    and isinstance(span_s, (int, float)) and span_s > 0):
                begins = resets - span_s
            if begins is not None and begins > now:
                where = (f"line {m0:5.1f}% (floor) | window starts in "
                         f"{human_delta(begins - now)}")
            else:
                where = f"line {m0:5.1f}% (floor) | window start unknown"
        elif band:
            # Both lines, throttle first. One number cannot say which of three
            # regions a bucket is in, and the throttle line is the one a hold
            # actually runs down to -- printing only the brake line would make
            # every wait below look longer than the hook will take.
            where = (f"lines {p['low']:5.1f}/{p['allowed']:5.1f}% "
                     f"| {p['elapsed'] * 100:5.1f}% elapsed")
        else:
            where = (f"line {p['allowed']:5.1f}% "
                     f"| {p['elapsed'] * 100:5.1f}% elapsed")
        if (mark in ("ENFORCED", "forced on") and p["region"] == "band"
                and p["wake"] is not None):
            band_wake = (p["wake"] if band_wake is None
                         else max(band_wake, p["wake"]))
        hold = describe_hold(p, enforced, chunk, band_hold, row_blind,
                             blind_hold, now)
        if k in at_reserve and at_reserve[k]["wake"] is not None:
            # At the reserve with its reset ahead, the reserve's hold is the
            # one that applies (decision 26): it runs to the reset, which
            # any pacing hold on the same window is clamped to. One with no
            # reset ahead keeps pacing's mark: beside a hard pacing hold
            # with_reserve lets it change nothing.
            mark = "RESERVE"
            hold = reserve_hold_text(at_reserve[k], now, chunk)
        print(f"  {k:22} {p['pct']:>3.0f}% used | {where} | "
              f"{mark:<{width}} | {hold}")

    if active and model == hook.DETECT and "model" in enforce:
        # Asked with no caller, so the verdict cannot see a `per call` row.
        # Without this it says "running" while those rows hold Fable for days.
        print("\n  (verdict below is for a caller with no per-model bucket; a "
              "caller whose model\n   has a `per call` row above also answers "
              "to that row)")
    if any(r["per_model"] and r not in rolled for r in at_reserve.values()):
        print("\n  (a per-model RESERVE row holds only callers of that model; "
              "the verdict below\n   is for a caller of any other model)")
    print()
    if d.get("reserve"):
        print_reserve_verdict(d, now)
        return 0
    if not d.get("paced"):
        if reserve and any(reserve_applies(r, None) for r in rolled):
            print_rolled_running(reserve, "with pacing off here" if
                                 gstate == "on" else
                                 f"with pacing suspended by global {gstate}")
        elif reserve:
            print(f"right now:      not paced -- only the reserve can hold "
                  f"here, and nothing is at {100 - reserve:g}%")
        else:
            print("right now:      not paced -- the hook returns immediately "
                  "here")
        return 0
    if not d.get("braked"):
        if not enforce:
            print("right now:      running -- override forces every enforced "
                  "window off")
        elif d.get("region") == "band":
            # Running while between the lines is only reachable with no
            # band_delay, and it is worth naming: the reader is above the
            # throttle line and nothing is holding them, which looks like the
            # band failing to work rather than the band working as configured.
            print("right now:      running -- between the lines, and with no "
                  "band_delay the")
            print("                band is pure release hysteresis: it costs "
                  "nothing to")
            print("                cross, and only deepens the hold the brake "
                  "line triggers.")
        else:
            print("right now:      running -- no enforced line is over")
        return 0

    reason = d.get("reason", "")
    wake_at = d.get("wake_at", now)
    chunk = d.get("chunk", chunk)
    region = d.get("region")
    # Which cap applies is the whole point of the second line: over the brake
    # line only max_delay can cut a hold short, while inside the band the hold
    # is the band's own, taken below the line and giving up no ceiling.
    cap = band_hold if region == "band" else max_delay
    # The sleep is chunked, so a frozen agent re-reads policy -- and re-derives
    # this wait -- far more often than the wait itself is long. That is what
    # lets `global off` free an already-frozen agent within one chunk.
    nap = min(chunk, max(1.0, wake_at - now))
    if cap is not None:
        nap = max(1.0, min(nap, cap))
    if d.get("blind"):
        why = reason[len("BLIND: "):] if reason.startswith("BLIND: ") else reason
        print(f"right now:      BRAKED, blind -- {why}")
        if age > MAX_STALE or d.get("expired"):
            # `status` has not attempted the refresh the hook tries first, so
            # wherever the hook would refresh, this is a conditional and not a
            # verdict.
            #
            # Expiry as well as age, because the hook's two refresh triggers
            # are not the same test. An expired reading forces a refresh on
            # the first pass WHATEVER the file's age, so a perfectly fresh
            # snapshot straddling a roll is exactly the case this caveat
            # exists for -- and the likeliest outcome is that the hook does
            # not hold at all: the refresh returns the post-roll sample, whose
            # missing reset clause is judged against the m0 floor, and a few
            # percent is under it. Without this the report asserted a blind
            # hold, and a blind_delay to wait out, for a call that sails
            # straight through.
            print("                The hook refreshes on demand before deciding, so it")
            print("                only actually holds here if that refresh fails.")
        print(f"                No release to solve for; it re-checks every "
              f"{human_delta(chunk)}.")
        if blind_hold is not None:
            # Name the knob that fires, so the number can be traced back to
            # a setting. A tie goes to blind_delay, as it does in the hook.
            knob = ("blind_delay" if blind_delay is not None
                    and blind_delay <= blind_hold else "max_delay")
            print(f"                {knob} lets the call through after "
                  f"{human_delta(blind_hold)}, and the")
            print("                next tool call looks again.")
        else:
            print("                blind_delay is off: it holds until a "
                  "usable reading")
            print("                appears, or the harness kills it at its "
                  "registered timeout.")
        if band_delay is not None:
            # The one place a reader will expect band_delay to apply and find
            # that it does not. Blind is reported as `over` on purpose: "I
            # cannot see" must not resolve to "I am under the brake line",
            # which is what letting band_delay release this would assert.
            print("                band_delay does not apply while blind, and "
                  "deliberately:")
            print("                only blind_delay and max_delay proceed on "
                  "data we know")
            print("                we do not have.")
    elif region == "band":
        when = datetime.fromtimestamp(wake_at).strftime("%a %H:%M")
        print(f"right now:      THROTTLED -- {reason}")
        # Not a stop, and the difference is the whole point of the second
        # line: the agent keeps working, one step per hold, while still under
        # the brake line. Nothing is being spent from the ceiling here.
        print(f"                holds {human_delta(cap)} per tool call, then "
              f"takes one step: a lower")
        print("                gear, not a stop, and still under the brake "
              "line.")
        if cap != band_delay:
            print(f"                (band_delay is "
                  f"{human_delta(band_delay)}; max_delay caps it here.)")
        if band_wake is not None and band_wake <= now:
            # The jitter zone. This reading is within RESET_JITTER of its own
            # printed reset, so it is kept rather than voided, its elapsed is
            # clamped to 1.0, and its release solves past the window end and
            # is clipped back to a `resets` already behind us. `decide`
            # substitutes the next chunk so the hook does not spin at the 1s
            # nap floor, and that substitute is what `wake_at` holds here --
            # a re-check time, not a crossing. Printing it as one would
            # promise full speed at an instant the throttle line can never
            # reach, which is a worse answer than the bare `0s` this used to
            # print, because it looks right.
            print(f"                No crossing to resume at: this window's "
                  f"printed reset has")
            print(f"                already passed, so the solve was clipped "
                  f"to an instant")
            print(f"                behind us. {human_delta(cap)} per call is "
                  f"what releases this,")
            print(f"                and the next look is in "
                  f"{human_delta(wake_at - now)}.")
        else:
            print(f"                Full speed resumes in "
                  f"{human_delta(wake_at - now)} ({when} local), when the")
            print("                throttle line catches up.")
    else:
        when = datetime.fromtimestamp(wake_at).strftime("%a %H:%M")
        print(f"right now:      BRAKED -- {reason}")
        # The hold runs down to the THROTTLE line, not back to the brake line.
        # Releasing at the brake line is what made every 1% tick cost another
        # hold, so naming the wrong line here would misreport the wait by a
        # whole band -- which is exactly the quantity the band was added to
        # buy.
        clears = f"{human_delta(wake_at - now)} ({when} local)"
        # With max_delay set the hook stops holding long before the line
        # catches up, so reporting the solved release as the wait would
        # overstate it by hours. Report what it will actually do.
        if max_delay is not None and wake_at - now > max_delay:
            print(f"                holds {human_delta(max_delay)} (max_delay), then "
                  f"proceeds while still over")
            if band:
                print(f"                the line; the throttle line {band:g}% "
                      f"under it clears in")
                print(f"                {clears}.")
            else:
                print(f"                the line; the line itself clears in "
                      f"{clears}.")
            print(f"                Each later tool call brakes again for up to "
                  f"{human_delta(max_delay)}.")
            print("                That clearing time is not a promise: every session")
            print("                draws on the same account-wide budget, so it can")
            print("                move out -- but the hold above is a timer and will")
            print("                not.")
        else:
            print(f"                releases in {human_delta(wake_at - now)} ({when} "
                  f"local); next check in {human_delta(nap)}")
            if band:
                print(f"                It runs down to the throttle line, "
                      f"{band:g}% below the brake")
                print("                line, so the step it takes is not "
                      "straight back into a hold.")
            print("                That release is not a promise: every session draws on")
            print("                the same account-wide budget, so it can move out.")

    reserve = entry.get("fanout_reserve",
                        dflt.get("fanout_reserve", DEFAULT_FANOUT_RESERVE))
    if reserve:
        ds = hook.decide(pol, st, key, now, degraded=age > MAX_STALE,
                         event="SubagentStart", override=override)
        if ds.get("braked"):
            extra = human_delta(ds.get("wake_at", now) - now)
            print(f"                A SubagentStart is held to m1 {m1}+{reserve} "
                  f"and waits {extra}.")
    return 0


BIN_MINUTES = 15  # smoothing window for burn-rate estimates


def cmd_burn(bin_minutes):
    """Characterize consumption rate, and derive the duty cycle it implies.

    Instantaneous rates are meaningless here: with 1% quantization and 60s
    sampling, a single tick reads as 60%/hour. So samples are binned before
    differencing, and rates are reported as a distribution rather than a number.

    Two rates matter and they answer different questions:
      average (idle included) -- what you are actually spending
      peak    (busy bins)     -- what heavy work costs while it runs
    The second one sets the duty cycle: how much of the clock a paced agent can
    actually be working.
    """
    records = load_log()
    if len(records) < 2:
        print("not enough samples yet")
        return 1

    # bucket -> window-start -> {bin_index: (first_pct, last_pct)}
    series = {}
    for rec in records:
        if rec["exit_code"] != 0:
            continue
        when = datetime.fromtimestamp(rec["ts_epoch"], timezone.utc)
        buckets, _unparsed, _info = parse_usage(rec["raw"], when)
        for key, b in buckets.items():
            if b["pct"] is None or b["window_seconds"] is None:
                continue
            # Segment by window identity, so a roll starts a fresh series
            # instead of registering as a huge negative jump.
            seg = b["resets_epoch"] if b["resets_epoch"] is not None else "unknown"
            slot = series.setdefault(key, {}).setdefault(seg, {})
            idx = rec["ts_epoch"] // (bin_minutes * 60)
            if idx in slot:
                slot[idx][1] = b["pct"]
            else:
                slot[idx] = [b["pct"], b["pct"]]

    gaps = sorted(b["ts_epoch"] - a["ts_epoch"]
                  for a, b in zip(records, records[1:]))
    median_gap = gaps[len(gaps) // 2] if gaps else 0
    print(f"burn rate over {len(records)} samples, {bin_minutes}-minute bins")
    print(f"median sampling interval: {median_gap}s\n")
    if median_gap > 150:
        # The daemon polls every 60s. A much larger median means most samples
        # came from the hook's on-demand refresh, which only fires on paced
        # folders while work is actually happening -- so idle time is simply
        # absent from the record and every "average" below is inflated.
        print("  WARNING: sampling looks activity-driven, not continuous.\n"
              "           These figures see only periods when paced work was\n"
              "           running, so idle time is missing and the average rates\n"
              "           below are overstated. Run `niceclaude watch` for a\n"
              "           representative baseline.\n")
    for key in sorted(series):
        rates, total_delta, total_hours = [], 0.0, 0.0
        window_seconds = None
        for seg, slot in series[key].items():
            idxs = sorted(slot)
            for a, b in zip(idxs, idxs[1:]):
                gap_h = (b - a) * bin_minutes / 60.0
                if gap_h <= 0:
                    continue
                delta = slot[b][1] - slot[a][1]
                if delta < 0:      # window rolled inside a segment; skip
                    continue
                rates.append(delta / gap_h)
                total_delta += delta
                total_hours += gap_h
            window_seconds = window_seconds or (5 * 3600 if key == "session" else 7 * 86400)

        if not rates or total_hours <= 0:
            print(f"  {key:22} insufficient data")
            continue

        rates.sort()
        avg = total_delta / total_hours
        busy = [r for r in rates if r > 0]
        peak = busy[int(len(busy) * 0.9)] if busy else 0.0
        line_rate = 100.0 / (window_seconds / 3600.0)   # %/h the pace line rises

        print(f"  {key}")
        print(f"    observed span     {total_hours:.1f}h, {total_delta:.0f} points consumed")
        print(f"    average rate      {avg:.2f} %/h  (idle included)")
        print(f"    busy-bin p90      {peak:.2f} %/h  ({len(busy)}/{len(rates)} bins active)")
        print(f"    pace line rises   {line_rate:.2f} %/h")
        if peak > 0:
            duty = min(1.0, line_rate / peak)
            print(f"    implied duty cycle {duty * 100:.0f}%  "
                  f"(~{duty * 60:.0f} min of work per hour at this intensity)")
        if avg > 0:
            print(f"    at average rate, a full window lasts {100 / avg:.1f}h "
                  f"of wall clock")
        print()
    return 0


def cmd_plot(out, outdir, days, m0, m1, band):
    """Draw the log against a pace line -- this folder's, unless overridden.

    The three geometry arguments arrive as None when the flag was not given,
    which is the only way to tell "the user asked for m0=5" from "the user
    asked for nothing" once the default stopped being a constant.

    `out` and `outdir` arrive as None the same way, and the figure defaults
    into this account's DATA_DIR rather than the current folder. The folder a
    `plot` runs in is normally a repository someone is working in, and a png
    appearing there mid-task is noise an agent has to reason about; it is also
    not really the user's file, but a view of account state that happened to
    be rendered from there. It goes where the state it draws already lives.
    `--dir .` asks for the old behaviour, `--out` names an exact path and wins
    over both, because scripts pass it and it has to keep meaning what it
    says. Writing somewhere other than the current folder is only safe because
    `render` prints the absolute path it wrote.
    """
    from . import plot as plotmod
    here = norm_path(os.getcwd())
    matched, pm0, pm1, pband = geometry_for(here)
    given = [f"--{name}" for name, v in (("m0", m0), ("m1", m1),
                                         ("band", band)) if v is not None]
    m0 = pm0 if m0 is None else m0
    m1 = pm1 if m1 is None else m1
    band = pband if band is None else band
    # Said out loud, because the default now comes from a file the reader
    # cannot see from here. A figure drawn against some other folder's line is
    # exactly the quiet wrongness this tool exists to catch, so it names whose
    # line it took before it draws anything.
    if len(given) == 3:
        # Naming a rule here would credit it with numbers it did not supply.
        source = "all from the command line"
    else:
        source = (f"from rule {matched}" if matched else
                  "from the policy defaults -- no rule covers this folder")
        if given:
            source += f", {', '.join(given)} from the command line"
    print(f"  line: m0={m0:g}, m1={m1:g}, band={band:g}  ({source})")
    records = load_log()
    kept = plotmod.clip(records, days)
    if len(kept) < len(records):
        unit = "day" if days == 1 else "days"
        print(f"  plotting {len(kept)} of {len(records)} samples "
              f"-- the last {days:g} {unit} of the log")
    series = plotmod.collect(kept, parse_usage)
    # Resolved here rather than in the parser so `--out` can win over `--dir`
    # explicitly; a parser default would make the two indistinguishable.
    #
    # Nothing is assumed about DATA_DIR being present or writable. An earlier
    # version of this comment argued it must exist because `load_log` reads
    # from it -- true, but it also claimed an empty log never reaches a
    # render, which is false: `render` IS reached and returns 1 at its
    # no-panels guard. Rather than rest on an invariant in another module,
    # `render` now guards the write itself and reports what it could not do.
    if out is None:
        out = os.path.join(outdir if outdir is not None else DATA_DIR,
                           "niceclaude-usage.png")
    return plotmod.render(series, out, m0, m1, band)


def cmd_list():
    pol = load_policy()
    for line in override_banner(pol=pol):
        print(line)
    override, _ = read_override()
    for line in global_meaning(pol, override):
        print(line)
    print(f"reserve:        {reserve_meaning(pol, override)}")
    print(f"defaults:       {json.dumps(pol.get('defaults', {}))}")
    if not pol.get("paths"):
        print("no folders configured")
        return 0
    for k in sorted(pol["paths"]):
        print(f"  {k}  {json.dumps(pol['paths'][k])}")
    return 0


def installed_version():
    """The version of the installed niceclaude distribution, or None.

    Read from distribution metadata rather than a literal in the source, so
    pyproject.toml stays the only place the number is stored. Two copies of a
    version cannot be kept in agreement by hand, and the one check that exists
    -- publish.yml comparing the git tag against pyproject.toml -- would not
    catch a second copy drifting.

    importlib.metadata is imported inside the function, not at module scope.
    The lookup walks sys.path for dist-info and measured ~200ms on Windows
    here; every command loads this module and only this one needs the number.
    """
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version("niceclaude")
    except PackageNotFoundError:
        return None


def cmd_version():
    """Print the installed version.

    Reports what is *installed*, which is the question worth answering: a stale
    build with a current checkout beside it is the failure this command exists
    to make visible, and a number read out of the source tree could not tell
    the two apart.

    Exits nonzero when there is no installed distribution to ask -- a source
    tree on sys.path with nothing installed, or an editable install that has
    been removed. Printing a guess there would misreport exactly the situation
    the command is for.
    """
    found = installed_version()
    if found is None:
        print("niceclaude: no installed distribution found -- running from a "
              "source tree?", file=sys.stderr)
        return 1
    print(f"niceclaude {found}")
    return 0


# The keys `niceclaude paths` prints, in order. A contract, not a convenience:
# smoke_installed.py and the deploy scripts read them by these names, so one is
# never renamed or dropped, and nothing else is ever added to the output.
PATHS_KEYS = ("config_key", "slug", "data_dir", "state_path", "log_path",
              "hook_log_path", "pid_path", "root_dir", "policy_path",
              "registry_path")


def current_paths():
    """The paths this process actually uses, keyed as PATHS_KEYS.

    Read from the module's own constants, not recomputed, so the answer is
    what `watch`, `stop` and `refresh` in this same environment will touch. The
    slug is not kept as a constant, so it is derived from the key through the
    one function that makes slugs.
    """
    return {
        "config_key": ACCOUNT_KEY,
        "slug": account_slug(ACCOUNT_KEY),
        "data_dir": DATA_DIR,
        "state_path": STATE_PATH,
        "log_path": LOG_PATH,
        "hook_log_path": HOOK_LOG_PATH,
        "pid_path": PID_PATH,
        "root_dir": ROOT_DIR,
        "policy_path": POLICY_PATH,
        "registry_path": REGISTRY_PATH,
    }


def cmd_paths(key):
    """`niceclaude paths [key]`: every path as JSON, or one value bare.

    The bare form exists for the POSIX-sh entrypoint, which has no jq and
    cannot count on python3 being on PATH: `$(niceclaude paths pid_path)` is
    all it needs. An unknown key is refused by the parser before this runs.
    """
    paths = current_paths()
    if key is None:
        print(json.dumps(paths, indent=2))
    else:
        print(paths[key])
    return 0


class _VersionAction(argparse.Action):
    """`--version`, without charging every other command for the lookup.

    argparse's built-in "version" action wants the string when the parser is
    built, so it would run installed_version() on every invocation. This defers
    it to the one call that actually prints something.
    """

    def __init__(self, option_strings, dest, help=None):
        super().__init__(option_strings, dest, nargs=0,
                         default=argparse.SUPPRESS, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        parser.exit(cmd_version())


# --- help text ---------------------------------------------------------------
#
# One entry per subcommand: the one-line summary the overview lists, the page
# that `niceclaude help <command>` and `niceclaude <command> --help` print, and
# optional examples printed after the options. Kept together, and apart from
# the parser, so the prose reads as prose. build_parser() looks every command
# up here, so a command with no entry cannot be built at all.
#
# The text is printed verbatim (RawDescriptionHelpFormatter), so it is wrapped
# here at 79 columns and the paragraphs are left as written. Argument help is
# different: argparse re-wraps it, so those strings live beside the arguments.

COMMAND_HELP = {
    "install": dict(
        summary="register the hook in Claude Code's settings",
        description="""\
Register the hook in Claude Code's user settings.

Merges a niceclaude-hook entry onto the PreToolUse and SubagentStart events in
Claude Code's settings.json (under ~/.claude, or CLAUDE_CONFIG_DIR). The rest
of that file -- your model, permissions, and other hooks on the same events --
is preserved, a file that cannot be parsed is refused rather than overwritten,
and running install twice updates the entry in place instead of registering
it twice.

Once registered, every session consults policy.json on every tool call. A
folder with no matching rule costs ~20ms and is not paced (only the global
reserve applies there: `niceclaude help reserve`), so turning pacing on or off
is afterwards only ever `niceclaude on` / `niceclaude off`.
Set NICECLAUDE_OFF=1 in a shell to exempt the sessions started from it.

The same registration is also written as a standalone fragment (path printed)
that `claude --settings <fragment>` applies to one session, for anyone who
would rather opt sessions in than carry the hook everywhere.

policy.json is created with defaults if it does not exist, and otherwise left
alone unless you pass --force. The policy is shared by every account on this
machine -- every CLAUDE_CONFIG_DIR -- so --force resets the rules for all of
them, and install names the other accounts it has recorded.

Install is per account: it registers the hook in the settings.json of the
config dir CLAUDE_CONFIG_DIR names, and nowhere else, so run it once from each
account's environment. Each run records that account in accounts.json in the
data directory, which is how `status` lists every account from any of them.

It also sets CLAUDE_ASYNC_AGENT_STALL_TIMEOUT_MS in that file's env block, to
the longest hold the hook can take plus 10 minutes. Claude Code otherwise
kills a background subagent after 10 minutes without progress, and a hold is
not progress, so a subagent held longer would be killed instead of paced. A
value you set yourself is left alone, with a warning if it is too short. What
install writes is recorded in claude_settings_stall_marker.json in the data
directory, so `uninstall` takes back that and nothing else.

--subagent-cache-1h or --subagent-cache-5m also sets subagentPromptCacheTtl in
the same file. Subagents (and workflows, teammates, compaction) get a 5-minute
prompt cache by default, even on a subscription; since Claude Code v2.1.242
the subagentPromptCacheTtl setting can raise it to 1h. A hold longer than 5
minutes may wake a subagent cold; 1h keeps it warm, but 1h cache writes bill
2x base input against 1.25x. Whether that pays depends on
the workload, so neither is the default and without a flag the key is left as
it is. The value written is recorded in claude_settings_marker.json in the
data directory, so `uninstall` can take back exactly that and nothing else.
""",
        examples="""\
examples:
  niceclaude install
  niceclaude install --force      # start over with a default policy.json
  niceclaude install --subagent-cache-1h
"""),

    "uninstall": dict(
        summary="un-register the hook, keeping policy and logs",
        description="""\
Un-register the hook, keeping policy and logs.

Removes exactly the niceclaude-hook entries `install` added to Claude Code's
settings.json and leaves the rest of the file as it was. The settings fragment
is deleted too. policy.json, usage.jsonl, state.json and an override.json
are kept, so a later `niceclaude install` picks up the same folders and
margins; a kept override is named, since it applies again on reinstall.

subagentPromptCacheTtl is removed only if `install --subagent-cache-*` set it
and it still holds the value written then; a value you set, or changed since,
is left in place and the reason printed.

Only the account CLAUDE_CONFIG_DIR names is un-registered. It stays in
accounts.json with its hook marked off, so `status` shows it as uninstalled on
purpose rather than as a hook that has gone missing.

This stops pacing everywhere at once. To stop it for one folder use
`niceclaude off`; to suspend every rule while keeping the hook registered use
`niceclaude global off`.
"""),

    "version": dict(
        summary="print the installed version",
        description="""\
Print the installed version.

The number is read from the installed distribution's metadata, not from the
source tree, so it reports what is actually running. A stale build beside a
newer checkout looks identical in every other way; this is how the two are
told apart. Exits nonzero when no distribution is installed at all.
`niceclaude --version` prints the same thing.
"""),

    "paths": dict(
        summary="print where this account's files live",
        description="""\
Print where niceclaude keeps its files for the current account.

The account is the one CLAUDE_CONFIG_DIR names. Unset, empty, or pointing at
~/.claude, it is the default account, whose files stay directly in the data
dir, as they always have. Any other config dir gets its own directory under
<data dir>/accounts/, so its snapshot, log, hook log and daemon pidfile are
kept apart. policy.json and accounts.json stay at the root, shared by every
account. A set NICECLAUDE_DIR is used as the data dir verbatim, for every
account.

With no KEY, prints all ten as a JSON object: config_key, slug, data_dir,
state_path, log_path, hook_log_path, pid_path, root_dir, policy_path and
registry_path. With KEY, prints that one value alone on one line, for scripts
that cannot parse JSON. config_key and slug are empty for the default account.
""",
        examples="""\
examples:
  niceclaude paths                 # everything, as JSON
  niceclaude paths pid_path        # one value, for a shell script
  CLAUDE_CONFIG_DIR=~/.claude-work niceclaude paths data_dir
"""),

    "watch": dict(
        summary="poll usage forever (the daemon)",
        description="""\
Poll usage forever: the daemon.

Every --interval seconds, run `claude -p /usage`, append the verbatim output
and its parsed buckets to usage.jsonl, and publish the parsed snapshot to
state.json for the hook to read. A failed poll is logged and the previous
snapshot is left to age out rather than overwritten; the hook treats a
snapshot older than 180s as stale and refreshes it on demand.

Runs in the foreground and writes a pidfile, so a second copy refuses to
start. Stop it with `niceclaude stop`. deploy/ has a systemd user unit, a
container entrypoint, and a Windows Scheduled Task script for keeping it
running.

Pacing works without the daemon -- the hook refreshes a stale snapshot itself,
costing ~2s on that one tool call -- but only the daemon records idle time, so
`burn` and `plot` are biased without it.
""",
        examples="""\
examples:
  niceclaude watch                 # foreground; Ctrl-C or `niceclaude stop`
  niceclaude watch --interval 120
"""),

    "sample": dict(
        summary="one poll, printed and logged",
        description="""\
Take one poll, print it, and log it.

Runs `claude -p /usage` once, appends the record to usage.jsonl, and prints
the parsed record as JSON (everything but the verbatim raw text). It does NOT
publish to state.json, so the hook never sees it; use `refresh` for that.

Exits nonzero if the poll failed or any line went unparsed, which makes this
the quickest check that the parser still understands what `/usage` prints.
"""),

    "refresh": dict(
        summary="one poll, written to the state file",
        description="""\
Take one poll and publish it to the state file.

Runs `claude -p /usage` once, appends the record to usage.jsonl, and if it
parsed writes the snapshot to state.json, which is what the hook reads. This
is the command the hook itself runs when it finds the snapshot older than
180s, and it is what keeps pacing working with no daemon.

Exits nonzero if the poll failed or produced no buckets; the old snapshot is
then left alone.
"""),

    "check": dict(
        summary="run misparse assertions over the log",
        description="""\
Run misparse assertions over the whole log.

Every sample stores the verbatim `/usage` output, so this re-parses the entire
history with the current parser and reports anything that does not hold:
lines that went unparsed, percentages or reset clauses that could not be read,
and usage that DECREASED inside a window without the window rolling -- which
never happens, so it can only be a misparse.

Run it after changing the parser, or when a snapshot looks wrong. Exits
nonzero when there are problems, or when there are no records to check.
"""),

    "stop": dict(
        summary="stop the running daemon",
        description="""\
Stop the running daemon.

Reads the pidfile `watch` wrote and terminates that process (SIGTERM, or
taskkill on Windows). Prints "no daemon running" and exits 0 if there is none,
including when the pidfile is left over from a process that has already gone.

Use this rather than killing by name: any shell whose command line merely
mentions `niceclaude watch` matches the same pattern, so a name-based kill can
take out its own wrapper.
"""),

    "on": dict(
        summary="pace a folder and its subfolders",
        description="""\
Pace a folder and everything under it.

Writes a rule for PATH into policy.json. A rule matches the folder and every
subfolder, by path component (so /a/b never matches /a/bc), and the longest
matching rule wins: a deeper `on` or `off` overrides a shallower one, and the
filesystem root is a valid catch-all. The hook re-reads policy.json on every
tool call, so the change reaches an already-running agent at its next
checkpoint.

Running `on` again for a path that already has a rule changes only the
settings you name and keeps the rest. Settings a rule does not carry fall back
to the `defaults` block of policy.json (initially m0 5, m1 8, no cap, a 7%
band held 3m per call, a blind hold ended at 4m), which `niceclaude list`
prints.

Each window's pace line is  allowed = m0 + f_t * (100 - m0 - m1),  where f_t
is the fraction of the window's time elapsed. Usage over the line brakes the
folder until the line catches up.

--band puts a second line below that one and makes a hold run down to it, so
work resumes with a band of headroom instead of a fraction of a percent. With
--band-delay the space between the lines becomes a lower gear -- one hold per
tool call, taken while still under the pace line -- rather than a free run.

A hold the hook cannot justify from data -- no usable reading, or a stale
one under the line with the refresh failing, or every over-line bucket
lacking a reset time -- is blind. --blind-delay ends it after that many
seconds (default 240, inside the 5-minute prompt cache) and lets the call
through, logged as blind-release; the next call looks again. A slow refresh
can still run past it. --no-blind-delay holds until it can see, or until
max_delay if one is set.

The per-model weekly bucket is enforced per call under `detect`, the
default for a rule with no model: each caller's model is read from its own
transcript, so a subagent on another model than its parent is paced on its
own bucket. --model opus (or fable, sonnet ...) paces every call as that
model instead. To enforce no per-model bucket, use --enforce session,week.

Subagents (and workflows, teammates, compaction) get a 5-minute prompt cache
by default, even on a subscription; since Claude Code v2.1.242 the
subagentPromptCacheTtl setting can raise it to 1h. A hold longer than 5
minutes may wake a subagent cold. --subagent-cache-1h or -5m writes
subagentPromptCacheTtl into PATH/.claude/settings.local.json and records it in
the rule, so `off` removes only that. Without a flag nothing is written, but
`on` notes when the TTL in force looks mismatched to this folder's max_delay:
a hold that can pass 270s against a 5m cache, or holds capped below it under a
1h one. 1h cache writes bill 2x base input against 1.25x, and whether that
pays depends on steps per wake and --band, so treat the note as a suggestion
and test it on your workload.

Unlike the pacing rule, the key does not cover the subtree: it reaches
sessions started in PATH. Outside Windows, Claude Code keeps
settings.local.json at a git repository's root, so if PATH is that root it
also reaches
sessions anywhere in that repository and its worktrees, and if PATH is inside
one, a value set in the root's settings.local.json takes precedence. Use
`install --subagent-cache-*` to cover every folder.

Claude Code adds **/.claude/settings.local.json to your global git excludes
only the first time it writes the file itself, so `on` asks git whether the
file is ignored and, if it is not, says to add it to .gitignore.
""",
        examples="""\
examples:
  niceclaude on ~/projects/nightly --model opus
  niceclaude on ~/projects/alpha --model opus --enforce session
  niceclaude on ~/projects/nightly --max-delay 240
  niceclaude on ~/projects/nightly --band 2 --band-delay 30
  niceclaude on ~/projects/nightly --blind-delay 600
  niceclaude on ~/projects/nightly --subagent-cache-1h
  niceclaude on / --model opus              # pace everything, then carve
  niceclaude off ~/projects/urgent          #   out what should run free
"""),

    "off": dict(
        summary="stop pacing a folder",
        description="""\
Stop pacing a folder, and everything under it.

Writes a rule for PATH with paced false. Because the longest matching rule
wins, this is also how a subtree is carved out of a paced parent: `on ~/work`
then `off ~/work/vendor` paces everything under ~/work except vendor. The rule
is kept rather than deleted, so a later `niceclaude on` for the same path
restores it with its settings intact. Running agents see the change at their
next tool call.

If `on --subagent-cache-*` wrote subagentPromptCacheTtl into the folder's
.claude/settings.local.json, `off` removes that key -- only if it still holds
the value written, and leaving the file itself in place.

To release every folder at once without touching any rule, use `niceclaude
global off`. To exempt one session rather than one folder, start it with
NICECLAUDE_OFF=1.
""",
        examples="""\
examples:
  niceclaude off ~/projects/nightly
  niceclaude off ~/projects/nightly/vendor  # carve a subtree out of a rule
"""),

    "global": dict(
        summary="master switch for pacing and the reserve, this account",
        description="""\
Master switch for pacing and the global reserve, for this account.

  on            pacing rules and the reserve both active (the default)
  off           both suspended: the one switch that turns niceclaude off
  reserve-only  pacing suspended, the reserve still holds

It is a kill switch only and never enables pacing anywhere: a folder is paced
if and only if some rule matches it, and this switch just gates whether the
rules are consulted.

The switch is per account, kept in this account's override.json next to
state.json, so suspending pacing here leaves other accounts paced. Under
NICECLAUDE_DIR every account shares that directory, and so shares the switch.
An older shared switch, `global.enabled` in policy.json, is still honoured:
false there turns every account off. `global on` clears it as well as setting
this account on, which turns every account it had suspended back on, and says
so when it does.

An agent the hook is already holding re-reads the switch every 15s while it
waits (the default chunk), so `global off` frees it within that.

To pace everything, pace a folder that contains everything: `niceclaude on /`
(or `niceclaude on C:\\`) is a valid catch-all, and `off` rules below it still
carve out.
""",
        examples="""\
examples:
  niceclaude global off            # break glass: release everything
  niceclaude global reserve-only   # stop pacing, keep the ceiling
  niceclaude global on             # resume the rules as they were
"""),

    "reserve": dict(
        summary="a ceiling on every window, in every folder",
        description="""\
The global reserve: a ceiling on every usage window, in every folder.

Any window whose reported usage is at or above 100 - PERCENT holds every tool
call it applies to until that window resets, in every folder, paced or not:
the session, the week, and each per-model bucket. A per-model bucket holds
only calls made by that model, as under --model detect, whatever the folder's
rule declares, so a Fable bucket at the line still lets Sonnet and Opus run.
Neither a rule's --enforce nor `override-off` narrows it; max_delay does not
cut it short. A reserve hold is logged as a brake whose reason starts
`reserve`.

One number for the whole install, shared by every account, in policy.json.
The default is 4: a window at 96% used or more holds. 0 turns it off, and is
the way to burn past it before a free reset. `global off` suspends it with
pacing; `global reserve-only` keeps it while suspending pacing. With no
argument it prints the current value.

In a folder nothing paces, the hook reads the snapshot but refreshes it only
when it is missing or another account's, when it is older than 180s and
some window sits within 20 points under the line, or when a window held at
the line passes its reset.
""",
        examples="""\
examples:
  niceclaude reserve               # show it
  niceclaude reserve 10            # hold every window at 90% used
  niceclaude reserve 0             # off: burn the week before a free reset
"""),

    "override-off": dict(
        summary="force windows off in every paced folder, this account",
        description="""\
Force windows off in every paced folder, for this account only.

WINDOWS is the --enforce spelling: session, week, model, comma-separated.
Every folder that is already paced ignores those windows, whatever its rule's
--enforce says, until the override is cleared; no rule is edited. Made for a
free reset of the usage limits: burn the weekly or per-model bucket down on
purpose before it lands, then clear the override.

The list REPLACES the forced-off set, so to un-force part of it, run the
command again with only what should remain. A window named here that was
forced on stops being forced on, and the move is printed. `clear` (or
`override-off-clear`) empties the forced-off set and leaves the forced-on set
alone. With no argument it prints the current override.

It never paces a folder that is not paced, and `global off` still releases
everything. A folder left with no window enforced runs free of pacing; the
global reserve still holds every window at its line. The override is
per account: it lives in this account's data directory, next to state.json,
so forcing the week off here does not let another account overspend its own.
Under NICECLAUDE_DIR every account shares that directory, and so shares the
override too.

Every `status` and `list` output starts with an OVERRIDE banner while one is
set, saying since when; the rows it overrides read `forced off` and are still
priced (`would hold ...`). Each change is logged to hook.log as `override`.
""",
        examples="""\
examples:
  niceclaude override-off week,model   # a free reset is coming: burn the week
  niceclaude override-off model        # keep only model forced off
  niceclaude override-off-clear        # back to every rule's own --enforce
"""),

    "override-on": dict(
        summary="force windows on in every paced folder, this account",
        description="""\
Force windows on in every paced folder, for this account only.

The mirror of `override-off`: every folder that is already paced enforces
WINDOWS (session, week, model, comma-separated) even where its rule's
--enforce leaves them out. The list REPLACES the forced-on set, a window
named here leaves the forced-off set, `clear` (or `override-on-clear`)
empties the forced-on set only, and with no argument it prints the override.

A folder that is not paced stays unpaced. Forcing model on where the rule
declares no model matches no per-model bucket, and `status` says so; under
--model detect it applies per call, as an enforced model always does.
""",
        examples="""\
examples:
  niceclaude override-on session
  niceclaude override-on clear         # same as override-on-clear
"""),

    "override-off-clear": dict(
        summary="empty this account's forced-off set",
        description="""\
Empty this account's forced-off set.

Every paced folder goes back to enforcing what its rule says for the windows
`override-off` had forced off. A forced-on set is left as it was. The same as
`niceclaude override-off clear`.
"""),

    "override-on-clear": dict(
        summary="empty this account's forced-on set",
        description="""\
Empty this account's forced-on set.

Every paced folder goes back to enforcing what its rule says for the windows
`override-on` had forced on. A forced-off set is left as it was. The same as
`niceclaude override-on clear`.
"""),

    "status": dict(
        summary="explain the policy for a folder",
        description="""\
Explain the policy for a folder, and what the hook would do there right now.

For PATH (default: the current directory) this reports whether the hook is
registered at all, the global switch, which rule matched and its effective
settings (model, m0/m1, max_delay, band, band_delay, enforced windows), and
then every usage bucket in the current snapshot: percent used, where the pace
line is, and the hold each one would impose, whether or not this folder
enforces it. Seeing the ignored buckets priced is how an --enforce choice is
checked rather than guessed at.

The final "right now" verdict comes from the hook's own decision function on
the same snapshot, so status cannot say running about a folder the hook is
holding. It reads THROTTLED between the lines, where work continues a step at
a time, and BRAKED above the pace line, where it stops. Either way it gives
the reason, the release time, and how often the hold is re-evaluated; with a
max_delay set it says what the cap will actually do.

The header also names this shell's account -- the one CLAUDE_CONFIG_DIR
names, or <default> -- and lists every account install has recorded or that has
a directory under accounts/, each with whether its hook is registered and
whether its daemon is running. It warns about a relative CLAUDE_CONFIG_DIR,
and about a pre-upgrade daemon still writing into the shared root. Where an
account's history was left in the root by an older version, it prints the
two `mv` commands that move it, to be run only if that history is this
account's alone.

While this account has an override set (`override-off`, `override-on`),
every status output starts with an OVERRIDE banner saying which windows and
since when, paced folder or not; the enforces line shows the rule's set and
the result, and overridden rows read `forced off` (still priced) or `forced
on`. A forced-off window the reserve still guards is named in the banner.

The header names the global switch's state (on, off or reserve-only) and the
level that set it, and the reserve. A window at the reserve reads RESERVE,
with how long it holds; the verdict says HELD by the reserve. In a folder no
rule paces, status lists the windows the reserve watches and whether any of
them would hold.

Warns when the snapshot is older than 180s, which usually means `watch` is not
running. If NICECLAUDE_OFF is set in this shell it says so, instead of
claiming the folder is paced.
""",
        examples="""\
examples:
  niceclaude status                # the current directory
  niceclaude status ~/projects/nightly
"""),

    "list": dict(
        summary="show all configured folders",
        description="""\
Show all configured folders.

Prints the global switch, the reserve, the `defaults` block, and every rule
in policy.json with its settings, sorted by path. This is the whole policy;
`status` explains how it applies to one folder. An OVERRIDE banner comes
first while this account has windows forced on or off (`override-off`,
`override-on`).
"""),

    "burn": dict(
        summary="characterize burn rate and duty cycle",
        description="""\
Characterize burn rate, and the duty cycle it implies.

Reads usage.jsonl and reports, per bucket, how fast usage is consumed: the
average rate with idle time included (what you are actually spending), the
p90 of busy bins (what heavy work costs while it runs), and how fast the pace
line rises, for comparison. The ratio of the last two is the duty cycle: how
much of the clock a paced agent can actually be working.

Instantaneous rates are meaningless with 1% quantization and 60s sampling -- a
single tick reads as 60%/h -- so samples are binned (--bin-minutes) before
differencing. Needs at least two samples. Warns if the record looks
activity-driven rather than continuous, which is what happens without `watch`
running: idle time is then missing and every average is overstated.
"""),

    "plot": dict(
        summary="graph utilization against the pace line",
        description="""\
Graph recorded utilization against the pace line.

Reads usage.jsonl and draws, per window, the recorded utilization over the
pace line, marking where it ran over. This answers the question the whole tool
exists to serve: is consumption actually tracking the line, and when did it
run hot?

One panel per bucket `/usage` reports: the 5-hour session window, the shared
weekly window, and the per-model weekly window for each model that has a limit
of its own -- `week:Fable` and the like. That last one is usually the tightest
of the three, so a plot without it can look comfortable while the line that
actually brakes your agents is nearly spent. A final panel overlays every
window on its own progress, where the diagonal IS the pace line and anything
above it was over budget whichever window it came from.

The figure is written beside this account's state -- the same directory as
usage.jsonl and state.json -- rather than into the folder you ran from. That
folder is usually a repository you are working in, and a stray
niceclaude-usage.png appearing in it mid-task is noise; the chart is a view of
account state rather than a file of yours. The absolute path is printed, so
you can click or paste it. `--dir .` writes into the current folder instead,
`--dir DIR` into any other, and `--out FILE` names an exact path and wins over
both.

`--days N` plots only the tail of the log: `--days 7` for the last week,
`--days 30` for the last month, fractions allowed (`--days 0.5` is twelve
hours). The whole log is the default, which on a long-running daemon is
eventually too wide to read -- a month of five-hour session windows is over a
hundred of them on one axis.

The count is back from the NEWEST SAMPLE, not back from now. Those are the
same instant whenever `watch` is running. They differ once a log has gone
stale, and there this is the more useful of the two: `--days 7` on a log that
stopped a month ago draws that log's last week rather than an empty figure.
Either way the x-axis is dated and the title carries the span, so you can see
which one you are looking at.

`--band N` draws the throttle line N points under the brake line and shades
between them, so the band reads as territory the trace travelled through
rather than a second stroke. Time spent in the band is time spent in the lower
gear -- cache-warm and still under the guarantee -- so seeing how much of a run
sat there is the quickest read on whether a band is sized right. Too thin and
the trace keeps punching through to the brake line; too fat and it never leaves
the band at all.

The line drawn by default is the one in force for the CURRENT FOLDER: the m0,
m1 and band of the rule covering it, falling back to the policy defaults for
anything that rule does not set, and to those defaults alone where no rule
covers it at all. It is the same geometry `status` prices here, read from the
same place, so the chart and the verdict cannot drift apart. The line taken is
printed before the figure is drawn, and the figure's title carries the numbers
either way.

All of `--m0`, `--m1` and `--band` override that: they redraw the log against
a line you are CONSIDERING, and change no policy. That is the point of them --
size a band against the run you already have, before you pace anything with
it.

Requires matplotlib, which is an optional extra:

    uv tool install "niceclaude[plot]"

The daemon and the hook never import it, so nothing else pays for it.
""",
        examples="""examples:
  niceclaude plot                       # the whole log, drawn against this
                                        # folder's own m0/m1/band
  niceclaude plot --days 7              # the last week
  niceclaude plot --dir .               # into the current folder instead
  niceclaude plot --days 30 -o month.png
  niceclaude plot --days 1 --m0 10      # redraw a day against a line
                                        # you are considering
  niceclaude plot --days 7 --band 2     # how much of last week would have
                                        # been spent in a 2-point band
"""),

    "help": dict(
        summary="detailed help for one command",
        description="""\
Show detailed help for one command.

`niceclaude help <command>` prints that command's full page: what it does and
what it reads and writes, each argument with its default, and examples. It is
the same page as `niceclaude <command> --help`. With no command, it prints the
overview and the list of commands.
""",
        examples="""\
examples:
  niceclaude help                  # the overview
  niceclaude help on
  niceclaude help status
"""),
}


def positive_days(text):
    """argparse type for --days: a number of days greater than zero.

    Unvalidated, `--days 0` would clip the log to the single newest sample and
    a negative would clip it to nothing, and either draws a figure that is
    empty rather than an error that says why. This tool's whole failure mode is
    being silently wrong about how much budget was spent, so the arguments that
    decide what gets counted refuse nonsense up front.
    """
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text}")
    if value <= 0:
        raise argparse.ArgumentTypeError(
            f"must be more than 0 days, got {text}")
    return value


def _command(sub, name):
    """Add one subcommand, wired to its COMMAND_HELP entry."""
    spec = COMMAND_HELP[name]
    return sub.add_parser(
        name, help=spec["summary"], description=spec["description"],
        epilog=spec.get("examples"),
        formatter_class=argparse.RawDescriptionHelpFormatter)


def _subagent_ttl_flags(parser, where, caveat=""):
    """The --subagent-cache-1h / --subagent-cache-5m pair, shared by `install`
    and `on` so the two cannot describe the same setting differently.

    `caveat` is appended to the 1h help and pointed at from the 5m help, so
    `on` can state its scope limits once without printing them twice."""
    see_1h = ". The same caveats as --subagent-cache-1h apply" if caveat else ""
    grp = parser.add_mutually_exclusive_group()
    grp.add_argument("--subagent-cache-1h", action="store_const", const="1h",
                     dest="subagent_ttl",
                     help=f"set subagentPromptCacheTtl to 1h {where}, so a "
                          f"hold longer than 5 minutes may not leave a "
                          f"subagent's prompt cache cold. 1h cache writes "
                          f"bill 2x base input against 1.25x for 5m, so this "
                          f"may or may not pay; test it on your workload. "
                          f"Needs Claude Code v2.1.242+. Default: leave the "
                          f"setting alone{caveat}")
    grp.add_argument("--subagent-cache-5m", action="store_const", const="5m",
                     dest="subagent_ttl",
                     help=f"set subagentPromptCacheTtl to 5m {where}: the "
                          f"cheaper TTL, and likely enough when max_delay "
                          f"keeps every hold under about 4.5 minutes{see_1h}")


def build_parser():
    """The parser, and the subcommand action whose `.choices` maps each command
    name to its own parser.

    Separate from main() so that `help` can print a sibling command's page,
    and so a test can walk every command and check that it has one.
    """
    ap = argparse.ArgumentParser(
        prog="niceclaude", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action=_VersionAction,
                    help="print the installed version and exit")
    sub = ap.add_subparsers(
        dest="cmd", required=True, metavar="<command>", title="commands",
        help="one of the commands below; `niceclaude help <command>` "
             "describes it in full")

    i = _command(sub, "install")
    i.add_argument("--force", action="store_true",
                   help="reset policy.json to the defaults as well. The "
                        "policy is shared, so this resets the rules of EVERY "
                        "account, not only this one; install names the other "
                        "accounts it has recorded. Without this an existing "
                        "policy is kept")
    _subagent_ttl_flags(i, "in Claude Code's user settings.json")
    _command(sub, "uninstall")
    _command(sub, "version")
    pa = _command(sub, "paths")
    pa.add_argument("key", nargs="?", choices=PATHS_KEYS, metavar="KEY",
                    help="print only this one value, bare, on one line: one "
                         "of " + ", ".join(PATHS_KEYS) + ". Default: all "
                         "of them, as JSON")
    w = _command(sub, "watch")
    w.add_argument("--interval", type=int, default=60, metavar="SECONDS",
                   help="seconds between polls (default: %(default)s); each "
                        "poll is one `claude -p /usage` call of about 2s")
    _command(sub, "sample")
    _command(sub, "refresh")
    _command(sub, "check")
    _command(sub, "stop")
    o = _command(sub, "on")
    o.add_argument("path",
                   help="the folder to pace; subfolders inherit the rule "
                        "unless a deeper rule overrides it")
    o.add_argument("--model",
                   help="`detect` (the default for a rule with no model) "
                        "reads each caller's model from its transcript; or "
                        "name the model every session here runs as (opus, "
                        "sonnet, fable ...). It selects the per-model weekly "
                        "bucket. A rule's existing model is kept unless this "
                        "is given")
    o.add_argument("--m0", type=float, metavar="PCT",
                   help="starting allowance, in percent of the window "
                        "(default: the policy's, initially 5). Without it "
                        "the pure diagonal would permit 0%% at 0%% elapsed "
                        "and nothing could ever begin")
    o.add_argument("--m1", type=float, metavar="PCT",
                   help="end-of-window reserve, in percent (default: the "
                        "policy's, initially 8). The line reaches 100 - m1 "
                        "at the window's end, so work comes in under the "
                        "wire rather than exactly on it")
    o.add_argument("--fanout-reserve", type=float, dest="fanout_reserve",
                   metavar="PCT",
                   help="extra reserve demanded of SubagentStart, on top of "
                        "m1 (default 0). Spawning a fan-out commits to far "
                        "more than one more step, so it can be held to a "
                        "higher bar while running agents finish")
    cap = o.add_mutually_exclusive_group()
    cap.add_argument("--max-delay", type=float, dest="max_delay",
                     metavar="SECONDS",
                     help="cap one hold at this many seconds, then proceed "
                          "while still over the line and brake again at the "
                          "next tool call. Keeps a wait shorter than the "
                          "prompt cache TTL, so the next turn is not re-read "
                          "from cold. Default: no cap, hold until the line "
                          "catches up")
    cap.add_argument("--no-max-delay", action="store_true", dest="no_max_delay",
                     help="remove the cap: hold until the line catches up. "
                          "Writes an explicit null, so it also overrides a "
                          "cap set in the policy's defaults")
    o.add_argument("--band", type=float, metavar="PCT",
                   help="put a second line this many percent below the pace "
                        "line, and end a hold there rather than at the line "
                        "itself (default: the policy's, initially 7). At 0 a "
                        "hold ends with under one quantum of headroom and "
                        "the next 1%% tick brakes again; a band means one "
                        "hold buys a band's worth of running. It costs its "
                        "width in hold time -- the weekly line rises "
                        "~0.52%%/h -- so a band much past 20 implies a hold "
                        "past the hook's registered timeout")
    thr = o.add_mutually_exclusive_group()
    thr.add_argument("--band-delay", type=float, dest="band_delay",
                     metavar="SECONDS",
                     help="hold this long per tool call while inside the "
                          "band, making it a lower gear instead of a free "
                          "run. Taken while still under the pace line, so it "
                          "gives up no ceiling. Default: the policy's, "
                          "initially 180 (3 minutes)")
    thr.add_argument("--no-band-delay", action="store_true",
                     dest="no_band_delay",
                     help="run the band at full speed: release hysteresis "
                          "only, no lower gear. Writes an explicit null, so "
                          "it also overrides a band_delay set in the "
                          "policy's defaults")
    blind = o.add_mutually_exclusive_group()
    blind.add_argument("--blind-delay", type=float, dest="blind_delay",
                       metavar="SECONDS",
                       help="end a hold that cannot see -- no usable usage "
                            "reading, or none that gives a release time -- "
                            "after this many seconds, and let the call "
                            "through; the next tool call looks again. 0 "
                            "never holds blind. Default: the policy's, "
                            "initially 240 (4 minutes), under the prompt "
                            "cache's 5-minute TTL")
    blind.add_argument("--no-blind-delay", action="store_true",
                       dest="no_blind_delay",
                       help="hold a blind call until a usable reading "
                            "appears (only max_delay, if set, or the "
                            "harness timeout then ends it). Writes an "
                            "explicit null, so it also overrides a "
                            "blind_delay set in the policy's defaults")
    o.add_argument("--enforce", metavar="WINDOWS",
                   help="comma-separated windows to pace against: session "
                        "(the 5h window), week (the shared weekly window), "
                        "model (the per-model weekly window). Default: all "
                        "three. `status` prices the ignored ones too")
    _subagent_ttl_flags(
        o, "in PATH/.claude/settings.local.json",
        ". Unlike the pacing rule it does not cover the subtree: it reaches "
        "sessions started in PATH (and, outside Windows, the whole "
        "repository when PATH is its root; inside a repository the root's "
        "settings.local.json wins). Use `install --subagent-cache-*` for "
        "every folder. If git does not ignore the file, add it to "
        ".gitignore: Claude Code adds its own exclude only the first time "
        "it writes the file itself")
    f = _command(sub, "off")
    f.add_argument("path",
                   help="the folder to stop pacing; subfolders follow unless "
                        "a deeper rule overrides it")
    g = _command(sub, "global")
    g.add_argument("state", choices=["on", "off", "reserve-only"],
                   help="off suspends pacing and the reserve for this "
                        "account; reserve-only suspends pacing and keeps the "
                        "reserve; on restores both, and clears the shared "
                        "switch")
    rv = _command(sub, "reserve")
    rv.add_argument("percent", nargs="?", metavar="PERCENT",
                    help=f"the reserve, 0 to {RESERVE_MAX}: any window at "
                         f">= 100 - PERCENT %% used holds until it resets. "
                         f"0 turns it off. With none, print it")
    for side in ("off", "on"):
        ov = _command(sub, f"override-{side}")
        ov.add_argument("windows", nargs="?", metavar="WINDOWS",
                        help=f"comma-separated windows to force {side} in "
                             f"every paced folder: session, week, model, as "
                             f"for --enforce. Replaces the forced-{side} set; "
                             f"a window named here leaves the other set. "
                             f"`clear` empties the set. With none, print the "
                             f"override")
        _command(sub, f"override-{side}-clear")
    s = _command(sub, "status")
    s.add_argument("path", nargs="?", default=os.getcwd(),
                   help="the folder to explain (default: the current "
                        "directory)")
    _command(sub, "list")
    bn = _command(sub, "burn")
    bn.add_argument("--bin-minutes", type=int, default=BIN_MINUTES,
                    metavar="MINUTES",
                    help="width of the smoothing bin (default: %(default)s)")
    pl = _command(sub, "plot")
    pl.add_argument("-o", "--out", default=None, metavar="FILE",
                    help="exact path to write (overrides --dir)")
    pl.add_argument("--dir", default=None, metavar="DIR", dest="outdir",
                    help="directory to write niceclaude-usage.png into "
                         "(default: this account's data directory; "
                         "--dir . for the current folder)")
    pl.add_argument("--days", type=positive_days, default=None, metavar="DAYS",
                    help="plot only the last DAYS days of the log, counted "
                         "back from the newest sample rather than from now "
                         "(default: the whole log). Fractions are allowed: "
                         "--days 0.5 is the last twelve hours")
    pl.add_argument("--m0", type=float, default=None, metavar="PCT",
                    help="m0 of the line to draw (default: the m0 in force "
                         "for the current folder). Drawing only; the policy "
                         "is unchanged")
    pl.add_argument("--m1", type=float, default=None, metavar="PCT",
                    help="m1 of the line to draw (default: the m1 in force "
                         "for the current folder). Drawing only; the policy "
                         "is unchanged")
    pl.add_argument("--band", type=float, default=None, metavar="PCT",
                    help="draw the throttle line this far under the brake "
                         "line, and shade between them (default: the band in "
                         "force for the current folder, which is 0 -- the "
                         "brake line alone -- unless one is configured). "
                         "Drawing only; the policy is unchanged")
    h = _command(sub, "help")
    which = h.add_argument("command", nargs="?", metavar="command",
                           help="the command to describe; with none, print "
                                "the overview")
    # Validated against the finished list, so a typo is rejected with the
    # valid names rather than raising KeyError below. Includes `help` itself.
    which.choices = list(sub.choices)
    return ap, sub


def cmd_help(ap, sub, name):
    """`niceclaude help [command]`: the overview, or one command's full page.

    Prints exactly what `niceclaude <command> --help` prints, from the same
    parser object, so the two ways in cannot drift apart.
    """
    (ap if name is None else sub.choices[name]).print_help()
    return 0


def main(argv=None):
    ap, sub = build_parser()
    a = ap.parse_args(argv)
    if a.cmd == "help":
        return cmd_help(ap, sub, a.command)
    if a.cmd == "install":
        return cmd_install(a.force, a.subagent_ttl)
    if a.cmd == "uninstall":
        return cmd_uninstall()
    if a.cmd == "version":
        return cmd_version()
    if a.cmd == "paths":
        return cmd_paths(a.key)
    if a.cmd == "watch":
        return cmd_watch(a.interval)
    if a.cmd == "sample":
        rec = sample_once()
        append_log(rec)
        print(json.dumps({k: v for k, v in rec.items() if k != "raw"}, indent=2))
        return 0 if rec["parse_ok"] else 1
    if a.cmd == "refresh":
        rec = sample_once()
        append_log(rec)
        if rec["exit_code"] == 0 and rec["buckets"]:
            publish_state(rec)
            return 0
        return 1
    if a.cmd == "check":
        return cmd_check()
    if a.cmd == "stop":
        return cmd_stop()
    if a.cmd == "on":
        return cmd_on(a.path, a.model, a.m0, a.m1, a.fanout_reserve, a.enforce,
                      a.max_delay, a.no_max_delay, a.band, a.band_delay,
                      a.no_band_delay, a.subagent_ttl, a.blind_delay,
                      a.no_blind_delay)
    if a.cmd == "off":
        return cmd_off(a.path)
    if a.cmd == "global":
        return cmd_global(a.state)
    if a.cmd == "reserve":
        return cmd_reserve(a.percent)
    if a.cmd in ("override-off", "override-on"):
        return cmd_override(a.cmd[len("override-"):], a.windows)
    if a.cmd in ("override-off-clear", "override-on-clear"):
        return cmd_override(a.cmd[len("override-"):-len("-clear")], "clear")
    if a.cmd == "status":
        return cmd_status(a.path)
    if a.cmd == "list":
        return cmd_list()
    if a.cmd == "burn":
        return cmd_burn(a.bin_minutes)
    if a.cmd == "plot":
        return cmd_plot(a.out, a.outdir, a.days, a.m0, a.m1, a.band)
    return 1


if __name__ == "__main__":
    sys.exit(main())
