from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import tarfile
from collections import deque
from pathlib import Path

import pytest

from cf_agent import mirror
from cf_agent.mirror import MirrorTooLarge, PullResult, SandboxStartError, pull, push
from cf_agent.provider import ExecResult, ProviderError

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True
    ).stdout


def make_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("hello\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo


class FakeBox:
    id = "box-1"

    def __init__(self, results: list[ExecResult | Exception] | None = None):
        self.results: deque[ExecResult | Exception] = deque(results or [])
        self.puts: list[tuple[str, bytes]] = []
        self.runs: list[str] = []

    def run(self, script, *, env=None, timeout=600, on_stdout=None, on_stderr=None):
        self.runs.append(script)
        res = self.results.popleft() if self.results else ExecResult(exit_code=0)
        if isinstance(res, Exception):
            raise res
        return res

    def put(self, path, data):
        self.puts.append((path, data))

    def pty(self, cols, rows, *, env):
        raise NotImplementedError

    def destroy(self):
        pass


def tar_entries(data: bytes) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tf:
        return {m.name: m for m in tf.getmembers()}


def tar_read(data: bytes, name: str) -> bytes:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tf:
        return tf.extractfile(name).read()


# ---------------------------------------------------------------- push


def test_push_tar_contents(tmp_path, capsys):
    repo = make_repo(tmp_path)
    (repo / "sub").mkdir()
    (repo / "sub" / "b.py").write_text("print(1)\n")  # untracked, included
    (repo / ".gitignore").write_text("ignored.txt\n")
    (repo / "ignored.txt").write_text("nope\n")  # ignored, excluded
    (repo / ".env").write_text("SECRET=1\n")  # deny
    (repo / ".env.local").write_text("SECRET=1\n")  # deny
    (repo / "key.pem").write_text("pem\n")  # deny
    (repo / "id_rsa").write_text("rsa\n")  # deny
    (repo / "sub" / "id_rsa.pub").write_text("rsa\n")  # deny at depth
    (repo / "run.sh").write_text("#!/bin/sh\n")
    (repo / "run.sh").chmod(0o755)
    os.symlink("a.txt", repo / "link")
    # gitlink (mode 160000) without a real submodule checkout
    sha = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},vendor")
    (repo / "opencode.json").write_text(json.dumps({"$schema": "s", "model": "old", "k": 1}))

    box = FakeBox()
    push(box, repo, model="openrouter/x/y")

    assert [p for p, _ in box.puts] == [mirror.TTY_WRAPPER_PATH, mirror.UPLOAD_PATH]
    path, data = box.puts[1]
    assert path == mirror.UPLOAD_PATH
    entries = tar_entries(data)
    names = set(entries)
    assert "repo/a.txt" in names
    assert "repo/sub/b.py" in names
    assert "repo/.gitignore" in names
    assert "repo/run.sh" in names
    assert "repo/link" in names
    assert "repo/opencode.json" in names
    assert "repo/ignored.txt" not in names
    for denied in (".env", ".env.local", "key.pem", "id_rsa", "sub/id_rsa.pub"):
        assert f"repo/{denied}" not in names
    assert "repo/vendor" not in names
    assert not any(n == "repo/.git" or n.startswith("repo/.git/") for n in names)
    assert entries["repo/link"].issym() and entries["repo/link"].linkname == "a.txt"
    assert entries["repo/run.sh"].mode & stat.S_IXUSR
    merged = json.loads(tar_read(data, "repo/opencode.json"))
    assert merged == {"$schema": "s", "model": "openrouter/x/y", "k": 1}
    out = capsys.readouterr()
    assert "vendor" in out.out + out.err  # gitlink warning printed


def test_push_opencode_json_created_when_absent(tmp_path):
    repo = make_repo(tmp_path)
    box = FakeBox()
    push(box, repo, model="m")
    assert json.loads(tar_read(box.puts[1][1], "repo/opencode.json")) == {"model": "m"}


def test_push_linked_worktree_git_file_dropped(tmp_path):
    repo = make_repo(tmp_path)
    git(repo, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "feature")
    wt = tmp_path / "wt"
    assert (wt / ".git").is_file()
    box = FakeBox()
    push(box, wt, model="m")
    names = set(tar_entries(box.puts[1][1]))
    assert names == {"repo/a.txt", "repo/opencode.json"}
    assert "git init -q -b feature;" in box.runs[0]


