# Where this goes next: a framework, not a plugin

cf-agent started as "run OpenCode in a Cloudflare Sandbox from a Herdr pane". Everything
since has been discovering that each of those four nouns is a variable. This document is the
generalisation, written as Python sketches so the next person (or agent) has something to
type against rather than prose to interpret.

Nothing here is implemented unless it says so. Sketches are illustrative and deliberately
short; they leave out the error handling that `bridge.py`, `deliver.py` and `fanout.py`
already show how to do properly.

## What the build actually taught us

These are measurements from this repo, not opinions. They are the reason the abstractions
below are shaped the way they are.

| Finding | Number | Consequence for the design |
| --- | --- | --- |
| Model tokens dominate spend | $2.59 model vs $0.04 compute for the same three runs | Optimise agent *quality*, not container efficiency. A VM per agent is the cheap part. |
| A small model does real work | 14 tasks, $0.14 total, ~$0.01 each on DeepSeek V4 Flash | Fan-out is affordable. Scope, not model tier, is the quality lever. |
| Contracts beat capability | The task with a written contract (`core/records.py`) produced the strictest tests; the strongest model produced the worst functional bug | Give agents a contract and one file. Do not give them latitude. |
| An agent's exit code is not success | 3 of 13 exited 0 with a red suite or an empty diff | Verification must run **outside** the agent's control, in the sandbox, after it stops. |
| Transient start failures dominate at scale | 6 of 13 died on `pool_error`, none on capacity | Retry the start, not just the pool. A sandbox id exists before its container does. |
| Idle sandboxes are wiped | `/workspace` gone ~6.5 min after last activity; `GET /running` still says true | Liveness must be an application-level probe, never a platform flag. |
| Setup cost is the real waste | ~4 min of a ~6 min run is `uv sync` on half a vCPU | Bake dependencies into images. This is the highest-value efficiency work left. |

## The four axes

Today's code hard-codes one point in a four-dimensional space:

```
Provider  ×  Agent     ×  Frontend  ×  Delivery
Cloudflare   OpenCode     Herdr        PR
```

`provider.py` already abstracts the first. The other three are still literals scattered
through `agent.py`, `cli.py` and `deliver.py`. The work below is mostly moving those literals
behind protocols shaped like the one that already exists.

### Agent: what runs inside the box

`agent.py` is currently three module constants and a launch-line builder. Every coding agent
has the same shape — install, launch interactively, launch headlessly, be recognised by a
frontend — so it should be a protocol with one implementation per agent.

```python
# cf_agent/agents/base.py
from typing import Protocol

class AgentRuntime(Protocol):
    """A coding agent that can run inside a Box."""

    name: str                      # "opencode" | "claude-code" | "codex"
    detect_hint: str               # what a frontend uses to recognise it (Herdr's HERDR_AGENT)

    def install(self) -> str | None:
        """Shell to bake into the image, or None when the image already carries it."""

    def interactive(self, *, model: str) -> str:
        """Shell for a human-driven TUI session; ends the shell when the agent quits."""

    def headless(self, *, task: str, model: str) -> str:
        """Shell that performs `task` unattended and exits."""

    def config_files(self, *, model: str) -> dict[str, str]:
        """Files to write into the repo before launch, e.g. {'opencode.json': '...'}."""


class OpenCode:
    name = "opencode"
    detect_hint = "opencode"

    def install(self) -> str | None:
        return None  # baked into the sandbox image

    def interactive(self, *, model: str) -> str:
        return f"clear && {_TTY} opencode; exit"

    def headless(self, *, task: str, model: str) -> str:
        return f"{_TTY} opencode run --model {shlex.quote(model)} --auto {shlex.quote(task)}"

    def config_files(self, *, model: str) -> dict[str, str]:
        return {"opencode.json": json.dumps({"model": model}, indent=2)}
```

Claude Code and Codex are then additions, not rewrites. The one real unknown is
authentication: OpenCode takes a key from the environment, which is why the session-env trick
works. An agent that expects an OAuth flow needs a different credential path, and that should
be an explicit method on the protocol rather than a surprise at runtime.

### Frontend: what the human sees

Herdr is one frontend. The user has already named two more: a Neovim plugin and other agentic
clients. What every frontend needs is small:

```python
# cf_agent/frontends/base.py
class Frontend(Protocol):
    """Somewhere a human can watch and steer a running agent."""

    def open_pane(self, *, cwd: Path, env: dict[str, str], command: list[str]) -> str:
        """Start `command` in a terminal the user can see. Returns an opaque pane id."""

    def close_pane(self, pane_id: str) -> None: ...

    def notify(self, title: str, body: str) -> None: ...

    def report_state(self, pane_id: str, state: str) -> None:
        """working | idle | blocked, for frontends that show agent status."""
```

