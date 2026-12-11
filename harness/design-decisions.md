# Design decisions

Each entry records what was decided, why, and what was rejected. Where a
decision was reached by measurement rather than reasoning, the number is in
`platform-findings.md`.

---

## 1. Goal: pace, don't merely survive

Three different problems hide behind "stop Claude hitting its limits":

1. **Don't get cut off mid-task.** Reactive detection is enough — catch the
   limit error, sleep until reset. Small.
2. **Pace a budget** so unattended work doesn't consume what you need later in
   the week. Needs real accounting and a policy. Different program.
3. **Unattended endurance** across multiple windows.

This tool is (2), with (3) as a consequence. That matters because **pausing
never creates capacity** — with rolling windows, deferring work moves it in
time, it does not raise the ceiling. Only deliberate self-throttling changes
outcomes.

---

## 2. The pace line

For each window: if you are `f_t` of the way through its *time*, you should be
at most `f_t` of the way through its *budget*.

```
allowed(f_t) = m0 + f_t * (100 - m0 - m1)
```

- `m0` (default 5) is a **starting grubstake**. The pure diagonal permits 0% at
  0% elapsed, so without `m0` nothing could ever begin.
- `m1` (default 8) is an **end-of-window reserve**, so you come in under the
  wire rather than exactly on it. It also absorbs the quantization error in §4.

**Why this shape and not a schedule.** It needs no day-of-week policy, no
weekend handling, no holiday logic. Skip a day and headroom accumulates on its
own; hammer the foreground and background work goes quiet until the line catches
up. It self-balances against whatever actually happens.

**Rejected: a fixed daily allowance** (1/7 of the week per day). It requires
modelling your calendar, handles unexpected absence badly, and wastes headroom
that a quiet day should have banked.

---

## 3. Braking is a sleep, not a denial

A hook can stop a tool call two ways. Only one is right.

- **Deny** (exit 2): control returns to the model with a message. The model then
  *reasons about* the refusal — apologises, tries a workaround, burns tokens,
  derails the task.
- **Sleep**: the hook process simply doesn't return. Claude Code blocks on it.
  The agent freezes in place holding its full context, and on release continues
  as though nothing happened.

**Sleep, always.** Denial spends the very budget the tool exists to conserve.

**Corollary the implementation depends on:** Claude Code invokes hooks
synchronously and blocks. That blocking *is* the freeze. The hook must never
fork or background itself — if it returned early the agent would sail straight
through and the pacer would look installed while doing nothing.

---

## 4. No deadband — the signal already has one

The obvious worry is stutter: brake the instant you cross the line, release,
immediately cross again, and pay the prompt-cache re-creation cost every cycle.
The intuitive fix is a deadband: let usage run some margin `B` over the line
before braking.

**Not needed.** `/usage` reports **whole percentages**. That 1% quantum is a
floor on the minimum detectable overage, hence on the minimum possible brake:

| Window | 1% of window | Minimum brake |
|---|---|---|
| Session (5h) | 3 minutes | 3 min |
| Weekly (168h) | 100.8 minutes | 1.68 hours |

The quantization *is* a deadband, and on the weekly line it is already enormous.
An explicit `B` would only make an already-coarse controller coarser.

**This holds independent of burn rate.** Pause length = overage ÷ line-rise
rate. Overage is floored at 1% by the quantum; the rise rate is fixed by the
window length. Burn rate changes how long the *work burst* is, never how long
the *pause* is — so the conclusion survives contention between sibling agents.

It also disposes of the cache concern in both directions: 3-minute session
brakes sit under the prompt-cache TTL so the cache survives, and 1.68-hour
weekly brakes follow work bursts measured in hours, so one re-payment amortises
over a long run.

**Consequence:** the weekly loop is chunky. Under observed load the weekly
number moves ~1% every two hours, so you get a new observation about every two
hours and each control action lasts ~1.68 hours. It is "decide whether to run,
every couple of hours", not a fine-grained throttle. Expect that rather than be
surprised by it.

### 4a. …but the deadband is on the wrong side (amended)

The section above is still right about what it actually argues: **no deadband
above the line.** Letting usage run some margin `B` over the brake line before
braking would spend the ceiling to buy smoothness, and the 1% quantum already
supplies more hysteresis than an explicit `B` would.

What it got wrong is treating that quantum as symmetric. The quantum bounds
the *entry* to a brake. It says nothing about the *exit*, and the exit is where
the cost was hiding:

> a hold ends when `allowed(t) ≥ pess`, and `pess = pct + 1`

So a brake releases at the moment the line reaches one quantum above the
reported number — which means you resume with **under one quantum of real
headroom**, and the very next 1% tick puts you over again. The claimed deadband
is consumed entirely by the release, leaving none for the run that follows.

That turns the weekly line into the worst possible duty cycle: a 1.68-hour hold,
then roughly 1% of budget spent, then another 1.68-hour hold. Every hold is far
longer than the prompt-cache TTL, so **every 1% of weekly budget costs one full
cold context re-read**. §4's closing claim — "1.68-hour weekly brakes follow work
bursts measured in hours, so one re-payment amortises over a long run" — assumed
the burst between brakes was long. It is one quantum wide, which is exactly as
long as the quantum is, and that is not long at all.

**The fix is hysteresis, and it lives entirely below the brake line.** A second
line sits `band` percent lower, and a hold aims at *that* one. The brake line
keeps its meaning untouched — never above it — so §4's argument survives intact:
we still do not let usage run over the line before braking. We let it come
further *down* before releasing, which is a different knob on a different side
and costs nothing from the ceiling.

One hold then buys a whole band of running instead of one quantum, and the cold
re-read amortises over the band rather than over the tick. Setting `band_delay`
additionally turns that band into a lower gear rather than a free sprint, so the
brake line is approached slowly and often not at all.

The relationship to `max_delay` is the part worth keeping straight. `max_delay`
also bought cache-warmth, but it paid for it out of the ceiling — it is the one
knob that proceeds while over the line, which is why it is opt-in and why it is
how you end up hitting your head. The band buys the same warmth out of headroom
you had not yet spent. They compose, and they no longer compete.

**Hysteresis needs memory, and `decide` has none.** This is the part that is
easy to get wrong, and it was wrong in the first draft — where the band tested
green, read correctly in every docstring, and did nothing at all.

`decide` is stateless by design: it reclassifies from scratch on every pass, so
one snapshot can serve many folders and a policy edit reaches a frozen agent
within one chunk. But that means a bucket held above the brake line *stops being
`over`* the instant the line rises past `pess` — which is precisely the old,
zero-headroom release point. Recomputed honestly, the hold then ends there:
`region` becomes `band`, nothing brakes, and the log says `line-caught-up`,
which is also what a correct release says. The feature evaporates and leaves no
trace that it did.

`bucket_pace` returning the right wake time is not enough, because nothing ever
gets to use it. The memory has to live in `run`, which latches the KEY of every
bucket it has seen above that bucket's own brake line and passes the set back
into `decide`. A bucket that began above its own line runs all the way down to
its own throttle; a bucket whose band was wandered into from below is a lower
gear. Same region, opposite answers — and the only thing that can tell them
apart is where the hold started.

What the lower gear costs is one `band_delay` per tool call — for a hold that
was soft from the start. A band inherited at the END of a descent is charged
`max(0, band_delay - (now - brake_start))` instead (§24).

The testing lesson generalises: every test of a controller that samples a single
instant, or starts the loop already in its steady state, is blind to this entire
class of bug. The crossing is the behaviour.

**Ceiling worth knowing:** `install` registers the hook at `timeout`, and that
is the real limit on any hold — past it the harness kills the hook and the agent
proceeds *unpaced*, silently, since a killed process never logs its release.

It was 21600 (6h), and that leaked measurably: see `platform-findings.md` §8 for
the 198 unmatched brakes, spaced six hours apart to the second, in a folder that
had explicitly asked for no cap at all. Then 172800 (48h), which cleared every
hold observed at the time — until a weekly bucket at 92% against a 72.8% line
was killed at 48.00h to the second, three times in a month. A hold is bounded by
its window's own reset, so the true worst case is a single window — seven days.
Now 691200 (8 days): that window plus a day of slack, which puts the ceiling out
of reach. The upper bound is Node's: `STALL_TIMEOUT_MS` (below) must stay under
2³¹−1 ms, or `setTimeout` fires after 1ms.

This still interacts with band sizing, just no longer dangerously: a band costs
its width in hold time, ~1.94h per point on the weekly line. Keep it small
because a hold is time not working, not because the harness will cut it short.

---

## 5. Round pessimistically

Because reported `P%` could really be anything up to `(P+1)%`, the hook compares
`pct + 1` against the line. This is quantization error folded into the same
margin `m1` already exists to provide.

---

## 6. The wake time is computed, but never committed to

