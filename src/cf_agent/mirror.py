"""Worktree -> tar -> box (push) and box diff -> local patch (pull).

Takes any `Box` from the provider seam. Cloudflare-specific paths and the size cap are
imported from bridge.py (the spec keeps them there); nothing here talks HTTP directly.
"""

from __future__ import annotations

import datetime as _dt
import fnmatch
import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .agent import AGENT_CONFIG_FILE, TTY_WRAPPER, TTY_WRAPPER_PATH
from .bridge import MAX_UPLOAD_BYTES, REPO_DIR, UPLOAD_PATH
from .provider import Box, ExecResult, ProviderError

DENY: tuple[str, ...] = (".env", ".env.*", "*.pem", "id_rsa*")
BASELINE_TAG = "cf-agent-baseline"
INDEX_LOCK_RETRY_S = 0.5
GIT_INFO_EXCLUDE = r".venv/\nnode_modules/\n__pycache__/\n.cf-agent/\n"
REPO_MISSING_GUARD = f"test -d {REPO_DIR}/.git || {{ echo CF_AGENT_REPO_MISSING >&2; exit 97; }}"


class MirrorError(Exception):
    pass


class SandboxStartError(MirrorError):
    """The first `box.run` (readiness probe) raised a ProviderError."""


class MirrorTooLarge(MirrorError):
    def __init__(self, size: int, top5: list[tuple[str, int]]):
        self.size = size
        self.top5 = top5
        listing = ", ".join(f"{p} ({n} B)" for p, n in top5)
        super().__init__(f"worktree is {size} B > {MAX_UPLOAD_BYTES} B cap; largest: {listing}")


@dataclass
class PullResult:
    changed: bool = False
    applied: bool = False
    reason: str | None = None
    path: Path | None = None
    skipped: list[str] = field(default_factory=list)
    error: str | None = None
    # True when /workspace/repo is gone (exit 97): the sandbox was evicted and wiped, or the
    # push never completed. Nothing is recoverable, so callers may DELETE despite `error`.
    repo_missing: bool = False


# ---------------------------------------------------------------- git helpers


