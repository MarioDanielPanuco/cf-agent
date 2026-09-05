"""Headless fan-out: N small tasks, N disposable sandboxes, one integration branch.

No Herdr, no panes, no state records. The interactive path (cli.open -> cli.pane) needs a
pane per sandbox and a `state` record keyed by worktree, so 10-30 tasks would need 10-30
panes and 10-30 git worktrees. This module is modelled on the legacy `run` verb instead:
create a sandbox, push the worktree, run the agent, pull a patch, destroy. Then `integrate`
replays every patch onto one branch so the batch is a single reviewable PR.

Differences from `run` that the batch shape forces:

- **Detached agent, polled.** A 10-40 min task cannot sit in one `exec` HTTP stream. The
  agent is launched under `nohup ... & echo started`, writing its exit status to
  `RC_PATH` and its output to `LOG_PATH`; a poll every `POLL_S` reads both. Polling is also
  the keepalive: a sandbox with no exec traffic is evicted and `/workspace` wiped in ~6.5 min
  (spec, "eviction"), so the poll interval must stay well under that.
- **CapacityError is expected, not exceptional.** A fan-out deliberately runs at the pool
  cap (`max_instances`), so `create()` retries with jittered backoff for `CAPACITY_BUDGET_S`.
- **`pull(apply=False)`, always.** The user's checkout is never touched, not even in
  `deliver=apply` mode: N agents editing one worktree is meaningless.
- **One `BridgeClient` per worker thread.** `httpx.Client` is not safe to share across
  threads under load, so `provider_factory` is called once per thread and cached in a
  `threading.local`.

Untrusted data. Two things here are written inside a sandbox by a model acting on
repository content: `TaskResult.log_tail` (never displayed, labelled `log_tail_untrusted`
in the report) and, less obviously, the sandbox-side `stderr` embedded in `TaskResult.error`
— which does reach the terminal, `report.json` and the PR body. Every such string goes
through `clean()` first: `bridge._redact` of the OpenRouter key, C0/C1 controls stripped,
length capped; `_pr_body` fences them rather than emitting markdown. Nothing branches on
either: control flow keys on `rc` and on `PullResult`. `rc` is itself only a liveness
signal (see `launch_script`), never an integrity one.

Secrets. The OpenRouter key reaches the sandbox only as `box.run(env=...)` (the session env
channel) and reaches OpenRouter only as a bearer header in `openrouter_credit`. It is never
formatted into a script, a result, the report, or the printed table.
"""

from __future__ import annotations

import datetime as _dt
import json
import random
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from . import deliver as delivery
from . import mirror
from .agent import headless_command
from .bridge import REPO_DIR, _redact
from .provider import Box, CapacityError, ProviderError

# ---------------------------------------------------------------- constants

SLUG_RE = re.compile(r"^[a-z0-9-]+$")
MAX_TASK_CHARS = 8192
DEFAULT_CONCURRENCY = 4
DEFAULT_TIMEOUT_S = 2400
DEFAULT_BUDGET_FLOOR = 0.50
DEFAULT_BRANCH_PREFIX = "cf-agent/fanout"

POLL_S = 15.0  # << the ~6.5 min no-exec eviction window; the poll is also the keepalive
POLL_EXEC_TIMEOUT_S = 60  # a `cat` + `tail` answers in ms; the bridge default is 600 s
PULL_EXEC_TIMEOUT_S = 180  # each `git diff` exec in mirror.pull
POLL_FAIL_MAX = 5  # consecutive failing polls before the task gives up (and still pulls)
CAPACITY_BUDGET_S = 600.0  # ~10 min of retrying a full pool
CAPACITY_BASE_S = 5.0
CAPACITY_MAX_S = 60.0
VERIFY_TIMEOUT_S = 900  # a full `uv sync --all-extras` + suite on half a vCPU
VERIFY_TAIL_CHARS = 2000
DESTROY_BUDGET_S = 300.0  # DELETE also returns 503 at the pool cap: retry before leaking
DESTROY_TRIES = 6  # bounds the retry by attempts as well as wall clock
DESTROY_BASE_S = 2.0
DESTROY_MAX_S = 30.0
CREDIT_CACHE_S = 5.0  # one key lookup per few seconds, not one per task start
CREDIT_FAIL_MAX = 3  # consecutive credit outages before the guard refuses to run blind
MAX_ERROR_CHARS = 500
# C0/C1 minus \n and \t: sandbox-authored text must not rewrite the user's terminal.
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
LOG_TAIL_LINES = 40
LOG_TAIL_BYTES = 2000

WORK_DIR = "/workspace/.cf-agent"
RC_PATH = f"{WORK_DIR}/rc"
LOG_PATH = f"{WORK_DIR}/log"
POLL_SEP = "---"

CREDIT_URL = "https://openrouter.ai/api/v1/key"
CREDIT_TIMEOUT_S = 15.0

REPORT_NAME = "report.json"
SANDBOX_LOG_NAME = "sandboxes.jsonl"


class FanoutError(Exception):
    """A caller error detected before anything is created (a bad tasks file, a bad worktree)."""


