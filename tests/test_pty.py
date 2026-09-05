"""Unit tests for cf_agent.pty (no network: queue-backed FakePtyConn + pty.openpty pair)."""

from __future__ import annotations

import os
import pty as _pty
import queue
import select
import signal
import threading
import time

import pytest

from cf_agent.pty import ExitReason, run_pty


class FakePtyConn:
    """Queue-backed PtyConn. recv() blocks on the queue; None ends the stream."""

    def __init__(self) -> None:
        self._q: queue.Queue[bytes | None] = queue.Queue()
        self.close_code: int | None = None
        self.last_error: str | None = None
        self.sent: list[bytes] = []
        self.resizes: list[tuple[int, int]] = []
        self.closed = threading.Event()
        self._lock = threading.Lock()

    # --- test-side driver ---
    def push(self, frame: bytes | None) -> None:
        self._q.put(frame)

    def end(self, code: int, *, last_error: str | None = None) -> None:
        self.close_code = code
        if last_error is not None:
            self.last_error = last_error
        self._q.put(None)

    # --- PtyConn protocol ---
    def send(self, data: bytes) -> None:
        with self._lock:
            self.sent.append(data)

    def resize(self, cols: int, rows: int) -> None:
        with self._lock:
            self.resizes.append((cols, rows))

    def recv(self) -> bytes | None:
        return self._q.get()

    def close(self) -> None:
        self.closed.set()
        if self.close_code is None:
            self.close_code = 1000
        self._q.put(None)


class Term:
    """A pty pair; the slave plays the pane's stdin/stdout, the master is the test harness."""

    def __init__(self, cols: int = 80, rows: int = 24) -> None:
        self.master, self.slave = _pty.openpty()
        self.set_size(cols, rows)

    def set_size(self, cols: int, rows: int) -> None:
        import fcntl
        import struct
        import termios

        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def type(self, data: bytes) -> None:
        os.write(self.master, data)

    def drain(self, timeout: float = 0.5) -> bytes:
        out = b""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            r, _, _ = select.select([self.master], [], [], left)
            if not r:
                break
            try:
                chunk = os.read(self.master, 65536)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        return out

    def close(self) -> None:
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass


@pytest.fixture
def term():
    t = Term()
    yield t
    t.close()


def wait_for(pred, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.005)


def run(conn, term, *, on_ready=None, keepalive_s=3600, driver=None):
    """Run run_pty on the test thread with `driver` (a thread) steering the fake conn."""
    ready_calls: list[int] = []

    def _on_ready():
        ready_calls.append(1)
        if on_ready:
            on_ready()

    t = None
    if driver:
        t = threading.Thread(target=driver, daemon=True)
        t.start()
    reason = run_pty(
        conn, on_ready=_on_ready, keepalive_s=keepalive_s, stdin_fd=term.slave, stdout_fd=term.slave
    )
    if t:
        t.join(timeout=2)
    return reason, ready_calls


def test_remote_exit_routes_binary_to_stdout_and_ready_is_silent(term):
    conn = FakePtyConn()

    def driver():
        conn.push(b"")  # ready
        wait_for(lambda: conn.resizes)  # initial resize after ready
        conn.push(b"hello\r\n")
        conn.push(b"world")
        time.sleep(0.05)
        conn.end(1011)

    reason, ready_calls = run(conn, term, driver=driver)
    assert reason is ExitReason.REMOTE_EXIT
    assert ready_calls == [1]
    out = term.drain()
    assert b"hello\r\nworld" in out
    # the ready frame itself produced nothing before the binary payload
    assert out.startswith(b"hello")
    # finally: alt-screen off + cursor on emitted
    assert out.endswith(b"\x1b[?1049l\x1b[?25h")
    # initial resize used the pty's current size
    assert conn.resizes[0] == (80, 24)


def test_on_ready_runs_before_initial_resize(term):
    conn = FakePtyConn()
    order: list[str] = []
    orig_resize = conn.resize

    def resize(c, r):
        order.append("resize")
        orig_resize(c, r)

    conn.resize = resize  # type: ignore[method-assign]

    def driver():
        conn.push(b"")
        wait_for(lambda: conn.resizes)
        conn.end(1011)

    run(conn, term, on_ready=lambda: order.append("ready"), driver=driver)
    assert order[:2] == ["ready", "resize"]