def _git(worktree: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(["git", *args], cwd=worktree, capture_output=True, check=False)
    if check and proc.returncode != 0:
        raise MirrorError(
            f"git {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    return proc


def _toplevel(worktree: Path) -> Path:
    out = _git(worktree, "rev-parse", "--show-toplevel").stdout.decode().strip()
    return Path(out)


def _branch(top: Path) -> str:
    proc = _git(top, "symbolic-ref", "--short", "-q", "HEAD", check=False)
    name = proc.stdout.decode("utf-8", "replace").strip()
    return name if proc.returncode == 0 and name else "detached"


def _head_sha(top: Path) -> str:
    proc = _git(top, "rev-parse", "--verify", "-q", "HEAD", check=False)
    sha = proc.stdout.decode().strip()
    return sha if proc.returncode == 0 and sha else "detached"


def _denied(rel: str, deny: tuple[str, ...]) -> bool:
    base = rel.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(base, pat) for pat in deny)


def worktree_key(worktree: Path) -> str:
    """`<basename>-<sha256(realpath)[:8]>` — same shape as state.py's record key."""
    real = os.path.realpath(worktree)
    return f"{os.path.basename(real)}-{hashlib.sha256(real.encode()).hexdigest()[:8]}"


# ---------------------------------------------------------------- push


def _enumerate(top: Path, deny: tuple[str, ...]) -> list[str]:
    """Relative paths to ship, in sorted order. Prints a warning per skipped gitlink."""
    gitlinks: set[str] = set()
    stage = _git(top, "ls-files", "-z", "--stage").stdout
    for rec in stage.split(b"\0"):
        if not rec:
            continue
        meta, _, path = rec.partition(b"\t")
        if meta.split(b" ", 1)[0] == b"160000":
            gitlinks.add(path.decode("utf-8", "surrogateescape"))

    raw = _git(top, "ls-files", "-z", "--cached", "--others", "--exclude-standard").stdout
    out: list[str] = []
    seen: set[str] = set()
    for rec in raw.split(b"\0"):
        if not rec:
            continue
        rel = rec.decode("utf-8", "surrogateescape")
        if rel in seen:
            continue
        seen.add(rel)
        if rel.split("/", 1)[0] == ".git":
            continue
        if rel in gitlinks:
            print(f"warning: skipping gitlink (submodule) {rel}", file=sys.stderr)
            continue
        if rel.endswith("/"):
            # `ls-files --others` reports a nested (non-submodule) repository as `dir/`;
            # it would ship as an empty directory entry, so name it instead.
            print(f"warning: skipping nested git repository {rel}", file=sys.stderr)
            continue
        if _denied(rel, deny):
            continue
        if not os.path.lexists(top / rel):
            continue  # tracked but deleted locally
        out.append(rel)
    out.sort()
    return out


def _vanished(rel: str, exc: OSError) -> None:
    print(f"warning: skipping {rel}: vanished during push ({exc.strerror})", file=sys.stderr)


def _top5(sizes: list[tuple[str, int]]) -> list[tuple[str, int]]:
    return sorted(sizes, key=lambda t: (-t[1], t[0]))[:5]


def _check_size(top: Path, rels: list[str]) -> list[tuple[str, int]]:
    """Fast reject on summed content bytes (a lower bound on the tar size).

    Returns `(rel, st_size)` for every path that still exists; the definitive cap is
    enforced on the tar itself in `push`.
    """
    sizes: list[tuple[str, int]] = []
    for rel in rels:
        try:
            sizes.append((rel, os.lstat(top / rel).st_size))
        except OSError as exc:
            _vanished(rel, exc)
    total = sum(n for _, n in sizes)
    if total > MAX_UPLOAD_BYTES:
        raise MirrorTooLarge(total, _top5(sizes))
    return sizes


def _agent_config(top: Path, model: str) -> bytes:
    cfg: dict = {}
    p = top / AGENT_CONFIG_FILE
    if p.is_file():
        try:
            loaded = json.loads(p.read_text("utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except (ValueError, OSError):
            cfg = {}
    cfg["model"] = model
    return (json.dumps(cfg, indent=2) + "\n").encode()


def _build_tar(top: Path, rels: list[str], config: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for rel in rels:
            if rel == AGENT_CONFIG_FILE:
                continue  # replaced by the merged copy below
            try:
                tf.add(top / rel, arcname=f"repo/{rel}", recursive=False)
            except OSError as exc:
                _vanished(rel, exc)
        info = tarfile.TarInfo(f"repo/{AGENT_CONFIG_FILE}")
        info.size = len(config)
        info.mode = 0o644
        info.mtime = int(time.time())
        tf.addfile(info, io.BytesIO(config))
    return buf.getvalue()


def _push_script(branch: str, head: str) -> str:
    return (
        f"set -e; rm -rf {REPO_DIR}; tar -xf {UPLOAD_PATH} -C {os.path.dirname(REPO_DIR)}; "
        f"cd {REPO_DIR}; git init -q -b {shlex.quote(branch)}; "
        f"printf '{GIT_INFO_EXCLUDE}' > .git/info/exclude; "
        "git add -A; git -c user.name=cf-agent -c user.email=cf-agent@local commit -q "
        f"--no-verify --allow-empty -m {shlex.quote(f'cf-agent baseline {head}')}; "
        f"git tag {BASELINE_TAG}; rm {UPLOAD_PATH}"
    )


def push(box: Box, worktree: Path, *, model: str, deny: tuple[str, ...] = DENY) -> None:
    top = _toplevel(Path(worktree))
    rels = _enumerate(top, deny)
    sizes = _check_size(top, rels)
    data = _build_tar(top, rels, _agent_config(top, model))
    if len(data) > MAX_UPLOAD_BYTES:
        # The PUT payload is the tar (512 B header + 512 B-padded body per entry, the
        # merged config, 1024 B trailer), so the cap must be measured on it.
        raise MirrorTooLarge(len(data), _top5(sizes))
    script = _push_script(_branch(top), _head_sha(top))
    try:
        box.put(TTY_WRAPPER_PATH, TTY_WRAPPER.encode())  # see agent.py: SIGWINCH delivery
        box.put(UPLOAD_PATH, data)
        res = box.run(script)
    except ProviderError as exc:
        raise SandboxStartError(f"sandbox failed to start: {exc.code or exc.status}") from exc
    if not res.ok:
        raise MirrorError(
            f"push script failed (exit {res.exit_code}, error {res.error}): {res.stderr.strip()}"
        )


# ---------------------------------------------------------------- pull


def _run_retry_lock(box: Box, script: str, timeout: int | None = None) -> ExecResult:
    kw = {} if timeout is None else {"timeout": timeout}
    res = box.run(script, **kw)
    if not res.ok and b"index.lock" in res.stderr_bytes:
        time.sleep(INDEX_LOCK_RETRY_S)
        res = box.run(script, **kw)
    return res


def _failure(res: ExecResult) -> str:
    if res.error is not None:
        return f"diff failed: {res.error}"
    if res.exit_code == 97:
        return "sandbox evicted: /workspace/repo is missing (CF_AGENT_REPO_MISSING)"
    return f"diff exited {res.exit_code}: {res.stderr.strip()[-500:]}"


def _write_patch(patch_dir: Path, key: str, data: bytes) -> Path:
    patch_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    utc = _dt.datetime.now(_dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    path = patch_dir / f"{key}-{utc}-{uuid.uuid4().hex[:8]}.patch"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        f = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise
    with f:
        f.write(data)
    return path


def _apply(top: Path, patch: Path) -> tuple[bool, str]:
    check = _git(top, "apply", "--check", str(patch), check=False)
    if check.returncode == 0:
        res = _git(top, "apply", str(patch), check=False)
        if res.returncode == 0:
            return True, "applied"
        return False, "apply failed after check passed: " + res.stderr.decode("utf-8", "replace")
    first = check.stderr.decode("utf-8", "replace").strip()
    check3 = _git(top, "apply", "--check", "--3way", str(patch), check=False)
    if check3.returncode == 0:
        res = _git(top, "apply", "--3way", str(patch), check=False)
        if res.returncode == 0:
            return True, "applied (3way)"
        return False, "3way apply failed after check passed: " + res.stderr.decode(
            "utf-8", "replace"
        )
    return False, f"git apply --check failed: {first}"


def apply_patch(worktree: Path, patch: Path) -> tuple[bool, str]:
    """`git apply --check` then `git apply` (3way fallback) of an existing patch file.

    Used by teardown paths that resume from `last_patch.path` and must never re-diff.
    """
    return _apply(_toplevel(Path(worktree)), patch)


def pull(
    box: Box,
    worktree: Path,
    patch_dir: Path,
    *,
    deny: tuple[str, ...] = DENY,
    key: str | None = None,
    apply: bool = True,
    exec_timeout: int | None = None,
) -> PullResult:
    """Diff the sandbox against its baseline into a patch file; apply it unless `apply=False`
    (deliver=pr: the caller commits it elsewhere and the worktree stays untouched).

    `exec_timeout` (seconds) bounds each remote exec; the default (None) keeps the bridge's
    own 600 s. Callers that must answer promptly — the MCP handlers — pass a smaller one.
    """
    top = _toplevel(Path(worktree))
    key = key or worktree_key(top)
    prefix = f"{REPO_MISSING_GUARD}; cd {REPO_DIR} && git add -A -N && "
    try:
        # `-c core.quotePath=false` + `-z`: paths arrive as exact bytes, NUL-separated,
        # never C-quoted (`"dir-\303\274/.env"` would defeat the basename deny match).
        names = _run_retry_lock(
            box,
            prefix + f"git -c core.quotePath=false diff -z --name-only {BASELINE_TAG} -- .",
            exec_timeout,
        )
        if not names.ok:
            return PullResult(error=_failure(names), repo_missing=names.exit_code == 97)
        changed_paths = [
            p.decode("utf-8", "surrogateescape") for p in names.stdout_bytes.split(b"\0") if p
        ]
        skipped = [p for p in changed_paths if _denied(p, deny)]
        excludes = f"':(exclude){AGENT_CONFIG_FILE}'" + "".join(
            f" {shlex.quote(f':!{p}')}" for p in skipped
        )
        res = _run_retry_lock(
            box, prefix + f"git diff --binary {BASELINE_TAG} -- . {excludes}", exec_timeout
        )
    except ProviderError as exc:
        return PullResult(
            error=f"{exc.method} {exc.path} -> {exc.status} {exc.code}: {exc.message}"
        )
    if not res.ok:
        return PullResult(error=_failure(res), skipped=skipped, repo_missing=res.exit_code == 97)
    if not res.stdout_bytes:
        return PullResult(changed=False, reason="no changes", skipped=skipped)
    path = _write_patch(Path(patch_dir), key, res.stdout_bytes)
    if not apply:
        return PullResult(changed=True, reason="not applied", path=path, skipped=skipped)
    applied, reason = _apply(top, path)
    return PullResult(changed=True, applied=applied, reason=reason, path=path, skipped=skipped)
