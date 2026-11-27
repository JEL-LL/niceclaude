# harness/

Design notes for `niceclaude`, written so a future session — on a different
machine, a different OS, or months later — can pick up the thread without
re-deriving anything or re-running experiments that already have answers.

Everything here is technical and public-safe.

## Read these in order

| File | What it holds |
|---|---|
| `design-decisions.md` | The control law, and every significant decision with its rationale and rejected alternatives |
| `platform-findings.md` | Empirical facts about Claude Code hooks and `/usage`, with the measurements behind them |
| `open-questions.md` | What is unverified, what is guessed, and what to do next |
| `test-matrix.md` | The behaviours that must hold, and how to re-check them |
| `windows-handoff.md` | **Self-contained brief for an agent on Windows** — the one platform still unverified |
| `windows-results.md` | Created by whoever runs the Windows checks |
| `freeze-validation.md` | Evidence for the 3-hour freeze |
| `model-detection-plan.md` | Plan for detecting the model per hook call (`open-questions.md` §9) |
| `blind-delay-plan.md` | Plan for `blind_delay`, the bounded wait on a hold that cannot see (`design-decisions.md` §22) |
| `expired-window-plan.md` | Plan for voiding a reading whose window has rolled, rather than extrapolating it (`design-decisions.md` §23) |
| `per-bucket-latch-plan.md` | Plan for owing a descent to the bucket that earned it, instead of to every banded bucket (`design-decisions.md` §24) |
| `override-plan.md` | Plan for `override-on` / `override-off`, a per-account switch forcing windows on or off in every paced folder (`design-decisions.md` §25) |
| `reserve-plan.md` | Plan for the global reserve, a ceiling at `100 - reserve` percent on every window in every folder, and the per-account `global` switch with its `reserve-only` state (`design-decisions.md` §26) |

## The one-paragraph summary

`niceclaude` paces Claude Code background work against its own usage windows so
unattended work yields budget to foreground work. Unix `nice` lowers a process's
scheduling priority so it yields CPU; this lowers a session's *budget* priority
so it yields tokens. A `PreToolUse` hook compares consumption against a
time-proportional "pace line" and, when the agent is running hot, **sleeps** —
freezing the agent in place until the line catches up.

## Shape of the system

```
niceclaude watch          tier 2, a daemon: polls `claude -p /usage` every 60s,
                          appends raw+parsed to usage.jsonl, publishes a raw
                          snapshot to state.json. Makes no decisions.

niceclaude-hook           tier 1, the hot path: runs on every PreToolUse and
                          SubagentStart, resolves this folder's policy, does
                          the pace-line arithmetic and the global reserve,
                          sleeps if hot. ~20ms.

niceclaude on/off/status  policy CLI. Folder-scoped, re-read every tool call,
                          so changes reach a running agent.
```

The split exists because decisions are per-folder but usage is account-global:
one snapshot serves many folders under different policies, and the expensive
poll happens once a minute rather than once per tool call.

## State on disk

```
<root>/policy.json            folder rules, shared by every account; re-read
                              on every hook invocation. `global.reserve` is
                              the global reserve (missing means 4, 0 is off);
                              `global.enabled` is the legacy shared switch,
                              false turning every account off
<root>/accounts.json          which config dirs `install` has been run against
<root>/claude_settings_marker.json
                              the subagentPromptCacheTtl `install` wrote, keyed
                              by Claude settings path (present only while set)
<data>/usage.jsonl            append-only history, raw stdout + parsed fields
<data>/state.json             latest snapshot (no decisions in it, by design)
<data>/hook.log               brake/release events — the only record of
                              overnight behaviour
<data>/daemon.pid             pidfile
<data>/override.json          windows `override-off` / `override-on` force off
                              or on in every paced folder, and since when;
                              and `global` (on/off/reserve-only), this
                              account's own switch, with `global_since`. Read
                              by the hook for a paced folder, and in every
                              folder while the global reserve is on
<config>/settings.json        optional --settings fragment; `install` registers
                              the hook in ~/.claude/settings.json
                              (CLAUDE_CONFIG_DIR)
```

`<root>` is `~/.local/share/niceclaude` on POSIX, `%LOCALAPPDATA%\niceclaude` on
Windows. `<data>` is the current account's directory: `<root>` itself for the
default account (`CLAUDE_CONFIG_DIR` unset, empty, or resolving to
`~/.claude`), and `<root>/accounts/<slug>` for any other, so two accounts on
one machine never share a snapshot, a log or a daemon. The slug is the config
dir's basename plus a CRC32 of its normalized path. `niceclaude paths` prints
the current account's paths, bar `override.json`: its key set is a fixed
contract, and the override sits in `data_dir` beside `state.json`.

`NICECLAUDE_DIR` overrides `<root>`, and is then `<data>` for every account,
unslugged; `<config>` follows it to `<NICECLAUDE_DIR>/config` (decision 16).
Accounts sharing one `NICECLAUDE_DIR` are told apart by the `config_key`
stamp on every snapshot and log record, which the hook and `load_log` check.

The account is read from the environment. A hook that loses
`CLAUDE_CONFIG_DIR` is keyed as the default account. Procedure B found that
`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1` does exactly that, and the payload
fallback that would cover it is not built yet (`open-questions.md` §10). Design: decision
19, and `per-account-state-plan.md`.

## Machine state left behind by development

Two things were changed outside the repo and should be known about before
anything is trusted or torn down:

1. **The hook is installed globally** in `~/.claude/settings.json`. This started
   as an out-of-repo hand edit; `niceclaude install` now does it, so it is no
   longer machine state that differs from a clean setup — see *Why the hook is
   installed globally* in the top-level README for the reasoning, which is the
   one that was written here first: safe because the default policy paces
   nothing, so the hook fires everywhere and does nothing unless a folder is
   explicitly paced.

   The original file is still backed up at
   `~/.claude/settings.json.bak-preniceclaude`, from the hand edit. To undo, run
   `niceclaude uninstall` (which removes only our entries), or `niceclaude global
   off` to neutralize the hook without touching settings, or `NICECLAUDE_OFF=1`
   to exempt one session.
2. **`/config/workspace/niceclaude` is a paced folder** (`m0=5`, `m1=8`,
   `--model opus`). `niceclaude list` shows every rule; `niceclaude off <dir>`
   removes one.

## If you are resuming work here

1. Read `open-questions.md` first — it is the live edge of the work.
2. `niceclaude check` re-runs the current parser over the entire stored history.
   Run it before trusting anything; `/usage` output has already changed format
   once during development.
3. `test-matrix.md` can be re-run in a few minutes and costs no tokens.
