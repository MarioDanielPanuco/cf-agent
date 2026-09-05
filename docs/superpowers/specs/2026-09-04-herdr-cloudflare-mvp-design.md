# Herdr + Cloudflare Sandbox MVP — design (v2, post-critique)

Date: 2026-09-05. Status: approved for implementation. v1 was reviewed by three adversarial
critics (failure modes, simplification, Herdr contract and secret hygiene); every surviving
edit is folded in below.

## Goal

A Herdr plugin, written in Python, that opens OpenCode (via OpenRouter) running inside a
Cloudflare Sandbox as a Herdr pane, with the user's current git worktree mirrored into the
sandbox and the resulting changes pulled back as a patch when the session ends. Nothing runs
locally except the plugin process. This is the first frontend (Herdr) and first provider
(Cloudflare) of a larger provider/agent/frontend abstraction; the MVP defines the provider
seam but implements only Cloudflare.

## Verified facts the design rests on

Measured against herdr 0.8.2 and the deployed bridge on 2026-09-04/05.

- Bridge PTY: `wss://<bridge>/v1/sandbox/:id/pty?cols&rows&session=<sid>` with bearer
  header. Server → TEXT `{"type":"ready"}` then BINARY pty bytes; TEXT
  `{"type":"error","message"}` on bad control input. Client → BINARY keystrokes, TEXT
  `{"type":"resize","cols","rows"}`. Shell exit does NOT close the socket (live finding
  2026-09-05, corrects an earlier reading): the WS stays open indefinitely after `exit`; a
  TEXT resize sent to the dead PTY is answered with TEXT
  `{"type":"error","message":"Invalid control message"}`, and only a subsequent BINARY send
  makes the server close with code 1011. Real tty, TERM=xterm-256color, no job control.
  The PTY shell has no controlling terminal, so a resize updates the winsize but delivers
  SIGWINCH to nobody and a TUI keeps its launch size (measured: OpenCode stayed at 30 rows
  after the pane grew to 50). A process that does `setsid()` + `TIOCSCTTY` + `tcsetpgrp`
  on fd 0 does receive SIGWINCH (measured). The agent is therefore launched through
  `agent.TTY_WRAPPER`, uploaded by `mirror.push` to `/workspace/.cf-agent/tty.py`.
  ~70 ms round trip.
- Secret injection: `POST /v1/sandbox/:id/session {"id","cwd","env"}` then `/pty?session=id`
  gives a shell whose env already has the vars. Session id must match
  `^[a-zA-Z0-9._-]{1,128}$`; a rejected id silently yields a PTY without the session (empty
  key). Never reuse a session id: a PTY on a dead session replays the old buffer and drops
  input. An exec sent with that Session-Id sees the env too; execs without it do not.
- Idle eviction: a sandbox with no open PTY was cold-restarted with `/workspace` wiped
  ~6.5 min after last activity. One with an open PTY plus a keystroke every 60 s survived
  12 min intact. `GET /running` returns true after a wipe and cannot detect loss.
- OpenCode 1.18.29 is baked into the image (Docker `ENV PATH`), resolvable from `bash -lc`
  exec and the PTY shell. Bridge argv exec still runs through `/bin/bash`.
- OpenCode's default OpenRouter model has no tool use. A project-level
  `<repo>/opencode.json` `{"model": "..."}` fixes it. The bridge file API 403s outside
  `/workspace`; `exec` can write to `$HOME`.
- Herdr detection: `HERDR_AGENT=opencode` in the foreground process env (inherited through
  `uv run` → python) makes Herdr apply the opencode screen manifest. Verified idle → working
  → idle on the real TUI streamed over the bridge PTY.
- Pane close by user/CLI: pane process gets stdin EOF and SIGHUP in the same millisecond
  (SIGHUP twice), SIGTERM at +260 ms, SIGKILL at ~+500 ms. A `[[events]] on="pane.closed"`
  hook fires for user/CLI closes with `HERDR_PLUGIN_EVENT_JSON =
  {"event":"pane_closed","data":{"type":"pane_closed","pane_id","workspace_id"}}`, and does
  NOT fire for self-exit. Self-exit (stdin EOF from the remote side) gives unlimited time.
