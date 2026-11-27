# Per-account window override — `override-on` / `override-off`

An account-wide switch that forces windows on or off in every paced folder,
overriding each rule's `--enforce` set, without editing any rule. Symbols are
cited by name, not line number.

**Status: implemented** (`design-decisions.md` §25, `tests/test_override.py`).
The design was settled with the user on 2026-11-26/27, one question at a time;
every decision below is theirs unless it is marked *implementer default*.
Traps 6 and 7 were resolved in §25: the file is not stamped with the account
key, and `uninstall` keeps it and names it.

**Test baseline before any change:** 967 passed, 6 skipped at 07e5eff
(`uv run --with pytest pytest tests/ -q`, Linux, ~38s).

---

## 1. The problem

Free resets of the usage limits are worth using, which means burning a weekly
or per-model bucket down **on purpose** before the reset lands. Today the only
ways to stop the weekly line holding work back are:

- `niceclaude on <folder> --enforce session` per folder, then remembering which
  folders were flipped and flipping each back afterwards. The user, verbatim:
  "I don't want to go through individual projects to turn off waiting on the
  weekly limit or model limit just to have to remember which ones I flipped off
  and then go back through all of them."
- `niceclaude global off`, which suspends **every** window, the 5-hour session
  line included, and is the wrong tool.

Wanted: one switch that drops chosen windows everywhere, plus a status page
that makes a forgotten override obvious. Turning it back off is manual
("switching it off doesn't need to be automatic").

## 2. The settled design

### D1. Three states per window, per account

Each of `session`, `week`, `model` is, for the current account, one of:

| State | Effect in every paced folder |
|---|---|
| forced off | ignored, even where the rule enforces it |
| forced on | enforced, even where the rule's `--enforce` omits it |
| follow rule | the rule's `enforce` decides, exactly as today (the default) |

All three windows are accepted in both directions, `session` included. The
user: "don't leave session out of the list just to be complete. The ability to
turn it off or force it on doesn't mean someone has to use it."

### D2. Commands

```
niceclaude override-off <windows>    # REPLACE the forced-off set with <windows>
niceclaude override-on  <windows>    # REPLACE the forced-on set with <windows>
niceclaude override-off-clear        # empty the forced-off set
niceclaude override-on-clear         # empty the forced-on set
niceclaude override-off clear        # alias of override-off-clear
niceclaude override-on  clear        # alias of override-on-clear
```

- `<windows>` takes the same spelling as `--enforce` (comma-separated, e.g.
  `week,model`).