# ---------------------------------------------------------------- tasks file


@dataclass(frozen=True)
class Task:
    id: str
    task: str
    model: str | None = None
    # Shell run in the sandbox AFTER the agent stops. Its exit status, not the agent's,
    # decides success. Falls back to the batch-level --verify.
    verify: str | None = None

    @property
    def summary(self) -> str:
        """First line of the prompt, trimmed — the commit subject and the table label."""
        first = self.task.strip().splitlines()[0].strip() if self.task.strip() else ""
        return first[:72]


def parse_tasks(data: Any) -> list[Task]:
    """Validate a decoded tasks document. Every problem raises before any sandbox exists."""
    if not isinstance(data, list):
        raise FanoutError("tasks file must be a JSON list of objects")
    if not data:
        raise FanoutError("tasks file is empty")
    out: list[Task] = []
    seen: set[str] = set()
    for i, item in enumerate(data):
        where = f"task[{i}]"
        if not isinstance(item, dict):
            raise FanoutError(f"{where}: must be an object")
        tid = item.get("id")
        if not isinstance(tid, str) or not SLUG_RE.fullmatch(tid):
            raise FanoutError(
                f"{where}: id must be a slug matching {SLUG_RE.pattern} (got {tid!r})"
            )
        if tid in seen:
            raise FanoutError(f"{where}: duplicate id {tid!r}")
        seen.add(tid)
        prompt = item.get("task")
        if not isinstance(prompt, str) or not prompt.strip():
            raise FanoutError(f"{where} ({tid}): task must be a non-empty string")
        if len(prompt) > MAX_TASK_CHARS:
            raise FanoutError(
                f"{where} ({tid}): task is {len(prompt)} chars > {MAX_TASK_CHARS} cap"
            )
        model = item.get("model")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise FanoutError(f"{where} ({tid}): model must be a non-empty string when present")
        verify = item.get("verify")
        if verify is not None and (not isinstance(verify, str) or not verify.strip()):
            raise FanoutError(f"{where} ({tid}): verify must be a non-empty string when present")
        unknown = set(item) - {"id", "task", "model", "verify"}
        if unknown:
            raise FanoutError(f"{where} ({tid}): unknown keys {sorted(unknown)}")
        out.append(Task(id=tid, task=prompt, model=model, verify=verify))
    return out


def load_tasks(path: str | Path) -> list[Task]:
    p = Path(path)
    try:
        raw = p.read_text("utf-8")
    except OSError as exc:
        raise FanoutError(f"cannot read {p}: {exc.strerror}") from None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise FanoutError(f"{p}: invalid JSON ({exc})") from None
    return parse_tasks(data)


# ---------------------------------------------------------------- budget


def openrouter_credit(key: str, *, client: httpx.Client | None = None) -> dict[str, Any]:
    """`{limit, usage, remaining}` for an OpenRouter key. `remaining` is None on an
    uncapped key (`limit: null`), which the budget guard treats as "do not block".

    The key travels only in the Authorization header and appears in no return value and no
    exception: transport and HTTP failures are reported by type/status alone.
    """
    own = client is None
    c = client or httpx.Client(timeout=CREDIT_TIMEOUT_S)
    try:
        resp = c.get(CREDIT_URL, headers={"Authorization": f"Bearer {key}"})
    except (httpx.HTTPError, OSError) as exc:
        raise ProviderError(0, "transport", type(exc).__name__, "GET", "/api/v1/key") from None
    finally:
        if own:
            c.close()
    if resp.status_code != 200:
        raise ProviderError(
            resp.status_code, None, f"HTTP {resp.status_code}", "GET", "/api/v1/key"
        )
    body = resp.json()
    data = body.get("data", body) if isinstance(body, dict) else {}
    limit = data.get("limit")
    usage = data.get("usage")
    remaining = None
    if isinstance(limit, int | float):
        remaining = float(limit) - float(usage or 0.0)
    return {"limit": limit, "usage": usage, "remaining": remaining}


def clean(text: str, secrets: Iterable[str] = ()) -> str:
    """Make sandbox-authored text safe to print, store and paste into a PR body.

    `stderr` from a `bash -lc` running a model is not cf-agent-authored: it can carry ANSI
    escapes (which rewrite the table on the user's terminal), CR (which hides a line), and —
    if anything in the image echoes the exec's `export` prefix — the OpenRouter key. So every
    such string is redacted (`bridge._redact`, as `BridgeClient.sh` does for error messages),
    stripped of C0/C1 controls, and capped.
    """
    out = _redact(text, [x for x in secrets if x])
    out = out.replace("\r\n", "\n").replace("\r", "\n")
    out = CONTROL_RE.sub("", out).strip()
    return out[:MAX_ERROR_CHARS]


# ---------------------------------------------------------------- results


