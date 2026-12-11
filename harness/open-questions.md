# Open questions

The live edge of the work. Read this first when resuming.

Status as of the end of the first development weekend: the **mechanism** is
thoroughly proven, the **policy** is not. See §1 and §8 — those are the two that
matter.

---

## 1. ~~Windows is unverified — the deployment blocker~~ — RESOLVED

**Resolved:** `windows-results.md` records the first Windows run. The hook is
invoked synchronously and blocks, so the freeze works. The three Windows-only
bugs it found are fixed, with regression tests. Windows has since been the
main development and daily-use platform. The original entry follows.

The code is platform-neutral (`%LOCALAPPDATA%`/`%APPDATA%`, `normcase`+`normpath`
paths, `ctypes` liveness, `taskkill`, quoting for spaced hook paths) but **not one
line has executed on Windows.**

**→ `harness/windows-handoff.md` is a complete, self-contained brief for an agent
on a Windows machine.** It has the version banner to capture, nine numbered
checks with expected outcomes, and a list of known non-issues not to chase. The
critical one is check 4: whether Claude Code invokes the hook synchronously and
blocks on it, which is the entire freeze mechanism and is not documented
behaviour.

Results go in `harness/windows-results.md`.

---

## 2. The over-limit rendering — mostly answered from source, narrow residual

Reading the renderer out of the binary (`platform-findings.md` §11) settled the
substance of this:

- **There is no over-limit branch.** At the limit it emits `100% used` in exactly
  the same format.
- **It cannot hang on rate limits** — a pure formatter over an already-fetched
  status payload, with no inference call on the path.

What genuinely remains unknown is narrow:

- Do the `extra_usage` or `seven_day_opus` buckets appear when an account is over
  or on overage billing? Both exist in the schema; neither has been observed
  rendered.
- Does the overage preamble appear as expected? It is allow-listed already, but
  only against a hand-written fixture.

**Cheapest closer:** have someone whose account is already over run the capture
in `platform-findings.md` §13 and send back the file. Costs them nothing —
`/usage` consumes no tokens. Ask them to glance at it first: the advisory block
can name internal skills, plugins and MCP servers.

---

## 3. Burn rate — measured once, needs a longer baseline

`niceclaude burn` answers this. First reading, over 4h of heavy interactive Opus
work:

| Bucket | Average (idle incl.) | Busy p90 | Line rises | Duty cycle |
|---|---|---|---|---|
| `session` | 12.0 %/h | 24.0 %/h | 20.0 %/h | **83%** |
| `week:all models` | 1.41 %/h | 4.0 %/h | 0.60 %/h | **15%** |

**The asymmetry is the finding.** The 5-hour line rises at 20 %/h and nearly
keeps pace with heavy consumption, so it barely binds. The weekly line rises at
0.60 %/h and is the real governor. Tuning session margins is close to pointless;
weekly margins are what matter.

At this intensity a paced agent works ~9 minutes per hour, so a two-day absence
yields roughly 7 hours of real work. That answers "is this worth running" —
yes — but from a 4-hour sample of one workload. Re-run after a few days of
genuine background use.

