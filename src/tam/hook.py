"""Agent hooks that report session ids back to tam."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

from tam import paths, state
from tam.tmux import pane_option, set_pane_option


def _ps(pid: int, field: str) -> str:
    proc = subprocess.run(["ps", "-o", f"{field}=", "-p", str(pid)], capture_output=True, text=True)
    return proc.stdout.strip()


def find_ancestor(name: str) -> int | None:
    """Closest ancestor process whose executable name is `name`."""
    pid = os.getppid()
    for _ in range(10):
        if pid <= 1:
            return None
        if os.path.basename(_ps(pid, "comm")) == name:
            return pid
        try:
            pid = int(_ps(pid, "ppid"))
        except ValueError:
            return None
    return None


def record_session(session_id: str, by_hand: bool = False) -> None:
    """Attach the session id to the current tam pane, if there is one.

    A Claude started by hand in a pane (by_hand) is saved from the seen file the
    hook has just written (state.capture), as long as it runs there; the pane is
    left as it is, so once Claude exits it is saved as a terminal again.
    """
    pane = os.environ.get("TMUX_PANE")
    if not pane or not session_id:
        return
    if not pane_option(pane, "@tam_harness"):
        if by_hand:
            state.snapshot()
        return
    set_pane_option(pane, "@tam_session_id", session_id)
    set_pane_option(pane, "@tam_started", "1")
    set_pane_option(pane, "@tam_status", "idle")
    state.snapshot()


def claude() -> int:
    """Claude Code SessionStart hook. Reads the hook JSON on stdin."""
    try:
        data = json.load(sys.stdin)
        session_id = data.get("session_id", "")
        pid = find_ancestor("claude")
        if pid:
            seen = paths.seen_dir()
            seen.mkdir(parents=True, exist_ok=True)
            (seen / str(pid)).write_text(
                json.dumps(
                    {
                        "pid": pid,
                        "tty": _ps(pid, "tty"),
                        "cwd": data.get("cwd", ""),
                        "session_id": session_id,
                        "time": int(time.time()),
                    }
                )
            )
        record_session(session_id, by_hand=pid is not None)
    except Exception as e:  # a hook must never break the agent
        print(f"tam hook: {e}", file=sys.stderr)
    return 0


def asks_you(message: str) -> bool:
    """True if a turn's last message ends with a question to you.

    A heuristic: the last line, without markdown around it, ends with "?".
    """
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    return bool(lines) and lines[-1].rstrip("*_`)] ").endswith("?")


def claude_stop() -> int:
    """Claude Code Stop hook: status waiting if the turn ends with a question, else idle."""
    try:
        pane = os.environ.get("TMUX_PANE")
        data = json.load(sys.stdin)
        message = data.get("last_assistant_message") or ""
        if pane:
            set_pane_option(pane, "@tam_status", "waiting" if asks_you(message) else "idle")
    except Exception as e:  # a hook must never break the agent
        print(f"tam hook: {e}", file=sys.stderr)
    return 0


def session(session_id: str) -> int:
    """Generic hook for other agents: `tam hook session <id>`."""
    try:
        record_session(session_id)
    except Exception as e:
        print(f"tam hook: {e}", file=sys.stderr)
    return 0
