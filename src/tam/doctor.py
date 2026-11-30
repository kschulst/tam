"""`tam doctor`: check that tam is set up, and suggest how to fix what is not.

Each check returns Results. A Result that is not ok has a fix: what to do, and
optionally an action, which `tam doctor --fix` runs after asking. The checks
only read; nothing changes without --fix.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from tam import paths

# every(N) in --bind, which the sidebar uses to refresh, came in fzf 0.73.0.
MIN_FZF = (0, 73, 0)

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"
MARK = {OK: "✓", WARN: "!", FAIL: "✗", INFO: "·"}


@dataclass
class Result:
    level: str
    text: str
    fix: str = ""
    action: Callable[[], object] | None = None


def _run(*cmd: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 127, "", str(e))


def _version(text: str) -> tuple[int, ...] | None:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
    return tuple(int(g or 0) for g in m.groups()) if m else None


def _dotted(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


def _home(path: Path | str) -> str:
    return str(path).replace(str(Path.home()), "~", 1)


# Programs


def check_tam() -> list[Result]:
    exe = paths.tam_executable()
    out = [Result(INFO, f"tam {paths.tam_version()}  {_home(exe)}")]
    on_path = shutil.which("tam")
    if not on_path:
        out.append(
            Result(
                FAIL,
                "tam is not on PATH; tmux.conf and the agent hooks call it by name",
                "add the directory with tam to PATH in your shell's profile",
            )
        )
    elif os.path.realpath(on_path) != os.path.realpath(exe):
        out.append(Result(INFO, f"tam on PATH is another one: {_home(on_path)}"))
    return out


def check_tmux() -> list[Result]:
    from tam.setup import MIN_TMUX

    if not shutil.which("tmux"):
        return [
            Result(FAIL, "tmux is not installed", "brew install tmux", _brew("install", "tmux"))
        ]
    version = _version(_run("tmux", "-V").stdout)
    if version and version[:2] < MIN_TMUX:
        need = _dotted(MIN_TMUX)
        return [
            Result(
                FAIL,
                f"tmux {_dotted(version[:2])} is too old; tam needs {need} or newer",
                "brew upgrade tmux",
                _brew("upgrade", "tmux"),
            )
        ]
    return [Result(OK, f"tmux {_dotted(version[:2]) if version else '?'}")]


def check_fzf() -> list[Result]:
    found = shutil.which("fzf")
    if not found:
        return [Result(FAIL, "fzf is not installed", "brew install fzf", _brew("install", "fzf"))]
    version = _version(_run(found, "--version").stdout)
    if version is None or version < MIN_FZF:
        shown = _dotted(version) if version else "of unknown version"
        fix = "brew upgrade fzf"
        prefix = _brew_prefix()
        if prefix and not found.startswith(prefix):
            fix += f", and put {prefix}/bin before {_home(os.path.dirname(found))} in PATH"
        return [
            Result(
                FAIL,
                f"fzf {shown} ({_home(found)}) is too old for the sidebar;"
                f" tam needs {_dotted(MIN_FZF)} or newer",
                fix,
                _brew("upgrade", "fzf"),
            )
        ]
    return [Result(OK, f"fzf {_dotted(version)}")]


def _brew_prefix() -> str:
    brew = shutil.which("brew")
    return str(Path(brew).parent.parent) if brew else ""


def _brew(*args: str) -> Callable[[], object] | None:
    if not shutil.which("brew"):
        return None
    return lambda: subprocess.run(["brew", *args], check=False)


# tmux


def check_tmux_conf() -> list[Result]:
    from tam.setup import TMUX_CONF_LINE, _tmux_conf, add_tmux_conf_line

    conf = _tmux_conf()
    text = conf.read_text() if conf.exists() else ""
    if "tam tmux-init" not in text:
        return [
            Result(
                FAIL,
                f"{_home(conf)} does not load tam, so a new tmux has none of tam's keys",
                f"add `{TMUX_CONF_LINE}` to {_home(conf)} (tam setup does)",
                lambda: add_tmux_conf_line(conf),
            )
        ]
    return [Result(OK, f"{_home(conf)} loads tam")]


def _server_path() -> str:
    from tam.tmux import tmux

    out = tmux("show-environment", "-g", "PATH", check=False).strip()
    name, sep, value = out.partition("=")
    return value if sep and name == "PATH" else ""


def _set_server_path(dirs: list[str]) -> None:
    """Put dirs first in the tmux server's PATH, now and in tmux.conf for the next start."""
    from tam.setup import _tmux_conf
    from tam.tmux import tmux

    current = [d for d in _server_path().split(":") if d and d not in dirs]
    value = ":".join([*dirs, *current])
    tmux("set-environment", "-g", "PATH", value)
    conf = _tmux_conf()
    text = conf.read_text() if conf.exists() else ""
    line = f'set-environment -g PATH "{":".join(dirs)}:$PATH"'
    if line in text:
        return
    lines = text.splitlines()
    # Before tam's line, which needs it to find tam.
    at = next((i for i, x in enumerate(lines) if "tam tmux-init" in x), len(lines))
    lines.insert(at, line)
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text("\n".join(lines) + "\n")


