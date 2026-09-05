"""cf-agent CLI: one-shot coding-agent run on a disposable Cloudflare Sandbox.

Lifecycle: create sandbox -> install OpenCode -> clone repo -> optional setup ->
`opencode run --auto` via OpenRouter -> collect `git diff` + untracked files -> destroy.
The OpenRouter key is exported inline for the single exec and never written to disk.
"""
from __future__ import annotations

import shlex
import sys
import time
from pathlib import Path

import click

from .bridge import BridgeClient

OPENCODE_INSTALL = "curl -fsSL https://opencode.ai/install | bash >/dev/null 2>&1"
DIFF_MARK = "=====CF_AGENT_DIFF====="

ENV_PREAMBLE = (
    'export PATH="$HOME/.opencode/bin:$PATH" '
    'UV_PYTHON_INSTALL_DIR="$HOME/.local/share/uv/python"; '
)


def build_script(repo: str, task: str, model: str, setup: str | None, ref: str | None) -> str:
    """Bash script executed in the sandbox. Only stdout after DIFF_MARK is the diff."""
    parts = [
        "set -euo pipefail",
        ENV_PREAMBLE,
        OPENCODE_INSTALL,
        f"cd /workspace && git clone -q {shlex.quote(repo)} repo && cd repo",
    ]
    if ref:
        parts.append(f"git checkout -q {shlex.quote(ref)}")
    if setup:
        parts.append(setup)
    parts += [
        f"opencode run --model {shlex.quote(model)} --auto {shlex.quote(task)} 2>&1",
        f"echo {DIFF_MARK}",
        "git add -A -N && git diff",  # -N makes untracked files show up in the diff
    ]
    return "\n".join(parts)


@click.command()
@click.option("--repo", required=True, help="Git URL to clone (public, or embed a token).")
@click.option("--task", required=True, help="Prompt for the agent.")
@click.option("--model", default="openrouter/anthropic/claude-sonnet-4.6", show_default=True)
@click.option("--setup", default=None, help="Shell run inside the repo before the agent (e.g. 'uv sync').")
@click.option("--ref", default=None, help="Branch/tag/commit to check out.")
@click.option("--out", type=click.Path(path_type=Path), default=None, help="Write diff here.")
@click.option("--timeout", default=1800, show_default=True, help="Seconds for the whole run.")
@click.option("--keep", is_flag=True, help="Do not destroy the sandbox afterwards.")
@click.option("--bridge-url", envvar="CF_BRIDGE_URL", required=True)
@click.option("--bridge-key", envvar="CF_BRIDGE_KEY", required=True)
@click.option("--openrouter-key", envvar="OPENROUTER_API_KEY", required=True)
def main(repo, task, model, setup, ref, out, timeout, keep, bridge_url, bridge_key, openrouter_key):
    """Run a coding agent on REPO in a disposable Cloudflare Sandbox and print the diff."""
    log = lambda m: click.echo(click.style(f"[cf-agent] {m}", fg="cyan"), err=True)
    with BridgeClient(bridge_url, bridge_key) as bc:
        t0 = time.time()
        sid = bc.create()
        log(f"sandbox {sid} created")
        try:
            script = build_script(repo, task, model, setup, ref)
            res = bc.sh(
                sid,
                script,
                env={"OPENROUTER_API_KEY": openrouter_key},
                timeout_ms=timeout * 1000,
                on_stdout=lambda c: sys.stderr.write(c),
                on_stderr=lambda c: sys.stderr.write(c),
            )
        finally:
            if keep:
                log(f"kept sandbox {sid}")
            else:
                bc.destroy(sid)
                log(f"sandbox {sid} destroyed")
        log(f"exit={res.exit_code} error={res.error} elapsed={time.time() - t0:.0f}s")

    _agent_out, _, diff = res.stdout.partition(DIFF_MARK + "\n")
    diff = diff if _ else ""
    if out:
        out.write_text(diff)
        log(f"diff written to {out} ({len(diff.splitlines())} lines)")
    else:
        click.echo(diff, nl=False)
    sys.exit(0 if res.ok else 1)


if __name__ == "__main__":
    main()