def test_push_size_cap_reports_top5(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    for i in range(7):
        (repo / f"f{i}.bin").write_bytes(b"x" * (100 + i))
    monkeypatch.setattr(mirror, "MAX_UPLOAD_BYTES", 500)
    box = FakeBox()
    with pytest.raises(MirrorTooLarge) as ei:
        push(box, repo, model="m")
    assert ei.value.size > 500
    assert [p for p, _ in ei.value.top5] == ["f6.bin", "f5.bin", "f4.bin", "f3.bin", "f2.bin"]
    assert box.puts == [] and box.runs == []


def test_push_script_exact(tmp_path):
    repo = make_repo(tmp_path)
    sha = git(repo, "rev-parse", "HEAD").strip()
    box = FakeBox()
    push(box, repo, model="m")
    expected = (
        "set -e; rm -rf /workspace/repo; tar -xf /workspace/.cf-agent/upload.tar -C /workspace; "
        "cd /workspace/repo; git init -q -b main; "
        "printf '.venv/\\nnode_modules/\\n__pycache__/\\n.cf-agent/\\n' > .git/info/exclude; "
        "git add -A; git -c user.name=cf-agent -c user.email=cf-agent@local commit -q "
        f"--no-verify --allow-empty -m 'cf-agent baseline {sha}'; "
        "git tag cf-agent-baseline; rm /workspace/.cf-agent/upload.tar"
    )
    assert box.runs == [expected]


def test_push_detached_head(tmp_path):
    repo = make_repo(tmp_path)
    sha = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "--detach")
    box = FakeBox()
    push(box, repo, model="m")
    assert "git init -q -b detached;" in box.runs[0]
    assert f"cf-agent baseline {sha}" in box.runs[0]


def test_push_provider_error_is_start_failure(tmp_path):
    repo = make_repo(tmp_path)
    box = FakeBox([ProviderError(500, "boom_code", "msg", "POST", "/x")])
    with pytest.raises(SandboxStartError) as ei:
        push(box, repo, model="m")
    assert str(ei.value) == "sandbox failed to start: boom_code"


def test_push_nonzero_exit_raises(tmp_path):
    repo = make_repo(tmp_path)
    box = FakeBox([ExecResult(stderr_bytes=b"tar: bad", exit_code=2)])
    with pytest.raises(mirror.MirrorError, match="tar: bad"):
        push(box, repo, model="m")


# ---------------------------------------------------------------- pull


def make_patch(tmp_path: Path, repo: Path, edit) -> bytes:
    """Clone `repo`, apply `edit(clone)`, and return `git diff --binary HEAD` bytes."""
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(repo), str(clone))
    edit(clone)
    git(clone, "add", "-A", "-N")
    return subprocess.run(
        ["git", "diff", "--binary", "HEAD", "--", "."],
        cwd=clone,
        env=GIT_ENV,
        check=True,
        capture_output=True,
    ).stdout