**Update 2026-10-05: re-run over the long history.** `niceclaude burn`,
35,599 samples, 15-minute bins, median sampling interval 60 s (so the
daemon's continuous baseline, not activity-driven):

| Bucket | Average (idle incl.) | Busy p90 | Line rises | Duty cycle |
|---|---|---|---|---|
| `session` | 2.58 %/h | 32.0 %/h | 20.0 %/h | 62% |
| `week:Fable` | 0.59 %/h | 12.0 %/h | 0.60 %/h | **5%** |
| `week:all models` | 0.49 %/h | 8.0 %/h | 0.60 %/h | **7%** |

- **The weekly lines are still the governors over time.** Their duty cycles
  are 5–7%, against 62% for the session line. `week:Fable` averages
  0.59 %/h against a line rising at 0.60 %/h, so across 1,592 hours,
  consumption ran almost exactly on the pace line. That is what a pacer
  holding it should produce.
- **The session line does most of the *braking*.** In the live `hook.log`
  (§8) it was the first hot bucket in 335 of 470 brakes, and `week:Fable`
  in 127. Busy work runs at a p90 of 32 %/h against a line rising at
  20 %/h, so bursts cross it often. Those holds are cheap: the line
  catches up fast.
- Both readings stand. "Tuning session margins is close to pointless" was
  too strong: they decide how often work is interrupted. The weekly margins
  decide how much work happens. One caveat on the brake count:
  `solidstate` runs `m1=0.5` and enforces only `session` and `week`, which
  tilts it towards `session`.
- The run reported `corrupt JSON at log line 35049`; see §14.

---

## 4. ~~Multi-hour freezes~~ — RESOLVED

A real `claude -p` process was held **10811 seconds (3h)** against an unreachable
pace line, released cleanly, and its tool call then completed with `rc=0`. Full
log in `harness/freeze-validation.md`. Combined with the earlier 120s and 700s
runs at `timeout: 21600`, there is no evidence of any ceiling.

---

## 5. `m0` and `m1` defaults are guesses

5 and 8. Structurally sound (`m0` must exceed 0 or nothing starts; `m1` must
exceed the 1% quantization error) but the specific values have never been tested
against a real workload — see §8, which is why. Both are per-folder overridable,
as is `fanout_reserve` and `chunk`.

The burn-rate asymmetry in §3 suggests effort should go into the weekly margins;
the session ones barely affect behaviour.

**Update 2026-10-05:** §8 now has real brakes, and the session line produced
most of them (335 of 470), so the session margins do affect behaviour. The
folders in use tune their own margins (`solidstate`: `m0=20`, `m1=0.5`), and
none has run the defaults long enough to judge 5 and 8 themselves. The
defaults remain unvalidated.

---

## 6. Not yet built

Done since first draft: plotting (`niceclaude plot`), burn-rate analysis
(`niceclaude burn`), daemon supervision (`deploy/`), the fan-out gate
(`--fanout-reserve`), and the pidfile/`stop` lifecycle.

Since done as well (checked 2026-10-05): `plot.py` has tests
(`tests/test_plot.py`), CI runs the suite on push
(`.github/workflows/tests.yml`), and the repo has a git remote and a
`LICENSE`. A PyPI publishing workflow exists (`publish.yml`, `RELEASING.md`).
Whether a release has been made is not recorded here.

Still missing:

- `UserPromptSubmit` and `Stop` hooks remain unused. Genuinely optional.

---

## 7. Behaviour after a long freeze is unexamined

An agent resuming after hours holds a plan formed before the gap — files may have
changed, branches moved, the world turned. Nothing has been thought about here at
all. Possibly out of scope; possibly the most interesting remaining problem for
genuinely unattended multi-day runs.

**Deferred by the user, 2026-10-09:** "might have value, but I am not
interested in it currently." Do not propose it unprompted. The sketch, for
when it is picked up:
- §8's data says it is real. Holds released by `line-caught-up` have a
  median of 37 min, a p90 of 2.2 h and a maximum of 44 h.
- The cheapest form leaves holds as they are. When a hold longer than some
  threshold (say 15 min) releases, the hook's `PreToolUse` output tells the
  model how long it was paused, and that files, branches and processes may
  have changed.
- Phase 0 would check that this output actually reaches the model.
- The open cost question is whether the re-checking it prompts spends more
  tokens than it saves.

---

## 8. ~~The pace line has never braked anything in anger~~ — RESOLVED by real use

**Resolved 2026-10-05, from the live `hook.log`** (2026-08-17 to 2026-10-05,
Windows, default account). It is now real use, not forced policies. Paced
folders: this repo, `solidstate` and `solidstate2`, each with its own margins
and band.

| Hold ended by | Count | Median | p90 | Max | Total |
|---|---|---|---|---|---|
| `band-release` (one band_delay) | 2,102 | 120 s | 240 s | 253 s | 89 h |
| `line-caught-up` | 248 | 37 min | 2.2 h | 44 h | 391 h |
| `max_delay-release` | 211 | 240 s | 240 s | 246 s | 12 h |
| `unpaced` (kill switch or policy edit) | 10 | 11 min | 48 h | 48 h | 97 h |

- 2,604 holds started: 470 `brake` lines (8 of them escalations from a
  throttle) and 2,170 `throttle`. Only 4 lines mention `BLIND`.
- 2,572 releases leave about 32 holds (1.2%) with no `release`. The log
  cannot say whether the harness killed them at the hook timeout, the
  session was closed while frozen, or they are still running. The user has
  accepted this rather than chase it (2026-10-09): the hook's timeout was 48
  hours, and an agent let go after a 48-hour hold does little harm. Revisited
  2026-11-01: three of them were 48h kills of weekly holds, so the timeout is
  now 8 days (`_shared.HOOK_TIMEOUT`), out of reach of any real hold.
- First token of each `brake` reason, i.e. the first hot bucket: `session`
  335, `week:Fable` 127, `week:all models` 3, and 5 others (blind or no
  buckets). In this use the 5-hour line did most of the braking. See §3.
- Nearly all of this is from September onwards: 5 holds in August, 2,283
  in September, 352 so far in October.

So the line governs real work, and holds end by every route the design
provides. What this does not show is §8's other question: whether a paced
agent's work stays *useful* across its holds. Nothing here measures that,
and §7 is the part of it that is unexamined.

The original entry follows.

**The most important caveat in this file.** Every brake ever observed was forced
with an artificial policy (`m0=0, m1=99`) to make the line unreachable.

The *mechanism* is proven from many angles: 3-hour freezes, subagent trees
freezing as a unit, the kill switch, blind/degraded handling, a 20ms hot path,
policy changes reaching a running agent.

The *policy* is untested. Across 3855 samples over 65 hours, **zero** samples
were above the line — utilization never came within 12 points of it, because the
machine was idle 87% of the time (`niceclaude plot`). So the pace line has never
actually had to govern anything.

Consequences:

- `m0`/`m1` are unvalidated in practice (§5).
- Whether a paced agent produces *useful* work or just stalls awkwardly is
  unknown. The 15% duty cycle in §3 is arithmetic, not observation.
- The graph's reassuring "0.0% above the line" is **weak evidence**, not strong.
  It says the line was never tested, not that the tool holds it.

**What would close this:** one genuinely busy background run — a real task, real
margins (`m0=5, m1=8`), enough work to push weekly utilization up to the line —
and then inspect `hook.log` for brake/release cycles and `niceclaude plot` for
the curve tracking the diagonal. Until that exists, treat the tool as
mechanically sound and behaviourally unproven.

---

## 9. ~~Detect the model per call, not per folder~~ — RESOLVED

Built 2026-10-05 in 1711dfd as `--model detect`, to the plan in
`model-detection-plan.md`; the decisions are `design-decisions.md` §20. The
hook reads each caller's model from its own transcript (`detect_model`,
`model_family` in `hook.py`), so an Opus organizer and its Fable subagents
answer to different lines. The open points below were settled there: no
precedence rule, since `detect` is a value of `--model` (D1); `SubagentStart`
is not detected, and the subagent's first tool call is (D2); ids map to
families through `model_family`; the read is bounded at 8 MiB (D6); and
`hook.log` carries a `model=` tag (D7). Tests are in
`tests/test_model_detection.py`. The original entry, and the proof of concept,
follow.

