# Global reserve — a hard ceiling on every window, in every folder

One percentage, set once for the whole install, that freezes any tool call
whose account has a usage window within that many points of 100%, until that
window resets. It applies in **every** folder, paced or not, and to every
window: `session`, `week`, and the per-model buckets. Symbols are cited by
name, not line number.

**Status: implemented** (`design-decisions.md` §26, `tests/test_reserve.py`).
Settled with the user on 2026-11-27; every decision below is theirs unless it
is marked *implementer default*, and §26 records how each implementer default
went and the two readings of R5 the plan left open. It was implemented
**after** `override-plan.md`, in its own phase, against a tree that already
had the override.

**Test baseline:** re-measure after the override commit lands; the baseline
before either change was 967 passed, 6 skipped at 07e5eff. Re-measured at 09fdf63,
with the override and before this change: 1068 passed, 6 skipped.

---

## 1. The problem

Pacing only protects folders that have a rule. An unpaced folder (every
ad-hoc session, every new project) can run an account's week or a model's
bucket to 100% and lock the user out of everything until the reset. The
reserve is a floor of headroom that nothing spends by accident.

## 2. The settled design

### R1. The setting

- **Stored in `policy.json`**, under `global` (e.g. `global.reserve`), so it
  is shared by every account, like the rest of the policy. Not per account.
- **One number, in percent, default 4.** A missing key means 4. Coerced with
  `coerce_num` like every other knob a human edits. Negative values clamp to 0;
  *implementer default:* values of 100 or more are rejected at the CLI, and in
  the file clamp to something that cannot freeze a fresh window (decide and
  document; a reserve of 100 would hold at 0% used).
- **0 turns it off.** There is no separate on/off switch for the reserve.
- *Implementer default:* the CLI verb is `niceclaude reserve <percent>`; a bare
  `niceclaude reserve` prints the current value and what it means.
- The default applies to existing installs on upgrade: a folder that was
  unpaced and unrestricted becomes subject to a 96% ceiling. That is
  intended. `CHANGELOG.md` calls it out as a behaviour change.

### R2. The rule

A window is **at the reserve** when its reported `pct >= 100 - reserve`. At the
default, a reading of 96% or more holds.

*Implementer default:* compare the reported `pct`, not `pess` (`pct + 1`). The
user's mental model is "status says 96%, it freezes"; `pess` would freeze at a
displayed 95. Write the comparison as an expression (`100 - reserve`), not a
number, everywhere in prose.

When any window that applies to the caller is at the reserve, the call is held
**until that window resets** (its `resets_epoch`). Several at once: until the
last of them resets. The hold re-reads `policy.json` every pass, as holds
already do, so setting the reserve to 0 or `global off` releases a frozen
agent within one chunk.

- *Implementer default:* the reserve hold is a **hard** hold that `max_delay`
  does **not** cut short. `max_delay` is a per-rule knob and the reserve is
  meant to be absolute; an unpaced folder has no rule to take one from anyway.
  The `HOOK_TIMEOUT` (8 days) already exceeds any window.
- Once the window's reset has passed, the reading is void (the
  `expired-window-plan.md` doctrine) and a refresh is due. If no refresh can
  be had, the hold is blind and `blind_delay` (from `defaults` in an unpaced
  folder) bounds it, as for any other blind hold. The same applies to a
  missing or foreign snapshot whose refresh fails: see R5. *(2026-12-11: in a
  folder with no pacing in force, neither a missing or foreign snapshot nor
  a reading whose window has reset since holds at all once the refresh
  fails; see the note under R5.)*

### R3. Every window, regardless of the folder's rule

- `session` and `week` (all models) always apply.
- **Per-model buckets apply as though the folder were `--model detect`,**
  whatever the folder's rule says, including a rule with a fixed model, a rule
  without one, or no rule at all. The user: "if Fable is over the reserve you
  can still run Sonnet and Opus etc." So a model bucket at the reserve holds
  only callers whose detected model family matches it (`model_matches`).
- *Implementer default:* detect lazily. Read the transcript only when some
  per-model bucket is actually at the reserve, so the normal case pays
  nothing for detection. Reuse `detect_model` / `model_family`; detection runs
  at most once per invocation, as it already does.
- *Implementer default:* an undetectable caller model is handled the way
  `--model detect` already handles it (read `model-detection-plan.md` and the
  code; mirror it, and say which way it went in `design-decisions.md`).
