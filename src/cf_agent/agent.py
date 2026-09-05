"""Agent-specific strings (OpenCode). The only place these literals live."""

import shlex

# The bridge PTY shell has no controlling terminal ("no job control"), so the kernel has no
# foreground process group to send SIGWINCH to and a TUI never learns about resizes (live
# finding, 2026-09-05: OpenCode stayed at its launch size after the pane grew). `TTY_WRAPPER`
# makes the agent a session leader that owns the pty, then execs it. Uploaded by mirror.push
# to TTY_WRAPPER_PATH (under /workspace/.cf-agent, which is git-excluded in the baseline).
TTY_WRAPPER_PATH = "/workspace/.cf-agent/tty.py"
TTY_WRAPPER = """\
import fcntl, os, sys, termios
try:
    os.setsid()
except OSError:
    pass
try:
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    os.tcsetpgrp(0, os.getpgrp())
except OSError as e:
    print(f"cf-agent tty wrapper: {e}", file=sys.stderr)
os.execvp(sys.argv[1], sys.argv[1:])
"""

_WRAP = f"python3 {TTY_WRAPPER_PATH}"
AGENT_LAUNCH = f"clear && {_WRAP} opencode; exit\n"  # `; exit` ends the remote shell on quit
AGENT_RECONNECT = f"clear && {_WRAP} opencode -c; exit\n"  # `-c` unverified on 1.18.29


def headless_command(task: str, model: str) -> str:
    """The bare OpenCode headless invocation: no `clear &&`, no trailing `; exit`, no newline.

    One string, two callers. `run_launch` wraps it for a PTY pane (which needs the clear and
    the shell-ending `; exit`); `fanout.py` embeds it in a detached `nohup sh -c '...'`, where
    both of those would be wrong — there is no terminal to clear, and the shell must not exit
    before the wrapper has written `$?` to the rc file the poller watches.
    """
    return f"{_WRAP} opencode run --model {shlex.quote(model)} --auto {shlex.quote(task)}"


def run_launch(task: str, model: str) -> str:
    """Headless launch line: OpenCode runs the task, prints to the pane, and exits.

    The trailing `; exit` then ends the remote shell, which the pane classifies as
    REMOTE_EXIT and turns into pull -> deliver -> destroy. Nobody has to type `/exit`,
    so a task-mode pane closes itself when the work is done.
    """
    return f"clear && {headless_command(task, model)}; exit\n"


AGENT_CONFIG_FILE = "opencode.json"
HERDR_AGENT = "opencode"