Usage never falls inside a window, so the moment the line rises to meet current
consumption is solvable in closed form.

**But the hook must not sleep straight to it.** Usage is frozen only for *this*
agent — the foreground session and sibling agents draw on the same
account-global budget and can consume during the freeze. An agent that slept
blindly to a precomputed instant would wake into a *worse* position than it went
under, and immediately blow the line.

So tier 1 sleeps in bounded chunks (`chunk`, default 15s), re-reads the snapshot
and policy, and recomputes. The wake time floats with real conditions.

`chunk` is also how long a policy change takes to reach a frozen agent, so it
trades responsiveness against idle wakeups. It only runs while something is
actually frozen.

---

## 7. Policy is keyed on folder, not session

Hooks receive `cwd`, `session_id`, `transcript_path`, `tool_name`, and
(inside subagents) `agent_id`/`agent_type`.

Folder-keying was chosen because it matches how people think — a project is a
directory — and because subfolders inherit naturally via longest-prefix match.

It also turned out to be **more robust than session-keying**: whatever
`session_id` a subagent reports, its `cwd` is the parent's. Keying on folder is
therefore immune to any future divergence in subagent session identity. (As
measured, `session_id` is currently uniform across the tree too, so either would
work today.)

Matching is on **path components, not string prefix** — otherwise `/foo/bar`
matches `/foo/barbaz` and silently paces the wrong tree. Paths are normalized
with `normcase` + `normpath` + `realpath`, which matters on Windows where
`C:\Proj` and `c:\proj` are the same directory but would otherwise be different
policy keys.

**One path is not ours to normalize: the hook command in `settings.json`.**
Claude Code runs hook commands through a shell, and on Windows that shell is
**Git Bash**, where a backslash is an escape character. A native path like
`C:\Users\me\.local\bin\niceclaude-hook.exe` is silently eaten before exec — no
error, no log, and every paced folder runs completely ungoverned while still
reporting itself paced. `cmd_install` therefore writes forward slashes on
Windows; they need no escaping and are accepted by the Windows API under both
`sh` and `cmd.exe`. Quoting still covers spaces, and is orthogonal.

Verified by a hook command of `echo x > /c/tmp/marker` landing at
`C:\tmp\marker`, and by a mangled backslash path producing a file literally
named `C<U+F03A>ncworkM-user.txt`. See `windows-results.md`.

Two normalization limits found on Windows and left as-is: `realpath` resolves a
`subst` drive back to its target (so `Z:\proj` and `C:\proj` share a policy,
which is right), but it does **not** resolve a UNC path to its local equivalent,
so `\\server\share\proj` and `C:\proj` are separate policy keys.

**Known limitation:** two agents running in the *same* folder cannot have
different policies. This surfaced when setting up a supervisor/worker pair —
an unpaced supervisor babysitting a paced worker — where both would naturally
run in the same repo.

The workaround uses the inheritance rule rather than fighting it: pace the
**subdirectory** the worker runs in and leave the parent unmatched. Longest
prefix only matches downward, so a supervisor in `/repo` is untouched by a rule
on `/repo/project`. A git worktree gives the same separation with a full copy
if the worker genuinely needs the repo root.

If per-session policy is ever actually needed, `session_id` is available in the
hook payload and `--session-id` lets a launcher choose it in advance — but that
is a real complexity increase and folder-keying has covered every case so far.

---

## 8. Install globally; exempt with an environment variable, not a settings scope

**Reversed.** This decision originally read *"install as a `--settings`
fragment, never globally"*, and the reasoning below is why — followed by why it
was wrong.

Hook settings merge **additively** across scopes (enterprise → user → project →
local → `--settings`), and **a narrower scope cannot un-register a hook defined
in a broader one.** So the conclusion drawn was that installing into
`~/.claude/settings.json` would pace foreground work with no way to exempt it.
`niceclaude install` wrote a standalone fragment, and only background invocations
passed `--settings <that file>`; foreground sessions didn't have the hook
disabled, they didn't have it at all.

The premise about settings scopes is correct and still is. Two things make the
conclusion not follow:

1. **The exemption need not be a settings scope.** `NICECLAUDE_OFF` is
   per-process. That is *finer*-grained than any settings file can be: it
   exempts one session in one shell, which is precisely the case this decision
   originally called impossible. It is also what lets an unpaced supervisor share
   a folder with a paced worker — a job decision 7's longest-prefix matching
   previously had to carry alone, via a subdirectory rule.
2. **A global hook is already inert where no rule matches.** `paced_entry()`
   resolves policy before touching the snapshot — added for a different reason
   (getting the order backwards made unpaced folders pay a ~2s refresh per call
   whenever the snapshot was stale), but it means the blast radius of a global
   install is exactly the set of folders named in `policy.json`.

