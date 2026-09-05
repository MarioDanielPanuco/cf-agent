"""Branch + PR delivery of a pulled patch (`deliver = "pr"`).

The user's worktree and index are never touched: the patch is applied in a temporary
detached `git worktree`, committed there, the commit is named by a `cf-agent/<key>-<utc>`
branch, the temporary worktree is removed, the branch is pushed to `origin` and a PR is
opened with `gh`. Every failure leaves the patch file where `mirror.pull` wrote it and
reports how far delivery got (`DeliverResult.branch` / `.pushed`), so the user can finish
by hand.

Baseline. The sandbox's baseline commit (mirror.push) is the *working tree* — tracked files
at their possibly-uncommitted content plus untracked files — not HEAD. So the patch is
applied on top of a snapshot of that same file set, built in a throwaway index
(`GIT_INDEX_FILE`) from the paths `mirror._enumerate` ships: `read-tree HEAD`, add the
shipped paths, `write-tree`. Tracked paths the mirror does not ship (deny list, gitlinks,
locally deleted files) stay at HEAD's version, so nothing secret or unshipped can enter the
branch. If that tree differs from HEAD's it becomes a first commit "cf-agent: local
uncommitted changes (baseline)" and the PR shows the local state as its first commit; on a
clean tree the agent commit sits directly on HEAD.

Process hygiene. Every git/gh subprocess runs with stdin closed, `GIT_TERMINAL_PROMPT=0`,
`GH_PROMPT_DISABLED=1` and a timeout (`LOCAL_TIMEOUT_S` / `REMOTE_TIMEOUT_S`), because
delivery also runs inside the `pane-closed` hook under the worktree lock where a credential
prompt would block forever. Repo hooks are bypassed (`core.hooksPath` pointed at an empty
directory) and commit signing is off for the delivery commits; stderr forwarded into
`DeliverResult.error` has `scheme://user:token@` credentials redacted.

`on_branch(branch, commit)` fires as soon as the local branch exists, before the push, so
the caller can persist it and a kill mid-push never yields a second branch from the same
patch. Only `run_gh` talks to `gh`; tests replace it. No shell is ever spawned (argv lists,
`--` before positionals) and nothing here receives or prints key material.
"""

from __future__ import annotations

import datetime as _dt
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import mirror

BRANCH_PREFIX = "cf-agent/"
FALLBACK_BASE = "main"
STDERR_TAIL = 500
LOCAL_TIMEOUT_S = 15.0  # worktree/index/commit/branch operations
REMOTE_TIMEOUT_S = 60.0  # git push, gh
BASELINE_SUBJECT = "cf-agent: local uncommitted changes (baseline)"
# Sandbox-side `.git/info/exclude` (mirror.GIT_INFO_EXCLUDE) as path components: shipped
# but never part of the baseline commit there, so never part of the snapshot here.
EXCLUDED_COMPONENTS = frozenset({".venv", "node_modules", "__pycache__", ".cf-agent"})
_CRED_RE = re.compile(r"://[^/@\s]+@")
_PR_URL_RE = re.compile(r"^https://\S+/pull/\d+$")

# `core.hooksPath` for every git call: a path that does not exist, so no repo hook (husky,
# lefthook, pre-commit, ...) runs during delivery. git neither warns nor fails on it.
NO_HOOKS_PATH = "/nonexistent/cf-agent-no-hooks"


@dataclass
class DeliverResult:
    branch: str | None = None  # local branch name once it exists
    commit: str | None = None
    pushed: bool = False
    pr_url: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GH_PROMPT_DISABLED": "1",
        "GH_NO_UPDATE_NOTIFIER": "1",
    }
    if extra:
        env.update(extra)
    return env