Filed 2026-10-02 at the user's request, to be built later; it is not part of
issue #1.

**Planned 2026-10-05:** `model-detection-plan.md`. Phase 0 is done and
recorded in `platform-findings.md` §16.

**The problem.** A folder declares its model (`--model`), and the `model`
window is checked against that. A session that runs on one model but spawns
subagents on another, for example Opus with Fable subagents, gets paced on
the declared model's per-model weekly bucket for every call. Once the Fable
bucket is used up, every call starts lagging, the Opus ones included, or the
other way round, depending on what was declared.

**The idea.** The hook payload already says who is calling. `transcript_path`
and `session_id` are always there, and `agent_id` is there when the caller is
a subagent. The model is the `message.model` of the last `type == "assistant"`
record in the caller's transcript:

- main agent: `transcript_path`
- subagent: `<dirname(transcript_path)>/<session_id>/subagents/agent-<agent_id>.jsonl`,
  and if that is missing, search under `dirname(transcript_path)` for
  `agent-<agent_id>.jsonl`

The user's working proof of concept, verbatim (2026-10-02). This is the
approach to port, not a question of whether it can be done. Write it in pure
Python for portability, without `jq` or `tac`.

```bash
#!/usr/bin/env bash
# resolve-model.sh — prints the model for whoever triggered this hook
input=$(cat)
main=$(jq -r '.transcript_path' <<<"$input")
sid=$(jq -r '.session_id' <<<"$input")
aid=$(jq -r '.agent_id // empty' <<<"$input")

last_model() { tac "$1" 2>/dev/null | jq -r 'select(.type=="assistant") | .message.model // empty' | head -n1; }

if [[ -n "$aid" ]]; then
  t="$(dirname "$main")/$sid/subagents/agent-$aid.jsonl"
  [[ -f "$t" ]] || t=$(find "$(dirname "$main")" -name "agent-$aid.jsonl" 2>/dev/null | head -n1)
  model=$(last_model "$t")
else
  model=$(last_model "$main")
fi
echo "${model:-unknown}"
```

It reads the transcript backwards (`tac`) and stops at the first assistant
record. In Python, seek to the end and read blocks backwards until a
parseable assistant line turns up, so the hot path never reads a whole
transcript.

**Open points for when it is built:**

- Precedence. A declared folder model is either an override or a fallback
  for when detection fails (no assistant record yet, as on the first call of
  a fresh subagent, or a missing file). The likely answer is: detected wins,
  declared is the fallback, and `unknown` falls back to `week` alone.
- On the first call, a subagent's transcript may hold no assistant record
  yet. Check what `SubagentStart` and the first `PreToolUse` actually see
  (phase-0 style, measure it before relying on it).
- Mapping `message.model` (e.g. `claude-fable-5-1`) onto the bucket's display
  name: `model_matches` already does a word match, so check it against real
  ids.
- Cost: one backwards read per hook call, against the ~20ms budget.
- `hook.log` should record the detected model, so a hold can be explained.

---

## 10. D10 is needed: the subprocess env scrub hides the config dir from hooks — OPEN

Filed 2026-10-02 as a TODO to run Phase 0 Procedure B of
`per-account-state-plan.md` on a machine with two logins. Ran 2026-10-30 on
Claude Code 2.1.314, Linux, against a second login (`platform-findings.md`
§15; plan review log, X3).

**What it found:**

1. `CLAUDE_CONFIG_DIR=<dir>`: the hook sees the value verbatim, in the parent
   and in the subagent. `.claude.json` is written at `<dir>/.claude.json`, and
   `~/.claude.json` is untouched.
2. `CLAUDE_CONFIG_DIR=<dir>` plus `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`: the
   hook does **not** see it, in any event. The session still runs on the
   second login, and `transcript_path` still lies under `<dir>/projects`.
3. `claude --config-dir`: not run. `claude --help` does not list the flag in
   2.1.314.

**What it means:** under the scrub, a second account's hooks are keyed as the
default account. They pace against its snapshot and log to its `hook.log`.
The plan's D10 payload fallback, which derives the config dir from
`transcript_path`, would recover the right key in every event observed. The
usual setups, the shell aliases and `install`, do not set the scrub, so they
are unaffected.

**What to do:** decide whether to build D10. It is a code change: the payload
fallback, `CONFIG_DIR_OVERRIDE` and the tests, as D10 and the plan's Phase 2 notes describe.
Then drop the `ASSUMPTION (Phase 0, unverified)` comment at
`_shared.ACCOUNT_KEY`. Until then, the scrub case is a known gap.

Still worth checking on a Mac with two accounts: `config_key` assumes that a
config dir resolving to `~/.claude` (through a symlink, say) is the default
login. On macOS the keychain entry may be keyed on the directory's spelling, so
it could be the same dir but not the same login.

---

## 11. ~~Sighting: `write_atomic` leaks `state.json.tmp.<pid>` on Windows~~ — FIXED