What tipped it was the cost on the other side. `niceclaude on <folder>` reads as
the entire interface, and under the fragment-only design it silently did nothing
unless you also remembered `--settings` on every launch. That is the tool's own
worst failure mode — *looks paced, isn't* — the one decision 11's fail-open-and-
log rule and the Windows backslash fix (decision 7's closing note) both exist to
keep out of the hot path. Shipping it in the install story was inconsistent.

Consequences, all of which the merge has to earn:

- `install` **merges** into a file it does not own, so it preserves unrelated
  keys and other people's hooks, refuses a file it cannot parse rather than
  overwriting it, and updates in place on reinstall rather than registering a
  duplicate (two entries double per-call latency, and after the tool venv moves
  one of them is dead while the file still looks right).
- `uninstall` exists, because a merging install needs a way back out that is not
  hand-editing JSON. `tests/test_install_merge.py` asserts the round trip
  restores the original exactly, which is the only assertion strong enough to
  catch an incidental mutation at depth.
- `status` reports whether the hook is registered *at all*, so *is this folder
  paced* and *is anything positioned to pace it* stop being confusable — the
  confusion that prompted the reversal.
- The fragment is still written. Someone who wants foreground sessions hook-free
  rather than merely exempt loses nothing.

---

## 9. Two tiers, and the snapshot carries no decision

The daemon publishes *raw usage*; the hook computes *decisions*.

Putting decisions in the snapshot would require one snapshot per folder, since
`m0`/`m1`/`model` vary per policy. Publishing raw means one snapshot serves
every folder.

The hook self-heals: if the snapshot is older than 180s it calls
`niceclaude refresh` synchronously. That costs a couple of seconds on one tool
call but stops a dead daemon from either wedging every agent or silently letting
them run unpaced.

---

## 10. Model must be declared

No hook event carries the model — verified across `PreToolUse`,
`SubagentStart`, `SubagentStop`, and `UserPromptSubmit`. So `--model` on the
folder policy is required, not a convenience.

It decides whether the per-model weekly bucket is enforced. Fable has its own
weekly budget **and** draws on the shared one; Opus and Sonnet have no per-model
bucket at all. Enforcing an unmatched model's bucket would brake on a budget the
agent isn't spending.

Enforced buckets: `session`, `week:all models`, plus `week:<declared model>` if
such a bucket exists. Brake on whichever demands the latest wake.

**Matching the label needs whole-word comparison, not equality.** The renderer
produces per-model labels two different ways: a hardcoded `"Current week
(Sonnet only)"` for max/team subscriptions, and a server-supplied `displayName`
for model-scoped limits (the source of the observed `"(Fable)"`). So the label
is neither stable nor predictable, and `week:sonnet` never equals `week:sonnet
only`.

An equality check therefore **fails silently** — the per-model weekly bucket
simply goes unenforced, with no error and nothing in the log, which is the worst
possible failure for a budget guard. `model_matches()` splits the label into
words instead, which handles both known forms and any future display name
containing the model's name. See `platform-findings.md` §4.

Still true of the payload, but no longer the only way: §20 lets a folder
declare `detect` and read the model per call from the caller's transcript.

---

## 11. Fail-safe direction

- Unparseable/missing snapshot → **brake** (the tool exists to prevent overspend).
- Crash inside the hook → **fail open** and log. A bug must never wedge every
  session; problems should surface via `check` and `hook.log`. That is a
  backstop for a bug, not a path any input may reach — `bucket_pace` now
  returns a shape, or its documented `None`, for any value `state.json` can
  carry in a bucket's fields (§23).
- A long hold → **keep holding**, if data justifies it. There is no
  self-imposed ceiling on such a hold. `MAX_BRAKE`
  (6h) used to be one, justified as "by then every window has rolled" — false,
  since the weekly and per-model weekly windows run seven days and are precisely
  the ones that bind for days. It also never fired once in 388 logged releases,
  because `install` registers the hook at `timeout: 21600`, the identical number,
  and the harness clock starts ~0.2s earlier at spawn. Two ceilings remain, and
  both are deliberate: `max_delay`, which you set per folder, and the registered
  timeout, which is the harness's. A release *while blind* is still logged
  distinctly (`max_delay-release-WHILE-BLIND`, or `blind-release` below),
  because it is a release we cannot justify from data.
- A long **blind** hold → **fail free** after `blind_delay` (default 240s),
  logged `blind-release`. This is the one exception to "keep holding", and it
  is the user's: never stall forever. A blind hold is one with no release data
  can justify, so it had no end but the harness timeout; see §22.
- The registered timeout kills the hook **silently** — the process dies before it
  can log. So an unmatched `brake` in `hook.log` means "timed out", not "hung".
- **Exception — a freshly rolled window.** After a reset the server omits the
  reset clause entirely (`Current session: 0% used`), so `f_t` is unknown. Naive
  fail-safe would brake *hardest at the moment headroom is greatest*. Instead,
  judge against `m0`, which `allowed()` never dips below. See
  `platform-findings.md` §3. The same floor answers every other bucket with no
  usable window position: a corrupt `window_seconds`, a non-numeric reset time,
  and a clause so far ahead that its window has not begun (§23).
- **A reading whose window has already rolled → brake, but as `blind`.** The
  other half of the case above: here the snapshot still carries the old
  window's reset clause, where a freshly rolled one carries none. Extrapolating
  that reading past its window's end is what §23 retired; the fail-safe is to
  void it rather than trust it in either direction.

---

## 12. Stale data is a lower bound, not noise

The failure that matters most: the hook wakes, tries to refresh, and **the
refresh itself fails** — network down, auth expired, or (the case this tool is
built around) usage already exhausted and `/usage` behaving unexpectedly.

An early version silently proceeded on whatever was in `state.json`, treating an
hours-old snapshot as current. That is the worst option: an agent could run all
night deciding from data taken before it went to sleep.

The resolution comes from monotonicity. **Usage only ever rises within a
window**, so an old reading is a *lower bound* on current consumption. That
gives an asymmetric rule:

> Stale data can justify **braking**, but never **allowing**.

The bound is on the window the reading was taken in, and nothing else. Usage
rises monotonically *within* a window; a reset zeroes it. So once that window
has rolled the reading is not a weak lower bound, it is no bound at all, and
the asymmetry above has nothing left to stand on (§23).

Concretely:

- Degraded snapshot already over the line → **brake with full confidence.** It
  can only have got worse since — while its own window is still running. Once
  that window has ended the reading supports no wake at all, so a hold resting
  on it alone is blind (§22, §23).
- Degraded snapshot under the line → **brake anyway**, flagged `BLIND`. Being
  under the line according to data known to be out of date is not evidence of
  headroom. Braking is not the same as braking forever, though: a blind hold
  lets the call through after `blind_delay` (§22).
- Fresh snapshot under the line → allow.

The two brake reasons are logged distinctly (`BLIND: snapshot Ns old and refresh
failing` versus `session 60% over line 22.4%`), and a mid-brake transition
between them is logged too. "Stopped because over budget" and "stopped because
blind" demand completely different responses, and `hook.log` is the only
overnight record.

Refresh attempts back off — 0, 15, 30, 60, 120, 300s — so a failing endpoint is
not hammered. But the *wake* cadence stays at `chunk`, because policy is re-read
every cycle: the kill switch must free a blind agent within one chunk rather
than one backoff interval.

---

## 13. Pure Python, stdlib only

Originally bash + `jq`, on the assumption that a shell hot path would beat
interpreter startup. **Measurement showed it did not** — the shell version spawned
`jq` two or three times per invocation, and each `jq` start cost about a whole
Python start. Both landed at 16ms.

Python therefore won on portability at zero latency cost, and made a whole class
of bug impossible: jq's `//` operator falls back on `false` as well as `null`,
which silently disabled the kill switch and would have turned a configured
`m0: 0` into `5`. `dict.get` has no such trap.

The hook lives in its own module importing only `json`/`os`/`sys`/`time`, with
`subprocess` imported lazily. Routing it through the CLI module would drag in
`argparse`/`re`/`subprocess` and cost ~13ms on every tool call in every agent
and subagent.

---

## 14. Daemon lifecycle via pidfile, never process-name matching

`pgrep -f "niceclaude watch"` matches *any* shell whose command line mentions
that string — including the wrapper script trying to do the killing. This
killed the controlling shell twice during development. The daemon writes a
pidfile; use `niceclaude stop`.

**The pidfile needs an explicit signal handler.** Cleanup lives in a `finally:`,
but Python's default `SIGTERM` handler terminates *without unwinding*, so the
`finally` never ran — every `stop`, `systemctl stop` and `docker stop` left a
stale pidfile behind. `read_pid()` liveness-checks, so this was usually
invisible; the failure appears only when a **recycled PID** matches the stale
entry and the next `watch` refuses to start. That is unlikely on a workstation
and quite likely in a fresh container PID namespace with a bind-mounted data
dir — i.e. exactly the deployment this tool is for.

Fixed by installing handlers for `SIGTERM`/`SIGINT`/`SIGHUP` that raise
`SystemExit`, which unwinds normally. Verified before and after: the old build
left `STALE: 3257`, the fixed build leaves nothing.

Two related sharp edges, left as-is but worth knowing:

- `watch` **exits 1** when a daemon is already running. Any supervisor with a
  restart policy needs a start-limit guard or it will spin. The shipped systemd
  unit sets `StartLimitIntervalSec`/`StartLimitBurst` for this.
- `stop` returns 0 whether or not it stopped anything, so its exit status
  cannot detect failure. Idempotent-stop is the right semantic, but a
  supervisor wanting certainty should signal the PID directly.


---

## 15. A fan-out is held to a stricter line than a tool call

`SubagentStart` originally ran the identical check as `PreToolUse`, which is
defensible — it does at least hold the spawn — but it treats two very different
commitments the same way.

Taking one more step in work already under way costs one turn. Spawning a
fan-out commits to a dozen agents each running their own tool loop. When
headroom is thin, the right behaviour is to let the running agent finish while
refusing to start new parallel work.

`fanout_reserve` adds to `m1` for `SubagentStart` events only. It changes the
bar, not the control law, so nothing about the pace line becomes
event-dependent. Default 0, which preserves the previous behaviour exactly.

```bash
niceclaude on ~/projects/nightly --model opus --fanout-reserve 10
```

Verified with a single folder at a single instant: `PreToolUse` allowed while
`SubagentStart` braked. Brake reasons carry the event name so the log
distinguishes them.

The hook learns the event from `hook_event_name` in the payload, which is
present on every event type.

---

## 16. Config and data directories are separate — and only one had an override

`settings.json` lives in `CONFIG_DIR` (`~/.config/niceclaude`,
`%APPDATA%\niceclaude`) while `usage.jsonl`, `state.json`, `policy.json` and
`daemon.pid` live in `DATA_DIR` (`~/.local/share/niceclaude`,
`%LOCALAPPDATA%\niceclaude`). That split follows platform convention and is
fine on a workstation.

It was a trap for containers: `NICECLAUDE_DIR` relocated only the data dir, so
persisting state needed **two** bind mounts, and forgetting the second one
loses `settings.json` — which silently unpaces everything rather than failing
loudly.

`NICECLAUDE_DIR` now also relocates config (to `<dir>/config`) unless
`NICECLAUDE_CONFIG_DIR` is set explicitly. One mount is now sufficient, and the
override remains available for anyone who wants the directories apart.

---

## 17. A folder chooses which windows it answers to

The windows are not interchangeable. They exist for different reasons:

- The **5-hour window** smooths a burst. It rises at 20 %/h, close to the rate
  heavy work consumes it, so it mostly stops you sprinting rather than stopping
  you working (`platform-findings.md`, and the duty-cycle table in
  `open-questions.md` §3).
- The **weekly window** protects budget for days you are not at the machine. It
  rises at 0.60 %/h and is the real governor.

Applying both to everything conflates those purposes. Work you are actively
tending has no reason to answer to a line whose whole job is to reserve budget
for your absence — you are *there*, spending it deliberately.

`enforce` selects any combination of `session`, `week`, and `model`; the default
is all three, preserving prior behaviour. `--enforce session` is the
round-robin foreground case: several projects each smoothed across their own
5-hour block, none of them throttled by a weekly budget being spent on purpose.

Two deliberate choices:

- **A malformed or empty value enforces everything.** This tool restrains
  spending, so an unparseable config must not silently un-pace a folder that
  still reports itself as paced. Failing toward restraint is the only safe
  direction.
- **Choosing a window that is absent from the snapshot brakes as `blind`**, it
  does not wave the agent through. If you asked to be paced against the session
  window and no session bucket is reported, the honest answer is "cannot tell",
  and the fail-safe applies (§11, §12): a blind hold, which `blind_delay` ends
  after 240s by default (§22).

`niceclaude status` prints the enforced set and marks the others `ignored`, so
the display can never disagree with the hook about what is being enforced.

---

## 18. `tzdata` on Windows, to buy out an inference that could fail open

`/usage` prints reset times in the zone named beside them, and on an ordinary
workstation that is an IANA name like `America/New_York`. Reading them as UTC
placed every reset four hours early on such a machine, which inflates the
elapsed fraction, which raises the pace line, which permits spending that should
have braked. Fail-open — see `windows-results.md` for the measurement.

Fixing the parse required resolving the zone, and there `zoneinfo` splits by
platform: Linux and macOS have a system tz database, **Windows ships none**.
Without one, `ZoneInfo("America/New_York")` raises and the only remaining option
is to read the time as machine-local.

That fallback is correct **if** the renderer prints the machine's own zone. Two
machines agreed and it is the obvious implementation, but it is not a documented
contract, and when such an inference is wrong the error is a whole UTC offset
whose direction depends on the sign — so it can land fail-open.

**`tzdata` is declared as a Windows-only dependency to remove the inference.**
Verified: with no system database `ZoneInfo` raises `ZoneInfoNotFoundError`;
with `tzdata` present it resolves.

The cost is bounded precisely:

- The marker `sys_platform == 'win32'` keeps Linux and macOS dependency-free.
- `tzdata` is pure data, no code, maintained by the Python core team.
- **The hot path is untouched.** The hook never parses a timezone; it reads the
  epoch the daemon already computed, so it remains stdlib-only everywhere.

"Zero dependencies" was a nice property, but it is not worth holding an
unverified assumption on the one axis where being wrong permits overspending.
The local-time fallback is retained as a backstop for installations that skip
dependencies, and is documented as such rather than as the intended path.

---

## 19. One data directory per Claude account, one policy for all of them

One machine can run several Claude accounts, by launching sessions with
`CLAUDE_CONFIG_DIR=~/.claude-work claude`. niceclaude used to have one data
directory whatever the account, so every account read and wrote the same
`state.json`. Each sample was correct; what went wrong was that nothing said
whose it was. A hook in account B paced on account A's snapshot whenever it
was fresh, and a `watch` started in A kept it fresh forever, so B was paced
on A's numbers almost entirely. That fails in both directions, which is worse
than most bugs here: where A is well under its line, B spends straight past
its own while looking paced. The histories mixed too, so `burn`, `plot` and
`check` differenced across unrelated series.

The fix keys the directory by account **and** stamps each snapshot and record
with the account, because neither alone is enough: the path cannot separate
two accounts that share a directory, and the stamp alone turns two busy
accounts into steady refresh churn over one file. The full reasoning, the
options rejected and seven rounds of review are in `per-account-state-plan.md`;
these are the decisions, under the labels that plan and the code use.

- **D1. `policy.json` is shared across accounts.** Policy is about folders,
  usage is about accounts, and §9 already splits the two. A per-account policy
  would bring back *looks paced, isn't*: run `on` from a shell without the work
  account's environment and that account's hooks never see the rule. The cost
  is that one folder cannot be paced differently per account. `install
  --force` resets the shared file, so it names the other accounts it affects.
- **D2. Unset, empty, or default `CLAUDE_CONFIG_DIR` is the default account,**
  whose files stay where they always were. "Default" means it resolves to
  `<home>/.claude`, so someone who exports `CLAUDE_CONFIG_DIR=~/.claude` keeps
  their history. With the variable set, even to the default dir, Claude reads
  `$CLAUDE_CONFIG_DIR/.claude.json` instead of `~/.claude.json`
  (`platform-findings.md` §15). The login and the usage are the same, so the
  data dir is too; only the diagnostic identity (D8) sees the difference. The
  comparison does a cheap `normcase(normpath())` first, and caches the
  resolved default per home.
- **D3. `NICECLAUDE_DIR` wins outright and is never slugged.** An explicit data
  dir means exactly that directory, for every account. It keeps the old
  one-directory workaround, the test suite's redirection, and §16's one bind
  mount. Accounts sharing it are told apart by the stamp (D6) and the log
  filter (D11), not by the path.
- **D4. A config dir is normalized by `norm_config_dir`,** which is
  `normcase(normpath(realpath(value)))` and deliberately never expands `~`.
  Claude does not expand it either: given `~/.claude` it made `<cwd>/~/.claude`
  and started logged out (`platform-findings.md` §15). The key has to follow
  Claude, because no stamp can catch niceclaude and Claude disagreeing about
  which directory is meant. A relative value resolves against the cwd, as
  Claude's does; `status` warns about it.
- **D5. The slug is a readable basename plus the CRC32 of the full key,** as in
  `accounts/claude-work-1a2b3c4d`. `zlib`, imported lazily and only for a
  non-default key, never `hashlib`, whose cold import measured 9–37ms against
  a 16ms hook. A collision only puts two accounts in one directory, where the
  stamp turns it into churn rather than mis-pacing.
- **D6. Every snapshot and log record carries `config_key`,** and
  `hook.load_state` rejects a snapshot stamped by another account as `{}`. Not
  as stale: a stale snapshot is a lower bound on usage (§12), but another
  account's usage says nothing about ours, and `decide(degraded=True)` would
  brake with full confidence on it. With `{}` the hook refreshes, and if that
  fails it brakes blind, which is the honest answer. A missing or unreadable
  file is absent, not foreign.
- **D7. A missing stamp matches the default key only.** What old code wrote
  stays valid for a single-account user, and a non-default account pays one
  refresh to replace it.
- **D8. The account identity is diagnostic, and read only by the CLI.** It is
  the `accountUuid` and `organizationUuid` pair from Claude's global config,
  stamped as `account` so that `check` can note a `/login` to a different
  account inside one log, or two directories holding one login. The hook never
  reads that file: it is tens of KB and grows with project history. Email,
  names, tokens and credentials are never read, stored or printed.
- **D9. Upgrade and downgrade: stop every daemon first; nothing is migrated
  automatically.** A pre-upgrade daemon started under a work
  `CLAUDE_CONFIG_DIR` keeps publishing unstamped snapshots into the root,
  which the default account trusts under D7. `status` warns when it sees the
  signs of one. A single non-default account's old history is left in the
  root, because whether a log is one account's or two accounts' interleaved is
  something only its owner knows, and a mixed log can never be split again.
  `status` prints the two `mv`s that move it, and leaves the choice.
  Downgrade needs nothing: old code ignores the new fields.
- **D10. The config dir may also come from the hook payload — deferred.** If a
  hook can lose `CLAUDE_CONFIG_DIR` (`claude --config-dir`, or
  `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`), the hook could recover the config dir
  from `transcript_path`. Nothing yet shows that it can: the check needs a
  second login, and is filed as Procedure B in `open-questions.md` §10. Until
  it runs, a hook that loses `CLAUDE_CONFIG_DIR` is keyed as the default
  account.
- **D11. `load_log` drops only records stamped by another account.** An
  unstamped record is kept under every key. That is looser than D7 on
  purpose: wrongly trusting a snapshot mis-paces, and it is transient, while
  wrongly hiding history cannot be undone. A directory two accounts shared
  before the upgrade stays mixed for that span, as it already was.

Two consequences shape the commands:

- **`install` is per account, and records the account.** It writes into the
  `settings.json` of the config dir `CLAUDE_CONFIG_DIR` names, so an account
  nobody ran `install` from has no hook at all. It records each config dir in
  `accounts.json` at the root, and `uninstall` marks the entry off rather than
  dropping it. That registry is the only place a config dir is known from,
  since a slug is one-way. `status` lists every account it knows of, checks
  each one's hook live in its own `settings.json`, and says whether its daemon
  is running. The registry records what `install` and `uninstall` did, not
  whether a hook exists: one can also come from project settings or the
  `--settings` fragment.
- **One daemon per account.** Each account has its own pidfile, so `watch` and
  `stop` act on the account their own environment names. One daemon sampling
  every account was considered and dropped: it would sample serially, so one
  hung `claude` would stall every account, and it would poll accounts whose
  credentials had expired. `deploy/` has a templated systemd unit and a
  `-ConfigDir` for the Windows task instead.

---

## 20. `--model detect`: pace each call on its caller's own model

§10's one declared model is wrong for a session that runs on one model and
spawns subagents on another. Declared `opus`, an organizer's Fable subagents
never answer to `week:Fable`. Declared `fable`, the organizer answers to it
too, and once that bucket is spent every call lags, Opus included. No payload
carries the model, but every caller has a transcript, and the `message.model`
of its newest assistant record says which model wrote it. `detect_model`
ports the user's proof of concept (`open-questions.md` §9) to pure Python;
`model_family` maps the id onto the word `model_matches` compares
(`claude-fable-5-1` gives `fable`). The full plan, the Phase 0 measurements
and the smaller decisions (D3–D8) are in `model-detection-plan.md`, under the
labels used here and in the code.

The only per-model bucket ever recorded is `week:Fable`, so in practice this
decides one thing per call: pace on the Fable line or not. Nothing here grows
machinery beyond that.

- **D1. `detect` is a value of `--model`, not a precedence rule.** A declared
  model behaves exactly as before, and `decide` ignores `caller_model` under
  it. `--model detect`, stored as `"model": "detect"` (`DETECT`, matched
  case-insensitively), makes `decide` use the family `run` detected instead.
  `detect` is also the default: `cmd_on` writes it into a rule that has no
  model and is given no `--model` (the user's call, after Phase 2), so the
  hook never has to guess. A rule with no model, written before that default
  existed, still enforces no per-model bucket. When
  detection finds nothing, the call has no per-model bucket, and `session`
  and `week` still apply.

  Rejected: a precedence rule, with the detected model winning and the
  declared one as the fallback (the likely answer `open-questions.md` §9
  recorded before the user chose `detect`, as Q1 in the plan). The user chose
  `detect` as one more value of `--model` (plan D1). It is the simpler form:
  there is no precedence to resolve. Two things follow from that: a declared
  folder never opens a transcript, and an undetected call is never paced on a
  declared model that, in a mixed session, would be the wrong one.
- **D2. `SubagentStart` does not detect.** The subagent's transcript does not
  exist yet when it fires (`platform-findings.md` §16, every run).
  `detect_model` returns None for it before looking, skipping both the
  derived path and the search. The search would fail on every fan-out and
  walk the whole project directory each time: 17 ms over 9,750 files warm,
  and one project dir here holds 22,541. Here the port departs from the proof
  of concept, which searches and prints `unknown`. It also skips
  `<synthetic>` records, skips a torn last line that would abort the proof
  of concept's `jq`, and stops at 8 MiB (plan D4, §2 and D6).
  The cost is bounded: a Fable subagent launches past the Fable line, and its
  first tool call, which sees its own record in every Phase 0 run, is held on
  it. `--fanout-reserve` therefore does not reach `week:Fable` under
  `detect`.
- **D9. A missing per-model bucket is ignored** (the user's
  call, made in Phase 1 review). When `model` is the only window enforced and
  the caller matches no row, `decide` returns `region: "free"` rather than
  the hard blind brake. That covers an Opus call, an unread model and a
  `SubagentStart` alike. In the user's words: "If you are just supposed to
  hold on Fable and you don't have Fable information, you don't just stop
  and catch fire, you just run free." Without it, every such call in an
  `--enforce model` folder took "no usable buckets in snapshot", uncapped
  under the default `max_delay` (as it then was; §22 now bounds it), and froze
  the organizer until the harness timeout. The case it lets through: a Fable call whose `week:Fable` row is
  missing, because the renderer drops a row whose utilization is null, runs
  unpaced. The row was present in 35,330 of 35,330 samples.

  Rejected:
  - *a list of the families that have buckets*, so that only a known Fable
    caller with no row would brake. It fails safe, but it needs upkeep every
    time a per-model bucket appears;
  - *a blind hold, as under a declared model.* It freezes the organizer, for
    hours, on a bucket it never draws on.

  The early return is narrow on purpose. An empty snapshot still brakes
  blind, and so does one missing an enforced `session` or `week` bucket
  (the cp1252 misparse once left only `week:Fable`): that is "cannot see",
  not "nothing applies", and §11 and §17 still govern it.

  The rule does not depend on `detect`. It was first built for `detect`
  only, then extended to declared models at the user's request ("fix §12 the
  same way"). So `{"model": "opus", "enforce": ["model"]}`, which names a
  model with no bucket, runs free too, where it used to brake blind on every
  call (`open-questions.md` §12).

Detection is lazy and cheap. `wants_detection` gates it to a paced `detect`
rule that enforces `model`, after `paced_entry`, so an unpaced folder never
opens a transcript for pacing (the global reserve, §26, opens one only when a
per-model bucket is at its line). `run` tries it at most once per invocation, because a
frozen agent cannot change model while frozen. The backwards read
(`_last_model`) gives up after `DETECT_CAP` (8 MiB) and returns None, and
`detect_model` never raises: an exception would fail the hook open.
`model_tag` adds `model=<family>(detected|declared)` or `model=none` to
`brake` and `throttle` lines in `hook.log`, so a hold can be explained.

## 21. `install` raises Claude Code's subagent stall watchdog

Claude Code aborts a background subagent that makes no progress for
`CLAUDE_ASYNC_AGENT_STALL_TIMEOUT_MS`, 600000 ms by default (GitHub issue
#85265 reports the same cutoff killing healthy agents). A hold in the
`SubagentStart` hook is not progress. In `hook.log`, a Fable subagent was
braked at `SubagentStart` at 02:12:43Z on 2026-09-16, and its transcript ends
at 02:22:43Z with `Agent stalled: no progress for 600s`, to the second. A
probe on Claude Code 2.1.296 reproduced it: with the variable at 30000 in a
settings `env` block, a 75s `SubagentStart` hold killed the agent at 30s, and
at 150000 the same hold completed. So any hold there longer than the timeout
loses the agent instead of pacing it.

`install` therefore writes the variable into the account's `settings.json`
`env` block by default. That is unlike `--subagent-cache-*`, which is opt-in
because it trades money. This one trades nothing but stall detection, and
without it, pacing subagents does not work. The value is `HOOK_TIMEOUT` plus
the default 10 minutes (`STALL_TIMEOUT_MS`, 691800000), so even after the
longest hold the hook can take, the model keeps its usual allowance to the
first chunk.

It follows the TTL's round-trip rules (§8). A value the user set is never
replaced, only warned about if it is shorter than `HOOK_TIMEOUT`. What install
writes is recorded per settings file in `claude_settings_stall_marker.json`.
`uninstall` removes the key only while it still matches that record, and
drops the `env` block if that empties it. A record that matches is replaced by
a later install, which is how a future release moves its own value. The marker
is a file of its own so that an older niceclaude still reads the TTL marker
intact.

`per-account-state-plan.md` §E rejected writing an `env` block for
`NICECLAUDE_DIR`. Its reasons do not carry over. That variable also had to
reach the CLI, which never sees a settings `env` block, while this one is
read only by Claude Code. And "one more key in a file niceclaude does not
own" is answered by the marker, as it is for the TTL.

Accepted cost: a subagent genuinely stuck on the API (the issue reports
this for a few percent of runs on some models) is no longer cut off after
10 minutes. `status` warns when the key is missing or short. It checks only
this account's user settings and the shell; project and managed settings
can still override it.

---

## 22. A blind hold ends after `blind_delay`, and fails free

§11 and §12 together made a blind hold uncapped. With `max_delay` off, the
default, a hold the hook could not justify from data lasted until a usable
reading appeared or the harness killed the hook at `HOOK_TIMEOUT`, then 48
hours later. The user overruled the design that produced that:

> There should never be a stall forever situation. I would rather fail free
> than stall for forever.

It was not hypothetical: 870 of 11,422 samples in the author's `usage.jsonl`
carry no buckets at all, and `hook.log` held 41 `BLIND` lines. So a blind hold
now ends after `blind_delay` seconds and lets the call through, logged
`blind-release`. The next tool call refreshes and decides afresh, with no
memory of the last one, and if still blind holds up to `blind_delay` again.
The full plan is `blind-delay-plan.md` (B1–B6).

**Why 4 minutes.** `DEFAULT_BLIND_DELAY` is 240 because the cost being bounded
is the prompt cache, not the wait. A hold that outlives the 5-minute TTL makes
the next turn re-read its whole context cold, and an agent blind on every call
would pay that on every call, burning budget while doing no work. Under the
TTL, a long outage degrades to a slow, cache-warm crawl. Longer is opt-in
(`on --blind-delay`); `--no-blind-delay` writes an explicit `null`, the old
hold-until-seen behaviour; 0 never holds blind, and a negative value clamps to
0 rather than to off (`blind_delay_of`). It is resolved like `band_delay`, by
`off_or_num` through rule, `defaults`, then the constant, so a `policy.json`
with no key gets 240. That is the behaviour change, and it is intended.

**What counts as blind.** One rule, stated once as THE BLIND RULE in
`hook.decide` and cited everywhere else:

> A hard hold is blind if and only if no bucket that governs it has a wake
> strictly in the future that its reading supports.

The governing buckets are the hot ones, plus the banded ones whose OWN key is
latched — that bucket's descent from over its own line is still owed, and no
other bucket's is (§24). An unusable bucket, or one over the `m0` floor with
no reset clause, supports no wake. Nor does a wake
at or before now: `bucket_pace` clamps every wake to its window's reset, so a
past one means the window has reset since the reading and the reading bounds
nothing. That gives three blind holds, `no usable buckets in snapshot`,
`BLIND: snapshot Ns old and refresh failing`, and a hot hold where every hot
entry is wake-less. One supported wake anywhere and the hold is not blind,
however wake-less the rest. A soft (band) hold is never blind.

Rounds 1–4 of the Phase 1 review each found a defect in a classification built
from staleness and special cases, which is why it became one rule with
staleness left out of it. **Staleness justifies holding, never proceeding**
(§12). A stale reading above a line proves the true one is above it too, and
any wake it gives is finite, so that hold is a real brake and `blind_delay`
does not touch it; only `max_delay` does. The asymmetry runs the other way in
the soft-band branch, which is the one place `decide` refuses stale data,
because a band hold is a kind of proceeding.

A blind hold latches nothing, and so has nothing to run down from: a key is
published only for a bucket judged over its own brake line with its own wake
still ahead, which is the conjunction this rule reads. The trap that matters —
a band bucket with a future wake "justifying" a descent the hold never earned,
un-blinding it and resetting the blind clock — cannot be built at all once a
latch is discharged only against its own bucket (§24). A bucket that did
cross keeps its latch through a later
blind spell: the descent is still owed.

**The clock is per invocation.** `blind_start` in `run` measures continuous
blindness within one tool call, so no call costs more than `blind_delay` of
it. Blind from the first pass, it starts at the start of `run`, so the refresh
the hook tries first is on the clock; a hold that turns blind mid-way starts it
at the start of the pass that first saw it; a pass that data justifies resets
it. Once the allowance is spent, `run` starts no new refresh (except on the
first pass, whose refresh is what may cure a merely stale snapshot), because
`refresh_snapshot` is synchronous. One already in flight can still overrun the
deadline by up to its own 180s timeout. That overrun is accepted, not fixed.

**Caps combine.** `blind_delay`, `max_delay` and `band_delay` are all
ceilings, and the tightest one in force ends the hold. The nap is bounded by
the blind deadline as by the others, never below 1s. A tie goes to
`blind-release`, since "we could not see" is the truer account; when
`max_delay` falls strictly first, its existing `max_delay-release-WHILE-BLIND`
label says the same. `status` prints a `blind_delay` line beside `band_delay`,
and its blind verdict names whichever knob will let the call through.

Rejected:

- *An uncapped blind hold*, the previous design. It is the stall-forever the
  rule forbids, on an outage the hook can do nothing about, and its only
  ceiling was the harness's silent kill, which logs nothing.
- *A cap that also releases holds data justifies*, i.e. `blind_delay` in
  `max_delay`'s place, or `max_delay` on by default. That proceeds while known
  to be over the line, which spends the ceiling the tool exists to protect;
  §11 keeps that opt-in. Bounding only the hold that cannot see keeps every
  real brake exactly as long as it was.
- *A blind allowance remembered across calls.* It would need state the hook
  does not keep, and the next call's refresh is the better test of whether
  the outage is over.

---

## 23. A reading whose window has rolled is void, not a position

`bucket_pace` computed `elapsed = (now - start) / window` with no upper bound,
so once `now` passed a bucket's reset the pace lines ran off the end of a
window that no longer existed: on a snapshot left by a daemon stopped two days
earlier, a session row priced in the hundreds of percent and marked `clear`
(README's *A reading whose window has rolled* carries the transcript). The
verdict that reading produced was right only by accident — `free` plus
`degraded` falls through to the blind branch, and nothing on that path
reasoned about the rolled window at all.

Such a reading is now **void**. It is not a lower bound on current usage, since
the window it measured was zeroed, and not evidence of headroom, since the
window running now has never been observed. So it lands where this codebase
already sends "cannot see": a blind hard hold, bounded by `blind_delay` (§22).
`decide` gives it a reason of its own, `<key>: window reset since this
reading`, rather than the wake-less arm's false `over floor`, and `status`
reports how long ago the window reset and calls the reading void instead of
printing lines for it. The full decision record is `expired-window-plan.md`
(E1–E14).

Expired is `now > resets + RESET_JITTER` — 120s, moved into `_shared.py` so
`cli` and `plot` stop keeping their own copies. The slack absorbs the server
rendering one reset instant a minute either way (`platform-findings.md` §3,
*Rendering jitter*), which without it would void two minutes of perfectly good
readings at every window end; inside it the lines clamp to their final height
rather than extrapolating, so `elapsed` now never exceeds 1.0 anywhere (E1,
E2).

The void return carries every key a live one carries, and fails toward holding
(`region: "over"`, no wake), because §11 fails open on a crash: a partial
shape that broke some forgotten consumer would not degrade one reading, it
would stop pacing the folder altogether (E3). Its `allowed` and `low` sit on
the `m0` floor only so a formatter cannot raise: a crash guard, never a line
that was in force, and no consumer may present them as one. Expiry is per
bucket, so an expired session beside a week bucket genuinely over its line
still produces a confident, non-blind hold on the week's own wake (E9). And a
void reading voids CONTENT without ageing the FILE, which `run`'s freshness
gate cannot see, so `decide` publishes the state on the verdict and `run`
forces one refresh on the first pass whatever the file's age (E6).

**The floor, not the void, for a position that is merely unreadable.** Three
other states reach `bucket_pace` with no usable window position: a
`window_seconds` of 0 or -5 or a quoted `"18000"`, a non-numeric
`resets_epoch`, and a reset clause so far ahead that the window it implies has
not *begun*. All take the `m0` floor shape with no wake, because garbage in the
window POSITION does not make the pct garbage — the pct is an independent and
typically fresh measurement, and the floor is already this codebase's answer to
"fresh pct, no usable position" (§11's freshly-rolled exception). It still
brakes whenever `pess > m0`, so nothing is allowed that a missing reset clause
would not also allow. A non-numeric `pct` is the opposite case and takes the
function's documented `None`, which `decide` files as unusable and THE BLIND
RULE classifies blind (E13).

Two of those were live defects rather than tidiness. A `window_seconds` of 0,
or a quoted one, raised out of the arithmetic into §11's fail-open and left the
folder unpaced on every call; and a not-yet-begun clause solved a wake most of
a day out that `decide` read as real, which made the hold confident and so
unreachable by `blind_delay` — the stall §22's rule forbids. Both needed the
whole floor shape rather than clamped lines, and that is the transferable part:
it is the missing wake, not the two numbers printed, that decides blind versus
confident (E12, E13).

Rejected:

- *Clamping `elapsed` to 1.0*, the obvious fix. It makes the display sane and
  the braking wrong: a stale 95% session reading would then sit permanently
  over the brake line's final height of 92% (`100 - m1` at the shipped
  margins) and brake on a window that reset days ago. The runaway
  extrapolation was the only thing preventing that, so the reading has to be
  voided rather than re-anchored.
- *Rolling the window forward* — treating an expired bucket as a new window at
  `resets` with 0% used. Sound when the snapshot is fresh, unsound when it is
  stale, so it would need gating on `degraded`: more policy surface for a case
  already covered. It is also factually wrong, since a session window starts at
  first activity and does not tile, so after a long idle there is likely no
  live window to roll into and `resets + k*window` fabricates one.
- *Validating `state.json` at load time* instead of in `bucket_pace`. That
  splits one judgement across two places, which is what centralising
  `bucket_pace` was for.
- *A void state of its own for a window that has not begun.* It needs no new
  state: "no usable window position" is precisely what the `m0` floor exists
  for, and a second one would be surface for no evidence.

---

## 24. A descent is owed to the bucket that earned it

`hard` was one boolean for the whole verdict while the pace lines are per
bucket. `decide`'s running-down branch discharged it against `max(h[2] for h in
banded)` -- whichever banded bucket woke last -- so a hold earned by the
session crossing its own brake line was run down to the WEEKLY throttle
whenever the week happened to be sitting in its band. In one measured case at
the shipped margins -- the session 30% against its own line of 22.4%, the week
50% against a weekly line of 52.0% -- a brake that solved to 0.9h still had
11.1h to run half an hour later, and by an hour in the session was free and
gone from the reason: the agent was held solely by a band it had wandered into.

`hard` is now `latched`, a set of bucket KEYS. `decide`'s hot branch publishes
the keys it judged over their own brake lines, `run` accumulates them across
the invocation, and the running-down branch takes `due` -- the latched subset
of `banded` -- and runs to `max(h[2] for h in due)`. `bucket_pace` already
solved every bucket's release against its own throttle line, so nothing new is
computed here; the defect was only `decide` aiming at the wrong one. The full
record is `per-bucket-latch-plan.md` (§1.1 for the cycle that re-armed the
latch on the next tool call, L1-L7 for the decisions).

**Only a bucket with a real wake latches.** The key comes from the hot branch
alone and only for an entry whose own wake is still ahead -- the same
conjunction THE BLIND RULE reads (§22). An unusable, expired or floor-judged
entry never saw a brake line and so owes no descent; a reading in the jitter
zone did see one, but its elapsed is clamped and it solves no instant to run
down to. Every other branch publishes an empty latch, which is what made
`run`'s old `not soft and not blind` guards redundant: a soft or a blind
verdict now carries nothing to latch, and the trap they were written for -- a
blind hold latching and then being "justified" by any band bucket's future
wake -- cannot be built out of a latch that is discharged only against its own
bucket.

§4a's hysteresis guarantee survives per bucket, and loses only its export to
buckets that never crossed anything (L5, L6).

**Two consequences a user sees.** A descent now commonly ends with an unlatched
sibling still in its band, which is a soft hold -- priced as §4a prices a band
inherited at the end of a descent, nothing at all once that descent has outrun
the knob -- and released under a label of its own,
`band-release-after-descent`. That label is
gated on the latch rather than on how the hold opened, so a hold that opened
blind and later became an ordinary throttle keeps the plain `band-release`. And
some holds that were confident are now blind, bounded by `blind_delay` (§22),
because a sibling's band reading supports nothing. The doctrine survives where
it is honest: a stale reading of the latched bucket ITSELF still supports its
own descent (§12).

Rejected:

- *One latch, gated on "any banded bucket has a supported wake".* That is the
  defect with per-bucket plumbing around it: the hold is still discharged
  against a bucket that earned nothing.
- *Giving `status` a latch of its own so that it stops disagreeing.* A one-shot
  command would have to invent where the hold began, and one that guessed would
  disagree with the hook in the other direction and more often (L7). The
  disagreement it keeps is no longer an edge case -- mid-descent, `status`
  prices that instant as a throttle of `band_delay` per call while the hook
  holds hard to the earner's own throttle line -- and the latch the hook
  actually holds is what `per-bucket-latch-plan.md`'s part B, publishing it
  so `status` can show it, would publish.

## 25. A per-account override of every paced folder's windows

`niceclaude override-off <windows>` and `override-on <windows>` force windows
off or on in every paced folder, without editing a rule. The case it serves is
a free reset of the usage limits: the budget it will wipe is worth burning, so
the weekly lines should stop holding work back everywhere until it lands. The
alternatives were `on --enforce` per folder (and remembering which ones to put
back) or `global off`, which drops the 5-hour line too. The settled design is
`override-plan.md` (D1-D6); what follows is the shape and the two questions
the plan left to implementation.

**The effective set is `(rule - forced_off) | forced_on`**, taken after
`normalize_enforce`, in one helper (`_shared.enforce_sets`) that `decide` and
`cmd_status` both call, so `status` cannot disagree with the hook. An empty
result runs free: `decide` returns before its no-usable-buckets branch, which
would otherwise brake blind on every call, and `run` returns `override` before
it reads the snapshot, so a folder enforcing nothing never pays for a refresh.
(With the global reserve on, §26, such a folder reads the snapshot under the
reserve's own refresh rule instead.)
`wants_detection` and `model_tag` read the same effective set, so a forced-on
`model` under `detect` is detected per call and a forced-off one is not.

**A hold the override ends says so.** The override is re-read every pass, so
a change mid-hold reaches the frozen agent within a chunk. One rule, in
`hook.override_ended`, decides the label: a release is `override` iff the
override differs from the one in force when the hold began AND `decide`
under that original override, on the same snapshot, would hold hard. It is
applied at the two exits a change can cause, the not-braked exit and the
soft (band cap) exit; otherwise each keeps its normal label. The
`max_delay` and `blind_delay` releases keep theirs regardless, being caps
that release whatever the override did. An override that leaves nothing
enforced is labelled `override` without that rule: before the snapshot is
read with the reserve at 0, and at the not-braked exit with it on (§26). The
real `decide`,
and the `band-release-after-descent` label, see only the latches of windows
still enforced; the counterfactual sees every latch the invocation earned,
since it asks about the hold as it began.

**It cannot pace anything.** `paced_entry` (the `global.enabled` check, then
the rule) runs first and the override is read only after it matched, so `off`
folders, unmatched folders and `global off` are untouched, and an unpaced
folder never opens the file. (Since §26 the file also holds the account's
`global` switch, so `run` reads it in every folder while the global reserve
is on; its forced windows still change only a paced rule's set.)

**Per account, not in `policy.json`.** Rules are about folders and shared;
an override is about one account's budget. It lives at
`<data>/override.json`. Under `NICECLAUDE_DIR` that one directory serves every
account, so they share it, as they share everything else there.

**A malformed file is no override.** `override_sets` accepts only a dict of
`off` / `on` lists of known window names; anything else reads as no override,
which fails toward pacing for a forced-off window and loses a forced-on one.
`status` and `list` print that the file is unreadable rather than staying
quiet, and the next `override-*` command rewrites it.

**Not stamped with the account key** (plan trap 6). `state.json` carries
`config_key` because a snapshot is data one account can publish into a
directory another account reads -- under `NICECLAUDE_DIR`, or from a
pre-upgrade daemon writing into the root (§19). The two cases a stamp could
address here do not need one. A hook that has lost `CLAUDE_CONFIG_DIR` is
keyed as the default account in full -- its `ACCOUNT_KEY`, its snapshot, its
override -- so a stamp would compare the default key with the default key and
pass; it would catch nothing. And under `NICECLAUDE_DIR` the plan's decision
(D3) is that the override is shared, so a stamp that made each account ignore
the others' override would be working around exactly what was decided. Only
the CLI writes the file, always from the current account's own data dir.

**Kept by `uninstall`** (plan trap 7). There is no reset command; `uninstall`
already keeps `policy.json`, the logs and the snapshot because it "stops
pacing, it does not forget your configuration", and the override is
configuration. Since it comes back into force on reinstall, `uninstall` names
it when one is set.

**Smaller choices**, the plan's implementer defaults, all followed: a bare
`override-on` / `override-off` prints the override; unknown window names, and
`clear` mixed with names, are refused (not passed through `normalize_enforce`'s
fall back to everything); `status` and `list` both carry the banner; each
direction records when its own command last set it (a move out of a set
leaves its time alone, and an emptied set has none); and each change is
logged as `override`, never under a brake verb. The file is rewritten rather
than deleted when both sets are emptied, because `write_atomic` already
retries the replace Windows can refuse while a hook holds the file, and a
delete has no such path.

Rejected:

- *Reading the override in `paced_entry`.* That function answers "is this
  folder paced", which the override must never change.
- *Letting an emptied set fall back to everything,* as a malformed `enforce`
  does. That fallback exists for broken config; an override emptying the set
  is a deliberate choice (D4).

## 26. A global reserve on every window, and a per-account `global` switch

Pacing protects only folders with a rule. An unpaced folder, which is every
ad-hoc session, could run a week or a model's bucket to 100% and lock the
account out of everything until the reset. The reserve is a floor of
headroom nothing spends by accident. The settled design is `reserve-plan.md`
(R1-R6); what follows is the shape and the choices the plan left open.

**The rule.** `global.reserve` in `policy.json`, one number for the install
(shared by every account), default `DEFAULT_RESERVE` (4), 0 for off. A window
holds when its REPORTED `pct >= 100 - reserve`, not `pess`, so "status says
96%, it freezes" at the default. The hold runs until that window's
`resets_epoch`; several at once, until the last. It applies in every folder,
to `session`, `week:all models` and each per-model bucket, and nothing
narrows it: not a rule's `--enforce`, not `override-off`, not `max_delay`. To
burn past it before a free reset the user sets `niceclaude reserve 0` and
back.

**One computation.** `_shared.reserve_scan` judges every usable bucket
against the line, and `reserve_applies` says whether a row binds a caller.
`hook.decide` folds the result into its verdict through `with_reserve`, so a
paced folder has one hold, not two, taking the later wake (trap 3). `status`
reads the same rows for its RESERVE marks and asks `decide` for its verdict
(trap 4). A reserve hold in a folder nothing paces is a full verdict with
`paced` False and `braked` True, every key the hold loop reads present
(trap 2); the bare `{"paced": False}` is returned only when nothing holds.
Every full verdict carries `reserve`, saying whether the reserve is part of
the hold.

**Per-model buckets, as under `--model detect`, whatever the rule says.** A
bucket at the line holds only a caller whose detected family matches it
(`model_matches`), so Fable at 97% leaves Sonnet and Opus running. Detection
is lazy: `run` opens the transcript only when some per-model bucket is at
the line (`reserve_wants_model`), at most once per invocation as before. An
undetectable caller is bound by no per-model bucket, which is what
`--model detect` already does with an unknown model (model-detection D1);
session and week still bind it. So does a `SubagentStart`, where detection
never looks (D2): the subagent's first tool call is what gets held.

**What holds, and what is blind.** A row at the line with its reset ahead
holds until that reset, and is a supported wake. A row at the line with no
reset ahead to wait for -- no reset clause, a window whose clause puts its
start in the future, or inside the `RESET_JITTER` slack past its printed
reset -- re-checks on the chunk and supports nothing, so a hold resting only
on such rows is blind and `blind_delay` ends it (THE BLIND RULE, §22).
A void reading at the line (the window rolled since, §23) is blind as well,
and forces a refresh, which is R2's "a refresh is due; if none can be had,
the hold is blind". A void reading below the line, and an unusable bucket,
hold nothing: they are not readings (trap 6). Beside a hard pacing hold an
unsupported reserve row changes nothing, so the verdict is left as pacing
made it, `reserve` False, and `hook.log` names the hold actually in force.

**`max_delay` does not cut it short** (*implementer default*). While some
reserve row has its reset ahead, `with_reserve` clears the verdict's
`max_delay`; once the reserve clears, the next pass restores it, measured
from the same `brake_start`, so a pacing hold beside it then releases at once
if its own cap has passed. A blind reserve hold keeps `max_delay` and
`blind_delay`, like any other blind hold: there is no reading for the reserve
to be absolute about.

**The global switch gets a third state, and becomes per account.**
`on` (pacing and the reserve), `off` (both: still the one switch that turns
the tool off), `reserve-only` (pacing suspended, the reserve kept). The
account's state is the `global` key of its `override.json`, with
`global_since`; missing, unknown, or in a file `override_sets` rejects, it
reads `on`, which fails toward pacing. The legacy shared `global.enabled` in
`policy.json` is still read: false turns every account off. `global off` and
`global reserve-only` write only the account's key; `global on` writes it
`on` and removes the shared flag (missing means on, and nothing writes it
false any more), and says so when that turns other accounts back on.
`_shared.global_state` is the one resolver, so `status` names the level that
is off. `override-*` carries the key over when it rewrites the file. Under
`NICECLAUDE_DIR` the switch is shared, as the override is (§25).
`uninstall` keeps it and names a switch that is not `on`.

**The hot path.** `run` reads `policy.json` first. The shared flag false
returns at once; so does an unpaced folder with the reserve at 0. Only then
is `override.json` read, now in every folder while the reserve is on, and an
account switched `off` returns before the snapshot. So with the reserve at 0
or the global state off, an unpaced folder reads `policy.json` (and, for the
account's own `off`, `override.json`) and no snapshot. Measured as a
subprocess against an unpaced folder with a fresh snapshot, median of 400
interleaved runs: 24.01ms before and 24.17ms after at the default reserve,
24.00ms and 24.02ms with the reserve at 0. No import was added.

**Freshness where nothing paces (R5),** in `hook.reserve_refresh_due`, kept
apart from the paced rule. A missing or foreign snapshot, one with no
timestamp, or one with no usable window is refreshed; if that fails, the
reserve holds blind (`NO_READING`) and `blind_delay` from `defaults` lets
the call through. A snapshot older than `MAX_STALE` is refreshed only when
some window's last reading is within `RESERVE_NEAR` (20) points under the
line, `100 - reserve - RESERVE_NEAR <= pct < 100 - reserve`; one already at
the line holds on the stale reading. A window at the line whose printed
reset has passed, in a snapshot sampled before that reset, is refreshed at
once (`hook.reserve_reset_due`, applied in every folder, paced or not, to
reserve rows only; pacing's buckets keep pacing's rule): that is the moment
a reserve hold on it ends, and inside the
`RESET_JITTER` slack `bucket_pace` does not yet call the reading void, so
neither staleness nor expiry would ask. A sample taken after the reset stops
the asking, so a successful refresh is not repeated every chunk; a failing
one follows `run`'s backoff (`REFRESH_BACKOFF`), and the row, having no
reset ahead, holds blind until `blind_delay` lets the call through -- at
the reset plus `blind_delay` (240s) at the defaults, re-trying the refresh
on the backoff meanwhile. A window that rolled since an at-or-near reading
is refreshed on the first pass, and later only once the file is stale, so a
hold does not re-run a subprocess every chunk. Paced folders otherwise keep
their own rule, and the reserve reads the same snapshot.

*Amended 2026-12-11: no blind hold where nothing paces.* The `NO_READING`
hold above is gone from folders with no pacing in force (no rule, an `off`
rule, `global reserve-only`). The refresh is unchanged, but when it fails
the call goes through at once: `decide` returns `{"paced": False}`, logs no
brake, and sleeps for nothing. A reading at or over `100 - reserve` still
holds there as before, a stale one included, and so does a fresh one with
no reset clause, or one sampled at or after its own printed reset inside
the `RESET_JITTER` slack, whose window may still be live (both blind, so
`blind_delay` bounds them). A reading at the line whose window has passed
its printed reset since the snapshot was taken -- void, or a reset between
the snapshot's `ts_epoch` and now (`hook.reserve_rolled`, the same test as
`hook.reserve_reset_due`; no timestamp counts as before the reset) -- is not
seeing, so there it counts as no reading: refreshed first, then let
through. (A hold on a reading taken after its reset ages out at reset plus
`RESET_JITTER` with no reset after the reading to trigger a refresh, so
`run` refreshes there itself before it lets any unpaced reserve hold go.)
A hold that loses
its reading that way, or to a deleted or foreign snapshot, releases as
`reserve-no-reading` rather than `reserve-cleared`, which keeps meaning the
window was seen to clear. A paced folder is unchanged: it keeps the blind
hold on a rolled reading, and on no reading `NO_READING`
where pacing has not already braked (an override that emptied the set). The
user: "If a folder is not paced, blind should not hold. However blind in a
paced folder should still hold. The global reserve should work regardless:
if you can see and you are over the global reserve you need to hold." With
no snapshot on a machine, the old rule made every tool call in every unpaced
folder wait out `blind_delay`, against the promise that an unpaced folder is
a no-op; `tests/smoke_installed.py` caught it. Tests:
`test_missing_or_foreign_refreshes_then_lets_an_unpaced_call_through`,
`test_an_unpaced_verdict_with_no_reading_does_not_hold`,
`test_a_paced_folder_with_no_reading_still_holds_blind`,
`test_void_and_unusable_buckets_are_not_readings`,
`test_an_unpaced_reading_at_the_line_with_no_reset_still_holds`,
`test_an_unpaced_reading_taken_after_its_reset_still_holds`,
`test_run_holds_an_unpaced_reading_taken_after_its_reset`,
`test_an_aged_out_unpaced_hold_looks_again_before_letting_go`,
`test_an_unpaced_reserve_hold_that_loses_its_reading_says_so` in
`tests/test_reserve.py`.

Two readings of R5 that the plan left open:

- *Every per-model bucket counts toward that refresh, whoever the caller.*
  Telling them apart needs the transcript, which R3 opens only for a bucket
  at the line. The cost is a refresh a non-matching caller might have
  skipped, at most once per `MAX_STALE` while refreshes succeed.
- *A stale reading inside the zone whose refresh fails is used as it is,*
  not held blind. R5 names only a missing or foreign snapshot as blind, and
  a blind hold on every call in every folder whenever the network is down
  and some window is above 76% at the default would be the stall §22 exists
  to prevent. A stale reading already at the line still holds.

**Release labels.** A reserve hold's release reads `reserve-off` when the
reserve was set to 0 and `reserve-cleared` when its window cleared
(and, since 2026-12-11, `reserve-no-reading` when its reading went away,
per the amendment above); the
kill switch keeps `unpaced`, and an override that emptied the set keeps
`override`. A reserve brake's reason starts `reserve`, e.g.
`reserve week:all models 97% >= 96`, so `grep ' brake '` still counts it and
the paired brake/release invariant holds.

**Smaller choices**, the plan's implementer defaults: the verb is
`niceclaude reserve <percent>`, bare printing the value; `reserve-only` is
the third state's name; the CLI refuses a reserve above `RESERVE_MAX` (99),
and a hand-edited `policy.json` clamps to it, so a fresh window at 0% never
holds; `DEFAULT_POLICY` carries no `reserve` key, so the default applies to
new and old installs alike. The test suite pins `NICECLAUDE_BIN` to a path
that does not exist (`tests/conftest.py`), because a test that runs the hook
in an unpaced folder with no snapshot would otherwise spawn the real
`niceclaude refresh`.

Rejected:

- *Comparing `pess`.* It would freeze at a displayed 95 under a reserve of 4.
- *A separate on/off switch for the reserve.* 0 is off.
- *Letting the rule's `--enforce` or the override narrow it.* The reserve is
  the one ceiling that holds whatever a folder or an account has relaxed.
- *A second hold loop for the reserve in paced folders.* One verdict, one
  hold, the later wake.