- **Replace, not add.** To un-force part of a set, run the command again with
  only what should remain. That is why the clear commands take no list (the
  user: "technically it isn't needed because you could also just run
  override-on again with only the item you wanted to retain"). A list on a
  clear may be accepted, but it is not required.
- **Each direction's clear affects only that direction.** `override-off-clear`
  after a reset leaves any forced-on windows as they were.
- **Cross-direction moves (user chose option A).** A window named in one
  command is removed from the other set. After `override-off
  session,week,model` then `override-on week`, forced-on is `{week}` and
  forced-off is `{session, model}`. The command prints what moved, e.g.
  `week: was forced off, now forced on`. A window is never in both sets, so
  nothing downstream has to resolve a conflict.
- *Implementer default:* a bare `override-on` / `override-off` (no argument)
  prints the current override state rather than erroring.
- *Implementer default:* unknown window names are an error. Do **not** route
  the CLI argument through `normalize_enforce`'s fall-back-to-everything, which
  exists for malformed config files, not typed commands. `clear` mixed with
  window names (`override-on clear,week`) is also an error.

### D3. Scope: per account (user chose option B)

Stored in the current account's data directory, e.g. `<data>/override.json`,
next to `state.json`. **Not** in `policy.json`.

The reason for the asymmetry: `policy.json` is deliberately shared across
accounts because rules are about folders (`_shared.py`, the comment at
`POLICY_PATH`): a rule set for `~/projects/alpha` paces that folder under
every account, each against its own snapshot. An override is about one
account's budget. Forcing the weekly line off to burn account A toward its
reset must not let account B overspend its own week.

Under `NICECLAUDE_DIR`, `<data>` is the same directory for every account, so
the override is then shared too. That follows from how `NICECLAUDE_DIR` already
behaves. Document it; do not work around it.

### D4. What the override can and cannot do

- **It only changes the enforce set of folders that are already paced.** A
  folder with no matching rule, or an `off` rule, stays unpaced, even with
  `override-on`. That mirrors `global on`, which never enables pacing anywhere.
- **`global off` beats everything.** The `global.enabled` check in `hook.py`
  (top of the policy resolution) happens before the override is ever consulted.
- **The effective set is**
  `(normalize_enforce(rule or defaults) − forced_off) ∪ forced_on`, computed
  after normalization.
- **An empty effective set means run free (user chose option A).** It does
  **not** fall back to enforcing everything. That fallback in
  `normalize_enforce` is for broken config; an override emptying the set is a
  deliberate choice, and `status` says so.
- *Implementer default:* forcing `model` on in a folder whose rule declares no
  model enforces nothing for that window (no per-model bucket matches).
  `status` says that rather than implying the folder is paced on it. Under
  `--model detect`, a forced-on `model` is per call, as `model` in the enforce
  set already is.

### D5. `status` shows the override, so a forgotten one is obvious (user approved this layout)

A banner at the top of **every** `status` output, paced folder or not (also
`niceclaude list`, *implementer default*):

```
OVERRIDE:       this account ignores week, model in every paced folder
                (forced off since Thu 11-26 14:02 local, 3h10m ago)
                undo: niceclaude override-off-clear
```

A forced-on set gets its own matching line ("forces session on ...", undo
`override-on-clear`). The "since" time plus the elapsed time is there so an
override left over from last week looks stale at a glance. Each direction
records when it was last set.

Rule block: the `enforces` line shows both the rule and the result:

```
  enforces      session  (rule says session, model, week;
                override forces week, model off)
```

Table mark column: `forced off` / `forced on` instead of `ENFORCED` /
`ignored` for overridden rows. **Forced-off rows still price the hold they
would cause** (`would hold 1d02h`), so the user knows how hard the line will
bite before clearing the override after the reset:

```
  session           20% used | line ... | ENFORCED   | clear
  week:all models   61% used | line ... | forced off | would hold 1d02h
  week:Fable        58% used | line ... | forced off | would hold 20h
```

A folder whose effective set is empty reads
`right now: running -- override forces every enforced window off`.

### D6. Logging

*Implementer default:* every override change is appended to `hook.log` with a
verb of its own (e.g. `override`), never `brake`/`release`/`throttle`, so the
invariant "an unmatched `brake` means the harness killed the hook" and
`grep ' brake '` both keep working.

## 3. Traps for the implementer

1. **The no-usable-buckets blind brake.** In `hook.decide`, when `enforced` is
   empty and the effective set is not `{"model"}`, the hook brakes blind with
   `"no usable buckets in snapshot"`. If the override empties the effective
   set, that branch would brake **blind** on every call, the exact opposite of
   what was asked. The empty-effective-set run-free return must come before
   that branch. The `enforce == {"model"}` run-free special case must likewise
   test the *effective* set.
2. **`status` duplicates the hook's enforce logic.** `cmd_status` computes
   `enforce` and `enforced` itself, next to the hook's version. Put the
   effective-set computation in one helper in `_shared.py` and call it from
   both, or `status` will disagree with the hook. ("ENFORCED has to mean acted
   on", per the comment in `cmd_status`.)
3. **Hot-path budget.** `hook.py` imports only `json`, `os`, `sys`, `time`, and
   is measured at about 16ms. Read the override file only after a paced rule
   has matched (same ordering argument as the policy-first resolution: unpaced
   folders pay nothing). Use no new imports. A missing file is the common case
   and must be cheap.
4. **A corrupt override file.** *Implementer default:* an unreadable or
   malformed file reads as no override (each rule enforces what it says), and
   `status` prints that the override file is unreadable. That fails toward
   pacing for forced-off, which is this tool's general direction (see
   `normalize_enforce`'s docstring). It does lose a forced-on set, and that
   should be visible in `status` rather than silent.
5. **Writes.** Use the same atomic-write pattern the CLI already uses for
   `policy.json`/`state.json`; the hook may read mid-write.
6. **Account keying.** Check whether `state.json`'s account-stamp mechanism
   (`hook.load_state`, `ACCOUNT_KEY`) should also stamp the override file. A
   hook that lost `CLAUDE_CONFIG_DIR` is keyed as the default account
   (`_shared.py`) and would read the default account's override. Decide, and
   record the decision in `design-decisions.md`.
7. **Cleanup verbs.** Check `uninstall`/reset paths (`cmd_reset` and friends,
   anything that lists `usage.jsonl`/`hook.log` for deletion) and decide
   whether they remove `override.json`.

## 4. Deliverables

- Behaviour: the helper in `_shared.py`, the hook change, CLI commands and
  argparse (including the `clear` alias parsing), `status`/`list` display.
- Tests: the three-state matrix per window; replace semantics;
  cross-direction moves; each clear affecting only its own direction;
  empty effective set runs free (not blind); `global off` wins; unpaced and
  `off` folders unaffected by `override-on`; per-account isolation (two
  `CLAUDE_CONFIG_DIR`s); corrupt file; `status` banner present in an unpaced
  folder; forced-off rows still priced; hot path untouched for unpaced
  folders.
- Docs: `README.md` (a section near "Pacing against only some windows", and
  the free-reset workflow as the example), `--help` text, `CHANGELOG.md`,
  `harness/design-decisions.md` §25, `harness/test-matrix.md`, the "State on
  disk" block in `harness/README.md`, and this file's status line.

The change touches the hot path, so `pipelines/ratchet.md` fits: phase 1
behaviour, phase 2 docs, as with `blind-delay-plan.md`. Confirm the phase
split with the user before spawning anything.

## 5. The workflow it serves

```bash
niceclaude override-off week,model   # a free reset is coming: burn the week
niceclaude status .                  # banner confirms; rows show "forced off"
# ... reset lands ...
niceclaude override-off-clear        # back to every rule's own --enforce
```