Fixed 2026-10-05. The cause was confirmed by reproduction: with a reader
holding `state.json` open in another process, `os.replace` raises
`PermissionError [WinError 5]`. The fix is in `cli.write_atomic`: `_replace`
retries for up to `REPLACE_RETRY_SECONDS`, a failed write removes its temp
file, and `publish_state` calls `_sweep_stale_tmps`, which removes
`state.json.tmp.<digits>` files older than `STALE_TMP_SECONDS` (10 minutes).
It goes by age rather than pid liveness, because a shared data dir can hold
another container's or host's pids, and it runs for state.json only, never in
Claude's settings dir. In
addition, `_watch_loop` survives a failed publish. Tests are in
`tests/test_write_atomic.py`. The original sighting follows.

Filed 2026-10-03. Not fixed, and not part of issue #1.

The live data dir (`%LOCALAPPDATA%\niceclaude`) held 39 stray
`state.json.tmp.<pid>` files, dated 2026-09-30 to 2026-10-02. That is
roughly one an hour of refreshing.

**Likely cause, unverified:** `cli.write_atomic` writes `<path>.tmp.<pid>` and
then calls `os.replace`. On Windows, `os.replace` raises `PermissionError`
while another process holds the target open, for example a hook reading
`state.json` at that moment. Nothing removes the temp file on that path, so
it is left behind, and that publish is lost: the snapshot stays one sample
older. On POSIX a rename over an open file succeeds, so this is Windows-only.

**To check:** whether the exception reaches `refresh`/`watch` and what they
log, and how often it happens.

**Likely fix:** retry `os.replace` briefly on `PermissionError`, then remove
the temp file in a `finally` if it still exists. One leftover temp file per
pid would also be enough for a later run to clean up.

---

## 12. ~~Sighting: a declared model with no bucket, enforcing only `model`, brakes blind forever~~ — FIXED

**Fixed 2026-10-05**, at the user's request, the same way as D9 in
`model-detection-plan.md`. With `model` the only window enforced, `decide`
now lets a call that matches no per-model row run free, under any declared
model, and not only under `detect`. Tests:
`test_declared_enforcing_only_model_*` in `tests/test_model_detection.py`.
The original entry follows.

Filed 2026-10-05, found in the Phase 1 review of model detection.
It predates `detect` and does not depend on it.

A rule such as `{"model": "opus", "enforce": ["model"]}` names a model that
has no per-model bucket (no `week:Opus` exists). `decide`'s enforced set is
then empty, so every call takes the hard "no usable buckets in snapshot"
blind brake. Under the default `max_delay` (none) that hold is uncapped and
runs to the harness timeout. The `detect` form of the same case is fixed in
`decide`. Under `detect` with only `model` enforced, a caller with no
matching row runs free (`model-detection-plan.md` D9). At the time of
filing, the declared form was not fixed.

---

## 13. ~~Sighting: stale test counts and "not yet built" items in the docs~~ — FIXED

**Fixed 2026-10-05.** As suggested below, the test counts were removed from
`README.md` *Tests* and `test-matrix.md`, not updated, so they cannot drift
again. §6 now records what has been built since, and §1 is marked resolved.
The original entry follows.

Filed 2026-10-05, seen while writing model detection's Phase 2 paperwork.
Not fixed, since it is unrelated to that work. The suite now has 735 tests,
but `README.md` *Tests* says 388, `test-matrix.md` *Automated first* says 52,
and §6 above says "Running the 52 tests". §6 also lists "No CI" and "No git
remote, no LICENSE", while the repo now has a git remote (`origin`),
`LICENSE`, and `.github/workflows/tests.yml`. A count that drifts this
easily may be better left out than kept in step.

---

## 14. Sighting: a stray fragment in `usage.jsonl` — CONTAINED

**Contained 2026-10-05, by the user's choice: hold the invariant, do not
lock.** Locking appends across Windows, POSIX and containers is far harder
than the problem deserves. Instead, a bad line costs that line and nothing
else. The hook never reads `usage.jsonl`, since it paces from the atomically
replaced `state.json`, so pacing was never at risk. `load_log`, the one
reader (`check`, `burn`, `plot`), had two gaps, both now closed:

- A fragment splitting a multi-byte character, such as `/usage`'s middle
  dot, raised `UnicodeDecodeError` out of the read and lost the whole log.
  The log is now decoded with `errors="replace"`.
- A fragment that is itself valid JSON (`true`, a number) was returned as a
  record, and `burn` would raise on `rec["exit_code"]`. Non-objects are now
  skipped.

Pinned by `tests/test_log_corruption.py`. Seven of its eight tests fail
against the old reader. The fragments themselves will keep appearing; that
is accepted. The original entry follows.

Filed 2026-10-05, seen when `niceclaude burn` reported `corrupt JSON at log
line 35049` in the live default account's `usage.jsonl`.

- Line 35049 is 8 bytes: `: true}`.
- Line 35048, before it, is a complete record (2026-10-02T20:12:37Z, 2,549
  bytes) that parses and ends `"parse_ok": true}`. So the fragment repeats
  the last bytes of a record that is itself intact.
- Line 35050 is a normal record, three minutes later.

It is harmless as it stands, because `load_log` skips the line and says so.
The likely cause is two appends to `usage.jsonl` colliding, from the daemon
and an on-demand refresh by the hook. If so, a worse collision could tear a
real record, not just repeat a tail. Worth checking how `append_log` writes
(one `write` of the whole line, or several; with what open mode) and
whether Windows append is atomic for that size.

---

## 15. Sighting: `coerce_num` reads a JSON boolean as a number — OPEN

Filed 2026-10-10, seen while writing `tests/test_blind_delay.py`.