- Herdr plugin runtime: commands are bare argv, cwd = plugin root unless `--cwd`, no PATH
  guarantee; `[[build]]` runs on `plugin install` only, never on `plugin link`, and gets no
  runtime env. Actions have no TTY; their stdout goes to the plugin log (64 KiB head cap).
  Plugin panes run argv in a real PTY and close when the process exits. The pane process
  does not get `HERDR_PANE_ID`; `HERDR_PLUGIN_CONTEXT_JSON.focused_pane_id` is the opener's
  pane. Context JSON has `focused_pane_cwd`, `workspace_cwd`; `worktree` is not reliable.
- Bridge capacity: `max_instances: 3`. When full, every call including DELETE returns 503
  `capacity_exceeded`. `POST /v1/sandbox` returns an id without starting a container.
- Bridge exec is stateless per call; each exec starts at `/workspace`. SSE stdout chunks
  are byte-aligned, not codepoint-aligned.

## Non-goals

Second provider, second frontend, sandbox reuse across pane launches, persistent sandboxes
across Herdr restarts, a mid-session pull action, warm pool, R2 backups, hydrate endpoint,
a hosted service, Windows, an initial typed task.

## Architecture

```
Herdr (local)                                    Cloudflare
┌───────────────────────────────┐                ┌──────────────────────────┐
│ action open ─ plugin.pane.open┼──────────────▶ │ Sandbox Bridge (Worker)  │
│ pane: python -m cf_agent pane │◀── wss /pty ──▶│   /session /pty /exec    │
│   raw tty <-> PtyConn         │                │   /file                  │
│   HERDR_AGENT=opencode        │                │ Sandbox (Firecracker VM) │
│ action destroy                │── exec diff ──▶│   /workspace/repo        │
│ event pane.closed ────────────┼── pull, DELETE▶│   opencode ─▶ OpenRouter │
│ startup sweep                 │── DELETE ─────▶│                          │
└───────────────────────────────┘                └──────────────────────────┘
```

Each sandbox lives exactly as long as one pane. It is pulled exactly once, at teardown,
under a per-worktree lock, by whichever of three paths gets there first: pane self-exit,
the `pane.closed` hook, or an explicit `destroy`. The startup sweep only deletes.

## Package layout (`~/Dev/cf-agent`)

```
herdr-plugin.toml
pyproject.toml            # deps: httpx, click, websockets, certifi; dev: pytest, ruff
src/cf_agent/
  provider.py   Protocol: Provider / Box / PtyConn, ExecResult, errors
  bridge.py     Cloudflare implementation: BridgeClient (HTTP) + CloudflareProvider/Box/PtyConn
  pty.py        asyncio raw-mode TTY <-> PtyConn bridge, keepalive, exit-reason classification
  mirror.py     worktree -> tar -> box; box diff -> local patch (takes a Box)
  state.py      per-worktree JSON records + flock, under HERDR_PLUGIN_STATE_DIR
  cli.py        click group `python -m cf_agent <verb>`; config loading; Herdr NDJSON helper;
                existing one-shot `cf-agent --repo --task` command kept as-is
  __main__.py   -> cli.main
tests/          pytest, no network
scripts/e2e.sh  manual end-to-end against the live bridge (documented, not in CI)
infra/          bridge Worker + Dockerfile (already updated with OpenCode)
```

pane/mirror/pty never import the Herdr helpers. The pane reads only `CF_AGENT_WORKTREE`,
`CF_AGENT_LAUNCH`, `HERDR_PLUGIN_STATE_DIR`, and config.

## Manifest

```toml
id = "mdpan.cf-sandbox"
name = "Cloudflare Sandbox"
version = "0.1.0"
min_herdr_version = "0.8.2"
platforms = ["linux", "macos"]

[[build]]
command = ["sh", "-c", "uv sync --no-dev"]          # cwd is the plugin root; uv must be on PATH

[[startup]]
command = ["sh", "-c", "exec \"$HERDR_PLUGIN_ROOT/.venv/bin/python\" -m cf_agent sweep"]

[[actions]]
id = "open"
title = "Open OpenCode in Cloudflare sandbox"
contexts = ["workspace", "pane"]
command = ["sh", "-c", "exec \"$HERDR_PLUGIN_ROOT/.venv/bin/python\" -m cf_agent open"]

[[actions]]
id = "destroy"
title = "Pull diff and destroy Cloudflare sandbox"
contexts = ["workspace", "pane"]
command = ["sh", "-c", "exec \"$HERDR_PLUGIN_ROOT/.venv/bin/python\" -m cf_agent destroy"]

[[panes]]
id = "opencode"
title = "OpenCode (Cloudflare)"
placement = "split"
command = ["sh", "-c", "exec \"$HERDR_PLUGIN_ROOT/.venv/bin/python\" -m cf_agent pane"]

[[events]]
on = "pane.closed"
command = ["sh", "-c", "exec \"$HERDR_PLUGIN_ROOT/.venv/bin/python\" -m cf_agent pane-closed"]
```