def _run(
    argv: list[str], cwd: Path, *, timeout: float, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[bytes]:
    """subprocess.run with stdin closed, prompts disabled and a hard timeout. A timeout or a
    missing binary comes back as a failed CompletedProcess (never raises)."""
    try:
        return subprocess.run(
            argv,
            cwd=cwd,
            env=_env(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            argv, 124, b"", f"timed out after {timeout:g} s".encode()
        )
    except OSError as exc:
        return subprocess.CompletedProcess(
            argv, 127, b"", f"{argv[0]}: {type(exc).__name__}: {exc}".encode()
        )


def _git(
    cwd: Path, *args: str, timeout: float = LOCAL_TIMEOUT_S, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[bytes]:
    hooks = ["-c", f"core.hooksPath={NO_HOOKS_PATH}"]
    return _run(["git", *hooks, *args], cwd, timeout=timeout, env=env)


def _tail(proc: subprocess.CompletedProcess[bytes]) -> str:
    err = proc.stderr.decode("utf-8", "replace").strip()
    err = _CRED_RE.sub("://***@", err)
    return err[-STDERR_TAIL:] if err else f"exit {proc.returncode}"


def run_gh(args: list[str], cwd: Path) -> subprocess.CompletedProcess[bytes]:
    """The `gh` seam. A missing binary is reported like any other failure (exit 127)."""
    return _run(["gh", *args], cwd, timeout=REMOTE_TIMEOUT_S)


def branch_name(key: str, now: _dt.datetime | None = None) -> str:
    now = now or _dt.datetime.now(_dt.UTC)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", key).strip("-.") or "worktree"
    return f"{BRANCH_PREFIX}{safe}-{now.strftime('%Y%m%dT%H%M%SZ')}"


def default_base(worktree: Path) -> str:
    """`gh repo view` default branch, else `origin/HEAD`, else `main`."""
    proc = run_gh(
        ["repo", "view", "--json", "defaultBranchRef", "-q", ".defaultBranchRef.name"], worktree
    )
    if proc.returncode == 0:
        name = proc.stdout.decode("utf-8", "replace").strip()
        # `-q` prints the literal `null` for a repo without a default branch.
        if name and name != "null" and re.fullmatch(r"[^\s]+", name) and not name.startswith("-"):
            return name
    head = _git(worktree, "symbolic-ref", "-q", "refs/remotes/origin/HEAD")
    if head.returncode == 0:
        ref = head.stdout.decode("utf-8", "replace").strip()
        prefix = "refs/remotes/origin/"
        if ref.startswith(prefix) and ref[len(prefix) :]:
            return ref[len(prefix) :]
    return FALLBACK_BASE


def _apply(wt: Path, patch: Path) -> str | None:
    """`git apply --check` then `git apply`, 3way fallback (as mirror._apply). None on success."""
    check = _git(wt, "apply", "--check", "--", str(patch))
    if check.returncode == 0:
        res = _git(wt, "apply", "--", str(patch))
        return None if res.returncode == 0 else f"apply failed after check passed: {_tail(res)}"
    first = _tail(check)
    check3 = _git(wt, "apply", "--check", "--3way", "--", str(patch))
    if check3.returncode == 0:
        res = _git(wt, "apply", "--3way", "--", str(patch))
        return None if res.returncode == 0 else f"3way apply failed after check: {_tail(res)}"
    return f"git apply --check failed: {first}"


def _pr_url(stdout: bytes) -> str | None:
    for line in reversed(stdout.decode("utf-8", "replace").splitlines()):
        line = line.strip()
        if _PR_URL_RE.match(line):
            return line
    return None


def _shipped_paths(top: Path) -> list[str]:
    """The file set mirror.push tars, minus what the sandbox's info/exclude drops."""
    out = []
    for rel in mirror._enumerate(top, mirror.DENY):
        if EXCLUDED_COMPONENTS.isdisjoint(rel.split("/")):
            out.append(rel)
    return out


def _snapshot_tree(top: Path, head_sha: str, scratch: Path) -> tuple[str | None, str | None]:
    """(tree sha of the working-tree snapshot, error). HEAD's tree overlaid with the shipped
    paths, built in a throwaway index so the user's index is never touched."""
    index = scratch / "index"
    env = {"GIT_INDEX_FILE": str(index)}
    res = _git(top, "read-tree", head_sha, env=env)
    if res.returncode != 0:
        return None, f"git read-tree failed: {_tail(res)}"
    try:
        paths = _shipped_paths(top)
    except mirror.MirrorError as exc:
        return None, f"snapshot failed: {exc}"
    if paths:
        spec = scratch / "paths"
        spec.write_bytes(b"\0".join(p.encode("utf-8", "surrogateescape") for p in paths))
        res = _git(
            top,
            "add",
            "--ignore-errors",
            f"--pathspec-from-file={spec}",
            "--pathspec-file-nul",
            timeout=REMOTE_TIMEOUT_S,  # hashes up to the 32 MiB mirror cap
            env=env,
        )
        if res.returncode != 0:
            return None, f"git add (snapshot) failed: {_tail(res)}"
    res = _git(top, "write-tree", env=env)
    if res.returncode != 0:
        return None, f"git write-tree failed: {_tail(res)}"
    return res.stdout.decode().strip(), None


def _baseline_commit(top: Path, head_sha: str, scratch: Path) -> tuple[str | None, str | None]:
    """(commit to build on, error): HEAD when the snapshot equals HEAD's tree, else a new
    commit of the snapshot with HEAD as parent."""
    tree, err = _snapshot_tree(top, head_sha, scratch)
    if err is not None:
        return None, err
    head_tree = _git(top, "rev-parse", "--verify", f"{head_sha}^{{tree}}").stdout.decode().strip()
    if tree == head_tree:
        return head_sha, None
    res = _git(
        top,
        "-c",
        "commit.gpgsign=false",
        "commit-tree",
        tree,
        "-p",
        head_sha,
        "-m",
        BASELINE_SUBJECT,
    )
    if res.returncode != 0:
        return None, f"git commit-tree failed: {_tail(res)}"
    return res.stdout.decode().strip(), None


def deliver_pr(
    worktree: Path,
    patch: Path,
    *,
    key: str,
    sandbox_id: str,
    model: str,
    summary: str,
    on_branch: Callable[[str, str], None] | None = None,
) -> DeliverResult:
    """Commit `patch` on a new `cf-agent/<key>-<utc>` branch, push it, open a PR.

    Never modifies `worktree`'s checkout or index on any path. Returns as far as it got:
    `error` set with `branch=None` means nothing was created; with `branch` set the branch
    exists locally (and on origin iff `pushed`). `on_branch(branch, commit)` is called right
    after the local branch exists and before anything touches the network.
    """
    worktree = Path(worktree)
    head = _git(worktree, "rev-parse", "--verify", "HEAD")
    if head.returncode != 0:
        return DeliverResult(error=f"no HEAD in {worktree}: {_tail(head)}")
    head_sha = head.stdout.decode().strip()
    if _git(worktree, "remote", "get-url", "origin").returncode != 0:
        return DeliverResult(error="no origin remote")
    top = mirror._toplevel(worktree)
    # Metadata a killed run (os._exit in the signal handler) left under .git/worktrees/.
    _git(worktree, "worktree", "prune")

    title = f"cf-agent: {summary}"
    body = f"Sandbox: {sandbox_id}\nModel: {model}\nPatch: {patch.name}\n"
    parent = Path(
        tempfile.mkdtemp(prefix=f"cf-agent-deliver-{re.sub(r'[^A-Za-z0-9._-]', '-', key)}-")
    )
    wt = parent / "wt"
    try:
        base, err = _baseline_commit(top, head_sha, parent)
        if err is not None:
            return DeliverResult(error=err)
        add = _git(worktree, "worktree", "add", "--detach", "--", str(wt), base)
        if add.returncode != 0:
            return DeliverResult(error=f"git worktree add failed: {_tail(add)}")
        try:
            err = _apply(wt, patch)
            if err is not None:
                return DeliverResult(error=err)
            res = _git(wt, "add", "-A")
            if res.returncode != 0:
                return DeliverResult(error=f"git add failed: {_tail(res)}")
            res = _git(
                wt,
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-q",
                "--no-verify",
                "-m",
                f"{title}\n\n{body}",
            )
            if res.returncode != 0:
                return DeliverResult(error=f"git commit failed: {_tail(res)}")
            commit = _git(wt, "rev-parse", "--verify", "HEAD").stdout.decode().strip()
            branch = branch_name(key)
            res = _git(worktree, "branch", "--", branch, commit)
            if res.returncode != 0:
                return DeliverResult(error=f"git branch failed: {_tail(res)}")
        finally:
            _git(worktree, "worktree", "remove", "--force", "--", str(wt))
    finally:
        shutil.rmtree(parent, ignore_errors=True)

    out = DeliverResult(branch=branch, commit=commit)
    if on_branch is not None:
        on_branch(branch, commit)
    push = _git(worktree, "push", "-u", "origin", "--", branch, timeout=REMOTE_TIMEOUT_S)
    if push.returncode != 0:
        out.error = f"push failed: {_tail(push)}"
        return out
    out.pushed = True
    pr = run_gh(
        [
            "pr",
            "create",
            "--head",
            branch,
            "--base",
            default_base(worktree),
            "--title",
            title,
            "--body",
            body,
        ],
        worktree,
    )
    url = _pr_url(pr.stdout) if pr.returncode == 0 else None
    if url is None:
        out.error = f"gh pr create failed: {_tail(pr)}"
        return out
    out.pr_url = url
    return out