`_shared.coerce_num` falls back on anything `float()` rejects, but `float()`
accepts a bool: `true` becomes 1.0 and `false` 0.0. So a hand-edited
`"max_delay": true` (someone reading it as "on") caps every hold at one
second, `"band_delay": false` turns the lower gear off, and `"m0": false`
draws the line with no grubstake — each one silently, where the docstring
promises garbage falls back to the default. Every knob read through
`coerce_num` or `off_or_num` is affected, `blind_delay` included.

Not fixed in the blind-delay work, being outside its scope. The likely fix is
an `isinstance(value, bool)` check before the `float()` in `coerce_num`, with
a test per knob; worth checking first that nothing writes a bool on purpose.

---

## 16. Sighting: `status` reads `band_delay` and `chunk` raw — OPEN

Filed 2026-10-10, seen while fixing the same problem for `max_delay` in the
blind-delay work. `cmd_status` reads `band_delay` and `chunk` with
`entry.get(...)` rather than resolving them the way `hook.decide` does
(`off_or_num` or `coerce_num`, with `band_delay <= 0` read as unset). So a
quoted value the hook coerces happily, `"band_delay": "30"`, crashes `status`
with a TypeError: in `human_delta`, or in `min()` against `max_delay`. And a
`band_delay` of 0, which the hook treats as no throttle, is printed as `0s per
tool call`. `max_delay` and `blind_delay` are now resolved as the hook does;
these two are not, being outside that work's scope.

---

## 17. Sighting: two stale cross-references in the harness docs — OPEN

Filed 2026-10-11, seen while writing the blind-delay docs. `test-matrix.md`'s
*Daemon lifecycle* section points to `design-decisions.md` §13 for "do not
manage it by process name", but that section is §14 (§13 is *Pure Python,
stdlib only*). And `harness/README.md`'s "Read these in order" table lists
every plan but `per-account-state-plan.md`, which decision 19 and the same
README's *State on disk* section both cite. Neither is wrong about behaviour;
both send a reader to the wrong place, or to nowhere.

---

## 18. Sighting: `plot.render`'s idle-span shading is zero-width — OPEN

Filed 2026-10-23, seen while routing void readings out of `_pace` in the
expired-window work. The per-sample loop in `render` means to shade the spans
where no window was running -- the comment above it says "shading those spans
says 'nothing to adhere to' rather than leaving a gap that reads as missing
data" -- but the shading never appears.

`run.append(...)` runs inside `if active:`, before the transition checks below
it. So at the inactive-to-active edge the guard `prev_active is False and
active` fires with `run` already non-empty, `xs[0] if not run else x` always
evaluates to `x`, and the call is `ax.axvspan(x, x, ...)`: zero width. The
`xs[0]` arm is unreachable, and in any case would only ever shade from the
segment's first sample rather than from the start of the inactive run. The
very first sample of a segment is not shaded either, since `prev_active` is
None there and neither branch fires.

Nothing is wrong with the arithmetic: `idle` is still counted correctly, so
the "N% of the log had no window running" note and the summary line are
right. Only the visual cue is missing, which is why it went unnoticed -- a
reader sees a gap and reads it as missing data, exactly what the shading was
added to prevent.

Not fixed in the expired-window work, being outside its scope, and it wants a
change of its own: the fix is to track where the inactive run began rather
than to patch the span's left edge. Worth doing soon, because that work routes
MORE samples into the idle path than before -- a sample whose reset clause
lags its own `ts_epoch` by more than `RESET_JITTER` now returns None from
`_pace` where it previously drew an extrapolated line.

---

## 19. ~~Sighting: `plot` prints the path it was given, not the resolved absolute path~~ — FIXED

**Fixed 2026-10-23.** `render` prints `os.path.abspath(out_path)`. `abspath`
rather than `realpath`: this is the path the user asked for, made usable, and
resolving symlinks would hand back somewhere they never named. Pinned by
`test_the_written_path_is_printed_absolute`, which renders to a relative name
from a chdir'd temp directory and asserts the printed string is absolute, ends
in that name, and exists -- an absolute path built from the wrong base would
satisfy the first check and still send a reader nowhere. The original entry
follows.

Filed 2026-10-23, from the author. `niceclaude plot` prints `wrote
<out_path>` with the path exactly as given, and the default is the bare
relative `niceclaude-usage.png`. A terminal that linkifies
paths cannot offer a click, and a reader who ran it from a different
directory has to go looking.

Print the full absolute path to the written file. The cost is one line and it
wants no design: the only judgement is to print the resolved absolute path
rather than the argument as given, since the argument is routinely relative
and the whole point is that the string be clickable.

---

## 20. ~~A latch earned on the 5h line is discharged against the WEEKLY throttle~~ — FIXED

**Fixed 2026-10-26 in `f93bdcd`**, documented in `2c23889`. `hard` became
`latched`, a set of bucket keys, so a descent is discharged against the bucket
that earned it: `due` is the latched subset of `banded`, and the running-down
branch aims at `max(h[2] for h in due)`. The measured case goes from a 0.9h
brake becoming ~9h to staying 0.9h. Decisions and the re-arming cycle are in
`per-bucket-latch-plan.md`; `design-decisions.md` §24 is the record.

**Still open, as parts B and C of that plan:** publishing the latch so
`status` can show which windows are descending, and a CLI verb to clear one
(the author's case: dropping a day-long weekly descent to band-delay pacing
while they are at the machine and want to talk to the model before leaving).
The original entry follows.

Filed 2026-10-23, from the author, who describes it as a cycle that yields
"a single step every day or so and only an expensive one".