`sh -c` (not `bash -lc`): a login shell sources `~/.profile`, whose output would pollute
the pane header and the `CF_AGENT_RESULT` line, could exec tmux/zsh and hijack the pane,
and whose stale `OPENROUTER_API_KEY` exports would silently override config. Dev install:
`uv sync && herdr plugin link "$PWD"`. Verify `herdr plugin install` from a throwaway repo
before tagging 0.1.0 (link never runs the build hook). Keybinding documented for the
user's `config.toml`, not declared in the manifest. `status` is a plain CLI verb, not an
action.

## Config

`$HERDR_PLUGIN_CONFIG_DIR/config.toml` (dir chmod 0700 on first use):

```toml
bridge_url = "https://cloudflare-sandbox-bridge.<sub>.workers.dev"
bridge_key = "..."            # or env CF_BRIDGE_KEY
openrouter_key = "..."        # or env OPENROUTER_API_KEY; use a spend-capped key
model = "openrouter/anthropic/claude-sonnet-4.6"
deliver = "pr"                # or "apply"; env CF_AGENT_DELIVER (see "Delivery")
```

File values win; env vars fill in only what the file omits (changed 2026-09-05 after sessions
were billed to an uncapped shell key while the capped key in the file sat unused). Loading
stats the file; if `mode & 0o077 != 0`, refuse with
"config.toml is group/world readable; chmod 600 <path>" (ssh semantics). `Config.redacted()`
is the only printable form; `str`/`repr` never contain key values.
`dataclasses.asdict(cfg)` (and `fields()`-driven serialisation) is forbidden: it would
enumerate the secret fields verbatim. Every action prints, in
its first output line `CF_AGENT_RESULT: {json}`, which source (`file` or `env`, by name)
each secret came from. Missing bridge or OpenRouter key → notification naming the config
path, exit 1.

## Components

### provider.py — the seam

```python
class ExecResult:  stdout_bytes: bytes; stderr_bytes: bytes; exit_code: int|None; error: str|None
                   stdout/stderr properties decode with 'replace'; ok = exit_code == 0 and error is None
class ProviderError(Exception): status, code, message, method, path   # never argv/body/headers
class CapacityError(ProviderError)
class Provider(Protocol):   create() -> Box
class Box(Protocol):        id: str
                            run(script: str, *, env: dict[str,str] | None = None, timeout: int = 600,
                                on_stdout=None, on_stderr=None) -> ExecResult
                            put(path: str, data: bytes) -> None
                            pty(cols: int, rows: int, *, env: dict[str,str]) -> PtyConn
                            destroy() -> None            # idempotent; 404 is success
class PtyConn(Protocol):    send(data: bytes); resize(cols, rows); recv() -> bytes | None
                            close(); close_code: int | None; last_error: str | None
```

Agent-specific strings live in one place (`cf_agent/agent.py` or a constants block):
`AGENT_LAUNCH = "clear && opencode; exit\n"`, `AGENT_RECONNECT = "clear && opencode -c;
exit\n"` (the trailing `; exit` ends the remote shell when OpenCode quits),
`AGENT_CONFIG_FILE = "opencode.json"`, `HERDR_AGENT = "opencode"`. Cloudflare-specific
constants (`/workspace/repo`, upload path, 32 MiB cap) live in bridge.py, not mirror.py.

### bridge.py — Cloudflare implementation

- `BridgeClient` (HTTP, extended): `create()`, `destroy(id)` (2xx and 404 → success),
  `running(id)`, `pool_stats()`, `create_session(id, cwd, env)` (asserts the id regex),
  `delete_session`, `exec(id, argv, *, cwd, timeout_ms, session=None, on_stdout, on_stderr)`,
  `read_file`, `write_file`, `persist`. Optional `Session-Id` header on exec/file calls.