`cli.py`'s `herdr_request` is already 90% of a `HerdrFrontend`. The others:

- **`NullFrontend`** — no UI at all. This is what `fanout` uses today, and making it explicit
  removes the "no Herdr, no panes, no records" special-casing from the batch path.
- **`NeovimFrontend`** — Neovim's RPC is a socket protocol much like Herdr's. `open_pane`
  becomes a terminal buffer in a split; `notify` becomes `vim.notify`. The plugin is then
  thin Lua over the existing HTTP client, not a reimplementation.
- **`TmuxFrontend`** — the cheap universal fallback, and a good forcing function: if tmux and
  Herdr both work, the abstraction is real.

Everything a frontend needs already crosses one boundary (`plugin.pane.open` and friends), so
this is a refactor rather than new capability. Do it when the second frontend arrives, not
before, or the protocol will be shaped entirely by Herdr.

### Delivery: where the work lands

`deliver.py` implements PR delivery well. `apply` is the other mode. The remaining ones we
have discussed:

```python
class Delivery(Protocol):
    def deliver(self, *, worktree: Path, patch: Path, meta: RunMeta) -> DeliverResult: ...

# Implemented: ApplyToWorktree, BranchAndPR
# Sketched below: StackedPRs, DirectPush, Artifact
```

`StackedPRs` is the interesting one for fan-out: instead of one integration branch, chain a
branch per task so each is reviewable alone but they compose. `gh pr create --base <previous>`
gives it for free.

## The framework, assembled

With those protocols, everything the CLI does today is one call:

```python
@dataclass
class Run:
    """One agent, one box, one result. The unit every entry point builds on."""
    provider: Provider
    agent: AgentRuntime
    frontend: Frontend
    delivery: Delivery
    model: str
    verify: str | None = None

    def execute(self, worktree: Path, task: str | None) -> RunResult:
        box = self.provider.create()
        try:
            mirror.push(box, worktree, files=self.agent.config_files(model=self.model))
            if task is None:                      # interactive: hand it to the frontend
                pane = self.frontend.open_pane(
                    cwd=worktree,
                    env={"HERDR_AGENT": self.agent.detect_hint},
                    command=attach_command(box),
                )
                wait_for_pane_exit(pane)
            else:                                 # headless: launch, poll, verify
                start_detached(box, self.agent.headless(task=task, model=self.model))
                poll_until_done(box)
                if self.verify and not verify_in_sandbox(box, self.verify).ok:
                    return RunResult.failed_verification()
            patch = mirror.pull(box, worktree)
            return self.delivery.deliver(worktree=worktree, patch=patch, meta=...)
        finally:
            destroy_with_retry(box)
```

`cf-agent open`, `cf-agent run`, `cf-agent fanout` and every MCP tool become thin wrappers
that choose the four components and call `execute`. Today those three paths each re-derive
the lifecycle, which is why a fix to one (the verification gate) did not reach the others.

### Scheduling many runs

`fanout.py` generalises to a scheduler that is not fan-out-specific:

```python
class Scheduler:
    """Runs many `Run`s under a concurrency cap and a spend cap."""

    def __init__(self, *, concurrency: int, budget: Budget, on_event=None): ...

    def submit(self, run: Run, worktree: Path, task: str) -> Future[RunResult]: ...
    def drain(self) -> list[RunResult]: ...
```

Two properties worth keeping from the current implementation, both learned the hard way:
every sandbox id is journalled to disk *before* any work, so a hard kill still leaves
something reapable; and a failure of one run never aborts the batch.

## Concrete future work

### 1. Budget watchdog (designed, not built)

The spend cap should stop the agent gracefully, not by API error. Poll credit, warn the agent
while it is idle, and hard-stop through the normal teardown so the work is still delivered.

```python
class BudgetWatchdog:
    def __init__(self, key: str, *, soft: float, hard: float, frontend: Frontend): ...

    def tick(self, run: Run) -> None:
        left = openrouter_credit(self.key)["remaining"]
        if left is None:
            return
        if left <= self.hard:
            run.stop(reason=f"budget exhausted (${left:.2f} left)")   # normal teardown
        elif left <= self.soft and run.agent_state() == "idle":
            run.send("Budget nearly exhausted. Finish the current change, leave the tree in "
                     "a working state, and stop.")
```

Typing into an agent only while it is idle is what makes this safe; mid-turn injection
corrupts the conversation. Herdr already reports that state, which is a good argument for
`Frontend.report_state` being on the protocol.

### 2. Baked dependency images (highest value per hour)

Roughly two thirds of a short run is `uv sync`. Bake a per-project image:

