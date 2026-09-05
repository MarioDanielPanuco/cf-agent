"""state.py: key derivation, flock'd update, pane mapping, liveness, signal-safe killed writer."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cf_agent import state
from cf_agent.provider import CapacityError, ProviderError
from cf_agent.state import Record, StateStore, Status


@pytest.fixture
def store(tmp_path: Path) -> StateStore:
    return StateStore(tmp_path / "state")


# --- key derivation ---------------------------------------------------------------------


def test_key_is_basename_and_sha256_prefix_of_realpath(tmp_path: Path):
    wt = tmp_path / "myrepo"
    wt.mkdir()
    link = tmp_path / "link"
    link.symlink_to(wt)
    real = os.path.realpath(wt)
    expected = "myrepo-" + hashlib.sha256(real.encode()).hexdigest()[:8]
    assert state.key_for(wt) == expected
    # symlinked path resolves to the same key
    assert state.key_for(link) == expected


def test_store_root_from_env(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "s"))
    s = StateStore.from_env()
    assert s.root == tmp_path / "s"


def test_store_from_env_defaults_to_herdr_layout(monkeypatch):
    """A plain shell (no Herdr env) gets Herdr's default plugin state dir."""
    monkeypatch.delenv("HERDR_PLUGIN_STATE_DIR", raising=False)
    root = StateStore.from_env().root
    assert str(root).endswith(".local/state/herdr/plugins/mdpan.cf-sandbox")


# --- record / update --------------------------------------------------------------------


def test_read_missing_returns_none(store: StateStore):
    assert store.read("k") is None


def test_update_creates_record_and_persists_all_fields(store: StateStore):
    def init(rec: Record | None) -> Record:
        assert rec is None
        return Record(worktree="/w", status=Status.PROVISIONING, claim="c1")

    out = store.update("k", init)
    assert out is not None and out.status is Status.PROVISIONING
    on_disk = json.loads((store.root / "boxes" / "k.json").read_text())
    assert on_disk["worktree"] == "/w"
    assert on_disk["status"] == "provisioning"
    assert on_disk["claim"] == "c1"
    assert set(on_disk) == set(Record.FIELDS)
    got = store.read("k")
    assert got == out


def test_update_applies_fn_to_existing(store: StateStore):
    store.update("k", lambda r: Record(worktree="/w", status=Status.PROVISIONING))

    def set_ready(rec: Record | None) -> Record:
        assert rec is not None
        rec.status = Status.READY
        rec.sandbox_id = "sb1"
        return rec

    store.update("k", set_ready)
    got = store.read("k")
    assert got is not None
    assert got.status is Status.READY and got.sandbox_id == "sb1" and got.worktree == "/w"


def test_update_returning_none_removes_record(store: StateStore):
    store.update("k", lambda r: Record(worktree="/w", status=Status.READY))
    store.update("k", lambda r: None)
    assert store.read("k") is None
    assert not (store.root / "boxes" / "k.json").exists()


def test_update_writes_no_tmp_leftovers(store: StateStore):
    store.update("k", lambda r: Record(worktree="/w", status=Status.READY))
    names = sorted(p.name for p in (store.root / "boxes").iterdir())
    assert names == ["k.json", "k.lock"]


def test_record_files_are_0600(store: StateStore):
    store.update("k", lambda r: Record(worktree="/w", status=Status.READY))
    mode = (store.root / "boxes" / "k.json").stat().st_mode & 0o777
    assert mode == 0o600


def test_update_inside_held_lock_does_not_deadlock(store: StateStore):
    store.update("k", lambda r: Record(worktree="/w", status=Status.READY))
    with store.locked("k"):
        store.update("k", lambda r: r.with_(status=Status.SELF_EXITING))
        got = store.read("k")
    assert got is not None and got.status is Status.SELF_EXITING