`hard` -- the running-down latch -- is one boolean for the whole verdict, not
one per bucket. `hook.run` latches it, on any hold that is neither soft nor
blind (`if not soft and not d.get("blind"): hard = True`); `decide` is
stateless and only ever CONSUMES it. The `banded and supported` branch in
`decide` then discharges it against `max(h[2] for h in banded)`, which is
whichever banded bucket wakes LAST. So a latch earned by
crossing the 5-hour brake line is run down to the WEEKLY throttle line
whenever the weekly bucket happens to be in its band. Measured, session free
at 3% and the week merely inside its band at 35%:

```
hard=False  hold='soft'  wake=0.40d   week:all models 35% in band (line 38.1%, throttle 31.1%)
hard=True   hold='hard'  wake=0.40d   ... [running down]
```

Without the latch that is a `soft` hold -- one `band_delay`, three minutes.
With it, a hard hold aimed days out. `max_delay` is off by default and the
hold is not blind, so neither of the two escapes applies.

**The cycle.** The 5-hour window starts at first activity, so it does not
begin until the first step after a sleep. That step is expensive -- the
prompt cache has gone cold over a multi-day hold -- and a single expensive
step is enough to push the weekly bucket into its band, which re-latches and
sleeps for days again. The 5-hour window then expires unused while the hold
runs. Net effect: roughly one step per cycle, and reliably the most expensive
kind.

**What the author wants:** the descent to the throttle line should be
independent per window type. Hitting the top of the 5-hour band should be
discharged against the 5-hour throttle line, not the weekly one.

Not a bug in the band's own logic -- a descent from over the line IS owed,
and the comment at the `banded and supported` branch argues correctly for it
within a single bucket. The defect is that the latch and its release target
are both global where the lines are per-bucket. A fix likely makes `hard` a
set of latched bucket keys and solves each descent against its own bucket,
which also removes the need for `supported` to scan every banded entry.

Adjacent to the expired-window work (`expired-window-plan.md`) but not
touched by it: that change stops a rolled window from extrapolating, which
makes the expired 5-hour window in this cycle honest, but does nothing about
the cross-bucket coupling.

---

## 21. ~~Sighting: `status` still raises on a corrupt `window_seconds`~~ — FIXED

**Fixed 2026-10-26.** `cmd_status`'s floor-branch tail now type-tests both
clause fields before comparing, the same guard `bucket_pace` uses (E13), so
`status` survives the snapshot it exists to diagnose. Pinned by
`test_status_survives_a_corrupt_clause_field`, parametrized over a quoted
`window_seconds` AND a quoted `resets_epoch` -- the first version tested only
the first field, and mutating the other half of the guard away left the whole
suite passing. The original entry follows.


Filed 2026-10-23, found while demonstrating the Phase 2 docs for
`expired-window-plan.md`. E13 closed the fail-open hazard in the HOT PATH:
`bucket_pace` now type-tests both clause fields before any arithmetic, so a
quoted `"18000"` in `state.json` takes the m0 floor shape instead of raising
into `hook.main`'s catch-all. `cmd_status` is the one consumer that still
raises on exactly that input.

The floor-branch tail that computes when a not-yet-begun window starts reads
`if b.get("resets_epoch") is not None and span_s and span_s > 0:`, and
`span_s > 0` is `str > int`. Reproduced end-to-end:

```
snapshot age:   0s
--> status RAISES TypeError: '>' not supported between instances of 'str' and 'int'
```

`niceclaude status` dies mid-table -- after the rule block, before any bucket
row -- so the one command you would reach for to diagnose a corrupt snapshot
is the one that cannot survive it.

**Not a regression.** Before the expired-window change `status` raised
earlier, inside `bucket_pace`'s own `resets - window`. Phase 1 fixed the hot
path and left this consumer behind, which is the honest way to describe it:
the hazard moved rather than appeared.

Severity is well below the hook's version of the same bug, and the difference
is worth stating. The hook failed OPEN and silently: a folder stopped being
paced and nothing said so. `status` fails LOUD: you get a traceback, on a
command that changes nothing. Loud and harmless is the right side of that
trade, which is why this is a sighting rather than a fix folded into the
expired-window work.

The fix is the same shape as E13's -- test the type before comparing -- and
wants its own change, with a test, rather than being appended to a docs
commit.

---

## 22. ~~`plot` writes its png into the working folder~~ — FIXED

**Fixed 2026-10-26.** The figure defaults to this account's `DATA_DIR`,
beside `state.json`. `--dir .` asks for the working folder, `--dir DIR` for
any other, `--out FILE` names an exact path and wins over both. `render`
guards the write and returns 1 with the absolute path rather than raising --
the default moved into a directory whose *writability* had never been
required, and a mistyped `--dir` used to traceback after the whole figure had
been drawn.

Two residuals, recorded rather than fixed:

- **Under a shared `NICECLAUDE_DIR`, accounts share one file.** The design
  question below assumed two accounts get two pngs under two trees. That is
  true of the default layout and false when `NICECLAUDE_DIR` is set, where
  every account resolves to the same `data_dir` -- verified: an account key of
  `''` and one of `work-abc` both give `/tmp/shared`. README documents that
  configuration as supported, so two accounts plotting there overwrite each
  other silently.
- **Overwrite is unchanged.** A second run still replaces the file without
  asking, which matters slightly more now that the destination is shared
  between runs from different folders rather than scoped to the one you were
  standing in.

The original entry follows.