- **The rule's `--enforce` set does not narrow the reserve**, and neither does
  the override: **the reserve is absolute.** `override-off week` stops pacing on
  the weekly line but the weekly reserve still holds at `100 - reserve`. To
  burn past it before a free reset, the user sets the reserve to 0 and back.
  `status` should make that obvious when an override is forcing a window off
  that the reserve still guards.

### R4. The global switch gets a third state

| `niceclaude global ...` | Pacing rules | Reserve |
|---|---|---|
| `on` (default) | active | active |
| `off` | suspended | **suspended** (one kill switch) |
| `reserve-only` *(implementer default name)* | suspended | active |

`off` stays the single switch that turns the tool off completely. The new
state suspends pacing while keeping the ceiling. `status` and `list` name the
state.

**The switch becomes per account** (user, 2026-11-27). Two levels exist:

- **Per account (new):** stored in the account's `override.json` (the file
  `override-plan.md` added, `<DATA_DIR>/override.json`), as one more key, e.g.
  `"global": "on" | "off" | "reserve-only"`, plus a since-time like the
  override's sets. Missing key means `on`. A corrupt file already reads as no
  override, so it reads as `on` too (fails toward pacing). The user chose this
  file over a new one: it already holds "this account's overrides of the
  shared policy", and one read serves both.
- **Shared (legacy):** `global.enabled` in `policy.json`, still read so
  existing installs behave exactly as before on upgrade. Nothing writes it
  `false` any more.

Effective state: if the shared `global.enabled` is `false`, every account is
**off** (what it already means). Otherwise the account's own key decides.

- `global off` and `global reserve-only` write **only** the account's key.
- `global on` writes the account's key `on` **and** clears the shared flag
  (sets it true or removes it). The user accepted that this turns every other
  account back on when the shared flag was false: "there is no reason to try
  and scramble and find out where everyone's personal configs are." When it
  does, the command says so.
- `status` names which level is off, e.g. "suspended for every account by the
  shared switch in policy.json (`niceclaude global on` clears it)".
- Hot path: the switch now has to be read in **every** folder (the reserve
  runs in unpaced folders and `global off` must stop it), so `override.json` is
  read once per call whenever pacing or the reserve could apply. A missing file
  is one failed open. Keep the order cheap: `policy.json` first; if the shared
  flag is false, stop without reading anything else.
- Under `NICECLAUDE_DIR` the per-account switch is shared like the override
  (same file); document it, as §25 does for the override.
- Supersedes the earlier line in this plan that `global` state lives in
  `policy.json`: only the reserve **percentage** stays shared there.

### R5. Freshness in unpaced folders (hot-path cost)

Today an unpaced folder reads only `policy.json` and returns
(`paced_entry` and the gate at the top of `run`); its docstring records why:
refreshing in unpaced folders once cost ~2s per tool call. The reserve now
makes unpaced folders read `state.json`. They must still almost never refresh.

The rule, in an unpaced folder (and under `reserve-only`):

- Read the snapshot that is on disk. A **missing** snapshot, or another
  account's (a foreign one, see `load_state`), is no information about this
  account, so it **must be refreshed**, exactly as the paced path already
  treats it (the comment above `load()` in `run`). The user: "If the only
  information you have is from another account, you will need to refresh."
  If that refresh fails, the call is **blind**: hold for `blind_delay` (from
  `defaults`), then let it through, the existing blind-hold rule
  (`design-decisions.md` §22). A successful refresh writes `state.json`, so
  the following calls have a reading and pay nothing extra.
- A **stale** snapshot (older than `MAX_STALE`) is refreshed **only if its last
  reading of some applicable window is within 20 points of the reserve line**,
  i.e. `pct >= 100 - reserve - 20`. Otherwise use it as it is. The user chose
  this: "Refresh if the reading is stale and if the last reading is within 20
  percent." (Read as 20 points below the reserve line; at the default that is
  a reading of 76% or more.)
- A stale reading already at the reserve holds without a refresh, on the
  existing doctrine that stale data can justify braking but never allowing,
  unless its window has reset since (then it is void and refreshed, R2).
- Refresh backoff and the once-per-invocation limits already in `run` apply.