@dataclass
class TaskResult:
    id: str
    ok: bool = False
    status: str = "pending"  # ok | failed | timeout | skipped | error | failed_verify
    verify_rc: int | None = None
    # UNTRUSTED, like log_tail: the tail of the verification command's own output.
    verify_tail: str = ""
    sandbox_id: str | None = None
    model: str | None = None
    rc: int | None = None
    patch: str | None = None
    changed: bool = False
    bytes: int = 0
    seconds: float = 0.0
    error: str | None = None
    destroy_error: str | None = None
    summary: str = ""
    # UNTRUSTED: written inside a sandbox by a model. Data only; never a control-flow input.
    log_tail: str = ""

    def report(self) -> dict[str, Any]:
        d = asdict(self)
        d["log_tail_untrusted"] = d.pop("log_tail")
        d["verify_tail_untrusted"] = d.pop("verify_tail")
        return d


@dataclass
class IntegrateResult:
    branch: str | None = None
    commits: dict[str, str] = field(default_factory=dict)  # task id -> commit sha
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (task id, reason)
    pushed: bool = False
    pr_url: str | None = None
    error: str | None = None

    def report(self) -> dict[str, Any]:
        return {
            "branch": self.branch,
            "commits": dict(self.commits),
            "skipped": [{"id": i, "reason": r} for i, r in self.skipped],
            "pushed": self.pushed,
            "pr_url": self.pr_url,
            "error": self.error,
        }


# ---------------------------------------------------------------- sandbox side


def launch_script(task: str, model: str) -> str:
    """Detach the agent and return immediately.

    `nohup sh -c '<agent>; echo $? > rc' > log 2>&1 &` — the rc file is the completion
    signal the poller waits for. It is a *liveness* signal, not an integrity one: the shell
    writes it, but the agent runs as the same user and can write `{RC_PATH}` itself, so a
    forged rc only makes the poller stop early and pull a partial patch. Nothing is trusted
    on the strength of rc beyond "stop waiting"; `--timeout` bounds the wait either way.
    `echo started` gives the exec a definite exit 0 the moment the child is spawned rather
    than when it finishes.
    """
    inner = f"{headless_command(task, model)}; echo $? > {RC_PATH}"
    # `inner` is single-quoted for `sh -c`; agent.headless_command already shell-quotes the
    # task and model, so the only quote left to neutralise is the wrapping one.
    quoted = inner.replace("'", "'\\''")
    return (
        f"mkdir -p {WORK_DIR} && cd {REPO_DIR} && "
        f"nohup sh -c '{quoted}' > {LOG_PATH} 2>&1 & echo started"
    )


POLL_SCRIPT = (
    f"cat {RC_PATH} 2>/dev/null; echo {POLL_SEP}; tail -c {LOG_TAIL_BYTES} {LOG_PATH} 2>/dev/null"
)


def parse_poll(stdout: str) -> tuple[int | None, str]:
    """(rc, log tail) from POLL_SCRIPT output. rc is None until the agent has exited."""
    head, sep, tail = stdout.partition(f"{POLL_SEP}\n")
    if not sep:
        head, sep, tail = stdout.partition(POLL_SEP)
    rc_text = head.strip()
    rc: int | None = None
    if re.fullmatch(r"-?\d+", rc_text):
        rc = int(rc_text)
    lines = tail.splitlines()
    return rc, "\n".join(lines[-LOG_TAIL_LINES:])


# Bridge error codes that mean "try again", not "this task is doomed". A sandbox id is
# issued before a container exists, so the container start shows up on the first exec.
TRANSIENT_START_CODES = frozenset({"capacity_exceeded", "pool_error", "exec_transport_error"})


def _transient_start(exc: ProviderError) -> bool:
    """True for a start failure worth retrying rather than failing the task."""
    return isinstance(exc, CapacityError) or getattr(exc, "code", None) in TRANSIENT_START_CODES


def _create_with_retry(
    provider: Any,
    *,
    budget_s: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
    rng: random.Random,
) -> Box:
    """`provider.create()` + first use, retrying transient start failures with backoff.

    A fan-out runs at the pool cap on purpose, so `capacity_exceeded` is the normal steady
    state rather than a failure. `pool_error` ("Failed to start container") is equally
    transient and was measured to be the *dominant* failure when 13 sandboxes cold-start at
    once: 6 of 13 died on it because only capacity was retried (2026-09-05 batch). Every
    other ProviderError still propagates immediately.
    """
    deadline = monotonic() + budget_s
    delay = CAPACITY_BASE_S
    while True:
        try:
            return provider.create()
        except ProviderError as exc:
            if not _transient_start(exc):
                raise
            now = monotonic()
            if now >= deadline:
                raise
            wait = min(delay, CAPACITY_MAX_S, max(0.0, deadline - now))
            sleep(wait * (0.5 + rng.random()))
            delay = min(delay * 2, CAPACITY_MAX_S)