def check_server() -> list[Result]:
    from tam import sidebar, state
    from tam.tmux import global_option, server_running, tmux

    if not server_running():
        return [Result(INFO, "no tmux server running; start tam and run tam doctor again")]
    out: list[Result] = []
    path = _server_path()
    missing = [n for n in ("tam", "fzf") if not shutil.which(n, path=path)]
    if missing:
        dirs = list(
            dict.fromkeys(os.path.dirname(found) for n in missing if (found := shutil.which(n)))
        )
        out.append(
            Result(
                FAIL,
                f"the tmux server's PATH does not find {' and '.join(missing)}, so"
                + (" tam's keys are not loaded at start" if "tam" in missing else "")
                + (" and" if len(missing) == 2 else "")
                + (" sidebars close as they start" if "fzf" in missing else ""),
                f"put {', '.join(map(_home, dirs))} first in the server's PATH, and add"
                f' `set-environment -g PATH "{":".join(dirs)}:$PATH"` before tam\'s line'
                " in tmux.conf"
                if dirs
                else "install them, then start tmux again",
                (lambda: _set_server_path(dirs)) if dirs else None,
            )
        )
    else:
        out.append(Result(OK, "the tmux server finds tam and fzf"))

    keys = tmux("list-keys", "-T", "root", "M-/", check=False)
    hooks = tmux("show-hooks", "-g", check=False)
    if " prompt " not in keys or "sidebar --ensure" not in hooks:
        out.append(
            Result(
                FAIL,
                "tam's keys and hooks are not loaded in this tmux (⌥ / does nothing)",
                "tam tmux-init",
                _tmux_init,
            )
        )
    else:
        out.append(Result(OK, "tam's keys and hooks are loaded"))

    if global_option(state.RESTORED_FLAG) != "1":
        out.append(
            Result(
                WARN,
                "tam has not started in this tmux, so nothing is saved for a reboot",
                "run tam",
            )
        )
    elif sidebar.shown():
        bare = [w for w in sidebar._by_window().values() if w["panes"] and not w["sidebars"]]
        if bare:
            out.append(
                Result(
                    FAIL,
                    f"{len(bare)} window{'s have' if len(bare) > 1 else ' has'} no sidebar",
                    "tam sidebar --ensure (if they close again, see the fzf lines above)",
                    sidebar.ensure,
                )
            )
        else:
            out.append(Result(OK, "every window has a sidebar"))
    else:
        out.append(Result(INFO, "the sidebar is hidden (⌥ S shows it)"))
    return out


def _tmux_init() -> None:
    from tam.setup import tmux_init

    tmux_init()


def check_state() -> list[Result]:
    f = paths.state_file()
    if not f.exists():
        return [Result(INFO, "nothing saved yet")]
    age = int(time.time() - f.stat().st_mtime)
    from tam.sidebar import ago

    return [Result(OK, f"saved {ago(age)} in {_home(f)}")]


# Agents


def check_agents() -> list[Result]:
    from tam.harness import installed_names

    names = installed_names()
    if not names:
        return [Result(FAIL, "no agent found on PATH (claude, codex, …)", "see tam agent")]
    out = [Result(OK, f"agents: {', '.join(names)}")]
    if "claude" in names:
        out += _check_claude_hooks()
    out += _check_mcp(names)
    return out


def _check_claude_hooks() -> list[Result]:
    from tam.setup import install_claude_hook

    settings = paths.claude_dir() / "settings.json"
    try:
        stale = install_claude_hook(settings, dry_run=True)
    except (OSError, ValueError):
        return [Result(WARN, f"cannot read {_home(settings)}")]
    if stale:
        return [
            Result(
                FAIL,
                "Claude Code's hooks for tam are missing or old, so statuses and"
                " session ids do not reach tam",
                "tam setup",
                lambda: install_claude_hook(settings),
            )
        ]
    return [Result(OK, "Claude Code has tam's hooks")]


