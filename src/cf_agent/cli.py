"""`python -m cf_agent <verb>` — Herdr plugin verbs, config loading, the Herdr NDJSON helper.

Verbs: open, pane, pane-closed, destroy, sweep, status, and the legacy one-shot `run`
(`cf-agent --repo --task`, still reachable through the `cf-agent` script entry).

Invariants (spec "Error handling invariants"):
- a sandbox is DELETEd only after a pull that returned ok, or when the user chose `destroy`,
  or when it has no baseline commit yet (push never completed: nothing of the user's in it);
- a record is removed only after DELETE returned 2xx/404, else it becomes `orphan`;
- the worktree is modified only by `git apply` after `git apply --check` passed, and only
  when the record says `deliver=apply`; in `pr` mode (the default) the patch is committed on
  a `cf-agent/<key>-<utc>` branch in a temporary worktree and pushed (see deliver.py);
- nothing printed, notified, or stored contains key material.

The `pane` verb's SIGHUP/SIGTERM handlers are installed by `cf_agent.__main__` before this
module (click, httpx, websockets) is imported; `_kill_handler` here is the same contract and
`KILLED_WRITER` is the slot both consult. Only `python -m cf_agent pane` gets that prelude;
the `cf-agent` console script has none, so `pane_cmd` re-installs the handlers itself and
seeds `KILLED_WRITER` from the prelude's pre-rendered writer when one exists.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click

from . import config as _config
from . import deliver as delivery
from . import fanout, mirror, state
from .agent import AGENT_LAUNCH, AGENT_RECONNECT, HERDR_AGENT
from .agent import run_launch as agent_run_launch
from .bridge import BridgeClient, CloudflareBox
from .config import DELIVER_MODES, Config, ConfigError
from .provider import Box, CapacityError, ProviderError
from .pty import ExitReason, run_pty
from .state import Record, StateStore, Status

PLUGIN_ID = "mdpan.cf-sandbox"
PANE_ENTRYPOINT = "opencode"
RESULT_PREFIX = "CF_AGENT_RESULT: "

PAUSE_S = 5.0  # pane: let the user read a failure before the pane closes
PANE_CLOSE_WAIT_S = 2.0  # destroy: wait for the pane pid after plugin.pane.close
SWEEP_CAP_S = 20.0
SWEEP_HTTP_TIMEOUT_S = 5.0  # sweep: one hung DELETE must not eat the 20 s cap
HOOK_SELF_EXIT_WAIT_S = 1.0  # hook: give a self_exiting pane that is being killed time to die
PATCH_MAX_AGE_S = 30 * 86400
HERDR_TIMEOUT_S = 6.0

# Signal-handler slot: a `state.KilledWriter` (os.open/write/rename only) or None.
KILLED_WRITER: Callable[[], None] | None = None


def _kill_handler(signum: int, frame: Any) -> None:
    """SIGHUP/SIGTERM: write status=killed via the pre-rendered writer, then `os._exit(0)`."""
    fn = KILLED_WRITER
    if fn is not None:
        fn()
    os._exit(0)


def _prelude_killed_writer() -> Callable[[], None] | None:
    """The writer `cf_agent.__main__._pane_prelude` rendered, if that prelude ran."""
    for name in ("cf_agent.__main__", "__main__"):
        mod = sys.modules.get(name)
        if mod is None or not hasattr(mod, "_pane_prelude"):
            continue
        fn = getattr(mod, "_initial_killed", None)
        if fn is not None:
            return fn
    return None


def install_kill_handlers() -> None:
    """Idempotent; keeps whatever writer the `__main__` prelude pre-rendered until the pane
    writes its first record (so no window exists where a kill writes nothing)."""
    global KILLED_WRITER
    if KILLED_WRITER is None:
        KILLED_WRITER = _prelude_killed_writer()
    signal.signal(signal.SIGHUP, _kill_handler)
    signal.signal(signal.SIGTERM, _kill_handler)


# ---------------------------------------------------------------- output


_BUFFER: list[str] | None = None


def emit(line: str = "") -> None:
    """Print, or buffer while an action defers everything behind its CF_AGENT_RESULT line."""
    if _BUFFER is not None:
        _BUFFER.append(line)
    else:
        click.echo(line)


@contextlib.contextmanager
def action_result(result: dict[str, Any]):
    """Guarantee `CF_AGENT_RESULT: {json}` is the first stdout line of an action."""
    global _BUFFER
    saved, _BUFFER = _BUFFER, []
    try:
        yield
    except (click.exceptions.Exit, SystemExit) as exc:
        code = exc.exit_code if isinstance(exc, click.exceptions.Exit) else exc.code
        if code not in (0, None):
            result.setdefault("error", f"exit {code}")
        raise
    except Exception as exc:
        result.setdefault("error", f"{type(exc).__name__}: {exc}")
        raise
    finally:
        lines, _BUFFER = _BUFFER, saved
        click.echo(RESULT_PREFIX + json.dumps(result, sort_keys=True))
        for line in lines or ():
            click.echo(line)


# ---------------------------------------------------------------- Herdr helper


class HerdrError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def herdr_request(method: str, params: dict[str, Any], *, timeout: float = HERDR_TIMEOUT_S) -> Any:
    """One NDJSON request over the Unix socket at HERDR_SOCKET_PATH; new connection per call.

    Only the line carrying our request id is the reply; notifications and other replies that
    Herdr may push first are skipped.
    """
    path = os.environ.get("HERDR_SOCKET_PATH") or str(Path.home() / ".config/herdr/herdr.sock")
    rid = uuid.uuid4().hex
    payload = (json.dumps({"id": rid, "method": method, "params": params}) + "\n").encode()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(path)
            s.sendall(payload)
            buf = b""
            while True:
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(msg, dict) or msg.get("id") != rid:
                        continue
                    if "error" in msg:
                        err = msg["error"] or {}
                        raise HerdrError(str(err.get("code", "error")), str(err.get("message", "")))
                    return msg.get("result")
                chunk = s.recv(65536)
                if not chunk:
                    raise HerdrError("eof", f"socket closed before a reply to {method}")
                buf += chunk
    except OSError as exc:
        raise HerdrError("socket", f"{method}: {type(exc).__name__}") from None


def notify(title: str, body: str, sound: str = "none") -> None:
    """Best-effort `notification.show`; always also printed. Never include key material."""
    emit(f"{title}: {body}" if body else title)
    with contextlib.suppress(HerdrError, OSError):
        herdr_request("notification.show", {"title": title, "body": body, "sound": sound})


def herdr_context() -> dict[str, Any]:
    raw = os.environ.get("HERDR_PLUGIN_CONTEXT_JSON") or "{}"
    try:
        ctx = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return ctx if isinstance(ctx, dict) else {}


# ---------------------------------------------------------------- worktree


class NotAWorktree(Exception):
    pass


def git_toplevel(path: str | Path | None) -> Path | None:
    if not path:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout.decode("utf-8", "replace").strip()
    return Path(out).resolve() if out else None


def resolve_worktree(ctx: dict[str, Any]) -> Path:
    """Prefer `workspace_cwd`'s toplevel; use the focused pane's only if it lies outside it."""
    ws = git_toplevel(ctx.get("workspace_cwd"))
    fp = git_toplevel(ctx.get("focused_pane_cwd"))
    if ws is None and fp is None:
        raise NotAWorktree(
            f"not inside a git worktree: workspace={ctx.get('workspace_cwd')!r} "
            f"focused={ctx.get('focused_pane_cwd')!r}"
        )
    if ws is None:
        return fp  # type: ignore[return-value]
    if fp is not None and not fp.is_relative_to(ws):
        return fp
    return ws


# ---------------------------------------------------------------- backend / config


class Backend:
    """Provider plus by-id box lookup and pool stats (the Provider Protocol has only create)."""

    def __init__(self, cfg: Config, *, timeout: float = 60.0):
        self._client = BridgeClient(cfg.bridge_url, cfg.bridge_key, timeout=timeout)

    def create(self) -> Box:
        return CloudflareBox(self._client, self._client.create())

    def box(self, sandbox_id: str) -> Box:
        return CloudflareBox(self._client, sandbox_id)

    def pool_stats(self) -> dict[str, Any]:
        return self._client.pool_stats()


def make_backend(cfg: Config, *, timeout: float = 60.0) -> Backend:
    return Backend(cfg, timeout=timeout)


def load_config() -> Config:
    return _config.load()


def store_from_env() -> StateStore:
    return StateStore.from_env()


def patch_dir(store: StateStore) -> Path:
    return store.root / "patches"


def _config_or_exit(result: dict[str, Any] | None = None) -> Config:
    try:
        cfg = load_config()
    except ConfigError as exc:
        notify("Cloudflare sandbox: config error", str(exc))
        raise click.exceptions.Exit(1) from None
    if result is not None:
        result["sources"] = cfg.sources()
    return cfg


# ---------------------------------------------------------------- shared teardown pieces


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with contextlib.suppress(OSError), path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


PULLED_EMPTY = {"path": None, "sha256": None, "applied": True}


def _patch_record(res: mirror.PullResult) -> dict[str, Any]:
    """`last_patch` for an ok pull. An empty pull records the PULLED_EMPTY marker so a later
    resume (hook after a kill between pull and DELETE) never re-diffs."""
    if res.path is None:
        return dict(PULLED_EMPTY)
    return {"path": str(res.path), "sha256": _sha256(res.path), "applied": res.applied}


def _summary(res: mirror.PullResult) -> str:
    if res.error:
        return f"pull failed: {res.error}"
    if not res.changed:
        s = "no changes"
    elif res.applied:
        s = f"{res.reason}: {res.path}"
    else:
        s = f"not applied ({res.reason}); patch kept at {res.path}"
    if res.skipped:
        s += f"; skipped (deny list): {', '.join(res.skipped)}"
    return s


def _set(store: StateStore, key: str, **changes: Any) -> Record | None:
    def fn(rec: Record | None) -> Record | None:
        return None if rec is None else rec.with_(**changes)

    return store.update(key, fn)


SUMMARY_MAX = 72


def _deliver_summary(rec: Record) -> str:
    """PR/commit title: the task when `open --task` gave one, else the sandbox id."""
    task = (rec.task or "").strip().splitlines()
    if task and task[0]:
        head = task[0]
        return head if len(head) <= SUMMARY_MAX else head[: SUMMARY_MAX - 1] + "…"
    return f"changes from sandbox {rec.sandbox_id or 'unknown'}"


def _deliver(
    store: StateStore, key: str, rec: Record, patch: Path, lp: dict[str, Any], *, model: str
) -> tuple[bool, str]:
    """deliver=pr: branch + push + PR from `patch`; fills `lp` (branch, pr_url, applied).

    Returns (delivered, reason). `applied=True` in `last_patch` means delivered.
    """

    def on_branch(branch: str, commit: str) -> None:
        # Persist the branch the moment it exists: a kill during the push that follows
        # (the handler still os._exit()s) must resume as "branch exists", never re-deliver.
        lp.update(branch=branch, pushed=False)
        _set(store, key, last_patch=dict(lp))

    dr = delivery.deliver_pr(
        Path(rec.worktree),
        patch,
        key=key,
        sandbox_id=rec.sandbox_id or "",
        model=model,
        summary=_deliver_summary(rec),
        on_branch=on_branch,
    )
    lp.update(applied=dr.ok, branch=dr.branch, pushed=dr.pushed, pr_url=dr.pr_url)
    if dr.ok:
        return True, f"PR opened {dr.pr_url}"
    _set(store, key, last_error=dr.error)
    if dr.branch and dr.pushed:
        return False, f"branch {dr.branch} pushed, PR not created: {dr.error}"
    if dr.branch:
        return False, f"branch {dr.branch} created locally, not pushed: {dr.error}"
    return False, f"delivery failed: {dr.error}"


def pull_into(
    store: StateStore,
    key: str,
    box: Box,
    worktree: str,
    *,
    model: str = "",
    exec_timeout: int | None = None,
) -> mirror.PullResult:
    """`mirror.pull` + deliver (per `record.deliver`) + record `last_patch` / `pull_failed`.
    Caller holds the key lock."""
    rec = store.read(key)
    # No record (unreachable today: every caller holds the lock with a live record) must
    # never apply into the worktree: the patch is written and kept, nothing else.
    mode = rec.deliver if rec is not None else "pr"
    res = mirror.pull(
        box,
        Path(worktree),
        patch_dir(store),
        key=key,
        apply=mode == "apply",
        exec_timeout=exec_timeout,
    )
    if res.error:

        def fail(rec: Record | None) -> Record | None:
            if rec is None:
                return None
            if rec.status is Status.ORPHAN:  # its pull already succeeded; only DELETE is owed
                return rec.with_(last_error=res.error)
            return rec.with_(status=Status.PULL_FAILED, last_error=res.error)

        store.update(key, fail)
        return res
    lp = _patch_record(res)
    if mode == "pr" and res.changed and rec is not None and res.path is not None:
        # Persist before acting: a kill mid-delivery leaves a resumable `last_patch`
        # (applied=False, no branch) so the hook re-delivers this patch, never re-diffs.
        _set(store, key, last_patch=dict(lp))
        res.applied, res.reason = _deliver(store, key, rec, res.path, lp, model=model)
    _set(store, key, last_patch=lp)
    return res


def resume_apply(store: StateStore, key: str, rec: Record, *, model: str = "") -> str:
    """Re-run check/apply (or delivery) from `last_patch.path` (never re-diff). Returns a
    summary. A pr-mode record whose branch already exists is not re-delivered: the branch
    is reported instead so a second push/PR is never attempted from the same patch."""
    lp = dict(rec.last_patch or {})
    if lp.get("applied"):
        if lp.get("path") is None:
            return "no changes (pull already recorded)"
        if lp.get("pr_url"):
            return f"already delivered: PR opened {lp['pr_url']}"
        return f"already applied: {lp.get('path')}"
    path = Path(str(lp.get("path", "")))
    if not path.is_file():
        return f"patch file missing: {path}"
    if rec.deliver == "pr":
        if lp.get("branch"):
            how = "pushed" if lp.get("pushed") else "local only"
            return (
                f"branch {lp['branch']} already exists ({how}); "
                f"{rec.last_error or 'PR not created'}; patch kept at {path}"
            )
        applied, reason = _deliver(store, key, rec, path, lp, model=model)
        _set(store, key, last_patch=lp)
        return f"{reason}: {path}" if applied else f"not delivered ({reason}); patch kept at {path}"
    applied, reason = mirror.apply_patch(Path(rec.worktree), path)
    _set(store, key, last_patch={**lp, "applied": applied})
    return f"{reason}: {path}" if applied else f"not applied ({reason}); patch kept at {path}"


def delete_or_orphan(store: StateStore, key: str, backend: Backend, rec: Record) -> str:
    """DELETE; 2xx/404 → record removed. Else orphan (+60 s retry). Returns a summary."""
    if not rec.sandbox_id:
        store.update(key, lambda _r: None)
        store.unmap_panes_for(key)
        return "no sandbox recorded; record removed"
    if state.finish_destroy(store, key, backend.box(rec.sandbox_id)):
        return f"sandbox {rec.sandbox_id} destroyed"
    return f"DELETE failed; sandbox {rec.sandbox_id} marked orphan, retried on the next verb"


def retry_orphans(
    store: StateStore, backend: Backend, *, budget_s: float | None = None
) -> list[str]:
    """Retry every due `orphan` DELETE. Returns one line per attempt.

    `budget_s` bounds the sweep by wall clock: with several stuck orphans each DELETE costs
    a full bridge round trip, and a caller that promised an immediate answer (the MCP
    handlers) must not pay minutes of unrelated latency before its own work starts. The
    orphans left over are retried on the next verb, as always.
    """
    out: list[str] = []
    now = time.time()
    deadline = None if budget_s is None else time.monotonic() + budget_s
    for key, rec in store.records():
        if deadline is not None and time.monotonic() >= deadline:
            break
        if rec.status != Status.ORPHAN:
            continue
        if rec.next_retry_at is not None and rec.next_retry_at > now:
            continue
        with store.locked(key):
            cur = store.read(key)
            if cur is None or cur.status != Status.ORPHAN:
                continue
            out.append(f"{key}: {delete_or_orphan(store, key, backend, cur)}")
    return out


def teardown(
    store: StateStore,
    key: str,
    backend: Backend,
    rec: Record,
    *,
    explicit: bool,
    model: str = "",
    exec_timeout: int | None = None,
) -> str:
    """pull → apply-if-check-passes → DELETE, under the key lock.

    `explicit=False` (hook, open): a pull error keeps the sandbox (`pull_failed`).
    `explicit=True` (destroy): the user chose destroy, DELETE regardless.
    A record that already carries `last_patch` resumes from it instead of re-diffing;
    an `orphan` (pull already ok, only DELETE owed) goes straight to DELETE.
    """
    with store.locked(key):
        if rec.status is Status.ORPHAN:
            summary = "orphan: pull already done"
        elif rec.last_patch is not None:
            summary = resume_apply(store, key, rec, model=model)
        elif rec.sandbox_id:
            res = pull_into(
                store,
                key,
                backend.box(rec.sandbox_id),
                rec.worktree,
                model=model,
                exec_timeout=exec_timeout,
            )
            summary = _summary(res)
            if res.error and not explicit and not res.repo_missing:
                return summary + "; sandbox kept, run destroy"
            if res.repo_missing:
                # Evicted-and-wiped or never pushed: nothing recoverable, DELETE is safe.
                summary += "; nothing to recover"
        else:
            summary = "nothing to pull"
        cur = store.read(key) or rec
        return summary + "; " + delete_or_orphan(store, key, backend, cur)


def _wait_dead(pid: int | None, start: int | None, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while state.is_alive(pid, start):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


# ---------------------------------------------------------------- click group


@click.group()
def cli() -> None:
    """OpenCode in a disposable Cloudflare Sandbox, as a Herdr pane."""


# -- open -------------------------------------------------------------------------------


# Block by status alone only while no pid can be consulted (provisioning) or another verb owns
# the record (destroying); for ready/self_exiting the pid liveness check is authoritative.
OPEN_BLOCKING = {Status.PROVISIONING, Status.DESTROYING}
PROVISIONING_STALE_S = 60.0


@cli.command("open")
@click.option(
    "--worktree",
    "worktree_opt",
    type=click.Path(path_type=Path),
    default=None,
    help="Git worktree to mirror (default: the focused Herdr pane's worktree). "
    "Use from a plain shell: `python -m cf_agent open --worktree .`",
)
@click.option(
    "--deliver",
    "deliver_opt",
    type=click.Choice(DELIVER_MODES),
    default=None,
    help="How pulled changes come back: `pr` (branch + push + PR; default) or `apply` "
    "(git apply to this worktree). Overrides config.toml and CF_AGENT_DELIVER.",
)
@click.option(
    "--model",
    "model_opt",
    default=None,
    help="OpenRouter model for this run. Overrides config.toml for this sandbox only.",
)
@click.option(
    "--task",
    "task_opt",
    default=None,
    help="Run OpenCode headless on this task instead of opening the interactive TUI. The "
    "pane closes itself when the task finishes, then the changes are delivered and the "
    "sandbox destroyed. The task also becomes the branch/PR title.",
)
def open_cmd(
    worktree_opt: Path | None,
    deliver_opt: str | None,
    task_opt: str | None,
    model_opt: str | None,
) -> None:
    """Action: open OpenCode in a new sandbox for the current worktree."""
    result: dict[str, Any] = {}
    with action_result(result):
        ctx = herdr_context()
        if worktree_opt is not None:
            ctx = {**ctx, "workspace_cwd": str(worktree_opt), "focused_pane_cwd": str(worktree_opt)}
        try:
            worktree = resolve_worktree(ctx)
        except NotAWorktree as exc:
            result["error"] = str(exc)
            notify("Cloudflare sandbox: not a git worktree", str(exc))
            raise click.exceptions.Exit(1) from None
        result["worktree"] = str(worktree)
        cfg = _config_or_exit(result)
        deliver_mode = deliver_opt or cfg.deliver
        result["deliver"] = deliver_mode
        backend = make_backend(cfg)
        store = store_from_env()
        for line in retry_orphans(store, backend):
            emit(f"orphan retry: {line}")

        key = state.key_for(worktree)
        result["key"] = key
        claim = uuid.uuid4().hex
        with store.locked(key):
            rec = store.read(key)
            blocking = rec is not None and rec.status in OPEN_BLOCKING
            if blocking and rec.status is Status.PROVISIONING and not state.record_is_alive(rec):
                # `open` wrote provisioning but the pane never checked in (Herdr died in
                # between). Expire it after PROVISIONING_STALE_S instead of blocking forever.
                blocking = time.time() - (rec.created_at or 0) < PROVISIONING_STALE_S
            if rec is not None and (state.record_is_alive(rec) or blocking):
                result["pane_id"] = rec.pane_id
                notify("Cloudflare sandbox: already open", f"{worktree} (pane {rec.pane_id})")
                raise click.exceptions.Exit(0)
            if rec is not None and rec.sandbox_id:
                emit(f"stale sandbox {rec.sandbox_id} for this worktree; tearing it down first")
                # Not `destroy`: a failing pull keeps the sandbox (invariant 1).
                emit(
                    teardown(store, key, backend, rec, explicit=False, model=rec.model or cfg.model)
                )
                left = store.read(key)
                if left is not None:
                    if left.status is Status.PULL_FAILED:
                        notify(
                            "Cloudflare sandbox: previous sandbox kept",
                            f"{rec.sandbox_id}: pull failed ({left.last_error}); run destroy",
                        )
                    else:
                        notify(
                            "Cloudflare sandbox: previous sandbox not removed",
                            f"{rec.sandbox_id} is orphan; retry later or raise max_instances",
                        )
                    raise click.exceptions.Exit(1)
            store.update(
                key,
                lambda _r: Record(
                    worktree=str(worktree),
                    status=Status.PROVISIONING,
                    claim=claim,
                    deliver=deliver_mode,
                    task=task_opt,
                    model=model_opt,
                ),
            )
            store.unmap_panes_for(key)

        params = {
            "plugin_id": PLUGIN_ID,
            "entrypoint": PANE_ENTRYPOINT,
            "placement": "split",
            "direction": "right",
            "cwd": str(worktree),
            "env": {
                "HERDR_AGENT": HERDR_AGENT,
                "CF_AGENT_WORKTREE": str(worktree),
                "CF_AGENT_LAUNCH": claim,
                **({"CF_AGENT_TASK": task_opt} if task_opt else {}),
            },
            "focus": True,
        }
        if ctx.get("focused_pane_id"):
            params["target_pane_id"] = ctx["focused_pane_id"]
        try:
            res = herdr_request("plugin.pane.open", params)
            pane_id = str(res["plugin_pane"]["pane"]["pane_id"])
        except (HerdrError, KeyError, TypeError) as exc:
            store.update(key, lambda r: None if r is not None and r.claim == claim else r)
            result["error"] = f"plugin.pane.open failed: {exc}"
            notify("Cloudflare sandbox: could not open pane", str(exc))
            raise click.exceptions.Exit(1) from None
        _set(store, key, pane_id=pane_id)
        store.map_pane(pane_id, key)
        result["pane_id"] = pane_id
        emit(f"opened pane {pane_id} for {worktree}")


# -- pane -------------------------------------------------------------------------------


def read_choice() -> str:
    """One line from stdin after the terminal was restored ('' on EOF)."""
    try:
        return sys.stdin.readline()
    except (OSError, ValueError):
        return ""


def _pause() -> None:
    if PAUSE_S:
        time.sleep(PAUSE_S)


def banner(*lines: str) -> None:
    """Pane text after `run_pty` restored the terminal: a leading blank line, then each line
    terminated with CRLF (the pty may still have ONLCR off), written and flushed at once."""
    sys.stdout.write("\r\n" + "".join(f"{line}\r\n" for line in lines))
    sys.stdout.flush()


def _size() -> tuple[int, int]:
    try:
        sz = os.get_terminal_size(sys.stdin.fileno())
        return sz.columns, sz.lines
    except (OSError, ValueError):
        return 80, 24


def _pane_set(store: StateStore, key: str, **changes: Any) -> Record | None:
    """Pane-side record write: re-render KILLED_WRITER from the new record inside the same
    locked region, so a kill can never observe a record newer than the writer's snapshot
    (e.g. lose `sandbox_id`)."""
    global KILLED_WRITER
    with store.locked(key):
        rec = _set(store, key, **changes)
        KILLED_WRITER = None if rec is None else store.killed_writer(key, rec)
    return rec


@cli.command("pane")
def pane_cmd() -> None:
    """Pane entrypoint: create sandbox, mirror the worktree, bridge the PTY, tear down."""
    global KILLED_WRITER
    install_kill_handlers()
    worktree = os.environ.get("CF_AGENT_WORKTREE") or ""
    launch = os.environ.get("CF_AGENT_LAUNCH") or ""
    if not worktree or not launch:
        emit("cf-agent pane: CF_AGENT_WORKTREE / CF_AGENT_LAUNCH not set (run the open action)")
        raise click.exceptions.Exit(3)
    try:
        store = store_from_env()
    except state.StateError as exc:
        emit(f"cf-agent pane: {exc}")
        raise click.exceptions.Exit(3) from None
    key = state.key_for(worktree)
    rec = store.read(key)
    if rec is None or rec.claim != launch:
        emit("cf-agent pane: stale launch (claim mismatch); run the open action again")
        raise click.exceptions.Exit(3)

    _pane_set(store, key, status=Status.STARTING)
    emit(f"worktree: {worktree}")
    emit("creating sandbox…")

    cfg = _config_or_exit()
    # `open --model` pins the model for this sandbox only; otherwise the config default.
    model = rec.model or cfg.model
    emit(f"model: {model}")
    backend = make_backend(cfg)
    for line in retry_orphans(store, backend):
        emit(f"orphan retry: {line}")
    try:
        box = backend.create()
    except CapacityError:
        stats: Any
        try:
            stats = backend.pool_stats()
        except ProviderError as exc:
            stats = {"error": str(exc)}
        emit(f"pool stats: {json.dumps(stats)}")
        emit(
            "pool full — run destroy on another box, wait ~7 min for idle eviction, "
            "or raise max_instances"
        )
        _pause()
        raise click.exceptions.Exit(2) from None
    except ProviderError as exc:
        emit(f"sandbox create failed: {exc}")
        _pause()
        raise click.exceptions.Exit(1) from None
    _pane_set(store, key, sandbox_id=box.id)
    emit(f"sandbox {box.id}; mirroring worktree…")

    try:
        mirror.push(box, Path(worktree), model=model)
    except Exception as exc:  # noqa: BLE001 - any push failure must reach the DELETE below
        # No baseline commit yet, nothing of the user's is in the sandbox: DELETE it without
        # a pull (spec invariant 1 carve-out). Catch everything, not just MirrorError: an
        # unexpected exception here must not leak a live sandbox with no way back to it.
        emit(str(exc) if isinstance(exc, mirror.MirrorError) else f"mirror push failed: {exc!r}")
        with store.locked(key):
            emit(delete_or_orphan(store, key, backend, store.read(key) or rec))
        _pause()
        raise click.exceptions.Exit(1) from None
    pid = os.getpid()
    _pane_set(store, key, status=Status.READY, pane_pid=pid, pane_pid_start=state.pid_start(pid))

    def open_pty() -> Any:
        cols, rows = _size()
        c = box.pty(cols, rows, env={"OPENROUTER_API_KEY": cfg.openrouter_key})
        _pane_set(store, key, session_id=getattr(c, "session_id", None) or uuid.uuid4().hex)
        return c

    try:
        conn = open_pty()
    except ProviderError as exc:
        emit(f"could not open PTY: {exc}; sandbox kept, run destroy")
        _pause()
        raise click.exceptions.Exit(1) from None
    # With a task, OpenCode runs headless and exits when it is done; the `; exit` in the
    # launch line then ends the remote shell, which is REMOTE_EXIT: pull, deliver, destroy.
    # The pane closes itself, so a task-mode sandbox needs no attention at all.
    task = os.environ.get("CF_AGENT_TASK") or ""
    launch_bytes = (agent_run_launch(task, model) if task else AGENT_LAUNCH).encode()
    if task:
        emit(f"running task headlessly; the pane closes itself when done: {task[:100]}")

    while True:
        reason = run_pty(conn, on_ready=lambda c=conn, b=launch_bytes: c.send(b))
        if reason is ExitReason.STDIN_EOF:
            fn = KILLED_WRITER
            if fn is not None:
                fn()
            os._exit(0)
        if reason is ExitReason.REMOTE_EXIT:
            banner("agent exited — pulling changes, then destroying the sandbox…")
            break
        # LOST_LINK: terminal already restored by run_pty.
        last_error = getattr(conn, "last_error", None)
        detail = getattr(conn, "close_detail", None)
        code = getattr(conn, "close_code", None)
        why = last_error or detail or "no error frame"
        why = f"{why} (close code {code})" if code is not None else why
        _pane_set(store, key, last_error=why)
        banner(
            f"connection lost — sandbox kept. {why}. Enter: reconnect, q then Enter: pull+destroy"
        )
        choice = read_choice()
        if choice == "":
            fn = KILLED_WRITER
            if fn is not None:
                fn()
            os._exit(0)
        if choice.strip().lower().startswith("q"):
            break
        try:
            conn = open_pty()
        except ProviderError as exc:
            emit(f"reconnect failed: {exc}")
            continue
        launch_bytes = AGENT_RECONNECT.encode()

    # REMOTE_EXIT (or q): pull → apply → DELETE under the lock; the handler is disarmed (it
    # still exits, but writes nothing) so a SIGHUP mid-pull leaves `self_exiting` + last_patch
    # for the hook (spec pane step 6).
    KILLED_WRITER = None
    with store.locked(key):
        _set(store, key, status=Status.SELF_EXITING)
        res = pull_into(store, key, box, worktree, model=model)
        if not res.error:
            cur = store.read(key) or rec
            emit(_summary(res))
            emit(delete_or_orphan(store, key, backend, cur))
    if res.error:  # pause outside the lock so a concurrent `destroy` is not held up
        emit(f"pull failed: {res.error}; sandbox kept, run destroy")
        _pause()
        raise click.exceptions.Exit(1)


# -- pane-closed --------------------------------------------------------------------------


PULL_THEN_DELETE = {
    Status.KILLED,
    Status.STARTING,
    Status.PROVISIONING,
    Status.READY,
    Status.PULL_FAILED,
    Status.ORPHAN,
}


def event_pane_id() -> str | None:
    raw = os.environ.get("HERDR_PLUGIN_EVENT_JSON") or ""
    try:
        ev = json.loads(raw)
        pane_id = ev["data"]["pane_id"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return None
    return str(pane_id) if pane_id else None


@cli.command("pane-closed")
def pane_closed_cmd() -> None:
    """Event hook: tear down the sandbox whose pane just closed."""
    pane_id = event_pane_id()
    if pane_id is None:
        return
    try:
        store = store_from_env()
    except state.StateError:
        return
    try:
        key = store.key_for_pane(pane_id)
    except state.StateError:
        return
    if key is None:
        return
    cfg = _config_or_exit()
    backend = make_backend(cfg)
    for line in retry_orphans(store, backend):
        emit(f"orphan retry: {line}")

    with store.locked(key):
        rec = store.read(key)
        if rec is None:
            store.unmap_pane(pane_id)
            return
        if rec.status is Status.SELF_EXITING and state.record_is_alive(rec):
            # Herdr sends pane.closed and SIGHUP concurrently: the pane may be mid-pull and
            # about to die (handler disarmed). Give it a moment, then re-read.
            _wait_dead(rec.pane_pid, rec.pane_pid_start, HOOK_SELF_EXIT_WAIT_S)
            rec = store.read(key)
            if rec is None:
                store.unmap_pane(pane_id)
                return
        alive = state.record_is_alive(rec)
        if rec.status is Status.DESTROYING or (rec.status is Status.SELF_EXITING and alive):
            emit(f"{key}: {rec.status.value}, nothing to do")
            return
        if rec.status is Status.SELF_EXITING:
            if rec.last_patch:
                summary = resume_apply(store, key, rec, model=rec.model or cfg.model)
            elif not rec.sandbox_id:
                summary = "nothing to pull"
            else:
                summary = _summary(
                    pull_into(
                        store,
                        key,
                        backend.box(rec.sandbox_id),
                        rec.worktree,
                        model=rec.model or cfg.model,
                    )
                )
                cur = store.read(key) or rec
                if cur.status is Status.PULL_FAILED:
                    notify("Cloudflare sandbox: pull failed", summary + "; sandbox kept")
                    return
            cur = store.read(key) or rec
            summary += "; " + delete_or_orphan(store, key, backend, cur)
        elif rec.status in PULL_THEN_DELETE:
            summary = teardown(
                store, key, backend, rec, explicit=False, model=rec.model or cfg.model
            )
        else:
            summary = f"unexpected status {rec.status.value}"
    notify("Cloudflare sandbox: pane closed", f"{rec.worktree}: {summary}")


# -- destroy ------------------------------------------------------------------------------


@cli.command("destroy")
def destroy_cmd() -> None:
    """Action: pull the diff and destroy the sandbox for the current worktree."""
    result: dict[str, Any] = {}
    with action_result(result):
        try:
            worktree = resolve_worktree(herdr_context())
        except NotAWorktree as exc:
            result["error"] = str(exc)
            notify("Cloudflare sandbox: not a git worktree", str(exc))
            raise click.exceptions.Exit(1) from None
        result["worktree"] = str(worktree)
        cfg = _config_or_exit(result)
        backend = make_backend(cfg)
        store = store_from_env()
        for line in retry_orphans(store, backend):
            emit(f"orphan retry: {line}")
        key = state.key_for(worktree)
        result["key"] = key
        with store.locked(key):
            rec = store.read(key)
            if rec is None:
                notify("Cloudflare sandbox: nothing to destroy", str(worktree))
                return
            result["pane_id"] = rec.pane_id
            if state.record_is_alive(rec):
                _set(store, key, status=Status.DESTROYING)
                if rec.pane_id:
                    with contextlib.suppress(HerdrError):
                        herdr_request("plugin.pane.close", {"pane_id": rec.pane_id})
                if not _wait_dead(rec.pane_pid, rec.pane_pid_start, PANE_CLOSE_WAIT_S):
                    emit(f"pane pid {rec.pane_pid} still alive after {PANE_CLOSE_WAIT_S}s")
                rec = store.read(key) or rec
            summary = teardown(
                store, key, backend, rec, explicit=True, model=rec.model or cfg.model
            )
        result["summary"] = summary
        notify("Cloudflare sandbox: destroyed", f"{worktree}: {summary}")


# -- sweep --------------------------------------------------------------------------------


def prune_patches(pdir: Path, max_age_s: float = PATCH_MAX_AGE_S) -> int:
    if not pdir.is_dir():
        return 0
    cutoff = time.time() - max_age_s
    n = 0
    for p in pdir.glob("*.patch"):
        with contextlib.suppress(OSError):
            if p.stat().st_mtime < cutoff:
                p.unlink()
                n += 1
    return n


@cli.command("sweep")
def sweep_cmd() -> None:
    """Startup: DELETE sandboxes whose pane is dead (no pull), retry orphans, prune patches."""
    deadline = time.monotonic() + SWEEP_CAP_S
    try:
        store = store_from_env()
    except state.StateError as exc:
        emit(f"sweep: {exc}")
        return
    emit(f"pruned {prune_patches(patch_dir(store))} old patch files")
    cfg = _config_or_exit()
    backend = make_backend(cfg, timeout=SWEEP_HTTP_TIMEOUT_S)
    for key, rec in store.records():
        if time.monotonic() >= deadline:
            emit("sweep: time cap reached")
            break
        if rec.status is Status.DESTROYING:
            continue
        with store.locked(key):
            cur = store.read(key)
            if cur is None or cur.status is Status.DESTROYING:
                continue
            if state.record_is_alive(cur):
                continue  # a live pane owns it (incl. self_exiting with a live pid)
            emit(f"{key}: {cur.status.value} → {delete_or_orphan(store, key, backend, cur)}")


# -- status -------------------------------------------------------------------------------


def _age(created_at: float | None) -> str:
    """Human-readable age from a Unix timestamp, e.g. '2h5m' or '30s'."""
    if created_at is None:
        return "?"
    secs = int(time.time() - created_at)
    secs = max(secs, 0)
    if secs < 60:
        return f"{secs}s"
    m, s = divmod(secs, 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h{m:02d}m"
    d, h = divmod(h, 24)
    return f"{d}d{h:02d}h"


@cli.command("status")
@click.option(
    "--json", "as_json", is_flag=True, default=False, help="Print raw JSON (original format)."
)
def status_cmd(as_json: bool) -> None:
    """Show sandbox records and pool stats. Human-readable by default; use --json for raw JSON."""
    records: list[dict[str, Any]] = []
    with contextlib.suppress(state.StateError):
        store = store_from_env()
        records = [{"key": k, **r.to_dict()} for k, r in store.records()]
    stats: Any
    try:
        stats = make_backend(load_config()).pool_stats()
    except (ConfigError, ProviderError) as exc:
        stats = {"error": str(exc)}

    if as_json:
        click.echo(json.dumps({"records": records, "pool_stats": stats}, indent=2, sort_keys=True))
        return

    # Human-readable output
    if not records:
        click.echo("no sandboxes")
    else:
        for rec in records:
            pane_id = rec.get("pane_id") or "-"
            sandbox_id = rec.get("sandbox_id") or "-"
            status_val = rec.get("status", "?")
            age = _age(rec.get("created_at"))
            key = rec.get("key") or "-"
            click.echo(f"{key}  {status_val}  pane={pane_id}  sandbox={sandbox_id}  age={age}")

    if isinstance(stats, dict) and "error" not in stats:
        # Bridge /v1/pool/stats fields: assigned, total, warm, maxInstances.
        assigned = stats.get("assigned", "?")
        max_inst = stats.get("maxInstances", "?")
        click.echo(f"pool: {assigned}/{max_inst} assigned")
    else:
        err = stats.get("error", str(stats)) if isinstance(stats, dict) else str(stats)
        click.echo(f"pool: unavailable ({err})")


def fanout_orphan_sink(store: StateStore, worktree: Path) -> Callable[[str, str, str], None]:
    """A sink that turns a fan-out sandbox whose DELETE never succeeded into an `orphan`
    record, so the existing recovery machinery (`retry_orphans`, run by every verb) reaps it.

    Fan-out deliberately keeps no records for *running* tasks — one per worktree is the
    record key, and a batch shares one worktree. A leaked sandbox is the one thing that must
    outlive the batch: it holds a pool slot and bills until something DELETEs it, and
    "never drop a sandbox id without a record" applies to fan-out like everything else. The
    key is namespaced per (task, sandbox) so concurrent leaks cannot collide.
    """

    def sink(task_id: str, sandbox_id: str, error: str) -> None:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{task_id}-{sandbox_id}")[:100]
        with contextlib.suppress(state.StateError, OSError):
            store.update(
                f"fanout-{safe}",
                lambda _rec: Record(
                    worktree=str(worktree),
                    status=Status.ORPHAN,
                    sandbox_id=sandbox_id,
                    last_error=error,
                    next_retry_at=time.time() + state.ORPHAN_RETRY_S,
                ),
            )

    return sink


# -- fanout -------------------------------------------------------------------------------


@cli.command("fanout")
@click.option(
    "--worktree",
    type=click.Path(path_type=Path, exists=True, file_okay=False),
    required=True,
    help="Git worktree to mirror into every sandbox (read-only: never modified).",
)
@click.option(
    "--tasks",
    "tasks_path",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    required=True,
    help="JSON list of {id, task, model?}.",
)
@click.option("--concurrency", default=fanout.DEFAULT_CONCURRENCY, show_default=True)
@click.option("--model", default=None, help="Default model (per-task `model` wins).")
@click.option(
    "--out",
    type=click.Path(path_type=Path),
    default=None,
    help="Directory for patches and report.json (default: a fanout-<utc> dir under the "
    "state store's patches/).",
)
@click.option("--budget-floor", default=fanout.DEFAULT_BUDGET_FLOOR, show_default=True)
@click.option("--timeout", default=fanout.DEFAULT_TIMEOUT_S, show_default=True)
@click.option(
    "--verify",
    default=None,
    help="Shell run in the sandbox after the agent stops; its exit status, not the agent's, "
    "decides success. A task whose verification fails is never integrated. Per-task "
    "`verify` in the tasks file wins.",
)
@click.option("--branch-prefix", default=fanout.DEFAULT_BRANCH_PREFIX, show_default=True)
def fanout_cmd(
    worktree: Path,
    tasks_path: Path,
    concurrency: int,
    model: str | None,
    out: Path | None,
    budget_floor: float,
    timeout: int,
    verify: str | None,
    branch_prefix: str,
) -> None:
    """Run a batch of tasks headlessly, then integrate them onto one branch and PR it.

    No Herdr, no panes, no state records: each task gets its own disposable sandbox and its
    own patch, and every patch that applies lands as one commit on one review branch.
    """
    cfg = _config_or_exit()
    try:
        tasks = fanout.load_tasks(tasks_path)
    except fanout.FanoutError as exc:
        click.echo(f"cf-agent: {exc}", err=True)
        raise click.exceptions.Exit(2) from None

    if out is None:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        out = patch_dir(store_from_env()) / f"fanout-{stamp}"
    out = Path(out)

    def credit() -> dict[str, Any]:
        return fanout.openrouter_credit(cfg.openrouter_key)

    store = store_from_env()
    cancel = threading.Event()

    # Ctrl-C: cooperative. The pool joins its running workers no matter what, so the only way
    # an interrupt stops a batch in less than `--timeout` is for the tasks themselves to
    # notice, break out of the poll, pull and destroy. A second Ctrl-C restores the default
    # handler, i.e. the user can still force a KeyboardInterrupt (and leak).
    def _interrupt(signum: int, frame: Any) -> None:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        cancel.set()
        click.echo("\ninterrupted: finishing running tasks (pull + destroy), starting no more")

    with contextlib.suppress(ValueError):
        signal.signal(signal.SIGINT, _interrupt)

    try:
        start_credit = credit()
    except ProviderError as exc:
        start_credit = {"error": f"{exc.status} {exc.code or '-'}"}
    click.echo(f"credit at start: {start_credit}")
    click.echo(f"{len(tasks)} task(s), concurrency {concurrency}, patches in {out}")

    stats: dict[str, Any] = {}
    results = fanout.run_fanout(
        tasks,
        worktree=worktree,
        out_dir=out,
        provider_factory=lambda: make_backend(cfg),
        openrouter_key=cfg.openrouter_key,
        model=model or cfg.model,
        concurrency=concurrency,
        timeout_s=timeout,
        verify=verify,
        budget_floor=budget_floor,
        credit_fn=credit,
        cancel=cancel,
        orphan_sink=fanout_orphan_sink(store, worktree),
        stats=stats,
    )
    integ = fanout.integrate(worktree, results, branch_prefix=branch_prefix)
    try:
        end_credit = credit()
    except ProviderError as exc:
        end_credit = {"error": f"{exc.status} {exc.code or '-'}"}

    report = fanout.write_report(
        out, results, integ, credit_start=start_credit, credit_end=end_credit, batch=stats
    )
    click.echo("")
    click.echo(fanout.format_table(results, integ))
    click.echo("")
    click.echo(f"credit at end: {end_credit}")
    if integ.branch:
        where = integ.pr_url or ("pushed to origin" if integ.pushed else "local only")
        click.echo(f"branch {integ.branch}: {where}")
    if integ.error:
        click.echo(f"integration: {integ.error}")
    for tid, reason in integ.skipped:
        click.echo(f"not integrated: {tid}: {reason}")
    click.echo(f"report: {report}")
    if stats.get("credit_failures"):
        click.echo(
            f"budget guard: {stats['credit_failures']} credit lookup failure(s) "
            f"(last {stats.get('credit_last_error')})"
            + ("; stopped starting tasks" if stats.get("stopped") else "")
        )
    leaked = stats.get("leaked_sandboxes") or []
    if leaked:
        # Loud and last: each of these holds a pool slot and bills until it is DELETEd. They
        # are recorded as orphans, so `cf-agent status` (or any verb) retries them.
        click.echo("")
        click.echo(
            f"LEAKED SANDBOXES ({len(leaked)}): {' '.join(leaked)} — recorded as orphans; "
            "run `cf-agent status` to retry the DELETEs",
            err=True,
        )
    counts = fanout.summarise(results)
    sys.exit(0 if counts.get("ok", 0) == len(results) else 1)


# -- mcp ----------------------------------------------------------------------------------


@cli.command("mcp")
def mcp_cmd() -> None:
    """Serve the cf-agent MCP server over stdio (same as the `cf-agent-mcp` script)."""
    # Imported here, not at module scope: cf_agent.mcp_server imports this module.
    from . import mcp_server

    mcp_server.main()


# ---------------------------------------------------------------- legacy one-shot `run`

OPENCODE_INSTALL = "curl -fsSL https://opencode.ai/install | bash >/dev/null 2>&1"
DIFF_MARK = "=====CF_AGENT_DIFF====="

ENV_PREAMBLE = (
    'export PATH="$HOME/.opencode/bin:$PATH" UV_PYTHON_INSTALL_DIR="$HOME/.local/share/uv/python"; '
)


def build_script(repo: str, task: str, model: str, setup: str | None, ref: str | None) -> str:
    """Bash script executed in the sandbox. Only stdout after DIFF_MARK is the diff."""
    parts = [
        "set -euo pipefail",
        ENV_PREAMBLE,
        OPENCODE_INSTALL,
        f"cd /workspace && git clone -q -- {shlex.quote(repo)} repo && cd repo",
    ]
    if ref:
        parts.append(f"git checkout -q {shlex.quote(ref)} --")
    if setup:
        parts.append(setup)
    parts += [
        f"opencode run --model {shlex.quote(model)} --auto {shlex.quote(task)} 2>&1",
        f"echo {DIFF_MARK}",
        "git add -A -N && git diff",  # -N makes untracked files show up in the diff
    ]
    return "\n".join(parts)


@cli.command("run")
@click.option("--repo", required=True, help="Git URL to clone (public, or embed a token).")
@click.option("--task", required=True, help="Prompt for the agent.")
@click.option("--model", default=_config.DEFAULT_MODEL, show_default=True)
@click.option("--setup", default=None, help="Shell run inside the repo before the agent.")
@click.option("--ref", default=None, help="Branch/tag/commit to check out.")
@click.option("--out", type=click.Path(path_type=Path), default=None, help="Write diff here.")
@click.option("--timeout", default=1800, show_default=True, help="Seconds for the whole run.")
@click.option("--keep", is_flag=True, help="Do not destroy the sandbox afterwards.")
@click.option("--bridge-url", envvar="CF_BRIDGE_URL", required=True)
@click.option("--bridge-key", envvar="CF_BRIDGE_KEY", required=True)
@click.option("--openrouter-key", envvar="OPENROUTER_API_KEY", required=True)
def run(repo, task, model, setup, ref, out, timeout, keep, bridge_url, bridge_key, openrouter_key):
    """One-shot: run a coding agent on REPO in a disposable sandbox and print the diff."""

    def log(m: str) -> None:
        click.echo(click.style(f"[cf-agent] {m}", fg="cyan"), err=True)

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


def _run_main(args: list[str], standalone_mode: bool = True) -> Any:
    return run.main(args=args, prog_name="cf-agent", standalone_mode=standalone_mode)


def main(argv: list[str] | None = None) -> Any:
    """Script entry: `cf-agent <verb> …` is the group; `cf-agent --repo … --task …` is `run`."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in cli.commands or args[0] in ("-h", "--help"):
        return cli.main(args=args, prog_name="cf-agent")
    return _run_main(args)


if __name__ == "__main__":
    main()