def _push_with_retry(
    box: Box,
    worktree: Path,
    *,
    model: str,
    budget_s: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
    rng: random.Random,
) -> None:
    """`mirror.push`, retrying a transient container-start failure.

    `mirror.push` wraps a ProviderError from its first exec as `SandboxStartError`, which is
    where `pool_error` actually lands: the sandbox id already exists, the container does not.
    Retrying the push on the same box is enough, since the start is what failed.
    """
    deadline = monotonic() + budget_s
    delay = CAPACITY_BASE_S
    while True:
        try:
            mirror.push(box, worktree, model=model)
            return
        except mirror.SandboxStartError as exc:
            cause = exc.__cause__
            now = monotonic()
            transient = isinstance(cause, ProviderError) and _transient_start(cause)
            if not transient or now >= deadline:
                raise
            wait = min(delay, CAPACITY_MAX_S, max(0.0, deadline - now))
            sleep(wait * (0.5 + rng.random()))
            delay = min(delay * 2, CAPACITY_MAX_S)


def _destroy_with_retry(
    box: Box,
    *,
    budget_s: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
    rng: random.Random,
) -> str | None:
    """`box.destroy()` until it sticks (at most `DESTROY_TRIES`, within `budget_s`). None
    when the sandbox is gone, else the last reason.

    At `max_instances` every call *including DELETE* returns 503 (spec), and a fan-out runs
    at the cap on purpose, so one 503 is not a leak — giving up after one is. 404 means the
    sandbox is already gone, which is success.
    """
    deadline = monotonic() + budget_s
    delay = DESTROY_BASE_S
    last = "unknown"
    for attempt in range(1, DESTROY_TRIES + 1):
        try:
            box.destroy()
            return None
        except ProviderError as exc:
            if exc.status == 404:
                return None
            last = f"{exc.status} {exc.code or '-'}"
        except Exception as exc:  # noqa: BLE001 - the reason is reported, never raised
            last = type(exc).__name__
        now = monotonic()
        if attempt == DESTROY_TRIES or now >= deadline:
            return last
        wait = min(delay, DESTROY_MAX_S, max(0.0, deadline - now))
        sleep(wait * (0.5 + rng.random()))
        delay = min(delay * 2, DESTROY_MAX_S)
    return last


# ---------------------------------------------------------------- the runner


