"""Make the in-repo package importable without installing it.

The project keeps its source under src/, so a plain `pytest` run cannot see
`niceclaude` unless src/ is on sys.path. Do it here rather than relying on an
editable install, so the suite works straight from a checkout.

NICECLAUDE_DIR is redirected before the import: _shared computes DATA_DIR at
module scope, and nothing in the suite should be able to touch the real
~/.local/share/niceclaude even by accident.

CLAUDE_CONFIG_DIR is redirected for a sharper reason. `niceclaude install` now
edits Claude Code's own settings file, so an unredirected run of this suite
would rewrite the developer's live ~/.claude/settings.json. The tests below
assert that the merge preserves what it finds, but a test suite must not need
its subject to be correct in order to be safe to run.
"""

import os
import sys
import tempfile

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

# Assigned, never setdefault: a developer running the suite from inside a
# Claude Code session that set CLAUDE_CONFIG_DIR (any non-default account)
# would otherwise keep their live config dir, and every `install` test that
# does not pin SETTINGS_PATH itself rewrote that account's settings.json
# with the suite's placeholder hook path.
_TMP = tempfile.gettempdir()
os.environ["NICECLAUDE_DIR"] = os.path.join(_TMP, "niceclaude-pytest")
os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(_TMP, "niceclaude-pytest-claude")
os.environ.pop("NICECLAUDE_OFF", None)   # a developer's shell must not skew the suite
# The hook's self-heal runs `$NICECLAUDE_BIN refresh`, falling back to the
# `niceclaude` on PATH, which runs the real `claude`. The global reserve reads
# the snapshot in folders nothing paces, so any test that runs the hook with no
# snapshot would otherwise spawn it. A path that does not exist fails at once
# (refresh_snapshot catches the error and reports a failed refresh); a test
# that wants a refresh to succeed monkeypatches refresh_snapshot.
os.environ["NICECLAUDE_BIN"] = os.path.join(_TMP, "niceclaude-pytest-no-bin")

import pytest  # noqa: E402


def pytest_configure(config):
    # The repo has no pytest ini section to declare markers in.
    config.addinivalue_line(
        "markers", "real_account_key: do not pin ACCOUNT_KEY to \"\"")


@pytest.fixture(autouse=True)
def _default_account(request, monkeypatch, tmp_path):
    """Run every test as the default account, unless it says otherwise.

    The CLAUDE_CONFIG_DIR set above is never the default, so the real
    import-time ACCOUNT_KEY is a temp path. Under it every hand-written,
    unstamped snapshot in the suite would count as another account's and be
    ignored -- the legacy rule trusts a missing stamp under the default key
    only. A test about the key itself opts out with the `real_account_key`
    marker, and sets the key it means explicitly.

    The registry is pinned for everyone: `install` is called throughout the
    suite, and would otherwise pile entries up in the persistent
    NICECLAUDE_DIR.
    """
    from niceclaude import _shared, cli, hook
    if request.node.get_closest_marker("real_account_key") is None:
        for mod in (_shared, hook, cli):
            monkeypatch.setattr(mod, "ACCOUNT_KEY", "")
    monkeypatch.setattr(cli, "REGISTRY_PATH", str(tmp_path / "accounts.json"))
    # Every install writes the stall marker, so it is pinned the same way.
    monkeypatch.setattr(cli, "STALL_MARKER_PATH",
                        str(tmp_path / "claude_settings_stall_marker.json"))
    # The hook reads the override on every paced call and `status` prints it,
    # so one left in the persistent NICECLAUDE_DIR by any test (or by hand)
    # would change what every later test's paced folder enforces.
    override = str(tmp_path / "override.json")
    monkeypatch.setattr(hook, "OVERRIDE_PATH", override)
    monkeypatch.setattr(cli, "OVERRIDE_PATH", override)