def test_pull_applies_patch_and_writes_0600_file(tmp_path):
    repo = make_repo(tmp_path)

    def edit(c: Path):
        (c / "a.txt").write_text("hello\nworld\n")
        (c / "new.bin").write_bytes(bytes(range(256)))

    patch = make_patch(tmp_path, repo, edit)
    box = FakeBox(
        [
            ExecResult(stdout_bytes=b"a.txt\0new.bin\0", exit_code=0),
            ExecResult(stdout_bytes=patch, exit_code=0),
        ]
    )
    pdir = tmp_path / "patches"
    res = pull(box, repo, pdir)
    assert isinstance(res, PullResult)
    assert res.error is None and res.changed and res.applied
    assert res.reason == "applied"
    assert res.skipped == []
    assert (repo / "a.txt").read_text() == "hello\nworld\n"
    assert (repo / "new.bin").read_bytes() == bytes(range(256))
    assert res.path is not None and res.path.parent == pdir
    assert res.path.read_bytes() == patch
    assert stat.S_IMODE(res.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(pdir.stat().st_mode) == 0o700
    assert res.path.name.endswith(".patch")
    assert len(box.runs) == 2
    assert (
        "test -d /workspace/repo/.git || { echo CF_AGENT_REPO_MISSING >&2; exit 97; }"
        in (box.runs[1])
    )
    assert "git diff --binary cf-agent-baseline -- . ':(exclude)opencode.json'" in box.runs[1]


def test_pull_check_failed_leaves_worktree_untouched(tmp_path):
    repo = make_repo(tmp_path)
    patch = make_patch(tmp_path, repo, lambda c: (c / "a.txt").write_text("changed\n"))
    (repo / "a.txt").write_text("local edit\n")  # conflicting local content
    box = FakeBox(
        [
            ExecResult(stdout_bytes=b"a.txt\0", exit_code=0),
            ExecResult(stdout_bytes=patch, exit_code=0),
        ]
    )
    res = pull(box, repo, tmp_path / "p")
    assert res.error is None and res.changed
    assert res.applied is False
    assert res.reason and "a.txt" in res.reason
    assert res.path is not None and res.path.read_bytes() == patch
    assert (repo / "a.txt").read_text() == "local edit\n"


def test_pull_3way_fallback_reports_mode(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "a.txt").write_text("line1\nline2\nline3\nline4\n")
    git(repo, "commit", "-qam", "lines")
    # remote patch edits line4; local commit edits line1 -> plain apply fails on context,
    # --3way succeeds because the preimage blob is in the local ODB.
    patch = make_patch(
        tmp_path, repo, lambda c: (c / "a.txt").write_text("line1\nline2\nline3\nL4\n")
    )
    (repo / "a.txt").write_text("L1\nline2\nline3\nline4\n")
    git(repo, "commit", "-qam", "local")
    box = FakeBox(
        [
            ExecResult(stdout_bytes=b"a.txt\0", exit_code=0),
            ExecResult(stdout_bytes=patch, exit_code=0),
        ]
    )
    res = pull(box, repo, tmp_path / "p")
    assert res.applied is True
    assert res.reason == "applied (3way)"
    assert (repo / "a.txt").read_text() == "L1\nline2\nline3\nL4\n"


def test_pull_ok_and_empty_means_no_changes(tmp_path):
    repo = make_repo(tmp_path)
    box = FakeBox([ExecResult(exit_code=0), ExecResult(exit_code=0)])
    res = pull(box, repo, tmp_path / "p")
    assert res.error is None and res.changed is False and res.applied is False
    assert res.path is None
    assert not (tmp_path / "p").exists() or list((tmp_path / "p").iterdir()) == []


@pytest.mark.parametrize(
    "result",
    [
        ExecResult(stderr_bytes=b"CF_AGENT_REPO_MISSING\n", exit_code=97),
        ExecResult(exit_code=None, error="timeout"),
        ExecResult(stdout_bytes=b"diff --git a/x b/x\n", exit_code=128),
        ProviderError(503, "capacity_exceeded", "full", "POST", "/v1/sandbox/x/exec"),
    ],
)
def test_pull_non_ok_is_error_not_no_changes(tmp_path, result):
    repo = make_repo(tmp_path)
    box = FakeBox([result])
    res = pull(box, repo, tmp_path / "p")
    assert res.error
    assert res.changed is False and res.applied is False and res.path is None
    assert (repo / "a.txt").read_text() == "hello\n"


def test_pull_exit_97_names_eviction(tmp_path):
    repo = make_repo(tmp_path)
    box = FakeBox([ExecResult(stderr_bytes=b"CF_AGENT_REPO_MISSING\n", exit_code=97)])
    res = pull(box, repo, tmp_path / "p")
    assert res.error and "evicted" in res.error


def test_pull_deny_list_excluded_and_skipped(tmp_path):
    repo = make_repo(tmp_path)
    patch = make_patch(tmp_path, repo, lambda c: (c / "a.txt").write_text("x\n"))
    box = FakeBox(
        [
            ExecResult(stdout_bytes=b".env\0a.txt\0conf/id_rsa\0key.pem\0", exit_code=0),
            ExecResult(stdout_bytes=patch, exit_code=0),
        ]
    )
    res = pull(box, repo, tmp_path / "p")
    assert res.skipped == [".env", "conf/id_rsa", "key.pem"]
    assert "':!.env' ':!conf/id_rsa' ':!key.pem'" in box.runs[1]
    assert "a.txt" not in box.runs[1].split("':(exclude)opencode.json'")[1]
    assert res.applied


def test_pull_retries_once_on_index_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(mirror, "INDEX_LOCK_RETRY_S", 0.0)
    repo = make_repo(tmp_path)
    box = FakeBox(
        [
            ExecResult(stderr_bytes=b"fatal: Unable to create '.git/index.lock'", exit_code=128),
            ExecResult(exit_code=0),
            ExecResult(stderr_bytes=b"fatal: Unable to create '.git/index.lock'", exit_code=128),
            ExecResult(stderr_bytes=b"fatal: Unable to create '.git/index.lock'", exit_code=128),
        ]
    )
    res = pull(box, repo, tmp_path / "p")
    assert len(box.runs) == 4
    assert res.error and "index.lock" in res.error


def test_patch_file_name_and_exclusive_create(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    patch = make_patch(tmp_path, repo, lambda c: (c / "a.txt").write_text("x\n"))
    box = FakeBox(
        [
            ExecResult(stdout_bytes=b"a.txt\0", exit_code=0),
            ExecResult(stdout_bytes=patch, exit_code=0),
        ]
    )
    res = pull(box, repo, tmp_path / "p", key="mykey")
    assert res.path.name.startswith("mykey-")
    stem = res.path.name.removesuffix(".patch")
    _, utc, suffix = stem.rsplit("-", 2)
    assert utc.endswith("Z") and len(suffix) == 8


# ---------------------------------------------------------------- review fixes


def test_push_put_provider_error_is_start_failure(tmp_path):
    repo = make_repo(tmp_path)
    box = FakeBox()

    def bad_put(path, data):
        raise ProviderError(503, "capacity_exceeded", "full", "PUT", "/x")

    box.put = bad_put
    with pytest.raises(SandboxStartError) as ei:
        push(box, repo, model="m")
    assert str(ei.value) == "sandbox failed to start: capacity_exceeded"
    assert box.runs == []


def test_push_size_cap_enforced_on_tar_bytes(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    # content sum (6 + 2*1400 = 2806 B) is under the cap; the tar (512 B header + 512 B
    # padding per entry, opencode.json entry, 1024 B trailer) is well over it.
    (repo / "x.bin").write_bytes(b"x" * 1400)
    (repo / "y.bin").write_bytes(b"y" * 1400)
    monkeypatch.setattr(mirror, "MAX_UPLOAD_BYTES", 3000)
    box = FakeBox()
    with pytest.raises(MirrorTooLarge) as ei:
        push(box, repo, model="m")
    assert ei.value.size > 3000
    assert ei.value.size % 512 == 0  # measured on the tar, not on file contents
    assert [p for p, _ in ei.value.top5][:2] == ["x.bin", "y.bin"]
    assert box.puts == [] and box.runs == []


def test_push_file_vanishing_between_enumerate_and_build_is_skipped(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    (repo / "gone.txt").write_text("bye\n")
    (repo / "gone2.txt").write_text("bye\n")
    orig_check = mirror._check_size
    orig_enum = mirror._enumerate

    def enum_then_delete(top, deny):
        rels = orig_enum(top, deny)
        (repo / "gone.txt").unlink()  # vanishes before _check_size
        return rels

    def check_then_delete(top, rels):
        orig_check(top, rels)
        (repo / "gone2.txt").unlink()  # vanishes before _build_tar

    monkeypatch.setattr(mirror, "_enumerate", enum_then_delete)
    monkeypatch.setattr(mirror, "_check_size", check_then_delete)
    box = FakeBox()
    push(box, repo, model="m")
    names = set(tar_entries(box.puts[1][1]))
    assert names == {"repo/a.txt", "repo/opencode.json"}
    err = capsys.readouterr().err
    assert "gone.txt" in err and "gone2.txt" in err


def test_push_nested_repo_dir_warned_and_skipped(tmp_path, capsys):
    repo = make_repo(tmp_path)
    nested = repo / "nested"
    nested.mkdir()
    git(nested, "init", "-q")
    (nested / "inner.txt").write_text("x\n")
    box = FakeBox()
    push(box, repo, model="m")
    names = set(tar_entries(box.puts[1][1]))
    assert not any(n.startswith("repo/nested") for n in names)
    assert "nested/" in capsys.readouterr().err


def test_pull_deny_list_survives_nonascii_paths(tmp_path):
    repo = make_repo(tmp_path)
    patch = make_patch(tmp_path, repo, lambda c: (c / "a.txt").write_text("x\n"))
    names = 'dir-ü/.env\0a.txt\0"quoted"/.env\0'.encode() + b"\xff-raw/.env\0"
    box = FakeBox(
        [
            ExecResult(stdout_bytes=names, exit_code=0),
            ExecResult(stdout_bytes=patch, exit_code=0),
        ]
    )
    res = pull(box, repo, tmp_path / "p")
    assert res.skipped == ["dir-ü/.env", '"quoted"/.env', "\udcff-raw/.env"]
    assert "git -c core.quotePath=false diff -z --name-only cf-agent-baseline -- ." in box.runs[0]
    tail = box.runs[1].split("':(exclude)opencode.json'")[1]
    assert "':!dir-ü/.env'" in tail
    assert "':!\"quoted\"/.env'" in tail
    assert "':!\udcff-raw/.env'" in tail
    assert "a.txt" not in tail
    assert res.applied