- `exec` accumulates raw bytes per stream and decodes once at the end; streaming callbacks
  get output from a per-stream `codecs.getincrementaldecoder("utf-8")("replace")`.
- Every non-2xx and every SSE `error` event → `ProviderError(status, code, message, method,
  path)`; `capacity_exceeded` → `CapacityError`. The exception never contains argv, body,
  or headers (`sh` embeds `export OPENROUTER_API_KEY=...` in argv). Unit test: a failing
  `run(env={"K":"sekret"})` raises and `"sekret" not in str(exc)`.
- `CloudflareProvider(client)`, `CloudflareBox`: `run` = inline-export + `bash -lc`;
  `put` = write_file; `pty(env=...)` = `create_session(f"cf-{uuid4().hex}", "/workspace/repo",
  env)` then open the WS with `?session=`; `CloudflarePtyConn.recv` handles `ready` (returns
  `b""` once, exposes `.ready`), `error` TEXT (stored in `last_error`, not returned), BINARY
  (returned), close (returns `None`, sets `close_code`). `websockets` sync client with a
  `certifi` SSL context, `ping_interval=20, ping_timeout=20`.

### pty.py

`run_pty(conn: PtyConn, *, on_ready: Callable[[], None], keepalive_s: float = 15) ->
ExitReason` where `ExitReason ∈ {STDIN_EOF, REMOTE_EXIT, LOST_LINK}`. Based on the verified
asyncio script (scratchpad `e2e/ptybridge.py`): raw mode, `loop.add_reader` on stdin, WS
reader task, SIGWINCH via `add_signal_handler` → `conn.resize`, initial resize after ready.

- Keepalive, PRIMARY: every 15 s send a resize with the current size over the same socket.
  The 15 s cadence also bounds how long a dead PTY goes unnoticed (see below). FALLBACK if
  the 8-minute e2e shows eviction: additionally `box.run("true")` every 45 s. The e2e runs
  each alone and records which suffices.
- Dead-PTY probe (live finding): the bridge does not close the socket when the shell exits;
  the next resize draws TEXT `{"type":"error","message":"Invalid control message"}`. When an
  `error` frame whose message contains `Invalid control message` arrives (surfaced by
  `CloudflarePtyConn.recv` as `conn.last_error` plus an empty `b""` wake frame once ready),
  `run_pty` enqueues one BINARY probe `b"\r"` (at most once per error message) and starts a
  10 s deadline (`PROBE_DEADLINE_S`). The `AGENT_LAUNCH`/`AGENT_RECONNECT` strings end with
  `; exit` so quitting OpenCode ends the remote shell and takes this path.