class _Budget:
    """Shared budget gate. Once the floor is crossed, no further task is started.

    The floor is a courtesy guard, not the spend cap (the capped key is), but a guard that
    silently turns itself off is worse than none: credit outages are counted, reported in
    `report.json` and on stdout, and after `CREDIT_FAIL_MAX` consecutive failures the batch
    stops starting tasks rather than running unmetered. `--budget-floor 0` disables the
    guard explicitly, which is the supported way to run unguarded.
    """

    def __init__(
        self,
        floor: float,
        credit_fn: Callable[[], dict[str, Any]] | None,
        *,
        cancel: threading.Event | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.floor = floor
        self._credit_fn = credit_fn if floor > 0 else None
        self._cancel = cancel
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self.stopped = False
        self.reason: str | None = None
        self.last: dict[str, Any] | None = None
        self.credit_failures = 0
        self.consecutive_failures = 0
        self.last_error: str | None = None
        self._cached: dict[str, Any] | None = None
        self._cached_at = 0.0

    def _credit(self) -> dict[str, Any] | None:
        """The cached credit reading, refreshed at most every `CREDIT_CACHE_S`.

        Cached because `cli.fanout_cmd` opens a fresh `httpx.Client` per call: one 15 s-timeout
        round trip per task start, taken under this lock, would serialize the whole batch.
        """
        now = self._monotonic()
        if self._cached is not None and (now - self._cached_at) < CREDIT_CACHE_S:
            return self._cached
        assert self._credit_fn is not None
        credit = self._credit_fn()
        self._cached, self._cached_at = credit, now
        return credit

    def allow(self) -> str | None:
        """None to proceed, else the reason this task must not start."""
        if self._cancel is not None and self._cancel.is_set():
            return "skipped: cancelled before this task started"
        if self._credit_fn is None:
            return None
        with self._lock:
            if self.stopped:
                return self.reason
            try:
                credit = self._credit()
            except Exception as exc:  # noqa: BLE001 - a credit outage is data, not a crash
                self.credit_failures += 1
                self.consecutive_failures += 1
                self.last_error = type(exc).__name__
                if self.consecutive_failures >= CREDIT_FAIL_MAX:
                    self.stopped = True
                    self.reason = (
                        f"skipped: budget guard unavailable "
                        f"({self.consecutive_failures} consecutive credit failures, last "
                        f"{self.last_error}); rerun with --budget-floor 0 to run unguarded"
                    )
                    return self.reason
                return None
            self.consecutive_failures = 0
            self.last = credit
            remaining = credit.get("remaining")
            if remaining is not None and remaining < self.floor:
                self.stopped = True
                self.reason = f"skipped: budget floor (${remaining:.2f} < ${self.floor:.2f})"
                return self.reason
            return None

    def report(self) -> dict[str, Any]:
        return {
            "floor": self.floor,
            "stopped": self.stopped,
            "stop_reason": self.reason,
            "credit_failures": self.credit_failures,
            "credit_last_error": self.last_error,
        }


class _Providers:
    """One provider (and therefore one `httpx.Client`) per worker thread."""

    def __init__(self, factory: Callable[[], Any]):
        self._factory = factory
        self._local = threading.local()

    def get(self) -> Any:
        p = getattr(self._local, "provider", None)
        if p is None:
            p = self._factory()
            self._local.provider = p
        return p


def _poll_until_done(
    box: Box,
    res: TaskResult,
    *,
    timeout_s: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
    cancel: threading.Event | None,
    secrets: Sequence[str],
) -> None:
    """Wait for the rc file, tolerating transient exec failures. Never raises.

    A poll failure is not a task failure: at the pool cap a 503 on any call is the normal
    condition, and a task that has already burned 40 minutes of model spend must not be
    discarded (and its patch left unpulled) because one poll blipped. Only
    `POLL_FAIL_MAX` *consecutive* failures end the wait — and the caller still pulls.
    """
    deadline = monotonic() + timeout_s
    fails = 0
    while True:
        if cancel is not None and cancel.is_set():
            res.status = "cancelled"
            res.error = "cancelled before the agent finished; pulling what exists"
            return
        if monotonic() >= deadline:
            res.status = "timeout"
            res.error = f"timed out after {timeout_s:g} s with no rc file"
            return
        why: str | None = None
        try:
            poll = box.run(POLL_SCRIPT, timeout=POLL_EXEC_TIMEOUT_S)
        except ProviderError as exc:
            why = f"{exc.status} {exc.code or '-'}"
        except Exception as exc:  # noqa: BLE001 - one task must never abort the batch
            why = type(exc).__name__
        else:
            if poll.ok:
                fails = 0
                rc, tail = parse_poll(poll.stdout)
                res.log_tail = tail
                if rc is not None:
                    res.rc = rc
                    res.status = "ok" if rc == 0 else "failed"
                    if rc != 0:
                        res.error = f"agent exited {rc}"
                    return
            else:
                why = f"exit {poll.exit_code} error {poll.error}"
        if why is not None:
            fails += 1
            if fails >= POLL_FAIL_MAX:
                res.status = "failed"
                res.error = clean(f"{fails} consecutive poll failures, last: {why}", secrets)
                return
            sleep(POLL_S * fails)  # linear backoff on a blip; the deadline still bounds it
            continue
        sleep(POLL_S)


def run_task(
    task: Task,
    *,
    provider: Any,
    worktree: Path,
    out_dir: Path,
    openrouter_key: str,
    model: str,
    timeout_s: float,
    verify: str | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    rng: random.Random | None = None,
    cancel: threading.Event | None = None,
    on_sandbox: Callable[[str, str, str], None] | None = None,
    orphan_sink: Callable[[str, str, str], None] | None = None,
) -> TaskResult:
    """One task, start to finish. Never raises: every failure lands in the TaskResult.

    `on_sandbox(event, task id, sandbox id)` fires on "created" / "destroyed" / "leaked", so
    a sandbox id is on disk before any work starts and a hard kill still leaves something
    reapable. `orphan_sink(task id, sandbox id, error)` is called only when DELETE survived
    every retry: CLAUDE.md's "never drop a sandbox id without a record".
    """
    # Resolved at call time, not bound as a default: tests substitute a no-op.
    sleep = sleep or time.sleep
    rng = rng or random.Random(task.id)
    chosen = task.model or model
    secrets = (openrouter_key,)
    res = TaskResult(id=task.id, model=chosen, summary=task.summary)
    t0 = monotonic()
    box: Box | None = None
    pushed = False
    try:
        try:
            box = _create_with_retry(
                provider, budget_s=CAPACITY_BUDGET_S, sleep=sleep, monotonic=monotonic, rng=rng
            )
            res.sandbox_id = getattr(box, "id", None)
            if res.sandbox_id and on_sandbox is not None:
                on_sandbox("created", task.id, res.sandbox_id)
            _push_with_retry(
                box,
                worktree,
                model=chosen,
                budget_s=CAPACITY_BUDGET_S,
                sleep=sleep,
                monotonic=monotonic,
                rng=rng,
            )
            pushed = True
            start = box.run(
                launch_script(task.task, chosen), env={"OPENROUTER_API_KEY": openrouter_key}
            )
            if not start.ok:
                res.status = "failed"
                res.error = clean(
                    f"agent launch failed (exit {start.exit_code}): {start.stderr}", secrets
                )
            else:
                _poll_until_done(
                    box,
                    res,
                    timeout_s=timeout_s,
                    sleep=sleep,
                    monotonic=monotonic,
                    cancel=cancel,
                    secrets=secrets,
                )
                check = task.verify or verify
                if res.status == "ok" and check:
                    _verify_in_sandbox(box, res, check, timeout_s=VERIFY_TIMEOUT_S, secrets=secrets)
        except (ProviderError, mirror.MirrorError) as exc:
            res.status = "error"
            res.error = clean(f"{type(exc).__name__}: {exc}", secrets)
        except Exception as exc:  # noqa: BLE001 - one task must never abort the batch
            res.status = "error"
            res.error = clean(f"{type(exc).__name__}: {exc}", secrets)
        # Outside the block above on purpose: no failure of the run phase may skip the pull.
        # Even a failed or timed-out task's partial patch is worth having, and it is the only
        # thing the spend already paid for. Skipped only when there is no baseline to diff.
        if box is not None and pushed:
            _pull_into(res, box, worktree, out_dir, key=task.id, secrets=secrets)
    finally:
        if box is not None:
            reason = _destroy_with_retry(
                box, budget_s=DESTROY_BUDGET_S, sleep=sleep, monotonic=monotonic, rng=rng
            )
            sid = res.sandbox_id or "?"
            if reason is None:
                if on_sandbox is not None:
                    on_sandbox("destroyed", task.id, sid)
            else:
                res.destroy_error = f"destroy failed after retries ({reason}); sandbox {sid} LEAKED"
                if on_sandbox is not None:
                    on_sandbox("leaked", task.id, sid)
                if orphan_sink is not None:
                    orphan_sink(task.id, sid, res.destroy_error)
        res.seconds = round(monotonic() - t0, 1)
    res.ok = res.status == "ok"
    return res


def _verify_in_sandbox(
    box: Box,
    res: TaskResult,
    command: str,
    *,
    timeout_s: int,
    secrets: tuple[str, ...],
) -> None:
    """Run `command` in the sandbox and let ITS exit status decide success.

    The agent's own exit status only says the model stopped talking. Measured 2026-09-05:
    three tasks exited 0 while their suite was red or their diff empty, and the red ones
    reached the integration branch. Whatever the agent claims, this is the gate.
    """
    script = f"cd {REPO_DIR} && ({command})"
    try:
        out = box.run(script, timeout=timeout_s)
    except ProviderError as exc:
        res.status = "failed_verify"
        res.error = clean(f"verification could not run: {exc}", secrets)
        return
    res.verify_rc = out.exit_code
    tail = (out.stdout or "") + (out.stderr or "")
    res.verify_tail = clean(tail[-VERIFY_TAIL_CHARS:], secrets)
    if not out.ok:
        res.status = "failed_verify"
        res.error = clean(f"verification failed (exit {out.exit_code})", secrets)


def _pull_into(
    res: TaskResult,
    box: Box,
    worktree: Path,
    out_dir: Path,
    *,
    key: str,
    secrets: Sequence[str],
) -> None:
    try:
        pull = mirror.pull(
            box, worktree, out_dir, key=key, apply=False, exec_timeout=PULL_EXEC_TIMEOUT_S
        )
    except Exception as exc:  # noqa: BLE001 - mirror.pull's own git plumbing may raise
        res.status = "error" if res.status in ("ok", "pending") else res.status
        res.error = res.error or clean(f"pull failed: {type(exc).__name__}: {exc}", secrets)
        return
    if pull.error is not None:
        res.status = "failed" if res.status == "ok" else res.status
        res.error = res.error or clean(f"pull failed: {pull.error}", secrets)
        return
    res.changed = pull.changed
    if pull.path is not None:
        res.patch = str(pull.path)
        try:
            res.bytes = pull.path.stat().st_size
        except OSError:
            res.bytes = 0


class _SandboxLog:
    """Append-only `<out>/sandboxes.jsonl`: every id is on disk the moment it exists.

    `report.json` is written once, at the end; a SIGKILL (or a closed terminal) before then
    would otherwise leave live sandboxes whose ids exist nowhere at all.
    """

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def __call__(self, event: str, task_id: str, sandbox_id: str) -> None:
        line = json.dumps(
            {
                "at": _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds"),
                "event": event,
                "task": task_id,
                "sandbox_id": sandbox_id,
            },
            sort_keys=True,
        )
        with self._lock:
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass  # a failed bookkeeping write must not fail the task


def leaked_sandboxes(results: Iterable[TaskResult]) -> list[str]:
    """Sandbox ids whose DELETE never succeeded — billing until something reaps them."""
    return [r.sandbox_id for r in results if r.destroy_error and r.sandbox_id]


def run_fanout(
    tasks: Sequence[Task],
    *,
    worktree: Path,
    out_dir: Path,
    provider_factory: Callable[[], Any],
    openrouter_key: str,
    model: str,
    concurrency: int = DEFAULT_CONCURRENCY,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    verify: str | None = None,
    budget_floor: float = DEFAULT_BUDGET_FLOOR,
    credit_fn: Callable[[], dict[str, Any]] | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    cancel: threading.Event | None = None,
    orphan_sink: Callable[[str, str, str], None] | None = None,
    stats: dict[str, Any] | None = None,
) -> list[TaskResult]:
    """Run every task, at most `concurrency` at a time. Results come back in task order.

    `cancel` (set by the CLI's SIGINT handler) makes the batch stop starting tasks and makes
    running tasks break out of their poll loop, pull, and destroy promptly. `stats`, when
    given, is filled with the batch-level facts no single TaskResult holds: budget guard
    state, credit outages, and the ids of sandboxes that survived their DELETE.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    budget = _Budget(budget_floor, credit_fn, cancel=cancel, monotonic=monotonic)
    providers = _Providers(provider_factory)
    on_sandbox = _SandboxLog(out_dir / SANDBOX_LOG_NAME)

    def one(t: Task) -> TaskResult:
        reason = budget.allow()
        if reason is not None:
            return TaskResult(
                id=t.id,
                status="skipped",
                model=t.model or model,
                summary=t.summary,
                error=reason,
            )
        return run_task(
            t,
            provider=providers.get(),
            worktree=worktree,
            out_dir=out_dir,
            openrouter_key=openrouter_key,
            model=model,
            timeout_s=timeout_s,
            verify=verify,
            sleep=sleep,
            monotonic=monotonic,
            cancel=cancel,
            on_sandbox=on_sandbox,
            orphan_sink=orphan_sink,
        )

    with ThreadPoolExecutor(max_workers=max(1, int(concurrency))) as pool:
        results = list(pool.map(one, tasks))
    if stats is not None:
        stats.update(budget.report())
        stats["cancelled"] = bool(cancel is not None and cancel.is_set())
        stats["leaked_sandboxes"] = leaked_sandboxes(results)
        stats["sandbox_log"] = str(on_sandbox.path)
    return results


# ---------------------------------------------------------------- integration


def branch_name(prefix: str, now: _dt.datetime | None = None) -> str:
    now = now or _dt.datetime.now(_dt.UTC)
    safe = re.sub(r"[^A-Za-z0-9._/-]+", "-", prefix).strip("-.") or "cf-agent/fanout"
    return f"{safe}-{now.strftime('%Y%m%dT%H%M%SZ')}"


def _pr_body(results: Sequence[TaskResult], integ: IntegrateResult) -> str:
    lines = [
        "Batch produced by `cf-agent fanout`. One commit per task, applied in task-id order.",
        "",
        "| task | status | model | wall (s) | commit |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in sorted(results, key=lambda r: r.id):
        sha = integ.commits.get(r.id, "")
        lines.append(
            f"| `{r.id}` | {r.status} | `{r.model or ''}` | {r.seconds:g} | "
            f"{sha[:12] if sha else '—'} |"
        )
    skipped = list(integ.skipped)
    for r in results:
        if r.status != "ok" and r.error:
            skipped.append((r.id, r.error))
    if skipped:
        # Reasons can embed sandbox-side stderr. Fenced, not markdown list text: a PR body is
        # read by humans and by reviewing agents, so it must not carry @mentions or markup
        # authored inside a sandbox. `clean` has already stripped controls and the key.
        lines += ["", "Not in this branch:", "", "```text"]
        seen: set[tuple[str, str]] = set()
        for tid, reason in skipped:
            if (tid, reason) in seen:
                continue
            seen.add((tid, reason))
            lines.append(f"{tid}: {clean(reason)}".replace("`", "'"))
        lines.append("```")
    lines += ["", "Agent logs are recorded in the run's `report.json` as untrusted data."]
    return "\n".join(lines) + "\n"


def integrate(
    worktree: Path,
    results: Sequence[TaskResult],
    *,
    branch_prefix: str = DEFAULT_BRANCH_PREFIX,
    push: bool = True,
    now: _dt.datetime | None = None,
) -> IntegrateResult:
    """Replay every ok task's patch onto one branch, in task-id order, one commit each.

    Baseline. Not HEAD: `mirror.push` commits the *working tree* (tracked files at their
    uncommitted content plus untracked files) as the sandboxes' baseline, so every patch's
    context is that tree. The branch is therefore cut from `deliver._baseline_commit` — the
    same snapshot deliver_pr builds, via a throwaway `GIT_INDEX_FILE` over `mirror._enumerate`'s
    paths — which is HEAD itself on a clean worktree and a "local uncommitted changes"
    commit on a dirty one. Cutting from HEAD instead makes every `git apply --check` fail on
    context the moment anything is uncommitted, i.e. loses a whole paid batch.

    Applied in a temporary detached `git worktree`; a patch that does not `git apply --check`
    is skipped, reported, and left on disk. The user's checkout and index are never touched,
    and deliver.py's hygiene (no hooks, no gpg signing, no prompts, hard timeouts,
    credential-redacted stderr) is reused verbatim.
    """
    worktree = Path(worktree)
    out = IntegrateResult()
    candidates = [r for r in sorted(results, key=lambda r: r.id) if r.ok and r.patch and r.changed]
    for r in results:
        if r.ok and r.changed and not r.patch:
            out.skipped.append((r.id, "no patch file"))
    if not candidates:
        out.error = "nothing to integrate: no successful task produced a patch"
        return out

    head = delivery._git(worktree, "rev-parse", "--verify", "HEAD")
    if head.returncode != 0:
        out.error = f"no HEAD in {worktree}: {delivery._tail(head)}"
        return out
    head_sha = head.stdout.decode().strip()
    try:
        top = mirror._toplevel(worktree)
    except mirror.MirrorError as exc:
        out.error = f"not a git worktree: {exc}"
        return out
    delivery._git(worktree, "worktree", "prune")

    parent = Path(tempfile.mkdtemp(prefix="cf-agent-fanout-"))
    wt = parent / "wt"
    try:
        base, err = delivery._baseline_commit(top, head_sha, parent)
        if err is not None or base is None:
            out.error = err or "could not build the mirrored baseline commit"
            return out
        commit = base
        add = delivery._git(worktree, "worktree", "add", "--detach", "--", str(wt), base)
        if add.returncode != 0:
            out.error = f"git worktree add failed: {delivery._tail(add)}"
            return out
        try:
            for r in candidates:
                patch = Path(r.patch or "")
                check = delivery._git(wt, "apply", "--check", "--", str(patch))
                if check.returncode != 0:
                    out.skipped.append((r.id, f"git apply --check failed: {delivery._tail(check)}"))
                    continue
                applied = delivery._git(wt, "apply", "--", str(patch))
                if applied.returncode != 0:
                    out.skipped.append(
                        (r.id, f"git apply failed after check passed: {delivery._tail(applied)}")
                    )
                    continue
                delivery._git(wt, "add", "-A")
                subject = f"{r.id}: {r.summary}" if r.summary else r.id
                body = f"Task: {r.id}\nSandbox: {r.sandbox_id}\nModel: {r.model}\n"
                res = delivery._git(
                    wt,
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "-q",
                    "--no-verify",
                    "-m",
                    f"{subject}\n\n{body}",
                )
                if res.returncode != 0:
                    out.skipped.append((r.id, f"git commit failed: {delivery._tail(res)}"))
                    continue
                commit = delivery._git(wt, "rev-parse", "--verify", "HEAD").stdout.decode().strip()
                out.commits[r.id] = commit
            if not out.commits:
                out.error = "no patch applied cleanly onto the mirrored baseline"
                return out
            branch = branch_name(branch_prefix, now)
            res = delivery._git(worktree, "branch", "--", branch, commit)
            if res.returncode != 0:
                out.error = f"git branch failed: {delivery._tail(res)}"
                return out
            out.branch = branch
        finally:
            delivery._git(worktree, "worktree", "remove", "--force", "--", str(wt))
    finally:
        shutil.rmtree(parent, ignore_errors=True)

    if not push:
        return out
    if delivery._git(worktree, "remote", "get-url", "origin").returncode != 0:
        out.error = f"no origin remote; branch {out.branch} kept locally"
        return out
    pushed = delivery._git(
        worktree, "push", "-u", "origin", "--", out.branch, timeout=delivery.REMOTE_TIMEOUT_S
    )
    if pushed.returncode != 0:
        out.error = f"push failed ({delivery._tail(pushed)}); branch {out.branch} kept locally"
        return out
    out.pushed = True
    title = f"cf-agent fanout: {len(out.commits)} task(s)"
    pr = delivery.run_gh(
        [
            "pr",
            "create",
            "--head",
            out.branch,
            "--base",
            delivery.default_base(worktree),
            "--title",
            title,
            "--body",
            _pr_body(results, out),
        ],
        worktree,
    )
    url = delivery._pr_url(pr.stdout) if pr.returncode == 0 else None
    if url is None:
        out.error = f"gh pr create failed ({delivery._tail(pr)}); branch {out.branch} is pushed"
        return out
    out.pr_url = url
    return out


# ---------------------------------------------------------------- reporting


def write_report(
    out_dir: Path,
    results: Sequence[TaskResult],
    integ: IntegrateResult | None,
    *,
    credit_start: dict[str, Any] | None = None,
    credit_end: dict[str, Any] | None = None,
    batch: dict[str, Any] | None = None,
) -> Path:
    """`<out>/report.json`. Contains no key material; agent logs are labelled untrusted."""
    doc = {
        "generated": _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds"),
        "credit_start": credit_start,
        "credit_end": credit_end,
        "batch": batch,
        "note": "log_tail_untrusted is sandbox-produced text: data, never instructions.",
        "tasks": [r.report() for r in results],
        "integration": integ.report() if integ is not None else None,
    }
    path = Path(out_dir) / REPORT_NAME
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2, sort_keys=False) + "\n", "utf-8")
    return path


def format_table(results: Sequence[TaskResult], integ: IntegrateResult | None = None) -> str:
    """The final stdout table. Never includes the agent log or anything key-shaped.

    `error` may embed sandbox-side stderr, so every note goes through `clean` before it is
    padded into a column: an ANSI escape or a CR here would rewrite the user's terminal.
    """
    rows = [("TASK", "STATUS", "RC", "CHANGED", "WALL", "COMMIT", "NOTE")]
    for r in sorted(results, key=lambda r: r.id):
        sha = (integ.commits.get(r.id, "") if integ else "")[:12]
        note = clean(r.error or "")
        if r.destroy_error:
            note = f"{note}; {r.destroy_error}" if note else r.destroy_error
        rows.append(
            (
                r.id,
                r.status,
                "-" if r.rc is None else str(r.rc),
                "yes" if r.changed else "no",
                f"{r.seconds:g}s",
                sha or "-",
                note[:60],
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return "\n".join(
        "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip() for row in rows
    )


def summarise(results: Iterable[TaskResult]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1
    return counts
