"""`python -m cf_agent <verb>`.

Two verbs get a stdlib-only prelude before `cf_agent.cli` (click, httpx, websockets) loads:

- `pane`: SIGHUP/SIGTERM handlers are installed as the very first statements. Herdr sends
  SIGHUP, SIGTERM (+260 ms) and SIGKILL (~+500 ms) on pane close; the import cost of the
  heavy modules is inside that budget, so the handler must exist before they load. Until
  `cli.pane` installs its own writer, the handler pre-renders `status=killed` from the
  record `open` wrote (so a kill before `create()` still leaves a hook target).
- `pane-closed`: the hook fires for every pane close; without a `panes/<pane_id>` mapping
  it must exit 0 within ~50 ms, which rules out importing click first.

Only `cf_agent.state` (stdlib + `provider.py`) is imported here.

Only `python -m cf_agent` runs these preludes. The `cf-agent` console-script entry point
(`cf_agent.cli:main`) has no prelude: it imports click/httpx/websockets first and installs
the `pane` handlers only inside `cli.pane_cmd`, so it must not be used as the pane command
in the plugin manifest.
"""

from __future__ import annotations

import json
import os
import signal
import sys

_initial_killed = None


def _on_kill(signum, frame) -> None:
    cli = sys.modules.get("cf_agent.cli")
    fn = getattr(cli, "KILLED_WRITER", None) if cli is not None else None
    if fn is None:
        fn = _initial_killed
    if fn is not None:
        fn()
    os._exit(0)


def _pane_prelude() -> None:
    global _initial_killed
    signal.signal(signal.SIGHUP, _on_kill)
    signal.signal(signal.SIGTERM, _on_kill)
    try:
        from . import state

        store = state.StateStore.from_env()
        worktree = os.environ.get("CF_AGENT_WORKTREE") or ""
        if worktree:
            key = state.key_for(worktree)
            rec = store.read(key)
            if rec is not None and rec.claim == os.environ.get("CF_AGENT_LAUNCH"):
                _initial_killed = store.killed_writer(key, rec)
    except Exception:  # noqa: BLE001 - never break the pane; cli.pane reports the error
        _initial_killed = None


def _pane_closed_prelude() -> bool:
    """True when the hook should continue into cli (a pane mapping exists)."""
    try:
        ev = json.loads(os.environ.get("HERDR_PLUGIN_EVENT_JSON") or "")
        pane_id = str(ev["data"]["pane_id"])
        from . import state

        store = state.StateStore.from_env()
        return store.key_for_pane(pane_id) is not None
    except Exception:  # noqa: BLE001 - malformed event/env: nothing to tear down
        return False


def _run() -> None:
    verb = sys.argv[1] if len(sys.argv) > 1 else None
    if verb == "pane":
        _pane_prelude()
    elif verb == "pane-closed" and not _pane_closed_prelude():
        sys.exit(0)
    from .cli import main

    main()


if __name__ == "__main__":
    _run()