```python
def image_for(worktree: Path) -> str:
    """Content-addressed image tag for this project's dependency closure."""
    lock = (worktree / "uv.lock").read_bytes()
    return f"cf-agent-deps:{hashlib.sha256(lock).hexdigest()[:12]}"
```

Build it once per lockfile change, push to the Cloudflare registry, and select it per run.
A 6-minute task becomes a 2-minute task and the win multiplies by N in a fan-out. The Nix
route is the same idea with a better cache key: build the closure with a flake, copy the
store paths into the image, and the tag is the derivation hash.

### 3. Second provider: AWS

Proves the seam is not Cloudflare-shaped. `boto3` with the standard credential chain, one
Firecracker-backed instance or Lightsail box per run.

```python
class AwsProvider:
    def create(self) -> Box:
        r = self.ec2.run_instances(ImageId=self.ami, InstanceType="t4g.small",
                                   MinCount=1, MaxCount=1, ...)
        return SsmBox(self.ssm, r["Instances"][0]["InstanceId"])

class SsmBox:
    """`run` over SSM Run Command; `pty` over an SSM session. Same Protocol, no bridge."""
```

The awkward part is `PtyConn`: SSM sessions are a websocket protocol of their own, so the
interactive path needs a real adapter while the headless path is nearly free. Ship headless
first; `fanout` does not need a PTY at all.

### 4. Language servers in the image

Discussed and worth doing: bake `rust-analyzer`, `pyright` or `gopls` into the sandbox image
so the agent inside gets type-aware navigation instead of grep. This lives and dies with the
agent, so the ~6.5 minute eviction that makes a *shared* language-server service impractical
is irrelevant here. Plausibly a larger quality gain than a model upgrade, and far cheaper.

Not recommended: a long-lived language server in a sandbox that local agents query. A warm
index is the whole point and sandboxes are cold and ephemeral; local LSP costs nothing.

### 5. Browser rendering for web work

Cloudflare Browser Rendering runs the browser on Cloudflare's side, so a sandbox doing web
work needs an HTTP client rather than a bundled Chromium.

```python
class BrowserTool:
    """Exposed to the in-sandbox agent as a CLI, backed by a bridge route."""
    def screenshot(self, url: str) -> bytes: ...
    def rendered_html(self, url: str) -> str: ...
```

Open question: whether Browser Rendering can reach a sandbox's own tunnel URL, which is what
makes "run the dev server, then look at it" work.

### 6. Sandbox as CI

The user's instinct, and it stands on its own. After a fan-out integrates, run the suite once
in a clean sandbox from the merged branch, so the PR carries a real result rather than N
per-agent claims. Same machinery, no agent:

```python
def ci(provider: Provider, worktree: Path, ref: str, command: str) -> ExecResult:
    box = provider.create()
    try:
        mirror.push(box, worktree, ref=ref)
        return box.run(command, timeout=1800)
    finally:
        box.destroy()
```

### 7. Sub-agents spawned from inside a sandbox

Discussed as the "LangGraph-shaped" idea without LangGraph. The primitive already exists:
`cf-agent run` creates a sandbox, runs an agent headlessly and returns a diff. Bake the
package into the image and the in-sandbox agent can call it as a tool.

The cost is a real trust decision: the bridge key must enter the sandbox, which today it
never does. With a per-pane session and a single-tenant sandbox that is the same boundary the
OpenRouter key already crosses, but a runaway agent could then spend money on its own. Do not
build this before the budget watchdog exists, and cap the depth at one.

### 8. Multi-model routing

Per-task model selection exists (`--model`, `Record.model`). The next step is choosing it
from the task rather than by hand:

```python
def route(task: Task) -> str:
    """Cheap model for mechanical work; strong model where a contract cannot constrain."""
    if task.verify and task.touches_one_file:
        return "openrouter/deepseek/deepseek-v4-flash-0731"
    return "openrouter/anthropic/claude-sonnet-4.6"
```

Worth grounding in data before automating: our one comparison had the cheap model producing
the strictest tests and the expensive one producing the worst bug, which is a sample size of
three and should not be over-read.

## Open questions

- **Sandbox SDK 1.0** lands soon and has no Python client. Our exposure is one 29-line
  TypeScript file plus the bridge's HTTP surface, which is the argument for keeping the
  Python side HTTP-only. Pin `@cloudflare/sandbox` to an exact version first: it is currently
  `"*"`, so a fresh install would pull a breaking major.
- **How much of this is reinvention?** Some of what `mirror.py` and `deliver.py` do may exist
  in the SDK already. Worth an audit before the framework hardens; deleting our version is
  cheaper than maintaining it.
- **`/v1/pool/stats` reports a stale `maxInstances`** (said 3 while 7 sandboxes ran). It is
  the number the capacity error quotes to users, so it should be read from the container
  application rather than the Worker's own config.