def test_stdin_bytes_forwarded_and_eof_returns_stdin_eof(term):
    conn = FakePtyConn()

    def driver():
        conn.push(b"")
        wait_for(lambda: conn.resizes)
        term.type(b"ls\r")
        wait_for(lambda: b"ls\r" in b"".join(conn.sent))
        os.close(term.master)  # hang-up: slave read returns EOF / EIO
        term.master = -1

    reason, _ = run(conn, term, driver=driver)
    assert reason is ExitReason.STDIN_EOF
    assert b"ls\r" in b"".join(conn.sent)


def test_sigwinch_sends_resize_with_new_size(term):
    conn = FakePtyConn()

    def driver():
        conn.push(b"")
        wait_for(lambda: conn.resizes)
        term.set_size(120, 40)
        os.kill(os.getpid(), signal.SIGWINCH)
        wait_for(lambda: (120, 40) in conn.resizes)
        conn.end(1011)

    reason, _ = run(conn, term, driver=driver)
    assert reason is ExitReason.REMOTE_EXIT
    assert (120, 40) in conn.resizes


def test_keepalive_resizes_with_current_size(term):
    conn = FakePtyConn()

    def driver():
        conn.push(b"")
        wait_for(lambda: len(conn.resizes) >= 3)
        conn.end(1011)

    reason, _ = run(conn, term, keepalive_s=0.02, driver=driver)
    assert reason is ExitReason.REMOTE_EXIT
    assert len(conn.resizes) >= 3
    assert all(r == (80, 24) for r in conn.resizes)


@pytest.mark.parametrize("code", [1006, 1000, 1001, None])
def test_non_1011_close_is_lost_link(term, code):
    conn = FakePtyConn()

    def driver():
        conn.push(b"")
        wait_for(lambda: conn.resizes)
        conn.end(code, last_error="bad control input")

    reason, _ = run(conn, term, driver=driver)
    assert reason is ExitReason.LOST_LINK
    assert conn.last_error == "bad control input"


def test_close_before_ready_is_lost_link_and_on_ready_not_called(term):
    conn = FakePtyConn()

    def driver():
        conn.end(1006)

    reason, ready_calls = run(conn, term, driver=driver)
    assert reason is ExitReason.LOST_LINK
    assert ready_calls == []
    assert conn.resizes == []


def test_1011_close_after_error_frame_is_lost_link(term):
    """Spec: 'error TEXT then close' is LOST_LINK regardless of close code."""
    conn = FakePtyConn()

    def driver():
        conn.push(b"")
        wait_for(lambda: conn.resizes)
        conn.end(1011, last_error="session crashed")

    reason, _ = run(conn, term, driver=driver)
    assert reason is ExitReason.LOST_LINK
    assert conn.last_error == "session crashed"  # left on conn for the banner / record


def test_1011_close_without_error_frame_is_remote_exit(term):
    conn = FakePtyConn()

    def driver():
        conn.push(b"")
        wait_for(lambda: conn.resizes)
        conn.end(1011)

    reason, _ = run(conn, term, driver=driver)
    assert reason is ExitReason.REMOTE_EXIT
    assert conn.last_error is None


def test_on_ready_raising_is_classified_by_reader_not_propagated(term):
    conn = FakePtyConn()

    def boom():
        raise OSError("socket is dead")

    def driver():
        conn.push(b"")
        wait_for(lambda: conn.resizes)  # resize still attempted after on_ready failed
        conn.end(1006)

    reason, ready_calls = run(conn, term, on_ready=boom, driver=driver)
    assert reason is ExitReason.LOST_LINK
    assert ready_calls == [1]


