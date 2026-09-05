"""Raw-mode local TTY <-> PtyConn bridge (asyncio), keepalive, exit-reason classification.

Adapted from the verified scratchpad `e2e/ptybridge.py`, but consuming a `PtyConn` rather than
a raw WebSocket. `PtyConn.recv()` is synchronous, so it runs on a daemon thread that hands
frames to the event loop via `call_soon_threadsafe`; a daemon thread (rather than an
executor) means a stdin-EOF return is never blocked on a recv that has not yet unblocked.

Exit classification (spec, corrected by the 2026-09-05 live finding):
  stdin EOF / OSError on stdin -> STDIN_EOF (Herdr is closing us; return immediately)
  conn ends with close_code 1011 and no error frame -> REMOTE_EXIT (remote shell exited)
  conn ends with close_code 1011 after an `error` TEXT whose message contains
    "Invalid control message" -> REMOTE_EXIT (see below; the only sanctioned 1011+error case)
  anything else (incl. 1011 after any other `error` TEXT, or no close within
    PROBE_DEADLINE_S of that error) -> LOST_LINK

Live finding: when the remote shell exits the bridge does NOT close the socket. It stays open
indefinitely; the next TEXT resize (keepalive, every `keepalive_s`) is answered with TEXT
{"type":"error","message":"Invalid control message"}, and only a subsequent BINARY send makes
the server close with 1011. So on that error we enqueue one BINARY probe (b"\r", at most once
per error message) and start a PROBE_DEADLINE_S deadline: a 1011 close before the deadline is
the shell exit; no close by the deadline is a lost link.

`error` TEXT frames never reach stdout: the conn stores them in `conn.last_error` (and, once
ready, surfaces them as an empty b"" wake frame that renders nothing), which is the value
callers use for the closing banner and the state record. `conn.last_error` is left untouched
by this module.

Nothing that can block runs on the event loop: `conn.send` runs on a daemon sender thread fed
by a `queue.Queue`, and pane-stdout writes go through a non-blocking fd + `loop.add_writer`
with a pending buffer. The STDIN_EOF path therefore returns without waiting on either.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import os
import queue
import signal
import sys
import termios
import threading
import tty
from collections.abc import Callable

from cf_agent.provider import PtyConn

RESTORE_SEQ = b"\x1b[?1049l\x1b[?25h"  # alt-screen off, cursor on
DEAD_PTY_ERROR = "Invalid control message"  # bridge's reply to a resize on an exited shell
PROBE = b"\r"  # BINARY send that makes the bridge close a dead PTY with 1011
PROBE_DEADLINE_S = 10.0  # no close this long after the probe -> LOST_LINK


class ExitReason(enum.Enum):
    STDIN_EOF = "stdin_eof"
    REMOTE_EXIT = "remote_exit"
    LOST_LINK = "lost_link"


def _size(fd: int) -> tuple[int, int]:
    try:
        cols, rows = os.get_terminal_size(fd)
    except OSError:
        cols, rows = 80, 24
    return cols, rows


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def _classify_close(close_code: int | None, last_error: str | None) -> ExitReason:
    """1011 with no error frame, or 1011 after the dead-PTY error, is the shell exiting;
    an `error` TEXT with any other message before the close means the session failed,
    whatever the close code says."""
    if close_code != 1011:
        return ExitReason.LOST_LINK
    if last_error is None or DEAD_PTY_ERROR in last_error:
        return ExitReason.REMOTE_EXIT
    return ExitReason.LOST_LINK


def run_pty(
    conn: PtyConn,
    *,
    on_ready: Callable[[], None],
    keepalive_s: float = 15,
    stdin_fd: int | None = None,
    stdout_fd: int | None = None,
) -> ExitReason:
    """Bridge the local terminal to `conn` until one side ends; return why.

    `stdin_fd`/`stdout_fd` default to the process's stdin/stdout and exist for tests.
    Raw mode is entered on `stdin_fd` and restored in `finally`, alongside emitting
    `RESTORE_SEQ`; both are guarded because after SIGHUP the pty is gone (EIO).
    """
    in_fd = sys.stdin.fileno() if stdin_fd is None else stdin_fd
    out_fd = sys.stdout.fileno() if stdout_fd is None else stdout_fd

    old_attrs = None
    try:
        old_attrs = termios.tcgetattr(in_fd)
        tty.setraw(in_fd)
    except (termios.error, OSError):
        old_attrs = None

    try:
        return asyncio.run(_run(conn, on_ready, keepalive_s, in_fd, out_fd))
    finally:
        with contextlib.suppress(OSError):
            _write_all(out_fd, RESTORE_SEQ)
        if old_attrs is not None:
            with contextlib.suppress(termios.error, OSError):
                termios.tcsetattr(in_fd, termios.TCSADRAIN, old_attrs)


async def _run(
    conn: PtyConn,
    on_ready: Callable[[], None],
    keepalive_s: float,
    in_fd: int,
    out_fd: int,
) -> ExitReason:
    loop = asyncio.get_running_loop()
    frames: asyncio.Queue[bytes | None] = asyncio.Queue()
    stdin_eof = asyncio.Event()

    def reader_thread() -> None:
        while True:
            frame = None
            try:
                frame = conn.recv()
            except Exception as exc:  # noqa: BLE001 - any transport failure is link loss
                # Leave a trace for the banner/record; the close code stays None.
                with contextlib.suppress(Exception):
                    conn.close_detail = f"recv raised {type(exc).__name__}"
            try:
                loop.call_soon_threadsafe(frames.put_nowait, frame)
            except RuntimeError:  # loop already closed
                return
            if frame is None:
                return

    threading.Thread(target=reader_thread, name="pty-recv", daemon=True).start()

    # Uplink: conn.send blocks on TCP backpressure, so it lives on its own daemon thread.
    outbox: queue.Queue[bytes | None] = queue.Queue()

    def sender_thread() -> None:
        while True:
            item = outbox.get()
            if item is None:
                return
            with contextlib.suppress(Exception):  # the reader thread classifies a dead link
                conn.send(item)

    sender = threading.Thread(target=sender_thread, name="pty-send", daemon=True)
    sender.start()

    # Pane stdout: non-blocking fd + add_writer, so a stalled pty never freezes the loop.
    pending = bytearray()
    writer_armed = False

    def flush_stdout() -> None:
        nonlocal writer_armed
        while pending:
            try:
                n = os.write(out_fd, pending)
            except BlockingIOError:
                if not writer_armed:
                    loop.add_writer(out_fd, flush_stdout)
                    writer_armed = True
                return
            except OSError:  # pty gone (EIO after SIGHUP): drop output
                pending.clear()
                break
            del pending[:n]
        if writer_armed:
            loop.remove_writer(out_fd)
            writer_armed = False

    def on_stdin() -> None:
        try:
            data = os.read(in_fd, 65536)
        except BlockingIOError:  # in_fd may share the non-blocking flag with out_fd
            return
        except OSError:
            data = b""
        if not data:
            loop.remove_reader(in_fd)
            stdin_eof.set()
            return
        outbox.put(data)

    def send_resize() -> None:
        cols, rows = _size(in_fd)
        with contextlib.suppress(Exception):
            conn.resize(cols, rows)

    async def keepalive() -> None:
        while True:
            await asyncio.sleep(keepalive_s)
            send_resize()

    out_was_blocking: bool | None = None
    with contextlib.suppress(OSError):
        out_was_blocking = os.get_blocking(out_fd)
        os.set_blocking(out_fd, False)

    loop.add_reader(in_fd, on_stdin)
    winch_installed = False
    with contextlib.suppress(Exception):  # not the main thread, or no signal support
        loop.add_signal_handler(signal.SIGWINCH, send_resize)
        winch_installed = True

    ready = False
    keepalive_task: asyncio.Task[None] | None = None
    probe_deadline: asyncio.Task[None] | None = None
    probed_error: str | None = None  # the error message the probe was sent for (at most once)
    reason: ExitReason
    try:
        while True:
            get = asyncio.ensure_future(frames.get())
            eof = asyncio.ensure_future(stdin_eof.wait())
            waiting: set[asyncio.Future[object]] = {get, eof}
            if probe_deadline is not None:
                waiting.add(probe_deadline)
            done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            if eof in done:
                get.cancel()
                reason = ExitReason.STDIN_EOF
                break
            eof.cancel()
            if probe_deadline is not None and probe_deadline in done and get not in done:
                # The dead-PTY probe drew no close: the socket is up but nothing answers.
                get.cancel()
                reason = ExitReason.LOST_LINK
                break
            frame = get.result()
            if frame is None:
                reason = _classify_close(conn.close_code, conn.last_error)
                break
            err = conn.last_error
            if err is not None and DEAD_PTY_ERROR in err and err != probed_error:
                # Shell exit is not signalled by a close; only a BINARY send to the dead PTY
                # makes the bridge close with 1011. Probe once and bound the wait.
                probed_error = err
                outbox.put(PROBE)
                if probe_deadline is not None:
                    probe_deadline.cancel()
                probe_deadline = asyncio.ensure_future(asyncio.sleep(PROBE_DEADLINE_S))
            if not ready and frame == b"":
                ready = True
                with contextlib.suppress(Exception):  # dead socket: reader thread classifies
                    on_ready()
                send_resize()
                keepalive_task = asyncio.ensure_future(keepalive())
                continue
            if frame:
                pending.extend(frame)
                flush_stdout()
    finally:
        if keepalive_task is not None:
            keepalive_task.cancel()
        if probe_deadline is not None:
            probe_deadline.cancel()
        with contextlib.suppress(Exception):
            loop.remove_reader(in_fd)
        if writer_armed:
            with contextlib.suppress(Exception):
                loop.remove_writer(out_fd)
        if out_was_blocking is not None:
            with contextlib.suppress(OSError):
                os.set_blocking(out_fd, out_was_blocking)
        outbox.put(None)  # unblock the sender thread (it is daemon; a stuck send cannot hang us)
        if winch_installed:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(signal.SIGWINCH)

    if reason is ExitReason.STDIN_EOF:
        # Do nothing else that could block: close on a daemon thread and return now.
        threading.Thread(target=conn.close, name="pty-close", daemon=True).start()
    else:
        with contextlib.suppress(Exception):
            conn.close()
        sender.join(timeout=1.0)  # close() unblocks a stalled send; daemon otherwise
    return reason