Filed 2026-10-23, from the author. `niceclaude plot` defaults `-o/--out` to
the bare `niceclaude-usage.png`, so the figure lands in whatever folder the
command ran in -- which is normally a repository an agent is working in. A
stray png appearing mid-task is noise the agent then has to reason about, and
it is not the author's file in any meaningful sense: it is a view of account
state that happens to have been rendered from there.

**Proposed:** default the output beside `state.json` in the per-account
`DATA_DIR`, the same place the snapshot and `usage.jsonl` already live, and
keep a way to ask for the working folder instead -- the author's sketch is
`--dir .`.

This became viable only with `da760b7`, which made `plot` print the absolute
path it wrote. A default that writes somewhere other than the current
directory is a trap if the command does not say where; with the absolute path
printed, and now clickable, it is just a better default.

Open design questions, none of them hard:

- **Flag shape.** `--dir DIR` beside the existing `-o/--out`, or make `--out`
  alone mean "exactly this path" while an unqualified run goes to `DATA_DIR`?
  An explicit `--out` must keep meaning exactly what it says either way, since
  scripts pass it.
- **Which account's directory.** `DATA_DIR` is per account (§19), so two
  accounts would get two pngs under two trees. That is almost certainly right
  -- the figure is a view of that account's usage -- but it means `plot` run
  under a different `CLAUDE_CONFIG_DIR` writes somewhere else, and the printed
  path is what makes that discoverable rather than confusing.
- **Overwrite.** Today a second run silently replaces the file in whatever
  folder it was in. Moving to a shared directory makes that more likely to
  matter, not less.

Small, self-contained, and wants no control-law thought. Worth doing next to
whichever change touches `plot` or `cli.py`'s parser anyway.

---

## 23. Per-window `m0` and `m1`, and the missing "unset" verb — OPEN

Filed 2026-10-26, from the author: "I want to be able to set m0 and m1
separately for the different things but I don't want to have to."

**Why it is wanted, in this file's own data.** §3 records the weekly line as
the real governor -- duty cycle 5-7% against the session line's 62% -- and
concludes "tuning session margins is close to pointless; weekly margins are
what matter." One `m0`/`m1` pair per folder means tuning both together, which
is tuning the wrong one.

### The shape: one more link on a cascade that already exists

Margins resolve `rule -> defaults -> built-in` today, inline in `decide`:
`coerce_num(entry.get("m0", defaults.get("m0", DEFAULT_M0)), DEFAULT_M0)`.
What is wanted is `window-scope -> rule -> defaults -> built-in`:

```json
"/home/me/proj": {
  "paced": true,
  "m0": 5, "m1": 8,
  "windows": { "week": {"m1": 0.5}, "session": {"m0": 20} }
}
```

Four decisions make it "do not have to" rather than "have to":

- **Resolve each key independently, never as a block.** `windows.week.m1` set
  alone must leave `m0` falling through. Fetching a scope *object* and using
  it when present builds an all-or-nothing override, and the user is back to
  specifying everything.
- **Key by window KIND, not by bucket key** -- `session` / `week` / `model`,
  the vocabulary `DEFAULT_ENFORCE` already defines. Literal bucket keys are
  server-supplied and unstable; `model_matches` exists precisely because
  "week:Sonnet only" and "week:(Fable)" are not predictable. A second
  vocabulary for the same three things will drift from the first.
- **Extend the existing resolver, do not write a parallel one.** Add a scope
  argument to the `off_or_num`/`coerce_num` lookup. This repo has paid for
  that lesson twice: `bucket_pace` was centralised so `status` could not
  disagree with the hook, and `RESET_JITTER` shipped as two copies that review
  had to merge.
- **Say what a present `null` means in a scope.** `off_or_num` exists because
  for `band_delay` a written `null` means OFF while an absent key means
  inherit. For a margin "off" is meaningless, so `coerce_num`'s simpler
  cascade is right -- but state it, because the two resolvers side by side
  invite the wrong one.

### The hard part, and it is pre-existing

The author asked the question that exposes it: *"once I have set a separate
slope for the 5 hr window, how do I remove it so that it falls through?"*

**There is no answer today, for any knob.** `niceclaude on` has `--no-max-delay`,
`--no-band-delay` and `--no-blind-delay`, and every one of them writes an
explicit `null`, which means OFF. Not one of them DELETES a key, which is what
"fall through to the level above" requires. `grep` for an unset/clear/inherit
flag in `cli.py` finds nothing. The only way back to inherited behaviour is to
hand-edit `policy.json`.

So the cascade needs **three states, not two**: set, explicitly off, and
unset -- and the CLI currently expresses only the first two. Adding a scope
level without an unset verb makes a one-way door: every per-window margin a
user tries is permanent until they open the JSON.

Options for the verb, none chosen:

- A general `niceclaude on . --unset week.m0`, which solves it once for every
  scoped knob rather than growing one flag per knob. Most surface, least
  repetition.
- Per-knob `--inherit-week-m0`, matching the existing `--no-X` shape. Reads
  consistently with what is there; multiplies flags by scopes.
- An empty value, `--week-m0 ''`, meaning delete. Fewest flags, but it
  overloads a value slot with a verb and is easy to pass by accident.

Whichever is chosen should probably be retrofitted to the existing `--no-X`
knobs too, since "turn it off" and "go back to inheriting" are genuinely
different operations and the tool can currently only say the first.

### Open design question, worth a second opinion before code