def test_list_records(store: StateStore):
    store.update("a", lambda r: Record(worktree="/a", status=Status.READY))
    store.update("b", lambda r: Record(worktree="/b", status=Status.ORPHAN))
    assert {k for k, _ in store.records()} == {"a", "b"}


def test_status_values_match_spec():
    assert {s.value for s in Status} == {
        "starting",
        "provisioning",
        "ready",
        "self_exiting",
        "killed",
        "pull_failed",
        "destroying",
        "orphan",
    }


def test_record_roundtrip_of_nested_and_optional_fields(store: StateStore):
    rec = Record(
        worktree="/w",
        status=Status.PULL_FAILED,
        last_patch={"path": "/p/x.patch", "sha256": "ab" * 32, "applied": False},
        last_error="boom",
        next_retry_at=1234.5,
        pane_pid=42,
        pane_pid_start=99,
    )
    store.update("k", lambda r: rec)
    assert store.read("k") == rec


# --- two-process flock: no lost fields --------------------------------------------------

_WORKER = """
import sys
from cf_agent.state import StateStore, Record, Status
root, field, n = sys.argv[1], sys.argv[2], int(sys.argv[3])
s = StateStore(root)
for i in range(n):
    def fn(r, i=i):
        if r is None:
            r = Record(worktree="/w", status=Status.READY)
        setattr(r, field, f"{field}-{i}")
        return r
    s.update("k", fn)
"""


def test_two_processes_updating_concurrently_lose_nothing(store: StateStore):
    n = 150
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _WORKER, str(store.root), field, str(n)],
            env=env,
        )
        for field in ("sandbox_id", "session_id")
    ]
    for p in procs:
        assert p.wait(timeout=120) == 0
    rec = store.read("k")
    assert rec is not None
    assert rec.sandbox_id == f"sandbox_id-{n - 1}"
    assert rec.session_id == f"session_id-{n - 1}"


# --- panes/<pane_id> mapping ------------------------------------------------------------


def test_pane_mapping(store: StateStore):
    assert store.key_for_pane("p1") is None
    store.map_pane("p1", "k")
    assert (store.root / "panes" / "p1").read_text() == "k"
    assert store.key_for_pane("p1") == "k"
    store.unmap_pane("p1")
    assert store.key_for_pane("p1") is None
    store.unmap_pane("p1")  # idempotent


def test_pane_id_must_be_a_single_path_segment(store: StateStore):
    with pytest.raises(state.StateError):
        store.map_pane("../x", "k")
    with pytest.raises(state.StateError):
        store.key_for_pane("a/b")


# --- pid + start-time liveness ----------------------------------------------------------


def test_pid_start_reads_proc_stat_field_22(tmp_path: Path):
    proc = tmp_path / "proc"
    (proc / "123").mkdir(parents=True)
    # comm contains spaces and parens; field 22 counted after the last ')'
    # fields 3..21: state + 18 numeric fields; field 22 = starttime
    fields = ["S"] + [str(i) for i in range(4, 22)] + ["777777"] + ["9"] * 10
    (proc / "123" / "stat").write_text("123 (my (weird) name) " + " ".join(fields) + "\n")
    assert state.pid_start(123, proc_root=proc) == 777777
    assert state.pid_start(124, proc_root=proc) is None


def test_own_pid_is_alive_with_real_proc():
    start = state.pid_start(os.getpid())
    assert isinstance(start, int) and start > 0
    assert state.is_alive(os.getpid(), start)
    assert not state.is_alive(os.getpid(), start + 1)


def test_dead_pid_is_not_alive():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    start = state.pid_start(p.pid)
    p.wait()
    assert not state.is_alive(p.pid, start)


def test_is_alive_with_none_pid():
    assert not state.is_alive(None, None)


# --- signal-safe killed writer ----------------------------------------------------------


