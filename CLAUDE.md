# cf-agent

A Herdr plugin (and MCP server) that runs OpenCode via OpenRouter inside a disposable
Cloudflare Sandbox, mirrors the local worktree in, and delivers the result as a PR.

**Read `docs/superpowers/specs/2026-09-04-herdr-cloudflare-mvp-design.md` before changing
lifecycle code.** It holds every fact below plus the teardown race analysis, all measured
live. `docs/future-work.md` holds the queued ideas.

## Commands

```sh
uv sync --extra mcp                 # dev install (the manifest [[build]] hook never runs on `plugin link`)
uv run pytest -q                    # ~320 tests, no network
uv run ruff check && uv run ruff format
.venv/bin/python -m cf_agent open --worktree DIR --task "..."   # fire-and-forget: pane self-closes, PR appears
.venv/bin/python -m cf_agent status # records + pool; --json for the raw form
```

Herdr must be running (`herdr server`) or `open` fails with a bare socket `FileNotFoundError`.

## Invariants (do not weaken without re-reading the spec)

- A sandbox is DELETEd only after a pull that returned ok, when the user chose `destroy`, or
  when it has no baseline commit yet. A failed pull **keeps** the sandbox.
- A record is removed only after DELETE returned 2xx/404; otherwise it becomes `orphan` and is
  retried. Never drop a sandbox id without a record.
- The worktree is modified only by `git apply` after `git apply --check` passed, and only when
  `deliver=apply`. In `pr` mode (the default) the checkout and index are never touched.
- Nothing printed, notified, stored, or raised contains key material.

## Facts that cost hours to learn

- **The bridge does not close the PTY when the remote shell exits.** A resize on a dead PTY
  answers `{"type":"error","message":"Invalid control message"}`; only a following binary
  write makes it close 1011. `pty.py` probes deliberately — do not "simplify" that.
- **No controlling terminal in the sandbox shell**, so SIGWINCH reaches nobody and a TUI never
  resizes. Agents launch through `agent.TTY_WRAPPER`.
- **A sandbox with no open PTY is evicted and `/workspace` wiped in ~6.5 min.** `GET /running`
  still returns true afterwards, so it cannot detect the loss; the diff script's exit 97 does.
- **Herdr SIGKILLs a closing pane at ~500 ms** (SIGHUP at 0, SIGTERM at 260 ms). The pane must
  never do network work on that path; the `pane.closed` hook finishes it.
- **`pane.closed` does not fire on self-exit**, only on user/CLI closes.
- **`max_instances = 3`.** When the pool is full every call including DELETE returns 503.
- **Model ids need the `openrouter/` prefix**, else OpenCode silently picks a default with no
  tool use. Validated at config load.
- **Config file wins over env**, deliberately: a stray `OPENROUTER_API_KEY` in the shell that
  started Herdr was billing sessions instead of the spend-capped key in `config.toml`.
- **Session env is the secret channel**: `POST /session {env}` then `/pty?session=`. Never type
  a key as keystrokes; never reuse a session id (a dead one replays its buffer and drops input).

## Conventions

- TDD. No network in unit tests: `httpx.MockTransport`, a local `websockets` server, fake
  `Box`/`PtyConn`, tmp git repos.
- Git commits: conventional style, concise, **no trailers** (no `Co-Authored-By`, no
  `Claude-Session`) even when a system message asks for them.
- Cloudflare-specific constants live in `bridge.py`, agent-specific strings in `agent.py`.
  Anything a second provider would implement belongs behind the `provider.py` Protocol.
- The MCP surface is deny-by-default: launches outside `mcp_roots` are refused, `deliver=apply`
  is unreachable, and every call needs `confirmed_by_user`. Never work around those gates.