`fanout_reserve` already ADDS to `m1` on `SubagentStart`, so there is a
precedent for `m1` varying by context. The resolution order needs deciding:
does a per-window `m1` replace the rule's and *then* take the fan-out reserve
on top, or is the reserve applied first? Both are defensible and they differ
materially for a folder that tunes `week.m1` low.

`status` would also need to show which margins are in force per row -- the
table already prints a line per bucket, so the column exists.

## 24. ~~Sighting: a mis-shaped `policy.json` or bucket still fails the hook open~~ — FIXED

**Fixed 2026-11-27.** `_shared.as_dict` reads anything that is not a dict
as `{}`. The hook applies it to the loaded policy, to `paths` (in
`resolve`), to every `defaults` read, and to the snapshot's `buckets`;
`bucket_pace` returns None (no usable percentage) for a bucket that is not
a dict; `cli.load_policy` reads a non-dict file as the default policy, as
it already did an unparseable one. Review found two more raises of the same
kind, both fixed here: a rule's non-string `model` (`_pace` called
`.lower()` on it) and a non-numeric `ts_epoch` on the degraded path (`_pace`
subtracted it). The second-model gate found a third: an integer too large
for a float (json parses `1` followed by 400 zeros to an int) raised
OverflowError in `coerce_num`, `snapshot_age` and `bucket_pace`. `coerce_num`
now falls back on one, and the snapshot's numbers that the hook and
`bucket_pace` read go through `_shared.finite`, which reads one as missing.
(`cli.py`'s own reads do not yet: sighting 25.) A mis-shaped policy is
therefore no rules with the reserve at its default, so a window at the line
still holds. Covered by
`tests/test_malformed_files.py`; a 392-case sweep of mis-shaped policy,
override and state files through `hook.run` raised 14 times on this fix's
first draft and 0 after. The original report follows.


Found while writing the global reserve (`design-decisions.md` §26), not
fixed there. Three hand-edit or corruption shapes still raise inside
`hook.run`, which `hook.main` catches, logs `-- failing open`, and turns into
a call that is neither paced nor held by the reserve:

- `policy.json` that parses to something other than a dict (`[]`):
  `hook.resolve` calls `policy.get` and raises AttributeError. (The reserve's
  own reads, `_shared.policy_global`, already tolerate it.)
- `"paths"` that is a non-empty non-dict (`[1]`): `resolve` calls `.items()`
  on it. An empty one is fine, because `[] or {}` is `{}`.
- a bucket in `state.json` that is not a dict (`"session": [1]`): the pacing
  loop in `hook._pace` hands it to `bucket_pace`, which calls `.get` on it.
  `_shared.reserve_scan` skips such a bucket, so the reserve alone would
  survive it, but a paced folder fails open first.

Reproduced on this tree: `hook.resolve([], "/w")` and
`hook.decide({"paths": {"/w": {"paced": True}}}, {"ts_epoch": now,
"buckets": {"session": [1]}}, "/w", now)` both raise AttributeError.
`cli.load_policy` also raises on a `policy.json` that is a list
(`pol.setdefault`). The fix is the same shape as `coerce_num`'s: treat the
unusable value as missing, in the direction that keeps pacing.


## 25. Sighting: `status` raises on absurd numbers in `state.json` — OPEN

Found by the second-model gate on the sighting 24 fix, 2026-11-27, and left
open there: the hook itself is clean (a 50,400-case sweep of `hook.run`,
including `±1e308`, `±10**300` and `10**400` in every snapshot field,
raised nothing), but `cli.py` reads some of the same fields without
`_shared.finite`, so `niceclaude status` shows a traceback. Visible, not a
fail-open, which is why it was not folded into 24.

- `cmd_status`, the branch for `p["elapsed"] is None`: `begins = resets -
  span_s` and `human_delta(begins - now)` raise OverflowError on a
  `resets_epoch` or `window_seconds` of `10**400`.
- `print_reserve_verdict` and the status wake lines call
  `datetime.fromtimestamp` on a wake taken from a finite but absurd
  `resets_epoch` (`1e308`): "timestamp out of range for platform time_t".
  The guard `override_banner` uses (`try/except (OverflowError, OSError,
  ValueError)`) is the pattern to copy.
- `legacy_daemon_suspected`: `time.time() - ts` on a root `state.json` whose
  `ts_epoch` is `10**400`.

Fix shape: `_shared.finite` for those reads, and the guarded
`fromtimestamp` wherever a wake is rendered as a date.

## 26. Sighting: an unpaced call with no reading of this account pays a refresh every time — OPEN

Found 2026-12-11 while removing the unpaced blind hold (design decision 26,
amended that day). With the reserve on and no snapshot of this account
(none, another account's, or one with no usable window), `run` in a folder
no rule paces asks `reserve_refresh_due`, which says yes, and runs one
synchronous `refresh_snapshot` before letting the call through. When that
refresh fails, the next tool call still finds no reading and refreshes
again: `REFRESH_BACKOFF` and `next_try` live inside one
invocation of `run`, and each tool call is a new one. Five consecutive
`hook.run` calls in an unpaced folder with no `state.json` and a failing
refresh made five refreshes. In the installed smoke test such a call took
1.4s to 2.1s, against the README's "an unpaced tool call still costs about
20ms" and close to `tests/smoke_installed.py`'s 2000ms "hot path is not
pathologically slow" limit, which it crossed once.

R5 asks for the refresh ("If the only information you have is from another
account, you will need to refresh"), so this is not a fix to fold in
silently. Possible shapes: a backoff that persists across invocations (a
timestamp of the last failed refresh on disk), or the README sentence
qualified for the no-snapshot case.