- Exit classification: stdin EOF/`OSError` on stdin → `STDIN_EOF` (Herdr is closing us;
  return immediately, do nothing else). WS close 1011 with no prior `error` TEXT frame →
  `REMOTE_EXIT`. WS close 1011 after an `error` whose message contains `Invalid control
  message` → `REMOTE_EXIT` (the only sanctioned 1011+error case; it is the probe's answer).
  No close within the probe deadline → `LOST_LINK`. Any other end (1006, no close frame,
  ping timeout, SSL/OS error, `error` TEXT with any other message then close — including
  such an `error` then 1011) → `LOST_LINK`; `run_pty` leaves the last error frame on
  `conn.last_error` for the banner and the record. Hence the pull+DELETE path is taken only
  for a genuine shell exit.
- `finally`: emit `\x1b[?1049l\x1b[?25h`, restore termios, each wrapped in `try/except
  OSError` (after SIGHUP the pty is gone and `tcsetattr` raises EIO).
- `error` TEXT frames are never rendered; the last one is kept for the closing banner and
  the record's `last_error`.
- Banners (`cli.banner`): after `run_pty` returned and restored the terminal, the pane
  writes `\r\n` then each banner line terminated with `\r\n` to stdout and flushes, so the
  `REMOTE_EXIT`/`LOST_LINK` text and the reconnect prompt are visible after the alt screen.

### mirror.py

`push(box: Box, worktree: Path, *, model: str) -> None`

1. Enumerate `git ls-files -z --cached --others --exclude-standard` at the toplevel. Drop
   any path whose first component is `.git` (a linked worktree's `.git` is a file), skip
   gitlinks (mode 160000) with a printed warning, drop deny-list matches (`.env`, `.env.*`,
   `*.pem`, `id_rsa*`). Total > 32 MiB → `MirrorTooLarge(size, top5)`.
2. Build an uncompressed tar in memory: `tarfile.add(path, arcname=f"repo/{rel}",
   recursive=False)` per entry (symlinks and exec bits preserved). Add
   `repo/opencode.json` built locally: load the repo's file if present, set `model`, dump.
   Add `repo/.git-info-exclude` content is NOT needed; instead the script below writes
   `.git/info/exclude`.
3. `box.put("/workspace/.cf-agent/upload.tar", tar)` then one `box.run` script:
   `set -e; rm -rf /workspace/repo; tar -xf /workspace/.cf-agent/upload.tar -C /workspace;
   cd /workspace/repo; git init -q -b <branch>; printf '.venv/\nnode_modules/\n__pycache__/\n.cf-agent/\n' > .git/info/exclude;
   git add -A; git -c user.name=cf-agent -c user.email=cf-agent@local commit -q --no-verify
   --allow-empty -m 'cf-agent baseline <local HEAD sha or detached>'; git tag
   cf-agent-baseline; rm /workspace/.cf-agent/upload.tar` with `branch = git symbolic-ref
   --short -q HEAD || detached`. This first `run` is also the readiness probe: a
   `ProviderError` here is surfaced as "sandbox failed to start: <code>".

`pull(box: Box, worktree: Path, patch_dir: Path, *, deny=DENY) -> PullResult`

1. `box.run`: `test -d /workspace/repo/.git || { echo CF_AGENT_REPO_MISSING >&2; exit 97; };
   cd /workspace/repo && git add -A -N && git diff --binary cf-agent-baseline -- .
   ':(exclude)opencode.json' <':!path' for each deny-list match of git diff --name-only>`.
   Retry once if stderr mentions `index.lock`.
2. `changed=False` ONLY when `res.ok` and stdout is empty. Any non-ok (503, 404/500, SSE
   error, exit 97 = evicted and wiped, timeout) → `PullResult(error=...)`. Callers never
   destroy on that path.
3. Patch file: `patch_dir` mkdir 0700; `os.open(O_WRONLY|O_CREAT|O_EXCL, 0o600)`; name
   `<key>-<utc>-<uuid4().hex[:8]>.patch`; write `stdout_bytes` directly.
4. Apply: `git apply --check <patch>` then `git apply <patch>`; only if `--check` fails,
   retry `--check --3way` / `--3way` and report which mode applied. (`--3way` implies
   `--index`, which rejects untracked or dirty local paths, and cannot help for files that
   were locally modified-but-uncommitted at push time because their preimage blobs are not
   in the local ODB.) On failure the worktree is untouched and `PullResult(applied=False,
   reason, path)`. `PullResult.skipped` lists deny-list paths excluded from the diff.

### deliver.py — Delivery

`deliver ∈ {pr, apply}`, default `pr`; resolved by `open` as `--deliver` > `config.toml` >
`CF_AGENT_DELIVER` > default and written into the record (`Record.deliver`), so pane,
`pane-closed` and `destroy` read one value. Records that predate the field load as `apply`.

`apply`: `mirror.pull` applies the patch as described above.

`pr`: `mirror.pull(apply=False)` only writes the patch file; `deliver_pr(worktree, patch, *,
key, sandbox_id, model, summary) -> DeliverResult(branch, commit, pushed, pr_url, error)`:
(a) resolve `HEAD` and `git remote get-url origin` (no remote → `error="no origin remote"`,
nothing created); `git worktree prune` (metadata a killed run left behind); (b) build the
*baseline*: the sandbox baseline is the working tree (mirror.py step 1), not HEAD, so in a
throwaway index (`GIT_INDEX_FILE`) `read-tree HEAD`, `add` the paths `mirror._enumerate`
ships (minus `.venv/ node_modules/ __pycache__/ .cf-agent/` components, which the sandbox's
info/exclude drops), `write-tree`; if the tree differs from HEAD's, `commit-tree` it with
HEAD as parent, subject `cf-agent: local uncommitted changes (baseline)` — the PR then shows
the local uncommitted state as its first commit; deny-listed, gitlink and locally deleted
tracked paths stay at HEAD. `git worktree add --detach -- <tmp> <baseline>`; (c) `git apply
--check` / `git apply` there with the same `--3way` fallback as `mirror._apply`; on failure
remove the temp worktree, return `error`, keep the patch; (d) `git add -A`, commit
(`-c commit.gpgsign=false`) with the repo's author/committer config, subject `cf-agent:
<summary>`, body naming sandbox id, model and the patch *basename* (never the local path);
(e) `git branch -- cf-agent/<key>-<UTC yyyymmddTHHMMSSZ> <commit>`, `git worktree remove
--force`, call `on_branch(branch, commit)` (the caller persists `last_patch.branch` so a
kill mid-push never yields a second branch), `git push -u origin -- <branch>`; (f) `gh pr
create --head <branch> --base <gh repo view defaultBranchRef (a literal `null` counts as
absent) | origin/HEAD | main>`, URL = last stdout line matching `^https://\S+/pull/\d+$`.
A push or `gh` failure returns `branch` (+ `pushed`) and `error` (stderr tail, with
`://user:token@` redacted) so the branch is not lost. Every git/gh subprocess runs with
`stdin=DEVNULL`, `GIT_TERMINAL_PROMPT=0`, `GH_PROMPT_DISABLED=1`, `core.hooksPath` pointed at
a nonexistent directory (no repo hooks run), and a timeout (15 s local, 60 s push/gh; a
timeout is reported as `push failed: timed out after 60 s`) — delivery also runs inside
the `pane-closed` hook under the worktree lock, where a prompt would block forever.
`summary` is `changes from sandbox <id>` (no task text reaches the plugin). subprocess argv
lists only, `--` before positionals, `run_gh` is the test seam.

Record semantics in `pr` mode: `last_patch.applied=True` means *delivered* (PR opened);
on failure `applied=False`, `last_patch.branch`/`pushed` as far as it got, `last_error`.
`pull_into` writes `last_patch {path, sha256, applied: false}` *before* calling
`deliver_pr`, and `branch` through `on_branch` as soon as it exists, so a kill at any point
of delivery resumes from the same patch (never re-diffs, never re-pushes).
A resume from `last_patch` re-delivers only when no branch exists yet. Summaries, banners
and notifications print the PR URL, else the branch name, else the patch path.

### state.py

One JSON per worktree at `$HERDR_PLUGIN_STATE_DIR/boxes/<key>.json`, key =
`<basename>-<sha256(realpath)[:8]>`. `state.update(key, fn)` takes `fcntl.flock(LOCK_EX)`
on `boxes/<key>.lock`, reads, applies `fn`, writes tmp+rename, releases. The same lock is
held across the entire `pull → apply → DELETE → remove record` sequence in every teardown
path. `panes/<pane_id>` → key file for the hook.

Fields: `worktree, sandbox_id, session_id, pane_id, claim, pane_pid, pane_pid_start
(/proc/<pid>/stat field 22, to defeat pid reuse), status, created_at, last_patch {path,
sha256, applied[, branch, pushed, pr_url]}, last_error, next_retry_at, deliver`.

`status ∈ {starting, provisioning, ready, self_exiting, killed, pull_failed, destroying,
orphan}`. Ownership: `open` writes `claim, pane_id, status=provisioning`; the pane writes
`sandbox_id, session_id, pane_pid, pane_pid_start, status ∈ {starting, ready, self_exiting,
killed, pull_failed}, last_patch, last_error`; hook/destroy/sweep write `destroying|orphan`
and remove records, and hook/destroy (via the shared pull step) may also write
`pull_failed`, `last_error` and `last_patch`.

### cli.py verbs

`open` (action):
1. Resolve worktree: prefer `workspace_cwd`'s `git rev-parse --show-toplevel`; use the
   focused pane's toplevel only if it lies outside it. `NotAWorktree` → notify, exit 1.
2. Load config (refuse on bad mode, missing keys). Retry any `orphan` DELETEs first.
3. `state.update`: if a record exists whose `pane_pid`(+start) is alive OR status ∈
   {provisioning, destroying} → notify "already open", exit 0. A dead `ready`/`self_exiting`
   record with a `sandbox_id` is torn down first (pull; a pull error keeps it: notify
   "previous sandbox kept; run destroy", exit 1). Else write
   `{status: provisioning, claim: uuid4().hex, worktree}`.
4. `plugin.pane.open {plugin_id, entrypoint: "opencode", placement: "split",
   target_pane_id: focused, direction: "right", cwd: worktree, env: {HERDR_AGENT:
   "opencode", CF_AGENT_WORKTREE, CF_AGENT_LAUNCH: claim}, focus: true}`; read
   `result.plugin_pane.pane.pane_id`; `state.update` → `pane_id`, write `panes/<pane_id>`.
5. First stdout line `CF_AGENT_RESULT: {json}` (secret sources, pane id).
   E2E must assert the pane sees `CF_AGENT_LAUNCH` (RPC `env` reaching a plugin pane is
   unverified; only the CLI `--env` path was measured).

`pane` (pane entrypoint):
1. Install stdlib `signal.signal` handlers for SIGHUP/SIGTERM as the very first statements,
   before importing httpx/websockets (import cost is inside the 500 ms budget). Handler:
   write `status="killed"` via `os.open(O_WRONLY|O_CREAT|O_TRUNC, 0o600)` + write + rename,
   no fsync, no logging, then `os._exit(0)`. Idempotent. Then write `status="starting"` as
   the first act so a kill before `create()` still leaves a hook target.
2. Read `CF_AGENT_WORKTREE`, `CF_AGENT_LAUNCH`; load record; `record.claim == CF_AGENT_LAUNCH`
   else print and exit 3. Print a header: resolved worktree, "creating sandbox…".
3. `box = provider.create()`; record `sandbox_id`. `CapacityError` → print `pool_stats()`
   and "pool full — run destroy on another box, wait ~7 min for idle eviction, or raise
   max_instances"; exit 2. Always create; never reuse.
4. `mirror.push(box, worktree, model=...)`; progress lines. Record `status=ready`,
   `pane_pid`, `pane_pid_start`.
5. `conn = box.pty(cols, rows, env={"OPENROUTER_API_KEY": key})`; record `session_id`.
   `run_pty(conn, on_ready=lambda: conn.send(AGENT_LAUNCH.encode()))`, with
   `AGENT_LAUNCH = "clear && opencode; exit\n"`.
6. On `ExitReason`:
   - `STDIN_EOF`: write `status="killed"`, `os._exit(0)`. The hook finishes.
   - `REMOTE_EXIT`: banner "agent exited — pulling changes, then destroying the
     sandbox…"; under the worktree lock write `status="self_exiting"`; `pull`; on
     `PullResult.error` → `status="pull_failed", last_error`, print "pull failed: …;
     sandbox kept, run destroy", pause 5 s, exit 1. Else record `last_patch`, then
     `box.destroy()`; 2xx/404 → remove record; otherwise `status="orphan",
     next_retry_at=now+60 s`. Print summary (applied / patch path / conflict reason /
     skipped). Exit 0.
   - `LOST_LINK`: keep `status="ready"`, restore the terminal, banner "connection lost —
     sandbox kept. <last error>. Enter: reconnect, q: pull+destroy". Reconnect = new
     `box.pty(...)` (new session id) and `on_ready` types `clear && opencode -c; exit\n`
     (`-c` on 1.18.29 is unverified; if the TUI rejects it, fall back to `clear &&
     opencode; exit\n`). `q` = the `REMOTE_EXIT` path.
   During the `REMOTE_EXIT` sequence (from the `self_exiting` write to the DELETE) the kill
   handler is disarmed: a `SIGHUP` still exits the pane but writes nothing, so the record
   stays `self_exiting` (+ `last_patch` once the pull returned) with a dead pid, and the
   hook resumes from `last_patch` (see below). An ok pull that produced no diff records
   `last_patch = {path: null, sha256: null, applied: true}` so the resume is a bare DELETE.

`pane-closed` (event): read `json["data"]["pane_id"]`; if `panes/<pane_id>` does not exist
exit 0 within ~50 ms (the hook fires for every pane close). Else under the lock, by status:
`killed|starting|provisioning|ready|pull_failed` → pull (best effort; patch file always
written; apply only if `--check` passes), then DELETE (2xx/404 → remove record, else
orphan); a pull error keeps the sandbox (`pull_failed`). `orphan` (its pull already returned
ok; only the DELETE is owed) → DELETE without re-pulling. Generalised resume: any record
that carries `last_patch`, whatever its status, resumes from it instead of re-diffing.
`self_exiting` with live pid → wait ≤ 1 s for the pid to die (Herdr sends `pane.closed`
and SIGHUP concurrently), re-read, and if still alive do nothing. `self_exiting` with dead
pid → if `last_patch.applied` skip apply, else re-run check/apply from `last_patch.path`
(never re-diff), then DELETE; with no `last_patch` and no `sandbox_id` just remove the
record. `destroying` → do nothing. Notify the outcome.

`destroy` (action): resolve worktree; under the lock: if `pane_pid` alive → `status=
"destroying"`, `plugin.pane.close(pane_id)`, wait ≤ 2 s for the pid to die. Then pull →
apply-if-check-passes → DELETE (2xx/404 → remove record, else orphan) → notify.

`sweep` (startup, cap 20 s): retry all `orphan` DELETEs (the sweep's `BridgeClient` uses a
5 s HTTP timeout so one hung DELETE cannot exceed the 20 s cap); for records whose `pane_pid`
(+start) is dead and status ∉ {`self_exiting` with live pid, `destroying`} → DELETE
(2xx/404 → remove record, else orphan). No pull in the sweep (persistent sandboxes across
Herdr restarts is a non-goal; the container is evicted ~6.5 min after the PTY dies anyway;
document the work-loss). Prune patch files older than 30 days.

`status`: print records (redacted) and `pool_stats()` as JSON. No Herdr context needed.

### Herdr helper (in cli.py)

`herdr_request(method, params)`: NDJSON over the Unix socket at `HERDR_SOCKET_PATH`, new
connection per request. `notify(title, body, sound="none")`: treat `reason != "shown"` as
non-fatal and always also print to stdout. Never put key material or key prefixes in
title/body ("bridge rejected key from <source name>").

## Error handling invariants

- A sandbox is DELETEd only after a pull that returned ok (changed or not) or after the
  user explicitly chose destroy. Carve-out: a sandbox that has no baseline commit yet
  (`mirror.push` never completed, so nothing of the user's is in it) may be deleted
  without a pull; `open` on a stale record is not `destroy` and keeps the sandbox
  (`pull_failed`, "run destroy") when its pull fails.
- A record is removed only after DELETE returned 2xx or 404; otherwise it becomes `orphan`
  and is retried at the start of every verb. A sandbox id is never dropped without a record.
- The worktree is modified only by `git apply` after `git apply --check` passed, and only
  when the record says `deliver=apply`; in `pr` mode the worktree is never modified (the
  patch is committed in a temporary worktree). Patch files are always kept.
- No exception, notification, log line, or state file contains key material.

## Testing

Unit (pytest, no network, CI):

- bridge: `httpx.MockTransport` — SSE parse including a multi-byte char split across
  chunks; error JSON → `ProviderError`; capacity mapping; session-id regex; secret not in
  exception `str`/`repr`; destroy treats 404 as success.
- mirror: tmp git repo → tar contents (`.git` as file, gitlink skipped, deny list, size
  cap, `opencode.json` present with merged model); pull with a fake Box returning a canned
  `git diff --binary` → applied / check-failed leaves worktree untouched / non-ok result is
  not "no changes".
- state: flock update helper with two processes → no lost fields; orphan on DELETE 503;
  pid+start liveness.
- config: 0644 refused, 0600 accepted, env override, redaction.
- pty: one frame-routing test against a local `websockets` server (TEXT never reaches
  stdout; resize sent on SIGWINCH; close code classification).

E2E (`scripts/e2e.sh`, manual, documented; run once before tagging 0.1.0): link plugin,
`open` on a small public repo, confirm `CF_AGENT_LAUNCH` reached the pane, type a prompt,
exit OpenCode → self-exit pull+destroy; reopen and close the pane from Herdr mid-session →
hook pulls+DELETEs; lost-link reconnect (kill the local network briefly); 8-minute keepalive
with resize-only and with exec-only.

## Open risks carried into implementation

- Keepalive via resize-only is unverified; fallback defined and measured in e2e.
- `opencode -c` for reconnect is unverified; fallback defined.
- RPC `env` reaching a plugin pane via `plugin.pane.open` is unverified; asserted in e2e.
- `max_instances: 3` caps concurrent panes at 3; raising it is a redeploy, documented.
- Session env is readable by any same-user process in the sandbox for the session's life
  (every OpenCode tool call). Accepted: per-pane session, single-tenant sandbox, keepalive/
  pull/destroy execs never pass Session-Id.
- OpenCode footer wraps at narrow split widths; cosmetic.