def test_blocked_send_does_not_delay_stdin_eof(term):
    conn = FakePtyConn()
    release = threading.Event()
    entered = threading.Event()

    def blocking_send(data: bytes) -> None:
        entered.set()
        release.wait()  # simulates TCP backpressure on the uplink

    conn.send = blocking_send  # type: ignore[method-assign]
    t0: list[float] = []

    def driver():
        conn.push(b"")
        wait_for(lambda: conn.resizes)
        term.type(b"x")
        entered.wait(2)
        assert entered.is_set()
        t0.append(time.monotonic())
        os.close(term.master)  # hang-up while send is stuck
        term.master = -1

    try:
        reason, _ = run(conn, term, driver=driver)
        elapsed = time.monotonic() - t0[0]
    finally:
        release.set()
    assert reason is ExitReason.STDIN_EOF
    assert elapsed < 0.5, elapsed


def test_full_stdout_does_not_stall_stdin_forwarding(term):
    """Pane stdout writes are non-blocking: an undrained pty must not freeze the loop."""
    conn = FakePtyConn()
    big = b"z" * (4 << 20)  # far beyond the pty master's buffer

    def driver():
        conn.push(b"")
        wait_for(lambda: conn.resizes)
        conn.push(big)
        time.sleep(0.1)  # let the loop hit the full pty
        term.type(b"ls\r")
        wait_for(lambda: b"ls\r" in b"".join(conn.sent), timeout=1.0)
        # now drain the pane output until everything arrived
        got = 0
        while got < len(big):
            chunk = term.drain(0.5)
            if not chunk:
                break
            got += len(chunk)
        assert got >= len(big)
        conn.end(1011)

    reason, _ = run(conn, term, driver=driver)
    assert reason is ExitReason.REMOTE_EXIT
    assert b"ls\r" in b"".join(conn.sent)


# --- dead-PTY probe (live finding: shell exit does not close the socket) -----------------


def _dead_pty_driver(conn, *, close_code: int | None, error: str):
    """After ready: emit the error frame (stored + empty wake frame); on the probe, close."""

    def driver():
        conn.push(b"")
        wait_for(lambda: conn.resizes)
        conn.last_error = error
        conn.push(b"")  # the bridge's empty wake frame for an error TEXT
        if close_code is not None:
            wait_for(lambda: b"\r" in conn.sent)
            conn.end(close_code)

    return driver


def test_dead_pty_error_probe_then_1011_is_remote_exit(term):
    conn = FakePtyConn()
    driver = _dead_pty_driver(conn, close_code=1011, error="Invalid control message")
    reason, _ = run(conn, term, driver=driver)
    assert reason is ExitReason.REMOTE_EXIT
    assert conn.sent.count(b"\r") == 1
    assert conn.last_error == "Invalid control message"
    assert b"Invalid" not in term.drain()  # never rendered


def test_dead_pty_error_without_close_by_deadline_is_lost_link(term, monkeypatch):
    import cf_agent.pty as pty_mod

    monkeypatch.setattr(pty_mod, "PROBE_DEADLINE_S", 0.3)
    conn = FakePtyConn()
    driver = _dead_pty_driver(conn, close_code=None, error="Invalid control message")
    t0 = time.monotonic()
    reason, _ = run(conn, term, driver=driver)
    elapsed = time.monotonic() - t0
    assert reason is ExitReason.LOST_LINK
    assert 0.3 <= elapsed < 2.0, elapsed
    assert conn.sent.count(b"\r") == 1
    assert conn.closed.is_set()


def test_other_error_message_then_1011_is_lost_link_and_no_probe(term):
    conn = FakePtyConn()

    def driver():
        conn.push(b"")
        wait_for(lambda: conn.resizes)
        conn.last_error = "session crashed"
        conn.push(b"")
        time.sleep(0.05)
        conn.end(1011)

    reason, _ = run(conn, term, driver=driver)
    assert reason is ExitReason.LOST_LINK
    assert b"\r" not in conn.sent


def test_probe_sent_at_most_once_per_error(term):
    conn = FakePtyConn()

    def driver():
        conn.push(b"")
        wait_for(lambda: conn.resizes)
        conn.last_error = "Invalid control message"
        for _ in range(3):  # repeated keepalives each draw the same error frame
            conn.push(b"")
        conn.push(b"x")
        wait_for(lambda: b"\r" in conn.sent)
        time.sleep(0.05)
        conn.end(1011)

    reason, _ = run(conn, term, driver=driver)
    assert reason is ExitReason.REMOTE_EXIT
    assert conn.sent.count(b"\r") == 1
