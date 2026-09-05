"""deliver.py: branch + push + PR from a patch, never touching the user's worktree."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from cf_agent import deliver
from cf_agent.deliver import DeliverResult, deliver_pr

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}

NEW_FILE_PATCH = b"""diff --git a/new.txt b/new.txt
new file mode 100644
index 0000000..ce01362
--- /dev/null
+++ b/new.txt
@@ -0,0 +1 @@
+hello
"""

CONFLICT_PATCH = b"""diff --git a/a.txt b/a.txt
index 3b18e51..3bd1f0e 100644
--- a/a.txt
+++ b/a.txt
@@ -1 +1,2 @@
-nothing like this
+foo
+bar
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch):
    for k, v in GIT_ENV.items():
        if k.startswith("GIT_"):
            monkeypatch.setenv(k, v)


@pytest.fixture
def repos(tmp_path: Path) -> tuple[Path, Path]:
    """(worktree clone, bare origin) with one commit on main."""
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "a.txt").write_text("hello\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "init")
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", "--bare", "--", str(seed), str(origin))
    wt = tmp_path / "wt"
    git(tmp_path, "clone", "-q", "--", str(origin), str(wt))
    (wt / "dirty.txt").write_text("uncommitted\n")  # a dirty worktree must survive delivery
    return wt, origin


@pytest.fixture
def patch(tmp_path: Path) -> Path:
    p = tmp_path / "x.patch"
    p.write_bytes(NEW_FILE_PATCH)
    return p


class FakeGh:
    def __init__(self, *, url="https://github.com/o/r/pull/7", fail: bool = False):
        self.calls: list[list[str]] = []
        self.url = url
        self.fail = fail

    def __call__(self, args: list[str], cwd: Path) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(args)
        if self.fail:
            return subprocess.CompletedProcess(args, 4, b"", b"gh: not logged in\n")
        if args[:2] == ["repo", "view"]:
            return subprocess.CompletedProcess(args, 0, b"main\n", b"")
        return subprocess.CompletedProcess(args, 0, f"{self.url}\n".encode(), b"")


def _snapshot(wt: Path) -> tuple[str, str]:
    return git(wt, "rev-parse", "HEAD").strip(), git(wt, "status", "--porcelain")


def test_success_creates_branch_pushes_and_returns_url(repos, patch, monkeypatch):
    wt, origin = repos
    gh = FakeGh()
    monkeypatch.setattr(deliver, "run_gh", gh)
    before = _snapshot(wt)
    res = deliver_pr(wt, patch, key="repo-abcd1234", sandbox_id="box-1", model="m/x", summary="s")
    assert isinstance(res, DeliverResult)
    assert res.error is None and res.pushed and res.pr_url == "https://github.com/o/r/pull/7"
    assert res.branch and res.branch.startswith("cf-agent/repo-abcd1234-")
    # branch exists locally and on origin, at a commit whose tree carries the patch
    assert git(wt, "rev-parse", "--verify", res.branch).strip() == res.commit
    assert git(origin, "rev-parse", "--verify", f"refs/heads/{res.branch}").strip() == res.commit
    assert git(origin, "show", f"{res.commit}:new.txt") == "hello\n"
    msg = git(origin, "log", "-1", "--format=%s%n%b", res.commit)
    assert msg.startswith("cf-agent: s\n") and "Sandbox: box-1" in msg and "Model: m/x" in msg
    assert git(origin, "log", "-1", "--format=%an <%ae>", res.commit).strip() == "t <t@t>"
    # user's worktree untouched: same HEAD, same status, no new.txt, temp worktree gone
    assert _snapshot(wt) == before
    assert not (wt / "new.txt").exists()
    assert git(wt, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert patch.is_file()
    pr = next(c for c in gh.calls if c[:2] == ["pr", "create"])
    assert pr[pr.index("--head") + 1] == res.branch and pr[pr.index("--base") + 1] == "main"
    assert pr[pr.index("--title") + 1] == "cf-agent: s"
    body = pr[pr.index("--body") + 1]
    assert patch.name in body and str(patch.parent) not in body  # no local path leaks
    assert str(patch.parent) not in msg


def test_no_origin_is_an_error_and_creates_nothing(repos, patch, monkeypatch):
    wt, _ = repos
    git(wt, "remote", "remove", "origin")
    gh = FakeGh()
    monkeypatch.setattr(deliver, "run_gh", gh)
    before = _snapshot(wt)
    res = deliver_pr(wt, patch, key="k", sandbox_id="b", model="m", summary="s")
    assert res.error == "no origin remote" and res.branch is None and not res.pushed
    assert git(wt, "branch", "--list", "cf-agent/*") == ""
    assert _snapshot(wt) == before and gh.calls == []


def test_patch_that_does_not_apply_removes_temp_worktree(repos, tmp_path, monkeypatch):
    wt, origin = repos
    bad = tmp_path / "bad.patch"
    bad.write_bytes(CONFLICT_PATCH)
    gh = FakeGh()
    monkeypatch.setattr(deliver, "run_gh", gh)
    before = _snapshot(wt)
    res = deliver_pr(wt, bad, key="k", sandbox_id="b", model="m", summary="s")
    assert res.error and "git apply --check failed" in res.error
    assert res.branch is None and not res.pushed and res.pr_url is None
    assert git(wt, "branch", "--list", "cf-agent/*") == ""
    assert git(wt, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert not any(p.name.startswith("cf-agent-deliver-") for p in Path(tmp_path).iterdir())
    assert _snapshot(wt) == before and bad.is_file() and gh.calls == []
    assert git(origin, "branch", "--list", "cf-agent/*") == ""


def test_gh_failure_keeps_pushed_branch_and_sets_error(repos, patch, monkeypatch):
    wt, origin = repos
    monkeypatch.setattr(deliver, "run_gh", FakeGh(fail=True))
    before = _snapshot(wt)
    res = deliver_pr(wt, patch, key="k", sandbox_id="b", model="m", summary="s")
    assert res.branch and res.pushed and res.pr_url is None
    assert res.error and "gh pr create failed" in res.error and "not logged in" in res.error
    assert git(origin, "rev-parse", "--verify", f"refs/heads/{res.branch}").strip() == res.commit
    assert _snapshot(wt) == before


def test_push_failure_keeps_local_branch(repos, patch, monkeypatch):
    wt, _ = repos
    git(wt, "remote", "set-url", "origin", str(wt.parent / "does-not-exist.git"))
    gh = FakeGh()
    monkeypatch.setattr(deliver, "run_gh", gh)
    res = deliver_pr(wt, patch, key="k", sandbox_id="b", model="m", summary="s")
    assert res.branch and not res.pushed and res.error and "push failed" in res.error
    assert git(wt, "rev-parse", "--verify", res.branch).strip() == res.commit
    assert gh.calls == []


def test_gh_missing_binary_is_reported_not_raised(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))  # no gh here
    proc = deliver.run_gh(["pr", "create"], tmp_path)
    assert proc.returncode == 127 and b"gh:" in proc.stderr


def test_default_base_falls_back_to_origin_head_then_main(repos, monkeypatch):
    wt, _ = repos
    monkeypatch.setattr(deliver, "run_gh", FakeGh(fail=True))
    git(wt, "push", "-q", "origin", "HEAD:refs/heads/dev")
    git(wt, "remote", "set-head", "origin", "dev")
    assert deliver.default_base(wt) == "dev"
    git(wt, "remote", "set-head", "origin", "--delete")
    assert deliver.default_base(wt) == "main"


def test_branch_name_sanitises_key():
    import datetime as dt

    name = deliver.branch_name(
        "my repo:x-1234abcd", dt.datetime(2026, 9, 4, 1, 2, 3, tzinfo=dt.UTC)
    )
    assert name == "cf-agent/my-repo-x-1234abcd-20260904T010203Z"


DIRTY_BASE_PATCH = b"""diff --git a/a.txt b/a.txt
index 1c7d1d7..0f4cf67 100644
--- a/a.txt
+++ b/a.txt
@@ -1,2 +1,3 @@
 hello
 local edit
+agent edit
diff --git a/u.txt b/u.txt
index 7f5c9c4..2f7d9a1 100644
--- a/u.txt
+++ b/u.txt
@@ -1 +1,2 @@
 untracked
+agent edit
"""


def test_patch_against_dirty_working_tree_applies_on_a_snapshot_baseline(
    repos, tmp_path, monkeypatch
):
    """The sandbox baseline is the working tree (mirror.push), not HEAD: a hunk whose
    preimage is uncommitted content, or that edits an untracked file, must still deliver."""
    wt, origin = repos
    (wt / "a.txt").write_text("hello\nlocal edit\n")  # tracked, modified, uncommitted
    (wt / "u.txt").write_text("untracked\n")  # untracked, never committed
    (wt / ".env").write_text("SECRET=1\n")  # deny-listed: never reaches the sandbox
    (wt / ".venv").mkdir()
    (wt / ".venv" / "x").write_text("venv\n")  # excluded in the sandbox by .git/info/exclude
    p = tmp_path / "dirty.patch"
    p.write_bytes(DIRTY_BASE_PATCH)
    monkeypatch.setattr(deliver, "run_gh", FakeGh())
    before = _snapshot(wt)
    res = deliver_pr(wt, p, key="k", sandbox_id="b", model="m", summary="s")
    assert res.error is None, res.error
    assert res.pushed and res.branch
    assert git(origin, "show", f"{res.commit}:a.txt") == "hello\nlocal edit\nagent edit\n"
    assert git(origin, "show", f"{res.commit}:u.txt") == "untracked\nagent edit\n"
    # two commits on top of the user's HEAD: baseline (local uncommitted state), then agent
    head = git(wt, "rev-parse", "HEAD").strip()
    log = git(origin, "log", "--format=%s", f"{head}..{res.commit}").splitlines()
    assert len(log) == 2 and log[0] == "cf-agent: s" and "baseline" in log[1]
    base = f"{res.commit}~1"
    assert git(origin, "show", f"{base}:a.txt") == "hello\nlocal edit\n"
    assert git(origin, "show", f"{base}:u.txt") == "untracked\n"
    assert git(origin, "show", f"{base}:dirty.txt") == "uncommitted\n"
    tree = git(origin, "ls-tree", "-r", "--name-only", res.commit).split()
    assert ".env" not in tree and not any(t.startswith(".venv/") for t in tree)
    # the user's worktree and index are untouched
    assert _snapshot(wt) == before
    assert (wt / "a.txt").read_text() == "hello\nlocal edit\n"
    assert git(wt, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_clean_tree_yields_a_single_commit_on_head(repos, patch, monkeypatch):
    wt, origin = repos
    (wt / "dirty.txt").unlink()
    monkeypatch.setattr(deliver, "run_gh", FakeGh())
    res = deliver_pr(wt, patch, key="k", sandbox_id="b", model="m", summary="s")
    assert res.error is None
    head = git(wt, "rev-parse", "HEAD").strip()
    assert git(origin, "rev-parse", f"{res.commit}~1").strip() == head


def test_tail_redacts_embedded_credentials():
    proc = subprocess.CompletedProcess(
        ["git"], 128, b"", b"fatal: unable to access 'https://user:ghp_SECRET@github.com/o/r/'\n"
    )
    err = deliver._tail(proc)
    assert "ghp_SECRET" not in err and "user:" not in err
    assert "https://***@github.com/o/r/" in err


def test_default_base_treats_null_from_gh_as_absent(repos, monkeypatch):
    wt, _ = repos

    class NullGh(FakeGh):
        def __call__(self, args, cwd):
            if args[:2] == ["repo", "view"]:
                return subprocess.CompletedProcess(args, 0, b"null\n", b"")
            return super().__call__(args, cwd)

    monkeypatch.setattr(deliver, "run_gh", NullGh())
    git(wt, "push", "-q", "origin", "HEAD:refs/heads/dev")
    git(wt, "remote", "set-head", "origin", "dev")
    assert deliver.default_base(wt) == "dev"


def test_pr_url_requires_a_pull_request_url():
    assert deliver._pr_url(b"https://github.com/o/r/pull/12\n") == "https://github.com/o/r/pull/12"
    assert (
        deliver._pr_url(b"https://github.com/o/r/pull/12\nhttps://cli.github.com/manual\n")
        == "https://github.com/o/r/pull/12"
    )
    assert deliver._pr_url(b"https://cli.github.com/manual\n") is None
    assert deliver._pr_url(b"Creating pull request\n") is None


def test_subprocesses_get_no_stdin_and_no_prompts(tmp_path):
    proc = deliver._run(
        ["sh", "-c", 'read x; echo "in:$x tp:$GIT_TERMINAL_PROMPT gh:$GH_PROMPT_DISABLED"'],
        tmp_path,
        timeout=5,
    )
    assert proc.stdout.strip() == b"in: tp:0 gh:1"


def test_push_times_out_instead_of_hanging(repos, patch, monkeypatch):
    wt, origin = repos
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nsleep 30\n")
    hook.chmod(0o755)
    monkeypatch.setattr(deliver, "REMOTE_TIMEOUT_S", 1.0)
    monkeypatch.setattr(deliver, "run_gh", FakeGh())
    t0 = time.monotonic()
    res = deliver_pr(wt, patch, key="k", sandbox_id="b", model="m", summary="s")
    assert time.monotonic() - t0 < 10
    assert res.branch and not res.pushed
    assert res.error == "push failed: timed out after 1 s"
    assert git(wt, "rev-parse", "--verify", res.branch).strip() == res.commit


def test_repo_hooks_are_bypassed(repos, patch, monkeypatch):
    wt, _ = repos
    hooks = wt / ".git" / "hooks"
    for name in ("post-checkout", "prepare-commit-msg", "post-commit", "pre-push"):
        h = hooks / name
        h.write_text(f"#!/bin/sh\necho {name} >> '{wt.parent / 'fired'}'\nexit 1\n")
        h.chmod(0o755)
    monkeypatch.setattr(deliver, "run_gh", FakeGh())
    res = deliver_pr(wt, patch, key="k", sandbox_id="b", model="m", summary="s")
    assert res.error is None, res.error
    assert not (wt.parent / "fired").exists()


def test_on_branch_fires_before_push(repos, patch, monkeypatch):
    wt, _ = repos
    seen: list[tuple[str, str]] = []
    pushed_at_callback: list[str] = []

    def on_branch(branch: str, commit: str) -> None:
        seen.append((branch, commit))
        pushed_at_callback.append(git(wt, "ls-remote", "--heads", "origin", branch))

    monkeypatch.setattr(deliver, "run_gh", FakeGh())
    res = deliver_pr(
        wt, patch, key="k", sandbox_id="b", model="m", summary="s", on_branch=on_branch
    )
    assert seen == [(res.branch, res.commit)] and pushed_at_callback == [""]


def test_leaked_worktree_metadata_is_pruned(repos, patch, monkeypatch):
    """A kill mid-delivery leaves `.git/worktrees/<x>` pointing at a vanished dir."""
    wt, _ = repos
    stale = wt.parent / "stale-wt"
    git(wt, "worktree", "add", "--detach", "--", str(stale), "HEAD")
    import shutil

    shutil.rmtree(stale)
    assert git(wt, "worktree", "list", "--porcelain").count("worktree ") == 2
    monkeypatch.setattr(deliver, "run_gh", FakeGh())
    res = deliver_pr(wt, patch, key="k", sandbox_id="b", model="m", summary="s")
    assert res.error is None
    assert git(wt, "worktree", "list", "--porcelain").count("worktree ") == 1