> **Superseded in part, 2026-12-11.** The blind hold in the first bullet is
> gone for folders with no pacing in force (no rule, an `off` rule, `global
> reserve-only`). The refresh rule is unchanged: no reading of this account
> is still refreshed. But if that refresh fails, the call goes through at
> once, with no hold and no `NO_READING` entry. A reading at or over
> `100 - reserve` still holds there, a stale one included, unless its window
> has passed its printed reset since the snapshot was taken: that one is not
> seeing either, so after R2's refresh fails it holds nothing
> (`reserve_rolled`). One sampled at or after its own printed reset, inside
> the `RESET_JITTER` slack, may describe a live window, and still holds.
> A reserve hold there whose reading goes away or rolls mid-hold, with the
> refresh failing, releases as `reserve-no-reading`, not `reserve-cleared`.
> In a paced folder
> blind still holds and `blind_delay` still ends it. The user: "If a folder
> is not paced, blind should not hold. However blind in a paced folder
> should still hold. The global reserve should work regardless: if you can
> see and you are over the global reserve you need to hold." Why: an unpaced
> folder is promised to be a no-op, and with no snapshot every tool call
> there waited out `blind_delay`. `tests/smoke_installed.py` caught it (the
> "hook allows an unpaced folder" check timed out).

Paced folders keep their existing freshness logic; the reserve check uses the
same snapshot the pacing decision used.

Budget: the unpaced hot path stays on `json`, `os`, `sys`, `time` (no new
imports), and its added cost is one small file read. Measure before and after
and record both numbers. Skip the snapshot read entirely when the reserve is
0 or the global state is `off`.

### R6. Status and logging

- `status` and `list` show the reserve in their header, e.g.
  `reserve: 4 (any window at >= 96% used holds until it resets)`, plus `off`
  when 0 or suspended by `global off`.
- `status` in an **unpaced** folder now shows the windows the reserve watches
  and whether any would hold, so "why is my unpaced session frozen?" has an
  answer. In the table, a window at the reserve is marked distinctly (e.g.
  `RESERVE`) with its hold (`holds until reset, 1d02h`).
- A reserve hold logs `brake`/`release` like any other hold, so the paired
  brake/release invariant and `grep ' brake '` keep working, with a reason
  that names the reserve (e.g. `reserve week:all models 97% >= 96`), so it is
  greppable apart from pacing holds.

## 3. Traps for the implementer

1. **The gate at the top of `run` returns `"unpaced"` before any snapshot.**
   That return now has to fall through to a reserve check when the reserve is
   on, without dragging the paced path's refresh rules along. Keep the
   unpaced branch's refresh rule (R5) separate from the paced one.
2. **`decide` returns `{"paced": False}` for an unpaced folder,** and callers
   test `paced` first. A reserve verdict in an unpaced folder must still be a
   verdict `run` can hold on, with every key the hold loop reads present
   (`decide`'s docstring explains why totality matters: `hook.main` fails
   open on any exception, which here would silently drop the reserve).
3. **Paced folders: one hold, not two.** The reserve is another reason to
   hold in the same verdict, taking the later wake. Do not run a second loop.
4. **`status` must share the computation** with the hook (one helper in
   `_shared.py`), as `bucket_pace` and the override's effective-set helper
   already are.
5. **SubagentStart:** `fanout_reserve` is unrelated (it raises `m1` in paced
   folders). Do not conflate the names in code or docs; the reserve is not
   raised for SubagentStart.
6. **Expired and unusable buckets** (`bucket_pace` returning None or
   `expired`) must not hold on the reserve as though they were readings.

## 4. Deliverables

- Behaviour: `_shared.py` helper and default, `hook.py` (paced and unpaced
  paths), the `reserve` verb and `global reserve-only` in `cli.py` with
  `--help` text, `status`/`list` display.
- Tests: default 4 when the key is missing; 0 disables; holds at exactly
  `100 - reserve` and not one below; unpaced folder holds; paced folder holds
  on a window its `--enforce` omits; override-off does not exempt; per-model
  bucket holds only a matching caller under any rule's model setting;
  `global off` disables, `reserve-only` keeps the reserve and drops pacing;
  release when the reserve is set to 0 mid-hold; unpaced refresh only when
  stale **and** within 20 points; missing/foreign snapshot forces a refresh,
  and a failed refresh holds for `blind_delay` then lets the call through (superseded 2026-12-11: an unpaced folder now lets it through at once, see R5); hot path does no snapshot read when reserve is 0 or global is off;
  `status` in an unpaced folder shows the reserve.
- Docs: `README.md` (a section of its own, plus the free-reset workflow
  showing `reserve 0` alongside `override-off`), `CHANGELOG.md` (flag the
  default as a behaviour change), `harness/design-decisions.md` (next free
  section after the override's), `harness/test-matrix.md`, the "State on disk"
  block in `harness/README.md` if a key is added, and this file's status line.
