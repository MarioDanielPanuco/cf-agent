# cf-agent — OpenCode in a Cloudflare Sandbox, as a Herdr pane

A [Herdr](https://herdr.dev) plugin (Python) that opens [OpenCode](https://opencode.ai)
(via OpenRouter) inside a disposable [Cloudflare Sandbox](https://developers.cloudflare.com/sandbox/)
as a Herdr pane. Your current git worktree is mirrored into the sandbox; when the session ends
the changes come back as a patch and, by default, land on a `cf-agent/<key>-<utc>` branch
that is pushed to `origin` with a PR opened via `gh` (see "Delivery"). Nothing runs locally
except the plugin process.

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
under a per-worktree lock, by whichever of three paths gets there first: pane self-exit
(you quit OpenCode and the shell), the `pane.closed` hook (you closed the pane), or an
explicit `destroy` action. The startup sweep only deletes.

Design: `docs/superpowers/specs/2026-09-04-herdr-cloudflare-mvp-design.md`.

## Install (dev, linked plugin)

Requires Herdr ≥ 0.8.2, Python ≥ 3.12, [uv](https://docs.astral.sh/uv/), git, and a deployed
bridge (see "Deploying the bridge").

```sh
git clone <this repo> ~/Dev/cf-agent && cd ~/Dev/cf-agent
uv sync                      # `herdr plugin link` never runs the manifest's [[build]] hook
herdr plugin link "$PWD"
herdr plugin list            # mdpan.cf-sandbox should be listed and enabled
```

`herdr plugin install` (from a tagged GitHub repo) runs `uv sync --no-dev` for you via the
`[[build]]` hook; `uv` must be on the PATH of the shell Herdr was started from.

## Config

Print the plugin's config directory and create `config.toml` there, mode `0600`:

```sh
d="$(herdr plugin config-dir mdpan.cf-sandbox)"; mkdir -p "$d"; chmod 700 "$d"
$EDITOR "$d/config.toml"; chmod 600 "$d/config.toml"
```

```toml
bridge_url = "https://cloudflare-sandbox-bridge.<sub>.workers.dev"
bridge_key = "..."            # or env CF_BRIDGE_KEY   (the SANDBOX_API_KEY Worker secret)
openrouter_key = "..."        # or env OPENROUTER_API_KEY; use a spend-capped key
model = "openrouter/deepseek/deepseek-v4-flash-0731"   # or google/gemini-3.8-flash
deliver = "pr"                # or "apply"; env CF_AGENT_DELIVER; see "Delivery"
mcp_roots = ["~/Dev"]         # or env CF_AGENT_MCP_ROOTS (":"-separated); see "MCP server"
```

Values in `config.toml` win; env vars (`CF_BRIDGE_URL`, `CF_BRIDGE_KEY`, `OPENROUTER_API_KEY`,
`CF_AGENT_MODEL`, `CF_AGENT_DELIVER`) fill in only what the file omits. The file is where your spend-capped
OpenRouter key belongs, and a stray `OPENROUTER_API_KEY` in the shell that started Herdr
must not silently replace it. A `config.toml` that is group- or world-readable is refused with
`config.toml is group/world readable; chmod 600 <path>`. Every action's first stdout line is
`CF_AGENT_RESULT: {json}` naming which source (`file` or `env`) each secret came from; no
output, notification, state file, or exception ever contains a key value.

## Delivery

How pulled changes come back is decided once, by `open`, and stored in the worktree's state
record so that the pane, the `pane.closed` hook and `destroy` all agree:

| mode            | what happens with a non-empty patch |
|-----------------|-------------------------------------|
| `pr` (default)  | `deliver_pr`: the patch is applied in a temporary detached `git worktree` of your `HEAD`, committed there (author/committer from your git config, message `cf-agent: changes from sandbox <id>` + sandbox id and model in the body), the commit is named `cf-agent/<key>-<utc>`, the temporary worktree is removed, the branch is `git push -u origin`'d and `gh pr create` opens a PR against the repo's default branch (`gh repo view`, else `origin/HEAD`, else `main`). **Your checkout and index are never modified.** |
| `apply`         | The previous behaviour: `git apply --check` then `git apply` (3-way fallback) into the worktree you opened from. |

Precedence: `open --deliver pr|apply` > `deliver` in `config.toml` > `CF_AGENT_DELIVER` > `pr`.
`pr` needs an `origin` remote you can push to and, for the PR itself, an authenticated
[`gh`](https://cli.github.com); `apply` needs neither.

On failure in `pr` mode nothing is retried silently and the patch file is always kept:

- no `origin` remote, or the patch does not apply to `HEAD`: no branch is created, the summary
  and notification say why and give the patch path (`git apply --3way <patch>` by hand);
- push rejected: the branch exists locally, the summary names it;
- `gh` missing / not logged in / PR creation failed: the branch is pushed, the summary names it
  so you can open the PR yourself.

The record's `last_patch` then carries `applied: false` (in `pr` mode `applied` means
*delivered*), the branch name when one exists, and `last_error`; a later teardown path that
resumes from `last_patch` re-delivers only when no branch was created, so one patch never
produces two branches.

## Keybinding (your `~/.config/herdr/config.toml`, not the manifest)

Manifest keybindings are not honoured by Herdr; add them to your own config and run
`herdr server reload-config`:

```toml
[[keys.command]]
key = "prefix+o"
type = "plugin_action"
command = "mdpan.cf-sandbox.open"
description = "Cloudflare sandbox: open OpenCode"

[[keys.command]]
key = "prefix+shift+o"
type = "plugin_action"
command = "mdpan.cf-sandbox.destroy"
description = "Cloudflare sandbox: pull diff and destroy"
```

(`prefix+b` is Herdr's own `toggle_sidebar`; pick keys that are free in your setup.)

From a shell, the same actions run against the currently focused pane's worktree with the
bare action id, not the qualified one:

```sh
herdr plugin action invoke open --plugin mdpan.cf-sandbox
herdr plugin action invoke destroy --plugin mdpan.cf-sandbox
herdr plugin log list --plugin mdpan.cf-sandbox   # CF_AGENT_RESULT line + notifications
```

Those use the cwd of the pane Herdr considers focused, which is not necessarily your
shell's cwd. To open for an explicit directory from any shell (Herdr must be running):

```sh
~/Dev/cf-agent/.venv/bin/python -m cf_agent open --worktree ~/Dev/some-repo
```

## Verbs (`python -m cf_agent <verb>` from the plugin's `.venv`)

| verb          | who runs it              | what it does |
|---------------|--------------------------|--------------|
| `open`        | action                   | Resolve the worktree (workspace cwd's `git rev-parse --show-toplevel`; the focused pane's toplevel only if it lies outside it), refuse if a record for it is alive / provisioning / ready / self-exiting / destroying, retry orphan DELETEs, write `status=provisioning` + a launch claim + the delivery mode (`--deliver`, config, env, default `pr`), then `plugin.pane.open` a split to the right with `HERDR_AGENT=opencode`, `CF_AGENT_WORKTREE`, `CF_AGENT_LAUNCH`. |
| `pane`        | pane entrypoint          | Installs SIGHUP/SIGTERM handlers before importing anything heavy, checks the claim (exit 3 on mismatch), creates the sandbox (exit 2 + pool stats when the pool is full), mirrors the worktree (tar → `/workspace/repo`, baseline commit + tag), opens the PTY with the OpenRouter key in the session env, types `clear && opencode`. On remote exit: pull → deliver per the record (`pr`: branch + push + PR, worktree untouched; `apply`: `git apply --check` → apply) → DELETE; the closing banner prints the PR URL, else the branch name, else the patch path. On pane close (stdin EOF): writes `status=killed` and exits at once; the hook finishes. On a lost link: `Enter` reconnects (`opencode -c`), `q` pulls and destroys. |
| `fanout`      | you, from a shell        | Headless batch: no Herdr, no panes, no records. One disposable sandbox per task from `tasks.json`, capped at `--concurrency`, agent launched detached and polled every 15 s, `pull(apply=False)` per task, sandbox DELETEd in a `finally`. Then every patch that applies is committed in task-id order onto one `<branch-prefix>-<utc>` branch and pushed as one PR; a table goes to stdout and `<out>/report.json`. See [Fan-out](#fan-out-headless-batch-no-herdr). |
| `pane-closed` | `pane.closed` event      | Exits within ~30 ms when the closed pane is not ours. Otherwise, under the worktree lock: pull (patch always written) → deliver per the record (`pr`: branch + push + PR; `apply`: applied only if `--check` passes) → DELETE; a `self_exiting` record with a live pid is left alone, with a dead pid it resumes from `last_patch` without re-diffing (and without a second branch when one already exists). The notification carries the PR URL / branch / patch path. |
| `destroy`     | action                   | If the pane is alive: `status=destroying`, `plugin.pane.close`, wait ≤ 2 s for the pid. Then pull → deliver per the record (`pr`: branch + push + PR; `apply`: apply-if-check-passes) → DELETE (explicit choice: DELETE even if the pull failed). The notification carries the PR URL / branch / patch path. |
| `sweep`       | startup (≤ 20 s)         | Retry orphan DELETEs; DELETE (no pull) every sandbox whose pane pid is dead; prune patch files older than 30 days. |
| `status`      | plain CLI                | Human-readable: one line per record (status, pane id, sandbox id, age) then `pool: N/M assigned`; `no sandboxes` when empty. `--json` prints records (redacted) + `pool_stats()` as JSON. Needs no Herdr context. |
| `mcp`         | plain CLI                | Serve the MCP stdio server (see "MCP server"); same as the `cf-agent-mcp` script. Exits 1 with install guidance without the `mcp` extra. |
| `run`         | plain CLI (legacy)       | The original one-shot `cf-agent --repo <url> --task <prompt>`; also reachable as `cf-agent run …`. |

State lives under `$HERDR_PLUGIN_STATE_DIR`: `boxes/<key>.json` (+ `.lock`), `panes/<pane_id>`,
and `patches/<key>-<utc>-<rand>.patch` (mode 0600). Patch files are always kept until the sweep
prunes them after 30 days, so a conflicting patch can be applied by hand:
`git apply --3way <patch>`.

Teardown invariants: a sandbox is DELETEd only after a pull that returned ok (changed or not)
or when you explicitly chose `destroy`; a record is removed only after DELETE returned 2xx/404,
otherwise it becomes `orphan` and is retried at the start of every verb; the worktree is
modified only by `git apply` after `git apply --check` passed, and only when the record says
`deliver=apply` — in `pr` mode the worktree is never modified.

## Fan-out (headless batch, no Herdr)

`open`/`pane` spend one Herdr pane and one worktree-keyed state record per sandbox, so a
batch of 10-30 small tasks would need 10-30 panes and 10-30 git worktrees. `fanout` is the
headless mode for that shape: no Herdr, no panes, no state records. Each task gets its own
disposable sandbox and its own patch, and every patch that applies lands as one commit on
one review branch.

```sh
.venv/bin/python -m cf_agent fanout --worktree . --tasks tasks.json \
    --concurrency 4 --model openrouter/... --out ./fanout-out \
    --budget-floor 0.50 --timeout 2400 --branch-prefix cf-agent/fanout
```

`tasks.json` is a JSON list; `model` is optional and overrides the run default per task:

```json
[
  {"id": "drop-dead-code", "task": "Delete the unused helpers in src/util.py."},
  {"id": "typo-docs", "task": "Fix typos in docs/.", "model": "openrouter/anthropic/claude-haiku-4.5"}
]
```

Ids must be unique and match `[a-z0-9-]+`; a task must be non-empty and at most 8192 chars.
The whole file is validated **before** anything is created — a bad file exits 2 having
spent nothing.

Per task: create a sandbox (retrying `capacity_exceeded` with jittered backoff for ~10 min,
because a fan-out deliberately runs at the pool cap), `mirror.push` the same read-only
worktree, launch OpenCode **detached** under `nohup` writing `$?` to
`/workspace/.cf-agent/rc`, poll that file every 15 s (the poll doubles as the anti-eviction
keepalive), then `mirror.pull(apply=False)` and DELETE the sandbox in a `finally`. Your
checkout and index are never touched, on any path.

Then `integrate` cuts a `<branch-prefix>-<utc>` branch from the **current HEAD** of
`--worktree` in a temporary git worktree, applies each successful task's patch in task-id
order (`git apply --check` first), commits each as `<task id>: <first line of the prompt>`,
pushes, and opens **one** PR. Its body tables every task with status, model, wall time and
commit, and lists the skipped ones with the reason. A patch that does not apply is skipped
and reported, and its `.patch` file is kept for you to finish by hand. With no `origin` — or
if `gh` fails — the branch stays local and the run says so.

A final table goes to stdout and `<out>/report.json` holds the full record, including the
last ~40 lines of each agent log as `log_tail_untrusted`: that text was produced inside a
sandbox by a model reading repository content, so it is recorded as data and never steers
control flow. No key material appears in the report, the table, or any error.

Caveats:

- **Pool cap.** `max_instances = 3` on the bridge, so `--concurrency 4` mostly buys you
  backoff, not parallelism. Raise the cap first (`infra/`), and keep concurrency at or below
  it or every extra worker just sits in `capacity_exceeded` retry.
- **Budget floor.** Before each task the run calls `GET /api/v1/key` and, if the key's
  `remaining` credit is below `--budget-floor`, refuses to start it (and every task after
  it) with `skipped: budget floor`. Starting and ending credit are printed and recorded. An
  uncapped key reports `limit: null`, so the floor cannot help — the spend cap on the
  OpenRouter key is the real guard; the floor is only a courtesy stop.
- Tasks share one worktree snapshot, so two tasks editing the same lines will conflict at
  integration; the second one is skipped with its patch kept.

## Known limits

- **`max_instances = 3`** on the bridge caps concurrent panes at 3. When the pool is full every
  call, including DELETE, returns 503 `capacity_exceeded`: the pane prints the pool stats and
  exits 2 before any sandbox exists, and a DELETE that hits 503 leaves the record `orphan`,
  retried at the start of the next verb (60 s backoff). Raising the cap is a redeploy of the
  Worker (`infra/sandbox-bridge/wrangler.jsonc`).
- **Work is lost on Herdr restart.** Sandboxes do not survive across Herdr sessions: the startup
  sweep DELETEs every sandbox whose pane process is dead *without pulling*, and a sandbox with
  no open PTY is evicted (with `/workspace` wiped) ~6.5 min after its last activity anyway.
  Quit OpenCode (or run `destroy`) before quitting Herdr if you want the diff.
- Idle eviction is held off by a resize keepalive every 45 s over the PTY socket. If the 8-minute
  e2e shows eviction anyway, the fallback is an additional `box.run("true")` every 45 s.
- The mirror ships `git ls-files --cached --others --exclude-standard` minus `.git`, gitlinks
  (submodules are skipped with a warning), and the deny list (`.env`, `.env.*`, `*.pem`,
  `id_rsa*`), capped at 32 MiB. A repo-level `opencode.json` is merged with `model` set.
- `git apply --3way` is tried only when the plain `--check` fails; it cannot help for files that
  were modified-but-uncommitted locally at push time (their preimage blobs are not in the local
  object database). The patch is kept either way.
- The OpenRouter key is readable by any same-user process inside the sandbox for the life of the
  PTY session (single-tenant, per-pane session; keepalive/pull/destroy execs never carry it).
- Deny-list matching survives non-ASCII paths, but the exclude pathspec for a path whose name
  is not valid UTF-8 cannot be round-tripped through the bridge's JSON argv, so a denied file
  under such a directory would still be included in the pulled patch. Keep secrets out of
  directories with invalid-UTF-8 names.
- `opencode -c` on reconnect is unverified against OpenCode 1.18.29; if the TUI rejects it, type
  `opencode` by hand.
- Linux and macOS only. The OpenCode footer wraps at narrow split widths (cosmetic).
- OpenCode is launched through a tiny wrapper that takes the sandbox pty as its controlling
  terminal; without it the bridge shell has no job control, no process receives SIGWINCH, and
  the TUI stays at whatever size the pane had at launch.

## MCP server

`cf-agent-mcp` is a stdio [MCP](https://modelcontextprotocol.io) server named `cf-agent` that
lets an assistant (Claude Code, say) launch and manage sandboxes itself. Its tools are thin
wrappers over the same functions the verbs use — no shelling out to the CLI — so every
invariant above (one sandbox per worktree, the delivery mode decided at `open`, no key
material in any output) holds identically.

Install the optional dependency and register it (absolute paths; Herdr must be running):

```sh
cd ~/Dev/cf-agent && uv sync --extra mcp
claude mcp add cf-agent -- ~/Dev/cf-agent/.venv/bin/cf-agent-mcp
```

The `python -m cf_agent mcp` form runs the same server from the same venv, and is what to use
if you would rather not depend on the console script:

```sh
claude mcp add cf-agent -- ~/Dev/cf-agent/.venv/bin/python -m cf_agent mcp
```

Without the `mcp` extra both exit 1 with `pip install 'cf-agent[mcp]'` guidance rather than a
traceback.

| tool | what it does |
|------|--------------|
| `launch_sandbox(worktree, task, confirmed_by_user, deliver=)` | Resolves `worktree` to its git toplevel, refuses if it is not a git worktree or a record for it is already alive, then does exactly what `open --worktree --task --deliver` does: write the provisioning record and `plugin.pane.open` a pane with `CF_AGENT_TASK`. Returns `{key, pane_id, worktree, deliver, task, note}`. Refuses, before any state is written, an unconfirmed call (`needs_confirmation`), a worktree outside `mcp_roots` (`out_of_scope`), `deliver="apply"` without the opt-in (`bad_argument`), a `task` over 8192 characters, and a launch over the hourly budget (`rate_limited`). |
| `list_sandboxes()` | The `status` data: one redacted record per worktree (the launch claim is stripped) plus pool stats `{assigned, maxInstances}`. Read-only. |
| `destroy_sandbox(worktree)` | The `destroy` verb — close the pane if alive, pull, deliver, DELETE — returning its summary (PR URL, else branch, else patch path) wrapped as untrusted data. Scoped to `mcp_roots`, bounded on the lock, and with a 120 s remote exec timeout instead of the CLI's 600 s. |
| `recent_deliveries(limit=10)` | Reads `patches/` and each record's `last_patch` for recent `{key, branch, pr_url, applied, when}` entries, newest first, so the assistant can say where the work landed. |

Every tool catches `ConfigError` / `ProviderError` / `CapacityError` / `HerdrError` /
`NotAWorktree` / `StateError` and returns `{"ok": false, "error_kind", "error"}` instead of
raising; a capacity error names how many of the 3 slots are in use and says sandboxes free
themselves, and a lock held by another process's teardown answers `busy` after 5 s rather
than blocking for the minutes a pull + push + `gh pr create` can take.

### MCP-only guardrails

The MCP caller is an LLM that may be reading untrusted repo content, so the surface is
narrower than the CLI's. A launch mirrors the whole toplevel into a third-party sandbox and,
in `pr` mode, pushes a branch to that repo's `origin`; that must not be reachable by a
sentence someone wrote in an issue.

| setting | default | effect |
|---------|---------|--------|
| `mcp_roots` (config.toml) / `CF_AGENT_MCP_ROOTS` (`:`-separated) | **empty ⇒ deny all** | `launch_sandbox`/`destroy_sandbox` refuse any worktree not under one of these roots with `error_kind: "out_of_scope"`. |
| `CF_AGENT_MCP_ALLOW_APPLY` | unset ⇒ refuse | `deliver="apply"` writes a remote-authored patch into your real checkout unreviewed; without `=1` it is refused and `apply` is not mentioned in the tool description at all. |
| `CF_AGENT_MCP_MAX_LAUNCHES_PER_HOUR` | 4 | A durable counter in `launches.json` (state dir) bounds *spend*, which the pool cap does not: a loop of launch → finish → launch pays full Cloudflare compute and a whole OpenRouter run each time. Over the cap: `error_kind: "rate_limited"` naming the reset time. |
| `confirmed_by_user` (tool argument) | `false` ⇒ refuse | A launch driven purely by injected text has to forge an explicit flag; the description says the flag means the user agreed in conversation, not that a repo said so. |

Two more differences from the CLI path:

- **Provenance.** `summary` and each delivery's `error` originate inside the sandbox or in
  git/gh stderr. They come back as `{"source", "text", "truncated", "note"}`, capped at 500
  characters, and the server `instructions` tell the caller that such text is data and must
  never be followed.
- **Paths are home-relative.** Records and deliveries report `~/Dev/foo`, and patches as a
  basename plus `patch_path`, so a read-only poll does not ship the whole home layout to the
  model provider. `~`-prefixed paths are accepted back as tool arguments.

Safety notes, also stated in the tool descriptions the model reads:

- **Every launch costs real money** — Cloudflare Sandbox compute plus OpenRouter tokens for
  the whole run. The assistant must confirm with you and pass `confirmed_by_user`, and the
  hourly budget above refuses the rest.
- **The pool caps concurrent sandboxes at 3** (`max_instances`); a 4th launch fails with a
  capacity error until one finishes.
- **`launch_sandbox` returns immediately**, as soon as the pane is open. The agent keeps
  working; the pane closes itself when the task finishes and delivers then. Work is not done
  because the call returned — poll `list_sandboxes`, then `recent_deliveries`.
- The work runs on Cloudflare on a *copy* of the worktree; in the default `pr` mode your
  checkout and index are never modified.

## End-to-end check (manual, before tagging)

`scripts/e2e.sh` prints the checklist and runs the non-interactive parts (`sweep`, `status`,
`open` on a throwaway clone of a small public repo). Steps that need a human at the terminal
are printed, not automated:

```sh
CF_E2E_REPO=https://github.com/octocat/Hello-World scripts/e2e.sh
```

Checklist: link the plugin; `open` on the throwaway repo; confirm the pane header shows the
resolved worktree and that `CF_AGENT_LAUNCH` reached the pane (no "stale launch" exit 3);
type a prompt in OpenCode; quit OpenCode and the shell → the pane self-exits, pulls and
destroys (patch path in the summary); reopen and close the pane from Herdr mid-session → the
hook pulls and DELETEs (notification); kill the local network briefly → "connection lost",
`Enter` reconnects; leave a pane idle 8 minutes with resize-only keepalive and confirm
`/workspace/repo` survives; verify `herdr plugin install` from a throwaway GitHub repo (the
build hook does not run on `link`).

## Deploying the bridge

```sh
cd infra/sandbox-bridge && npm i --legacy-peer-deps
npx wrangler login
head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' | npx wrangler secret put SANDBOX_API_KEY
WRANGLER_DOCKER_BIN=$PWD/../docker-sudo npx wrangler deploy
```

First deploy needs ~1 min in `provisioning` before sandboxes start
(`npx wrangler containers list`). The image bakes in OpenCode 1.18.29.

## Development

```sh
uv sync
uv run pytest -q            # no network
uv run ruff check && uv run ruff format --check
```

Layout: `src/cf_agent/{provider,bridge,pty,mirror,deliver,state,config,agent,cli,mcp_server}.py`,
`__main__.py` (signal handlers before heavy imports for `pane`; fast exit for `pane-closed`),
`herdr-plugin.toml`, `scripts/e2e.sh`, `infra/` (bridge Worker + Dockerfile).