def test_killed_writer_uses_only_open_write_rename(store: StateStore, monkeypatch):
    rec = Record(worktree="/w", status=Status.READY, sandbox_id="sb", claim="c")
    store.update("k", lambda r: rec)
    writer = store.killed_writer("k", rec)

    # Block everything but the allowed primitives while the handler body runs.
    import fcntl
    import json as _json

    def forbid(*a, **k):
        raise AssertionError("forbidden call inside signal handler")

    monkeypatch.setattr(fcntl, "flock", forbid)
    monkeypatch.setattr(_json, "dumps", forbid)
    monkeypatch.setattr(os, "fsync", forbid)
    monkeypatch.setattr("builtins.open", forbid)

    writer()
    writer()  # idempotent

    on_disk = json.loads((store.root / "boxes" / "k.json").read_text())
    assert on_disk["status"] == "killed"
    assert on_disk["sandbox_id"] == "sb"
    assert on_disk["claim"] == "c"
    names = sorted(p.name for p in (store.root / "boxes").iterdir())
    assert names == ["k.json", "k.lock"]


def test_killed_writer_works_before_any_record_exists(store: StateStore):
    writer = store.killed_writer("k", Record(worktree="/w", status=Status.STARTING))
    writer()
    got = store.read("k")
    assert got is not None and got.status is Status.KILLED and got.worktree == "/w"


# --- destroy-or-orphan helper -----------------------------------------------------------


class _Box:
    id = "sb"

    def __init__(self, exc: Exception | None = None):
        self.exc = exc
        self.calls = 0

    def destroy(self) -> None:
        self.calls += 1
        if self.exc:
            raise self.exc


def test_finish_destroy_removes_record_on_success(store: StateStore):
    store.update("k", lambda r: Record(worktree="/w", status=Status.SELF_EXITING))
    store.map_pane("p1", "k")
    box = _Box()
    assert state.finish_destroy(store, "k", box) is True
    assert store.read("k") is None
    assert store.key_for_pane("p1") is None


def test_finish_destroy_marks_orphan_on_503(store: StateStore, monkeypatch):
    monkeypatch.setattr(state.time, "time", lambda: 1000.0)
    store.update("k", lambda r: Record(worktree="/w", status=Status.SELF_EXITING))
    box = _Box(CapacityError(503, "capacity_exceeded", "full", "DELETE", "/v1/sandbox/sb"))
    assert state.finish_destroy(store, "k", box) is False
    rec = store.read("k")
    assert rec is not None
    assert rec.status is Status.ORPHAN
    assert rec.next_retry_at == 1060.0
    assert rec.last_error == "DELETE /v1/sandbox/sb -> 503 capacity_exceeded: full"


def test_finish_destroy_marks_orphan_on_500(store: StateStore):
    store.update("k", lambda r: Record(worktree="/w", status=Status.KILLED))
    box = _Box(ProviderError(500, None, "boom", "DELETE", "/v1/sandbox/sb"))
    assert state.finish_destroy(store, "k", box) is False
    assert store.read("k").status is Status.ORPHAN


# ---------------------------------------------------------------- bounded lock acquisition


def test_locked_with_timeout_raises_lock_timeout_when_held_elsewhere(tmp_path):
    import multiprocessing as mp

    from cf_agent.state import LockTimeout

    store = StateStore(tmp_path / "state")
    key = "k-1"
    started, release = mp.Event(), mp.Event()

    def holder(root: str) -> None:
        s = StateStore(root)
        with s.locked(key):
            started.set()
            release.wait(30)

    proc = mp.get_context("fork").Process(target=holder, args=(str(store.root),))
    proc.start()
    try:
        assert started.wait(10)
        t0 = time.monotonic()
        with pytest.raises(LockTimeout) as exc, store.locked(key, timeout=0.2):
            pass
        assert time.monotonic() - t0 < 5
        assert key in str(exc.value)
    finally:
        release.set()
        proc.join(10)


def test_locked_with_timeout_succeeds_when_free(tmp_path):
    store = StateStore(tmp_path / "state")
    with store.locked("k-1", timeout=1.0):
        pass
    with store.locked("k-1", timeout=1.0):  # released, so a second take works
        pass
