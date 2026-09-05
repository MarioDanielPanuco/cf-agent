# cf-agent

Run a coding agent (OpenCode via OpenRouter) on a disposable Cloudflare Sandbox and get the
diff back. Nothing runs locally except HTTP calls.

```
laptop ──HTTP──▶ Sandbox Bridge (Worker) ──▶ Sandbox (Firecracker VM)
                                               ├─ git clone <repo>
                                               ├─ opencode run --auto  ──▶ OpenRouter
                                               └─ git diff  ──▶ back to laptop
```

## Layout

- `src/cf_agent/bridge.py` — `BridgeClient`, an httpx wrapper over the
  [bridge HTTP API](https://developers.cloudflare.com/sandbox/bridge/http-api/):
  create / destroy / exec (SSE, streamed) / read_file / write_file / persist.
- `src/cf_agent/cli.py` — the `cf-agent` command. One exec does the whole lifecycle.
- `infra/sandbox-bridge/` — the deployed Worker (29-line shim over `@cloudflare/sandbox/bridge`)
  plus the `Dockerfile` that defines what every sandbox boots with.
- `infra/docker-sudo` — wrapper for `WRANGLER_DOCKER_BIN` when the user isn't in the docker group.

## Setup

```sh
uv sync
export CF_BRIDGE_URL=https://cloudflare-sandbox-bridge.<subdomain>.workers.dev
export CF_BRIDGE_KEY=...        # the SANDBOX_API_KEY Worker secret
export OPENROUTER_API_KEY=...   # use a spend-capped key
```

## Use

```sh
uv run cf-agent \
  --repo https://github.com/you/repo \
  --task "Add a benchmark for the parser; don't touch src/." \
  --setup "uv sync --group dev" \
  --out change.diff
```

Agent output streams to stderr; the diff (tracked + untracked, via `git add -N`) goes to
stdout or `--out`. The OpenRouter key is exported inline for the single exec and never
written inside the sandbox. `--keep` skips destroy for debugging.

## Deploying the bridge

```sh
cd infra/sandbox-bridge && npm i --legacy-peer-deps
npx wrangler login
head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' | npx wrangler secret put SANDBOX_API_KEY
WRANGLER_DOCKER_BIN=$PWD/../docker-sudo npx wrangler deploy
```

First deploy needs ~1 min in `provisioning` before sandboxes start
(`npx wrangler containers list`).

## Known behaviour (2026-09-04)

- `standard-1` reports 1 CPU / 4 GiB inside the VM.
- Workspace state was lost once after ~10 min idle; do the whole task in one exec.
- The sandbox user can't write `/usr/local/share/uv`; the CLI sets `UV_PYTHON_INSTALL_DIR`.
- A resolvent-sized task on claude-sonnet-4.6 cost ~$0.54 and took ~3.5 min.