def mcp_registration(agent: str) -> str | None:
    """The command an agent starts as tam's MCP server, "" if none, None if unknown."""
    from tam.history import codex_dir

    try:
        if agent == "claude":
            base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home())
            data = json.loads((base / ".claude.json").read_text())
            server = data.get("mcpServers", {}).get("tam")
        elif agent == "codex":
            data = tomllib.loads((codex_dir() / "config.toml").read_text())
            server = data.get("mcp_servers", {}).get("tam")
        elif agent == "gemini":
            data = json.loads((Path.home() / ".gemini" / "settings.json").read_text())
            server = data.get("mcpServers", {}).get("tam")
        else:
            return None
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, AttributeError):
        return None
    return str(server.get("command", "")) if isinstance(server, dict) else ""


def _check_mcp(agents: list[str]) -> list[Result]:
    from tam.mcp import AGENT_COMMANDS

    out: list[Result] = []
    for agent in agents:
        if agent not in AGENT_COMMANDS:
            continue
        command = mcp_registration(agent)
        if command is None:
            continue
        if not command:
            out.append(
                Result(WARN, f"{agent} does not have tam's MCP server", "tam mcp install", _mcp)
            )
        elif not shutil.which(command):
            out.append(
                Result(
                    FAIL,
                    f"{agent} starts tam's MCP server from {_home(command)}, which is gone",
                    "tam mcp install",
                    _mcp,
                )
            )
        else:
            out.append(Result(OK, f"{agent} has tam's MCP server"))
    return out


def _mcp() -> None:
    from tam import mcp

    # Keep the note in the instruction files as it is.
    note = any(f.exists() and mcp.NOTE_START in f.read_text() for f in mcp.note_files().values())
    mcp.install(note=note)


# Optional


def check_gh() -> list[Result]:
    if not shutil.which("gh"):
        return [Result(INFO, "gh is not installed: cards show no PR and issue links")]
    if _run("gh", "auth", "token").returncode != 0:
        return [
            Result(WARN, "gh is not logged in: cards show no PR and issue links", "gh auth login")
        ]
    return [Result(OK, "gh is logged in")]


def check_terminal() -> list[Result]:
    from tam.setup import option_key_report

    report = option_key_report()
    if report is None:
        return []
    ok, text = report
    if ok:
        return [Result(OK, text)]
    text, _, fix = text.partition(". Set ")
    return [Result(WARN, text, "set " + fix)]


CHECKS = [
    check_tam,
    check_tmux,
    check_fzf,
    check_tmux_conf,
    check_server,
    check_state,
    check_agents,
    check_gh,
    check_terminal,
]


def run_checks() -> list[Result]:
    out: list[Result] = []
    for check in CHECKS:
        try:
            out += check()
        except Exception as e:  # one broken check must not hide the others
            out.append(Result(WARN, f"{check.__name__.removeprefix('check_')}: {e}"))
    return out


def report(results: list[Result], hint: bool = True) -> list[Result]:
    """Print results and the steps to fix them, in order. Returns the steps."""
    for r in results:
        print(f"{MARK[r.level]} {r.text}")
    steps = [r for r in results if r.level in (FAIL, WARN) and r.fix]
    if steps:
        print("\nTo fix:")
        for i, r in enumerate(steps, 1):
            print(f"  {i}. {r.fix}")
        if hint and any(r.action for r in steps):
            print("\ntam doctor --fix runs the steps it can, asking before each.")
    return steps


def _ask(question: str) -> bool:
    if not sys.stdin.isatty():
        return True
    return input(f"{question} [Y/n] ").strip().lower() in ("", "y", "yes", "j", "ja")


def doctor(fix: bool = False) -> int:
    results = run_checks()
    steps = report(results)
    if fix:
        actions = [r for r in steps if r.action]
        for i, r in enumerate(actions, 1):
            if _ask(f"\n{i}/{len(actions)} {r.fix}?"):
                try:
                    r.action()
                except Exception as e:
                    print(f"✗ {e}")
        if actions:
            print("\nAfter the fixes:")
            results = run_checks()
            report(results, hint=False)
    return 1 if any(r.level == FAIL for r in results) else 0
