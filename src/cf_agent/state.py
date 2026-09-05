"""Per-worktree JSON records under `$HERDR_PLUGIN_STATE_DIR`.

Layout:
    boxes/<key>.json   one record per worktree, key = `<basename>-<sha256(realpath)[:8]>`
    boxes/<key>.lock   flock target; `update()` and `locked()` take LOCK_EX on it
    panes/<pane_id>    text file containing the key, for the `pane.closed` hook

Writes are tmp+rename so a reader never sees a torn file. Records never contain key material.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, fields, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from cf_agent.provider import ProviderError

ORPHAN_RETRY_S = 60


class StateError(Exception):
    pass


class LockTimeout(StateError):
    """`locked(key, timeout=…)` could not take the lock inside its deadline.

    Callers that must stay responsive (the MCP handlers) use it to answer "busy" instead of
    blocking for the whole of another process's teardown, which legitimately runs minutes.
    """


class Status(StrEnum):
    STARTING = "starting"
    PROVISIONING = "provisioning"
    READY = "ready"
    SELF_EXITING = "self_exiting"
    KILLED = "killed"
    PULL_FAILED = "pull_failed"
    DESTROYING = "destroying"
    ORPHAN = "orphan"


@dataclass
class Record:
    worktree: str
    status: Status
    sandbox_id: str | None = None
    session_id: str | None = None
    pane_id: str | None = None
    claim: str | None = None
    pane_pid: int | None = None
    pane_pid_start: int | None = None
    created_at: float | None = None
    last_patch: dict[str, Any] | None = None  # {path, sha256, applied}
    last_error: str | None = None
    next_retry_at: float | None = None
    # "pr" | "apply"; written by `open`. Records that predate the field were opened under
    # apply semantics, hence the default.
    deliver: str = "apply"
    # The task given at `open --task`, if any: the pane then runs OpenCode headless and
    # closes itself when the task finishes. Also becomes the branch/PR summary.
    task: str | None = None
    # Model id for this run, when `open --model` overrode the config default.
    model: str | None = None

    FIELDS = (
        "worktree",
        "sandbox_id",
        "session_id",
        "pane_id",
        "claim",
        "pane_pid",
        "pane_pid_start",
        "status",
        "created_at",
        "last_patch",
        "last_error",
        "next_retry_at",
        "deliver",
        "task",
        "model",
    )

    def __post_init__(self) -> None:
        self.status = Status(self.status)
        if self.created_at is None:
            self.created_at = time.time()

    def with_(self, **changes: Any) -> Record:
        return replace(self, **changes)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return {k: d[k] for k in self.FIELDS}

    def to_bytes(self) -> bytes:
        return (json.dumps(self.to_dict(), sort_keys=True) + "\n").encode()

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Record:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})


def key_for(worktree: str | Path) -> str:
    real = os.path.realpath(worktree)
    digest = hashlib.sha256(real.encode()).hexdigest()[:8]
    return f"{os.path.basename(real)}-{digest}"


def _segment(name: str, what: str) -> str:
    if not name or name in (".", "..") or "/" in name or "\x00" in name:
        raise StateError(f"invalid {what}: {name!r}")
    return name


class StateStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self._held: dict[str, int] = {}  # key -> fd of a lock this process holds

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> StateStore:
        env = os.environ if env is None else env
        # Herdr sets this for plugin processes; a plain shell gets Herdr's default layout.
        root = env.get("HERDR_PLUGIN_STATE_DIR") or str(
            Path.home() / ".local/state/herdr/plugins/mdpan.cf-sandbox"
        )
        return cls(root)

    # -- paths ---------------------------------------------------------------------------

    @property
    def boxes(self) -> Path:
        return self.root / "boxes"

    @property
    def panes(self) -> Path:
        return self.root / "panes"

    def record_path(self, key: str) -> Path:
        return self.boxes / f"{_segment(key, 'key')}.json"

    def lock_path(self, key: str) -> Path:
        return self.boxes / f"{_segment(key, 'key')}.lock"

    def _ensure_dirs(self) -> None:
        for d in (self.boxes, self.panes):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)

    # -- locking -------------------------------------------------------------------------

    LOCK_POLL_S = 0.05

    @contextlib.contextmanager
    def locked(self, key: str, timeout: float | None = None) -> Iterator[None]:
        """Hold LOCK_EX on boxes/<key>.lock. Re-entrant within one StateStore instance.

        `timeout=None` blocks (the CLI and pane paths own the teardown they wait for). A
        number bounds the wait: LOCK_EX|LOCK_NB is retried until the deadline and
        `LockTimeout` is raised rather than blocking indefinitely.
        """
        if key in self._held:
            yield
            return
        self._ensure_dirs()
        fd = os.open(self.lock_path(key), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if timeout is None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                self._flock_deadline(fd, key, timeout)
            self._held[key] = fd
            try:
                yield
            finally:
                del self._held[key]
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _flock_deadline(self, fd: int, key: str, timeout: float) -> None:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise LockTimeout(
                        f"another cf-agent process holds the lock for {key} (waited {timeout:g}s)"
                    ) from None
                time.sleep(self.LOCK_POLL_S)

    # -- records -------------------------------------------------------------------------

    def read(self, key: str) -> Record | None:
        try:
            raw = self.record_path(key).read_bytes()
        except FileNotFoundError:
            return None
        return Record.from_dict(json.loads(raw))

    def _write(self, key: str, rec: Record) -> None:
        path = self.record_path(key)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, rec.to_bytes())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp, path)

    def remove(self, key: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.record_path(key).unlink()

    def update(self, key: str, fn: Callable[[Record | None], Record | None]) -> Record | None:
        """Under the lock: read, apply `fn`, write tmp+rename. `fn` returning None removes."""
        with self.locked(key):
            self._ensure_dirs()
            new = fn(self.read(key))
            if new is None:
                self.remove(key)
            else:
                self._write(key, new)
            return new

    def records(self) -> list[tuple[str, Record]]:
        if not self.boxes.is_dir():
            return []
        out = []
        for p in sorted(self.boxes.glob("*.json")):
            rec = self.read(p.stem)
            if rec is not None:
                out.append((p.stem, rec))
        return out

    # -- panes/<pane_id> -----------------------------------------------------------------

    def pane_path(self, pane_id: str) -> Path:
        return self.panes / _segment(pane_id, "pane_id")

    def map_pane(self, pane_id: str, key: str) -> None:
        self._ensure_dirs()
        path = self.pane_path(pane_id)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, _segment(key, "key").encode())
        finally:
            os.close(fd)
        os.rename(tmp, path)

    def key_for_pane(self, pane_id: str) -> str | None:
        try:
            return self.pane_path(pane_id).read_text().strip() or None
        except FileNotFoundError:
            return None

    def unmap_pane(self, pane_id: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.pane_path(pane_id).unlink()

    def unmap_panes_for(self, key: str) -> None:
        if not self.panes.is_dir():
            return
        for p in self.panes.iterdir():
            with contextlib.suppress(OSError):
                if p.read_text().strip() == key:
                    p.unlink()

    # -- signal-safe killed writer ---------------------------------------------------------

    def killed_writer(self, key: str, rec: Record) -> KilledWriter:
        """Pre-render `rec` with status=killed; the returned callable is signal-handler safe."""
        self._ensure_dirs()
        path = self.record_path(key)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.killed")
        return KilledWriter(str(tmp), str(path), rec.with_(status=Status.KILLED).to_bytes())


class KilledWriter:
    """os.open + os.write + os.rename only; no locking, no logging, no allocation of note.

    Everything (paths, serialized bytes) is computed at construction time so the call site
    inside a signal handler does nothing that can block or re-enter Python-level state.
    """

    __slots__ = ("path", "payload", "tmp")

    def __init__(self, tmp: str, path: str, payload: bytes):
        self.tmp = tmp
        self.path = path
        self.payload = payload

    def __call__(self) -> None:
        try:
            fd = os.open(self.tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        except OSError:
            return
        try:
            view = memoryview(self.payload)
            while view:
                n = os.write(fd, view)
                view = view[n:]
        except OSError:
            os.close(fd)
            return
        os.close(fd)
        try:
            os.rename(self.tmp, self.path)
        except OSError:
            pass


# -- pid + /proc start-time liveness ------------------------------------------------------


def pid_start(pid: int | None, *, proc_root: str | Path = "/proc") -> int | None:
    """`/proc/<pid>/stat` field 22 (starttime, clock ticks since boot), or None if no such pid."""
    if pid is None or pid <= 0:
        return None
    try:
        raw = Path(proc_root, str(pid), "stat").read_bytes()
    except OSError:
        return None
    # comm (field 2) may contain spaces and parentheses; fields 3.. follow the last ')'.
    tail = raw[raw.rfind(b")") + 2 :].split()
    try:
        return int(tail[22 - 3])
    except (IndexError, ValueError):
        return None


def is_alive(pid: int | None, start: int | None, *, proc_root: str | Path = "/proc") -> bool:
    """True iff `pid` exists and its start time matches `start` (defeats pid reuse).

    A record without a recorded start (None) is treated as alive iff the pid exists.
    """
    if pid is None or pid <= 0:
        return False
    now = pid_start(pid, proc_root=proc_root)
    if now is None:
        return False
    return start is None or now == start


def record_is_alive(rec: Record | None, *, proc_root: str | Path = "/proc") -> bool:
    return rec is not None and is_alive(rec.pane_pid, rec.pane_pid_start, proc_root=proc_root)


# -- DELETE → remove record, else orphan ----------------------------------------------------


class _Destroyable:
    def destroy(self) -> None: ...


def finish_destroy(store: StateStore, key: str, box: _Destroyable) -> bool:
    """`box.destroy()`; on success remove the record (+ pane mapping), else mark `orphan`.

    Returns True when the record was removed. Never drops a sandbox id without a record.
    Callers hold `store.locked(key)` across the whole teardown; this re-enters that lock.
    """
    with store.locked(key):
        try:
            box.destroy()
        except ProviderError as exc:
            err = str(exc)

            def orphan(rec: Record | None) -> Record:
                if rec is None:
                    rec = Record(worktree="", status=Status.ORPHAN)
                rec.status = Status.ORPHAN
                rec.last_error = err
                rec.next_retry_at = time.time() + ORPHAN_RETRY_S
                return rec

            store.update(key, orphan)
            return False
        store.update(key, lambda _r: None)
        store.unmap_panes_for(key)
        return True
