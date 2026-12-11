# niceclaude

Pace Claude Code background work against its own usage windows, so unattended
work yields budget to whatever you do in the foreground.

Unix `nice` lowers a process's scheduling priority so it yields CPU to more
important work. `niceclaude` lowers a Claude Code session's *budget* priority so
it yields tokens to your foreground sessions. Same idea, different resource.

## The pace line

Every usage window has a start, an end, and a percentage consumed. If you are
`f_t` of the way through the window's *time*, you should be at most `f_t` of the
way through its *budget*:

```
allowed(f_t) = m0 + f_t * (100 - m0 - m1)
```

`m0` is a starting grubstake (the pure diagonal would permit 0% at 0% elapsed,
so nothing could ever begin). `m1` is an end-of-window reserve, so you come in
under the wire rather than exactly on it.

Above the line, the agent sleeps until the line rises to meet it. Usage never
falls, so the wake time is solvable in closed form — but it is recomputed on
every poll rather than committed to, because your foreground session and any
sibling agents draw on the same account-global budget and can push it later
while you wait.

This needs no day-of-week policy. Skip a day and headroom accumulates on its
own; hammer it in the foreground and background work goes quiet until the line
catches up.

A reading only prices the window it was taken in: once that window has reset,
the line is not stretched past its end to meet the reading, and the reading is
discarded instead — see
[a reading whose window has rolled](#a-reading-whose-window-has-rolled).

## Install

Not on PyPI yet — the release pipeline is in place but no version has been cut —
so install from git:

```bash
uv tool install "niceclaude[plot] @ git+https://github.com/JEL-LL/niceclaude"
```

Drop `[plot]` if you would rather not pull in matplotlib; everything except
`niceclaude plot` works without it.

### Updating a git install

`uv tool upgrade niceclaude` does **not** work here. It compares against an
index, finds no newer *version*, and reports *"Nothing to upgrade"* — the version
string in `pyproject.toml` has not moved, so from uv's point of view nothing has.
It never re-pulls the ref. The upgrade appears to succeed and you keep running
the old commit, which is a worse outcome than an error.

Re-run the install instead, with `--force`:

```bash
uv tool install --force "niceclaude[plot] @ git+https://github.com/JEL-LL/niceclaude"
niceclaude stop && niceclaude watch &   # the daemon holds the old code in memory
niceclaude install                      # idempotent; only writes if something changed
```

`niceclaude version` prints the installed version, read from the distribution's
metadata rather than from a literal in the source, so it reports what is actually
installed. Be aware of what it cannot tell you: for a git install the number does
not move between commits either, so two builds many commits apart both report
the same thing. To tell whether the *code* is current, check that a command you
expect is present (`niceclaude --help`) and that the plumbing is in place
(`niceclaude status .` distinguishes "registered" from "fragment only").

All three matter:

- `--force` is what makes uv discard the cached checkout and re-clone the ref.
- The **daemon is a long-lived process**, so it keeps running the old module until
  restarted. The hook is fine without this — it is a fresh process per tool call,
  so it picks up new code immediately.
- `niceclaude install` re-registers in case the hook path moved (a rebuilt tool
  venv can land elsewhere). It updates in place rather than adding a second
  registration, and prints `(already registered)` when there was nothing to do.

Verifying you actually moved is the awkward part, because `uv tool list` prints
the version from `pyproject.toml` — which is exactly the string that does not
change between commits. The revision uv resolved is recorded here:

```bash
grep -o 'rev = "[^"]*"' "$(uv tool dir)/niceclaude/uv-receipt.toml"
```

Pin a ref by appending it — `...@v0.1.0` for a tag, `...@<sha>` for a commit.
A `--force` reinstall is then the only thing that moves you off it, which is the
point of pinning.

If your install came from a local clone rather than the URL (the receipt says
`directory = ...` instead of a git ref), the equivalent is
`uv tool install --force ".[plot]"` from inside that clone after a `git pull`.

To hack on it, install from a clone instead:

```bash
git clone https://github.com/JEL-LL/niceclaude && cd niceclaude
uv tool install --editable ".[plot]"   # source edits take effect with no reinstall
```

Then wire it up:

```bash
niceclaude install                     # registers the hook in ~/.claude/settings.json
niceclaude on ~/projects/nightly --model opus
niceclaude watch                       # the poller (run it under systemd, a
                                       # container entrypoint, or just &)
```

That is the whole setup. `claude` is then launched normally, from anywhere — the
hook is registered once and every session consults the policy, so turning pacing
on or off is only ever `niceclaude on` / `niceclaude off`. Folders with no
matching rule are not paced: the hook answers *"is this folder paced?"* from
`policy.json` alone. The one thing that still applies there is the
[global reserve](#a-ceiling-on-every-window-the-global-reserve), which reads
the snapshot already on disk and almost never refreshes it, so an unpaced tool
call still costs about 20ms.

Every command has a full page. `niceclaude help on` (or `niceclaude on --help`)
says what the command does and what it reads and writes, describes each argument
with its default, and gives examples. `niceclaude help` alone lists the commands.

`install` **merges** into `~/.claude/settings.json` rather than writing it. Your
`model`, `permissions`, and your own hooks — including other hooks on the same
two events — all survive, and a file it cannot parse is refused rather than
overwritten. Running it twice updates in place instead of registering the hook
twice. `niceclaude uninstall` removes exactly what it added and leaves policy and
logs alone.

`install` also sets `CLAUDE_ASYNC_AGENT_STALL_TIMEOUT_MS` in that file's `env`
block, to the 8-day hook timeout plus 10 minutes. Claude Code kills a background
subagent that makes no progress for 10 minutes by default, and a hold is not
progress, so without this a subagent held longer is reported `Agent stalled`
and lost rather than paced. A value you have set yourself is left alone, with a
warning if it is too short; the value install writes is recorded in
`claude_settings_stall_marker.json` in the data directory, and `uninstall`
removes it only if it is still unchanged. `status` warns when the key is
missing. The trade: a subagent truly stuck on the API is no longer cut off at
10 minutes.

`install --subagent-cache-1h` (or `--subagent-cache-5m`) also sets Claude Code's
`subagentPromptCacheTtl` in that same file, in the same write. It is opt-in:
without a flag the key is left exactly as found. The value written is recorded in
`claude_settings_marker.json` in the data directory, and `uninstall` removes the
key only if that record exists and the key still holds the value it records — a
value you set yourself, or changed afterwards, stays. See
[Subagents and the 5-minute cache](#subagents-and-the-5-minute-cache) for when
either is worth it.

To exempt a single session, set `NICECLAUDE_OFF` to any non-empty value:

```bash
NICECLAUDE_OFF=1 claude          # this session is not paced, wherever it runs
```

That is the one exemption settings files cannot express, and the reason a global
install is safe — see below.

Pure Python. No `jq`, no shell dependency, so it runs the same on Linux, macOS
and Windows.

Dependency-free on Linux and macOS. On Windows it declares `tzdata`, because
Windows ships no timezone database and `/usage` prints IANA zone names — without
it the reset time has to be inferred as machine-local, and when that inference
is wrong the error is a whole UTC offset in a direction that can permit
overspending. The hook itself never touches timezones (it reads a precomputed
epoch), so the hot path is stdlib-only on every platform.

The hook is a separate entry point (`niceclaude-hook`) targeting a module that
imports only `json`, `os`, `sys` and `time`. That is not fussiness: it runs on
every tool call in every agent and subagent, and routing it through the main CLI
module would drag in `argparse`/`re`/`subprocess` and cost ~13ms a call.
Measured: 16ms for the minimal module, 29ms via the full CLI, and 16ms for the
bash+jq implementation this replaced — the shell version was no faster, because
it spawned `jq` two or three times per invocation.

## Why the hook is installed globally, and how it is exempted

This reverses an earlier decision, so both halves are worth stating.

Hooks merge additively across settings scopes, and a narrower scope cannot
un-register one defined in a broader scope. So `install` originally wrote only a
`--settings` fragment, on the reasoning that a global install could never be
exempted, and would therefore silently pace foreground work.

The constraint is real. The conclusion was not, for two reasons:

- **The hook does not pace where no rule matches.** It resolves the folder
  policy first, from `policy.json` alone, and only the global reserve -- a
  ceiling at `100 - reserve` percent of a window, 96% by default -- applies
  there. That ordering exists for a different
  reason — getting it wrong made unpaced folders pay a ~2s `/usage` refresh per
  tool call whenever the snapshot was stale — but it also means a global install
  changes nothing outside the folders you explicitly named.
- **The exemption does not have to live in settings.** `NICECLAUDE_OFF` is
  per-*process*, which is strictly finer-grained than any settings file: it
  exempts one session, in one shell, wherever that session runs. Settings scope
  could never have expressed that.

What the old shape bought in exchange was steep: `niceclaude on <folder>` looked
like the whole interface but silently did nothing unless you also remembered to
launch with `--settings`. A pacer that looks installed while doing nothing is the
failure mode this tool works hardest to avoid everywhere else, and the install
story was quietly committing it. `niceclaude status` now reports whether the hook
is registered at all, so the two facts — *is this folder paced* and *is anything
positioned to pace it* — can no longer be confused.

The fragment is still written, and `claude --settings <fragment>` still works, for
anyone who wants foreground sessions to be not merely exempt but hook-free.

## Policy

Folder-scoped, with subfolders inheriting and longest-prefix winning:

```bash
niceclaude on  ~/projects/nightly --model opus
niceclaude off ~/projects/nightly/vendor     # carve out a subtree
niceclaude status .                          # which rule matched, and why
niceclaude global off                        # break glass: release everything
```

`policy.json` is re-read on every tool call, so turning pacing on or off takes
effect on an already-running agent at its next checkpoint. No restart.

### Pacing everything, and what `global` actually does

`niceclaude global off` / `global on` is a **master kill switch only**. `off`
suspends every rule, and the global reserve, at once; `on` restores them.
`global reserve-only` suspends the rules but keeps the reserve. It never
*enables* pacing anywhere — a folder is paced if and only if some rule matches
it, and `global` just gates whether those rules are consulted. It defaults to
on, so `global on` is only ever an undo for a previous `off` or
`reserve-only`.

The switch is **per account**: it lives in the account's `override.json`,
beside its snapshot, so suspending pacing for one account leaves the others
paced (under `NICECLAUDE_DIR` every account shares it, as they share the
override). Older versions kept it in `policy.json` as `global.enabled`; that
is still honoured, and `false` there still turns every account off.
`niceclaude global on` clears it, which turns every such account back on, and
says so. `status` names which level is off.

To pace everything, pace a folder that contains it. The filesystem root is a
valid rule and works as a catch-all:

```bash
niceclaude on  / --model opus          # or `niceclaude on C:\ --model opus`
niceclaude off ~/projects/urgent       # then carve out what should run free
niceclaude on  ~ --model opus          # narrower catch-all: just your home dir
```

Longest-prefix still decides, and the root is the shallowest rule there is, so
every existing rule keeps overriding it and carve-outs work exactly as before.

Two agents in the *same* folder necessarily share a policy. Either pace the
**subdirectory** the worker runs in — longest-prefix only matches downward, so a
parent stays untouched — or start the supervisor with `NICECLAUDE_OFF=1`, which
exempts that session without touching the policy at all.

## Pacing against only some windows

Not every project should answer to every window. A project you are actively
tending wants the 5-hour line to smooth it out, but the weekly line exists to
protect budget for days you are *not* here — so it has no business throttling
work you are doing right now.

```bash
niceclaude on ~/projects/alpha --model opus --enforce session
```

`--enforce` takes any combination of `session`, `week` and `model` (the
per-model weekly bucket). The default is all three. `niceclaude status` prints
which windows a folder answers to and marks the rest `ignored`, so it never
lies about what is actually being enforced. (Under `--model detect`, with
`model` enforced, a per-model row reads `per call`; see
[Declaring the model](#declaring-the-model).)

This is what makes pacing useful in the *foreground*: several projects worked
round-robin can each be smoothed across their 5-hour block without any of them
being held back by a weekly budget you are deliberately spending.

### Overriding the windows everywhere at once, for one account

Sometimes the right `--enforce` set is temporary and account-wide. A free
reset of the usage limits is coming, and the budget it will wipe is worth
spending: the weekly and per-model lines should stop holding work back in
*every* paced folder until the reset lands, and then go back to what each rule
says. `override-off` does that without editing any rule:

```bash
niceclaude override-off week,model   # a free reset is coming: burn the week
niceclaude status .                  # banner confirms; rows show "forced off"
# ... reset lands ...
niceclaude override-off-clear        # back to every rule's own --enforce
```

`override-on` is the mirror image, forcing windows on even where a rule's
`--enforce` leaves them out. Each takes the `--enforce` spelling, and:

- **A list replaces that direction's set.** To un-force part of it, run the
  command again with only what should remain. `override-off-clear` (or
  `override-off clear`) empties the forced-off set and leaves forced-on alone;
  `override-on-clear` is the reverse. With no argument either command prints
  the current override.
- **A window is never forced both ways.** Naming it in one direction takes it
  out of the other, and the command prints the move
  (`week: was forced off, now forced on`).
- **It only changes what already-paced folders enforce.** A folder with no
  rule, or an `off` rule, stays unpaced under `override-on`, and `global off`
  still releases everything. A folder left enforcing nothing runs free of
  pacing.
- **It does not lift the global reserve.** `override-off week` stops the
  weekly *pace line* holding work back, but the week still holds at
  `100 - reserve` percent used. To burn past that too, set `niceclaude
  reserve 0` for the burn and put it back afterwards (see below).
- **It is per account.** The override lives in the account's own data
  directory, next to `state.json`, not in the shared `policy.json`: forcing
  the week off to burn one account toward its reset must not let another
  account overspend its own. Under `NICECLAUDE_DIR` every account shares one
  data directory, so they share the override too.

A forgotten override is the risk, so while one is set every `niceclaude status`
and `niceclaude list` starts with a banner, paced folder or not:

```
OVERRIDE:       this account ignores week, model in every paced folder
                (forced off since Thu 11-26 14:02 local, 3h10m ago)
                undo: niceclaude override-off-clear
```

In a paced folder the `enforces` line shows the rule's set and the result, and
the overridden rows read `forced off` (or `forced on`). A forced-off row is
still priced (`would hold 1d02h`), so you can see how hard that line will bite
before clearing the override. Each change is logged to `hook.log` as
`override`.

## A ceiling on every window: the global reserve

Pacing protects only the folders you named. Any other session -- every ad-hoc
`claude` in a new project -- could run the week, or a model's bucket, to 100%
and lock the account out of everything until it resets. The global reserve is
the floor of headroom nothing spends by accident:

```bash
niceclaude reserve        # reserve: 4 (any window at >= 96% used holds until it resets)
niceclaude reserve 10     # hold every window at 90% used
niceclaude reserve 0      # off
```

A window whose reported usage is at or above `100 - reserve` percent holds
every tool call it applies to **until that window resets**, in every folder,
paced or not. It watches the session, the week, and each per-model bucket.
A per-model bucket holds only calls made by that model, whatever the folder's
rule declares: with Fable at the line, Sonnet and Opus still run. A rule's
`--enforce`, the override, and `max_delay` do not narrow it or cut it short;
`global off` suspends it with pacing, and `global reserve-only` keeps it
while suspending pacing. The default is 4, and 0 turns it off. It is one
number for the whole install, kept in `policy.json`, shared by every account.

In a folder nothing paces the hook reads the snapshot on disk but almost
never refreshes it: only when there is none (or it is another account's),
or when it is older than 180s and some window's last reading is within 20
points of the line (76% at the default), or when a window held at the line
passes its reset, so the hold ends with a look at the new window. With no
reading at all and the refresh failing, the call goes straight through:
where nothing paces, the reserve holds only on a reading it can see. A
reading at the line whose window has passed its reset since counts as no
reading there, since it says nothing about the window now running. (In a
paced folder the same blind cases are held for `blind_delay`, as below.)

`status` shows the reserve in its header. In an unpaced folder it lists the
windows the reserve watches, and a window at the line reads `RESERVE` with
how long it holds. One at the line whose reset has passed since the reading
reads `clear` there instead, since the hook does not hold on it:

```
no pacing here, so only the reserve can hold; it watches:
  session                 10% used | clear
  week:all models         97% used | RESERVE  | holds until reset, 1d10h
```

A reserve hold is logged as a `brake` whose reason starts `reserve`, e.g.
`reserve week:all models 97% >= 96`, and its `release` reads `reserve-off`
(set to 0), `reserve-cleared` (the window reset), or `reserve-no-reading`
(the reading it held on is gone, or its window rolled, and the refresh
failed: nothing is seen to be at the line any more).

The free-reset workflow therefore lifts both lines, and puts both back:

```bash
niceclaude override-off week,model   # stop the weekly pace lines holding work back
niceclaude reserve 0                 # ...and the ceiling at 96%
# ... reset lands ...
niceclaude override-off-clear
niceclaude reserve 4
```

While an override forces a window off that the reserve still guards, the
OVERRIDE banner says so.

## Holding fan-outs to a higher bar

Spawning a dozen subagents commits to far more consumption than taking one more
step in work already under way. `--fanout-reserve` adds to `m1` for
`SubagentStart` only, so a running agent can finish while new parallel work is
held back:

```bash
niceclaude on ~/projects/nightly --model opus --fanout-reserve 10
```

Default 0, which makes the two events behave identically.

## Capping a single hold, so the prompt cache survives it

Being far over the line can solve to a wait of hours. That is correct as
restraint and can be self-defeating in practice: a hold longer than the prompt
cache TTL means the next turn re-reads the whole context from cold, so a wait
taken to save budget can cost more than it saved.

`--max-delay` caps **one hold**, not the total restraint:

```bash
niceclaude on ~/projects/nightly --model opus --max-delay 240   # seconds
```

Over the line, the hook now holds four minutes, releases while *still* over,
lets the agent take one step, and brakes again at the next `PreToolUse`. The
restraint is still applied — just as many short holds rather than one long one,
and the duty cycle it produces is roughly the same. What changes is that no
single wait outlives the cache.

Default is no limit, which holds until the line catches up — or, where a band is
configured, until the throttle line below it does. Pick a value under your cache
TTL; note the TTL drops sharply once an account is on overage billing, so a cap
chosen for the normal case may not help there.

To remove a cap:

```bash
niceclaude on ~/projects/nightly --no-max-delay
```

That writes an explicit `null` rather than dropping the key, so it also
overrides a cap set in `defaults` — otherwise "off" would silently leave one in
force wherever a default is configured.

This is the one setting that deliberately proceeds while *known* to be over the
line, so it is opt-in. (`--blind-delay`, below, proceeds when the hook cannot
tell where the line is, which is a different thing.) `niceclaude status` reports the cap and what it will actually do:

```
right now:      BRAKED -- session 90% over line 48.5%
                holds 4m00s (max_delay), then proceeds while still over
                the line; the line itself clears in 2h27m (Tue 17:46 local).
                Each later tool call brakes again for up to 4m00s.
```

Releases from a cap are logged as `max_delay-release` — distinct from
`line-caught-up`, so `hook.log` never conflates "we waited it out" with "we gave
up waiting".

It is no longer the only answer to the cache problem, though, and it is no
longer the first one to reach for. A cap buys cache warmth out of the *ceiling*,
because proceeding while over the line is exactly what it does. The next section
buys the same warmth out of headroom you had not spent yet.

### A hold that cannot see ends after 4 minutes

Some holds have no data behind them. The snapshot has no usable bucket; or it is
too old to trust and the refresh is failing, and it does not show you over the
line; or every bucket over the line has no reset time to solve against. The hook
calls that hold *blind*, and it used to last until a usable reading appeared —
or, through a long `/usage` outage, until the harness killed the hook at its
timeout, then two days later.

Now a blind hold ends after `blind_delay` seconds, default 240, and the call
goes through. The next tool call refreshes and looks again, and if it is still
blind, holds up to another 240s. The release is logged as its own reason:

```
2026-10-10T19:04:11Z release cwd=/home/you/projects/nightly after 240s (blind-release)
```

4 minutes because the cost worth bounding is the prompt cache, not the wait. A
hold that outlives the 5-minute TTL makes the next turn re-read its context
cold, and an agent blind on every call would pay that on every call. Under the
TTL, an outage degrades to a slow, cache-warm crawl rather than a freeze.

```bash
niceclaude on ~/projects/nightly --blind-delay 600     # seconds; 0 never holds blind
niceclaude on ~/projects/nightly --no-blind-delay      # hold until it can see
```

`--no-blind-delay` writes an explicit `null`, like the other `--no-` flags, so
it also overrides the default; a blind hold then ends only when a usable reading
appears, at `max_delay` if one is set, or at the harness timeout.

What it does *not* touch is a hold justified by data. A snapshot that is stale
but already over the line, with a real reset time, is a floor rather than a guess
— usage only rises — so that hold is as long as it always was, and only
`--max-delay` cuts it short. Where both caps are in force the tighter one wins;
if `max_delay` fires first on a blind hold the release is still logged
`max_delay-release-WHILE-BLIND`.

The 240s counts from the moment the hold went blind: from the start of the tool
call if it was blind from the outset, so the refresh the hook tries first is on
the clock, or from when a justified hold turned blind, and it starts over if
data justifies the hold again in between. A refresh already running when it
expires is not
interrupted, though, and can run past it by up to its own 3-minute timeout.

`niceclaude status` prints the setting beside `band_delay`, and a blind verdict
says when the call will go through:

```
  blind_delay   4m00s, then a blind hold lets the call through

right now:      BRAKED, blind -- no usable buckets in snapshot
                No release to solve for; it re-checks every 15s.
                blind_delay lets the call through after 4m00s, and the
                next tool call looks again.
```

### Subagents and the 5-minute cache

Subagents (and workflows, teammates, compaction) get a **5-minute** prompt cache
by default, even on a subscription; since Claude Code v2.1.242 the
`subagentPromptCacheTtl` setting can raise it to `1h`. A hold longer than 5
minutes may leave a subagent's cache expired, so its next step re-reads its
context cold. `1h` comes at a price: 1h cache writes bill 2x base input against
1.25x for 5m (reads are 0.1x either way).

`on` can set that for one folder:

```bash
niceclaude on ~/projects/nightly --subagent-cache-1h    # or --subagent-cache-5m
```

That writes the key into `~/projects/nightly/.claude/settings.local.json`
(creating it if needed, keeping every other key, and refusing a file it cannot
parse), and records the value in the folder's rule as `subagent_cache_ttl_written`.
`off` removes the key again — only if it still holds that value, and without
deleting the file. `install --subagent-cache-*` does the same for your user
settings.

Unlike the pacing rule, the key does not cover the subtree: it reaches sessions
started in that folder. Outside Windows, Claude Code keeps `settings.local.json`
at the git repository's root (a worktree uses the main checkout's), while still
reading one in the starting directory with the root's value winning. So if the
folder *is* a repository root, the key also reaches sessions anywhere in that
repository and its worktrees; if it is *inside* one, a value set in the root's
`.claude/settings.local.json` takes precedence. `on` says which applies when it
writes, and the advisory below reads the root's file first. Use
`install --subagent-cache-*` to cover every folder.

Claude Code adds `**/.claude/settings.local.json` to your global git excludes
only the first time it writes the file itself, so a file `on` wrote may not be
ignored. `on` asks git (`git check-ignore`) after writing, and if the file is not
ignored it says so — add it to `.gitignore`. Outside a repository, or without
git, it says nothing.

Without a flag `on` writes nothing, but it prints a note when the TTL in force
looks mismatched to the folder's `max_delay`: a hold that can run past 270s (no
cap, or a larger one) under a 5m cache, or holds capped at 270s or less under a
1h one. 270s rather than 300 because the TTL is counted from the cached request's
start, not from when the hold begins. The TTL "in force" follows Claude Code's
precedence among the sources niceclaude can see: `FORCE_PROMPT_CACHING_5M`, then
`CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL`, then the repository root's
`settings.local.json` (see above), the folder's `settings.local.json` and
`settings.json`, then your user settings, then `ENABLE_PROMPT_CACHING_1H`. It
does not read managed settings, `--settings`, `env` blocks inside settings files,
or a subagent's own `cacheTtl` frontmatter, any of which can change the answer.

Treat that note as a suggestion, not a verdict. Whether 1h pays depends on how
many steps run between long holds against how large the context is — sprinting to
the line and waking cold once can be cheaper when many steps run per wake — and a
wider `--band` buys more steps per hold, which moves the break-even again. Your
mileage may vary: try it on your own workload and compare `niceclaude burn` and
`status` over a window each way.

## A second line below the first, so one hold buys more than one tick

A hold used to end the moment the line reached `pess = pct + 1` — the
pessimistic reading of a number quoted in whole percent. That releases the agent
with under one quantum of real headroom, so the very next 1% tick puts it over
again. On the weekly window that is a 1.68-hour hold for every 1% of budget
spent, and every one of those holds is far longer than the prompt cache TTL. The
quantum supplies a deadband on the way *in* to a brake and none at all on the
way out, so the steady state was: hold, re-read the whole context from cold,
spend 1%, hold again.

`--band` puts a second line below the pace line and makes a hold run down to
*that* one:

```
brake line      allowed = m0 + f_t * (100 - m0 - m1)      # unchanged
throttle line   low     = max(m0, allowed - band)
```

The brake line keeps its exact old meaning — never above it — so nothing here is
spent from the ceiling; the hysteresis lives entirely below the guarantee. The
`max(m0, ...)` floor is what keeps a fresh window startable. `m0` is the
grubstake that lets work begin at all, and without the floor a window that had
just rolled would throttle its very first step, which is the one step the
grubstake exists to permit. With it, the band opens as the window advances.

Three regions, judged against `pess`:

| region | when | what happens |
|---|---|---|
| free | `pess <= low` | full speed, no hold |
| band | `low < pess <= allowed` | one `band_delay` per tool call, less at the end of a descent (below) |
| over | `pess > allowed` | hold until the **throttle** line catches up |

Both braking regions aim at the same target, the throttle line; the brake line
only decides whether the hold is capped. That is where the money is. One hold
now buys a whole band of running instead of one quantum, so the cold re-read
amortises over the band rather than over the tick.

### A hold runs down to the line that stopped it

Every bucket has its own pair of lines, and a hold that began over one bucket's
brake line runs down to *that* bucket's throttle line and no further. It used to
run down to whichever banded bucket woke last, which on the weekly line is a
different order of magnitude. In one measured case — the session 30% against
its own line of 22.4%, the week 50% against a weekly line of 52.0% it had
wandered into rather than crossed — a session brake that solved to 0.9 hours
still had 11.1 hours to run half an hour later. At that same instant it now has
0.4 hours left, which is the rest of the session's own descent.

Which is why the `band_delay` in the table above is the full price only for a
hold that was in the band from the start. A band left over at the end of a
descent is charged `max(0, band_delay - (time already held))` — nothing at all
for any descent longer than the knob — because the cap counts from the start of
the whole hold, not from the moment the band was entered.

So `hook.log` reads differently in two ways. A hold that opens `brake` now
usually ends on a band some other bucket is sitting in, under a reason of its
own — and since a descent that has outrun the knob is charged nothing for that
band, the duration printed beside it is the descent itself, which can be many
times the `band_delay` a plain `band-release` would have named. The 0.9-hour
descent above, at the default three minutes:

```
2026-10-26T13:25:16Z release cwd=/home/you/projects/nightly after 3228s (band-release-after-descent)
```

And a descent whose own bucket stops being readable — its window rolls under the
reading, or its percentage stops parsing — now ends `blind-release` at
`blind_delay`, where a sibling's band reading used to keep it confident for as
long as that sibling's own wake was still ahead. A reading of one bucket never
said anything about another one's descent.

### The two knobs are orthogonal

`--band` is geometry and nothing else. It is a percentage and it defaults to 7.
0 is not a special case that switches a feature off: it puts the throttle line
on top of the brake line, which is exactly the pre-band behaviour. There is no
`--no-band` because `--band 0` already says it.

`--band-delay` is what one hold costs *inside* the band, and it defaults to 180
— three minutes, one hold per tool call taken while still under the pace line,
so the brake line is approached slowly and often not reached at all. Set it to
`null` (`--no-band-delay`) and the band is pure release hysteresis instead: you
run through it at full speed, and only the brake line ever stops you.

So the shipped default is the lower gear, not the free run. A band crossed at
full speed is spent almost immediately, and what follows is the long hold the
band was added to avoid; three minutes a call is short against every prompt
cache TTL, so the crawl stays warm. Both numbers are in `defaults`, so
`niceclaude on ... --band 0 --no-band-delay` is how one folder opts out.

`--max-delay` is unchanged and keeps its old meaning, which makes four corners
worth knowing. Over the brake line with no cap, the hook holds until that
bucket's throttle line catches up; with a cap it holds that long and then
proceeds while still over the line, as before. Inside the band a hold costs
`band_delay` — less whatever a descent has already spent, as above — or
`min(band_delay, max_delay)` where the cap is the smaller; with `band_delay`
null, nothing holds at all. The two are not alternatives — the
tighter one wins.

Read against each other, they differ in what they spend. `--max-delay` buys
cache warmth out of the ceiling: it is the one knob that deliberately proceeds
while over the line, which is how you end up hitting your head. `--band` buys
the same warmth out of headroom you had not yet spent. They compose, and they no
longer compete — so if you set a cap to protect the cache, set a band first and
see whether you still want the cap.

One thing `--band-delay` will not do is release a *blind* agent. A snapshot too
stale to trust is reported as over the brake line, because "I cannot see" must
not resolve into "I am comfortably under the line". Only `--blind-delay` and
`--max-delay` proceed on data we know we do not have.

### Sizing a band, and the ceiling that limits it

`install` registers the hook with `timeout: 691200` — 8 days, and that is the
real limit on any hold. Past it the harness kills the hook, and a killed hook
does not brake: the agent proceeds *unpaced*, silently, because the killed
process never gets to log its release. An unmatched `brake` in `hook.log` is the
only trace.

It was six hours, which leaked: a weekly bucket can easily solve to a hold
longer than that, so a folder far over its line took one unpaced step every six
hours, indefinitely. Note the shape of that bug — it is worst exactly where you
asked for the most restraint, since `max_delay: null` means "hold however long
it takes" and the timeout was silently rewriting it to "hold six hours, then go
anyway".

A hold is bounded by its window's own reset, so the longest one that can ever be
demanded is a single window — seven days for the weekly buckets. The next value,
48h, leaked too, just more rarely: a weekly bucket far over its line solves to
more than two days, and the log showed holds killed at 48.00h to the second.
Eight days is one full window plus a day of slack, so a hold that reaches it is
a bug, not a pace. It cannot go much higher: the stall timeout `install` derives
from it must stay under Node's 2³¹−1 ms `setTimeout` limit, past which Node fires
after 1ms instead.

Do not remove the field to lift the limit: omitted, it reverts to the hook
default of ten minutes, which is far worse than the ceiling you were trying to
escape.

The weekly line rises about 0.52 %/h at the default margins, so a band costs
about 1.9 h of hold per point on the weekly line: the default 7 is roughly 13 h,
well inside the ceiling, and anything past about 25 would ask for a hold the
harness would kill. That is the real constraint on sizing — the band spends
nothing from the ceiling, only wall clock.

To size one against a run you already have rather than by arithmetic:

```bash
niceclaude plot --days 7 --band 2
```

The figure lands beside this account's state rather than in the folder you ran
from — that folder is usually a repository you are working in, and the chart
is a view of account state rather than a file of yours. `plot` prints the
absolute path it wrote, so you can click or paste it; `--dir .` puts it in the
current folder instead, and `--out FILE` names an exact path.

With no geometry flags at all, `plot` draws the line the **current folder is
actually paced against**: the `m0`, `m1` and `band` of the rule covering it,
falling back to `defaults` for anything that rule does not set, resolved
exactly the way `status` resolves them. A bare `niceclaude plot` therefore
grades a run against the line that governed it rather than against the
built-in 5/8/0, which is what it used to do — a folder paced with a band saw
its band missing from its own chart. The line it took is printed before it
draws:

```
  line: m0=5, m1=8, band=2  (from rule /home/you/projects/nightly)
```

Where no rule covers the folder it says so and uses the policy defaults, and
any flag you pass is named on that line too, so you can always tell which
numbers were yours.

`plot`'s `--band` — like its `--m0` and `--m1` — overrides that default and is
drawing only. It shades the band onto the log you already recorded and changes
no policy, so you can try a number against last week before pacing anything
with it. Time in the shaded
strip is time that would have been spent in the lower gear, cache-warm and still
under the guarantee. Too thin and the trace keeps punching through to the brake
line; too fat and it never leaves the band.

### The two configurations, and what `status` shows

Pure hysteresis — brake less often, and run at full speed once released:

```bash
niceclaude on ~/projects/nightly --model opus --band 2 --no-band-delay
```

The full lower gear — the same hysteresis, plus a deliberate crawl between the
lines. This is the default shape, so it is also what you get naming neither
knob:

```bash
niceclaude on ~/projects/nightly --model opus --band 2 --band-delay 30
```

`--no-band-delay` goes back to full speed through the band. Like `--no-max-delay`
it writes an explicit `null`, so it also overrides the `band_delay` in
`defaults` — which, since that default is now 180 rather than unset, is the only
way to ask for pure hysteresis.

`niceclaude status` reports the middle region as a state of its own, because
calling it BRAKED would say work has stopped when it has not, and calling it
running would hide a hold on every tool call:

```
  session                 20% used | lines  46.5/ 48.5% |  50.0% elapsed | ENFORCED | clear
  week:all models         47% used | lines  46.5/ 48.5% |  50.0% elapsed | ENFORCED | THROTTLES 30s/call

right now:      THROTTLED -- week:all models 47% in band (line 48.5%, throttle 46.5%)
                holds 30s per tool call, then takes one step: a lower
                gear, not a stop, and still under the brake line.
                Full speed resumes in 2h54m (Wed 21:03 local), when the
                throttle line catches up.
```

Both lines are printed once a band is configured, throttle first: one number
cannot say which of three regions a bucket is in, and the throttle line is the
one a hold actually runs down to, so quoting only the brake line would make
every wait shown above look longer than the hook will take.

Band holds are logged with the verb `throttle` rather than `brake`, so they
neither swamp `hook.log` nor spoil the invariant that an unmatched `brake` means
the harness killed the hook — `grep ' brake '` still counts real brakes.

## Why it is stopped, and for how long

A frozen agent looks identical to a hung one. `niceclaude status .`, run against
the folder it is sitting in, prices every line and then says what the hook would
do right now:

```
  session                 60% used | line  31.1% |  30.0% elapsed | ENFORCED | HOLDS 1h44m
  week:all models         31% used | line  18.9% |  16.0% elapsed | ENFORCED | HOLDS 1d02h
  week:Fable               3% used | line  18.9% |  16.0% elapsed | ignored  | clear

right now:      BRAKED -- session 60% over line 31.1%; week:all models 31% over line 18.9%
                releases in 1d02h (Sat 14:45 local); next check in 15s
                That release is not a promise: every session draws on
                the same account-wide budget, so it can move out.
```

Every line is priced, including the ones this folder ignores. Which line is the
painful one is not obvious in advance — the weekly line rises at 0.60 %/h against
the session line at 20 %/h, so their waits differ by orders of magnitude — and an
`ignored` row reading in days is the argument for or against your `--enforce`
set. Where a `--fanout-reserve` is configured, the stricter wait a
`SubagentStart` faces is reported too.

Two of those numbers are different things. **releases in** is when the line
rises to meet current usage. **next check in** is the sleep chunk: a braked
agent re-reads policy and re-derives its release that often, which is both why
`niceclaude global off` frees it within 15s and why the release time can move
out while it waits.

The verdict line comes from the hook's own `decide()` rather than a second copy
of the arithmetic, so `status` cannot report `running` while the hook is holding
the agent. What it cannot do is price a *descent*: it is one shot and has no
memory of where a hold began, so an agent part-way down to its own throttle line
is priced as the instant — one `band_delay` per tool call, the band it is
sitting in — where the hook will hold on until that line catches up, and
`hook.log` is the record of what the hook actually did. When the snapshot is too
stale to trust, it says `BRAKED, blind` and prints no release time, because
there is none to solve for; it says instead when `blind_delay` will let the call
through.

### A reading whose window has rolled

The percentage in a snapshot belongs to one particular window. Leave the daemon
down over a weekend and the 5-hour session window it was measuring ends long
before you look again, so the reading it left behind describes a window that no
longer exists. It is not a floor on what you have spent — that window was
zeroed — and not evidence of headroom either, since whatever is running now has
never been looked at. It is simply unreadable, and the hook treats it that way
rather than trusting it.

It used to extend the line past the end of the window instead, which is how a
52-hour-old snapshot produced this:

```
  session                  3% used | lines 839.9/853.9% | 1055.5% elapsed | ENFORCED | clear
```

Those numbers are what the `status` table printed for a window that had ended
two days earlier, and `clear` is what that row concluded: the line had floated
so far above any percentage the bucket could report that the reading classified
as free. Now the row says what it knows instead:

```
  session                  3% used | window reset 2d00h ago -- reading is void | ENFORCED | HOLDS -- unsolvable, re-checks every 15s, through after 4m00s

right now:      BRAKED, blind -- session: window reset since this reading
```

That hold is blind, so `blind_delay` bounds it like any other: 4 minutes by
default, then the call goes through, and `--no-blind-delay` holds until a
readable snapshot appears. It usually does not come to that: a rolled window
makes the hook refresh at once, however fresh the file it is holding, because
this reading went void without the file ageing at all. What the refresh finds
is typically no session window at all — the server prints no reset time until
first use starts a new one — which is judged against the `m0` grubstake, and
at 0% used that runs at full speed.

## Knowing whether it is worth running

```bash
niceclaude burn
```

Reports consumption rate per bucket and the duty cycle it implies. A sample
reading from heavy Opus work:

```
week:all models
  average rate      1.41 %/h  (idle included)
  busy-bin p90      4.00 %/h
  pace line rises   0.60 %/h
  implied duty cycle 15%  (~9 min of work per hour at this intensity)
```

The asymmetry is the useful part: the 5-hour session line rises at 20 %/h and
barely binds, while the weekly line rises at 0.60 %/h and is the real governor.
Tune the weekly margins; the session ones hardly matter.

## Running the daemon

```bash
niceclaude watch     # foreground; refuses to start twice (pidfile)
niceclaude stop      # stops it
```

`deploy/` has a systemd user unit, a container entrypoint, and a Windows
Scheduled Task script.

**Pacing still works without it.** If the snapshot goes stale the hook refreshes
on demand, costing a couple of seconds on that one tool call. What you lose is
the *record*: that refresh only fires on paced folders, at most every 180s, and
only while work is actually running — so idle time never gets sampled at all.

That biases exactly the analyses that matter. `burn` would never see the idle
stretches and would overstate your consumption rate; `plot` would show a record
that looks like continuous activity. (On a real weekend log, 87% of samples had
no live session window — with no daemon, that entire story is invisible.)

Both tools detect this and say so: `status` warns when the snapshot is older
than 180s, and `burn` reports its median sampling interval and flags input that
looks activity-driven rather than continuous. `check` is unaffected — for parser
regression, sparse real-world samples are as good as dense ones.

## More than one Claude account

Sessions started with `CLAUDE_CONFIG_DIR` set belong to that config dir's
account, with its own login and its own usage. niceclaude keeps each account's
snapshot, history, hook log and daemon apart, so one account is never paced on
another's numbers:

- **`install` is per account.** It registers the hook in the `settings.json` of
  the config dir `CLAUDE_CONFIG_DIR` names, and nowhere else. Run it once from
  each account's environment; an account nobody ran it from has no hook, and is
  not paced at all.
- **The policy is shared.** `on`, `off`, `global` and `list` act on one
  `policy.json` from any shell, and a folder is paced the same way under every
  account, each measured against its own usage. `install --force` therefore
  resets the rules of every account, and names the others it knows of.
- **The window override is not.** `override-off` and `override-on` act on the
  account their own shell names (see
  [Overriding the windows everywhere at once](#overriding-the-windows-everywhere-at-once-for-one-account)).
- **One daemon per account.** `watch` and `stop` act on the account their own
  shell names, so start a second `watch` with the second account's
  `CLAUDE_CONFIG_DIR` exported. `deploy/` has a templated systemd unit
  (`niceclaude@work`) and `niceclaude-task.ps1 -ConfigDir` for this.
- **`status` shows the accounts.** It names this shell's account, and lists
  every account `install` has recorded or that has a directory, each with
  whether its hook is registered and whether its daemon is running.
- **`check` notes a change of login.** With an account's usage in one log, a
  `/login` to a different account shows up as a `note:` line, as do two
  account directories holding the same login. Notes are diagnostic and leave
  the exit code alone; they name times and directories, never an account id.

The default account (`CLAUDE_CONFIG_DIR` unset, or resolving to `~/.claude`)
keeps its files exactly where they were. Any other account's live under
`accounts/<slug>/` in the data directory; `niceclaude paths` prints them.
Set `CLAUDE_CONFIG_DIR` to an absolute path: Claude does not expand a `~` in
it, and resolves a relative one against wherever a session starts, so `status`
warns about either.

One limit: the account is read from the environment. A hook that has lost
`CLAUDE_CONFIG_DIR` is keyed as the default account. That happens when a
session is started with `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`, which strips the
variable from hooks, so don't combine that setting with a second account
(`harness/open-questions.md` §10).

**Upgrading.** Stop every daemon first, including any started under another
account, and restart them after; see the CHANGELOG. If you ran one non-default
account before this version, its history was left in the shared data
directory, and `status` prints the two `mv` commands that move it. Run them
only if that history is that account's alone: a log two accounts wrote cannot
be split.

**If you used `NICECLAUDE_DIR` per account as a workaround,** it keeps working
exactly as before, with a separate policy per account. To rejoin the shared
policy:

1. `niceclaude stop` the daemon, from the shell with the old alias;
2. drop `NICECLAUDE_DIR` from the alias, keeping `CLAUDE_CONFIG_DIR`;
3. copy that `policy.json` to the data directory's root (`niceclaude paths
   policy_path` names it), or re-run `niceclaude on` for each rule;
4. restart `watch`.

The account's history stays in the old directory unless you move it into the
directory `niceclaude paths data_dir` names, as for an upgrade.

## Tests

```bash
uv run --with pytest pytest tests/ -q
```

No network, no tokens, a few seconds. `tests/smoke_installed.py`
additionally exercises the installed entry points — run it after
`uv tool install .`

## Declaring the model

Hooks receive `cwd`, `session_id`, `transcript_path`, `tool_name`, and, inside
a subagent, `agent_id` and `agent_type`, but **not the model**. `--model`
decides whether the per-model weekly bucket is enforced: Fable draws on both
its own weekly budget and the shared one, while Opus and Sonnet have no
per-model bucket at all. Today the only per-model bucket is `week:Fable`, so in
practice the choice is whether a call answers to the Fable line or not.

There are two ways to say which model that is. Detecting it is the default:
`niceclaude on` without `--model` writes `"model": "detect"` into a new rule,
and into an existing rule that has no model yet. A rule that already names a
model keeps it unless `--model` is given.

**Declare it.** `--model opus` (or `fable`, `sonnet`, ...) paces every call in
the folder as that model, main agent and subagents alike. That is how it always
worked, and it still works exactly that way. A rule written by an older
version with no model enforces no per-model bucket until `on` is next run
against it.

**Or detect it, per call.** `detect`, the default, reads the model from the
transcript of whoever made the call: the main agent's `transcript_path`, or a
subagent's own transcript when `agent_id` is set. The model is the
`message.model` of the newest assistant record, read backwards from the end of
the file, so the hook reads only as much of the tail as it takes to find one,
and never more than 8 MiB. The case a single declared model gets wrong is an
Opus organizer with Fable subagents. Declared
`opus`, the Fable subagents never answer to `week:Fable`. Declared `fable`, the
organizer does too, and once that bucket is spent every call lags, Opus
included. Under `detect` the Fable subagents' calls answer to `week:Fable` and
the organizer's do not.

```bash
niceclaude on ~/projects/nightly --model detect
```

Detection runs only in a paced folder whose rule enforces the `model` window,
once per hook call, so unpaced folders and `--enforce session` folders never
open a transcript. Three things to know about it:

- **`SubagentStart` is not detected.** The subagent's transcript does not exist
  yet when it fires, so under `detect` a fan-out has no per-model line, and a
  Fable subagent launches past the Fable line. Its **first tool call** is held
  instead: by then its transcript holds its own first assistant record.
- **A session's first call may not be detected.** The main agent's first tool
  call can race the transcript write and find no assistant record yet. A call
  whose model cannot be read has no per-model line for that call; `session`
  and `week` still apply as usual. A subagent never borrows its parent's model,
  since that is exactly the wrong answer in the case this exists for.
- **With only `--enforce model`, no matching row means run free.** A call
  that matches no per-model row is bound by nothing at all, so it runs rather
  than braking blind. Under `detect` that is an Opus call, an unread model or
  a `SubagentStart`; under a declared model it is one with no bucket, such as
  `opus`. It includes a Fable call when the snapshot has no `week:Fable` row,
  which happens when `/usage` leaves the row out. With `session` or `week`
  enforced as well, a missing row for one of those still brakes blind,
  because that is "cannot see" rather than "nothing applies".

`status` has no caller to read a model from, so under `detect` it marks a
per-model row `per call` rather than `ENFORCED` or `ignored`, and notes that
its verdict line is for a caller with no per-model bucket.

`hook.log` records which per-model bucket a hold could have answered to. Each
`brake` and `throttle` line ends with `model=fable(detected)`,
`model=opus(declared)`, or `model=none` when the rule declares no model, does
not enforce the `model` window, or the caller's model could not be read:

```
2026-10-05T18:02:11Z brake   cwd=/home/me/projects/nightly [PreToolUse] week:Fable 94% over line 61.2% model=fable(detected)
```

## Verifying the parser

Every sample stores `claude -p /usage` output verbatim alongside the parsed
fields, so a parser fix can be re-validated against the entire history:

```bash
niceclaude check
```

It asserts that usage never decreases inside a window, that reset timestamps
stay stable (within the two-minute jitter the server's rounding introduces),
and that no line went unparsed.

## Notes

- `/usage` reports whole percentages. That 1% quantum is a floor on how finely
  the pacer can act: 1% of the 5h session window is 3 minutes, 1% of the weekly
  window is 100 minutes. It supplies a deadband above the line for free, which
  is why there is no setting for one — but it supplies none below the line,
  where the release happens, which is what `--band` is for.
- Braking is a sleep, not a denial. Returning non-zero would hand the model a
  refusal to reason about, costing tokens and derailing the task.
- `PreToolUse` fires between API turns, so a freeze parks between connections
  rather than stalling one mid-flight.
- Hooks fire inside subagents too, so a fan-out freezes as a whole with no
  coordination between the agents.
- Claude Code invokes the hook **synchronously and blocks on it** — that
  blocking is the freeze. The hook must therefore never fork or background
  itself; if it returned early the agent would sail through and the pacer would
  look installed while doing nothing.
- The daemon writes a pidfile. Do not manage it by matching on process name:
  any shell whose command line merely mentions `niceclaude watch` matches the
  same pattern, so a name-based kill can take out its own wrapper. Use
  `niceclaude stop`.

## Windows

Verified on Windows 10 (PowerShell 5.1, Claude Code 2.1.228) — see
[`harness/windows-results.md`](harness/windows-results.md). The freeze mechanism
holds: Claude Code invokes the hook synchronously and blocks on it there too.

Three bugs surfaced on that first run, all now fixed:

- **Claude Code runs hook commands through Git Bash on Windows**, where a
  backslash is an escape character. The native path `install` used to write was
  mangled before exec, so the hook never ran and every paced folder was silently
  ungoverned. `install` now emits forward slashes, which need no escaping and
  work under both `sh` and `cmd.exe`. This constraint is load-bearing: anything
  that ever writes a hook command must keep it shell-safe.
- **`/usage` must be decoded as UTF-8 explicitly.** `text=True` alone uses the
  locale encoding — cp1252 on a US Windows install — which turned the U+00B7
  separator into `Â·` and dropped the two most important buckets.
- **The reset clause is in the timezone printed beside it, not UTC.** On a
  machine that is not set to UTC this put every reset hours early, inflating the
  elapsed fraction and raising the pace line — an error in the fail-open
  direction. Affects any non-UTC machine, not just Windows.

Two things to know rather than fix: the hook costs ~100ms per call there against
~20ms on Linux (half of it the console-script launcher), and a daemon killed
outside `niceclaude stop` (Task Scheduler's End, or `taskkill`) leaves a stale
`daemon.pid`, because that cannot run the cleanup handler; `niceclaude stop`
removes it itself.

**Source convention.** U+00B7 is written as the escape `\u00b7` in code, never
as the literal character, so every Python file stays pure ASCII. This is not
fussiness either: a PowerShell `Get-Content | Set-Content` round-trip decodes
as cp1252 and re-encodes as UTF-8, which double-encodes the separator *inside
`LINE_RE`* and breaks parsing in exactly the way the bug above did — silently,
because the file still imports and still looks correct in a terminal. Only
`git diff` shows it. `tests/test_source_encoding.py` enforces the convention.
Comments keep the literal, where readability wins and corruption is harmless.

## Releasing

See [RELEASING.md](RELEASING.md). Publishing is a tag push; the workflow builds,
tests, validates metadata, and installs and smoke-tests the built wheel before
anything reaches an index. Authentication is PyPI Trusted Publishing, so there
is no API token anywhere. [CHANGELOG.md](CHANGELOG.md) records what changed in
each version; the version itself is stored only in `pyproject.toml`.

## Design notes

`harness/` carries the design record — the control law and why it has that
shape, the measured platform behaviour behind each decision, what remains
unverified, and a token-free test matrix. Start with `harness/README.md`.

## License

MIT. See [LICENSE](LICENSE).
