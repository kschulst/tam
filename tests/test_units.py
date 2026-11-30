from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from tam.harness import Harness, load
from tam.setup import install_claude_hook
from tam.state import layout_size

from .test_reboot import TAM, env, tmux, wait_for  # noqa: F401  (env is a fixture)

CLAUDE = Harness("claude", start="claude -n {name}", resume="claude --resume {id}")
CODEX = Harness("codex", start="codex", resume="codex resume --last")


def test_claude_starts_without_id_and_resumes_with_id():
    argv, resuming = CLAUDE.command(name="api", session_id="", started=True, args=[])
    assert (argv, resuming) == (["claude", "-n", "api"], False)
    argv, resuming = CLAUDE.command(name="api", session_id="s1", started=True, args=["--x"])
    assert (argv, resuming) == (["claude", "--resume", "s1", "--x"], True)


def test_resume_without_id_requires_a_previous_start():
    assert CODEX.command(name="c", session_id="", started=False, args=[]) == (["codex"], False)
    assert CODEX.command(name="c", session_id="", started=True, args=[]) == (
        ["codex", "resume", "--last"],
        True,
    )


def test_user_config_overrides_builtin(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "tam").mkdir()
    (tmp_path / "tam" / "harnesses.toml").write_text(
        '[harness.claude]\nstart = "claude --permission-mode acceptEdits -n {name}"\n'
        '[harness.myagent]\nstart = "myagent"\n'
    )
    h = load()
    assert h["claude"].start.startswith("claude --permission-mode")
    assert h["claude"].resume == "claude --resume {id}"
    assert h["myagent"].resume is None


def test_install_claude_hook_is_idempotent_and_keeps_other_hooks(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({"model": "x", "hooks": {"SessionStart": [{"hooks": [{"command": "other"}]}]}})
    )
    assert install_claude_hook(settings) is True
    assert install_claude_hook(settings) is False
    data = json.loads(settings.read_text())
    assert data["model"] == "x"
    commands = [h["command"] for g in data["hooks"]["SessionStart"] for h in g["hooks"]]
    assert commands[0] == "other" and "tam hook claude" in commands[1]
    assert (tmp_path / "settings.json.tam-backup").exists()


def test_layout_size_both_formats():
    assert layout_size('{"V":2,"L":{"t":"p","w":80,"h":24}}') == (80, 24)
    assert layout_size("b25d,200x50,0,0{100x50,0,0,1,99x50,101,0,2}") == (200, 50)
    assert layout_size("garbage") is None


def test_claude_hook_sets_session_on_tam_pane(env):  # noqa: F811
    tmux("new-session", "-d", "-s", "k")
    subprocess.run([TAM, "tmux-init"], check=True)
    pane = tmux("list-panes", "-t", "=k:", "-F", "#{pane_id}").strip()
    payload = json.dumps({"session_id": "real-id", "cwd": "/x", "hook_event_name": "SessionStart"})

    # A pane that tam does not manage is left alone.
    subprocess.run(
        [TAM, "hook", "claude"],
        input=payload,
        text=True,
        check=True,
        env={**os.environ, "TMUX_PANE": pane},
    )
    assert tmux("show-options", "-pqv", "-t", pane, "@tam_session_id").strip() == ""

    tmux("set-option", "-p", "-t", pane, "@tam_harness", "claude")
    subprocess.run(
        [TAM, "hook", "claude"],
        input=payload,
        text=True,
        check=True,
        env={**os.environ, "TMUX_PANE": pane},
    )
    assert tmux("show-options", "-pqv", "-t", pane, "@tam_session_id").strip() == "real-id"


def test_hook_without_tmux_exits_zero():
    proc = subprocess.run(
        [str(Path(sys.executable).parent / "tam"), "hook", "claude"],
        input="not json",
        text=True,
        capture_output=True,
        env={k: v for k, v in os.environ.items() if k != "TMUX_PANE"},
    )
    assert proc.returncode == 0


def test_user_bindings_are_kept_and_cheatsheet_follows(env):  # noqa: F811
    tmux("new-session", "-d", "-s", "b")
    tmux("bind-key", "h", "select-pane", "-L")
    subprocess.run([TAM, "tmux-init"], check=True)
    assert "select-pane -L" in tmux("list-keys", "-T", "prefix", "h")
    assert "tam: new agent" in tmux("list-keys", "-N", "-T", "prefix", "a")

    sheet = subprocess.run(
        [TAM, "help", "--print"],
        capture_output=True,
        text=True,
        check=True,
        env={k: v for k, v in os.environ.items() if k != "TMUX"},
    ).stdout
    assert "Ctrl+b → a" in sheet
    assert "Open this sheet again: ⌥ h\n" in sheet + "\n"

    # Running tmux-init again keeps tam's own bindings.
    subprocess.run([TAM, "tmux-init"], check=True)
    assert "tam: new agent" in tmux("list-keys", "-N", "-T", "prefix", "a")


def test_humanize_prefix():
    from tam.cheatsheet import humanize

    assert humanize("C-b") == "Ctrl+b"
    assert humanize("C-a") == "Ctrl+a"
    assert humanize("M-Space") == "Alt+Space"
    assert humanize("C-M-x") == "Ctrl+Alt+x"
    assert humanize("`") == "`"


def test_dir_candidates_order_and_resolve(tmp_path, monkeypatch):
    from tam import dirs

    claude = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(dirs, "_zoxide_dirs", lambda: [])
    old, recent, here = (tmp_path / n for n in ("old", "recent", "here"))
    for d in (old, recent, here):
        d.mkdir()
    for name, cwd, mtime in (
        ("p1", old, 1000),
        ("p2", recent, 2000),
        ("p3", tmp_path / "gone", 3000),
    ):
        f = claude / "projects" / name / "s.jsonl"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"type": "user", "cwd": str(cwd), "message": {"content": "x"}}))
        os.utime(f, (mtime, mtime))

    # Current first, then by last use; directories that no longer exist are left out.
    assert dirs.candidates(str(here)) == [str(here), str(recent), str(old)]

    assert dirs.resolve("", str(recent)) == str(recent)
    assert dirs.resolve(str(old), "") == str(old)
    assert dirs.resolve(str(tmp_path / "nope"), "") is None


def test_new_with_dir(env):  # noqa: F811
    tmux("new-session", "-d", "-s", "d", "-c", str(env / "a"))
    pane = tmux("list-panes", "-t", "=d:", "-F", "#{pane_id}").strip()
    subprocess.run(
        [TAM, "new", "fake", "-n", "x", "-C", str(env / "c"), "--target", pane], check=True
    )
    wait_for(lambda: str(env / "c") in tmux("list-panes", "-a", "-F", "#{pane_current_path}"))
    bad = subprocess.run([TAM, "new", "fake", "-C", str(env / "nope"), "--target", pane])
    assert bad.returncode == 1


def test_brewfile_lists_required_tools():
    from tam.setup import REQUIRED_TOOLS, brewfile, brewfile_tools

    names = [name for name, _ in brewfile_tools(brewfile())]
    assert set(names) >= REQUIRED_TOOLS
    assert all(desc for _, desc in brewfile_tools(brewfile()))


def test_claude_hooks_all_events_idempotent_and_upgrade_old_install(tmp_path):
    from tam.setup import CLAUDE_HOOKS

    settings = tmp_path / "settings.json"
    # An install from an older tam version: Notification set "waiting", which
    # tam no longer uses; a user's own Notification hook stays.
    old = "command -v tam >/dev/null 2>&1 && tam hook claude || true"
    waiting = '[ -n "$TMUX_PANE" ] && tmux set -p -t "$TMUX_PANE" @tam_status waiting'
    mine = {"hooks": [{"type": "command", "command": "say hi"}]}
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [{"hooks": [{"command": old}]}],
                    "Notification": [mine, {"hooks": [{"command": waiting}]}],
                }
            }
        )
    )
    assert install_claude_hook(settings) is True
    assert install_claude_hook(settings) is False
    hooks = json.loads(settings.read_text())["hooks"]
    assert hooks["Notification"] == [mine]
    for event, matcher, command in CLAUDE_HOOKS:
        tam_groups = [(g.get("matcher"), h["command"]) for g in hooks[event] for h in g["hooks"]]
        assert (matcher, command) in tam_groups, event
    assert hooks["PreToolUse"] == [
        {
            "matcher": "AskUserQuestion|ExitPlanMode",
            "hooks": [
                {
                    "type": "command",
                    "command": '[ -n "$TMUX_PANE" ] && tmux set -p -t "$TMUX_PANE" @tam_status'
                    " waiting 2>/dev/null || true",
                }
            ],
        }
    ]


def test_a_turn_that_ends_with_a_question_waits_for_you():
    from tam.hook import asks_you

    assert asks_you("Done.\n\nShould I commit and push?")
    assert asks_you("Two options.\n\n**Which one do you want?**  \n")
    assert not asks_you("What changed?\n\nTests pass.")  # the question is not last
    assert not asks_you("")


def test_waiting_cards_stand_out_and_idle_ones_do_not():
    from tam.sidebar import WAITING, card, header

    def window(status):
        pane = {"@tam_harness": "claude", "pane_title": "✳ Fix login", "pane_current_path": "/x"}
        return {
            "name": "x:claude",
            "agent_pane": pane,
            "pane": pane,
            "statuses": [status],
            "panes": 1,
        }

    waiting = card(window("waiting"), 0, {})
    name, _, meta = waiting.splitlines()
    assert f"{WAITING}◆" in name and f"{WAITING}Fix login" not in name
    assert f"{WAITING}waiting for you" in meta
    idle = card(window("idle"), 0, {})
    assert WAITING not in idle and "idle" in idle.splitlines()[2]
    rows = [
        {
            "session_name": "s",
            "window_index": "1",
            "window_name": "a",
            "@tam_harness": "claude",
            "@tam_status": "waiting",
        },
    ]
    assert f"{WAITING}1 waiting" in header(rows)


def test_sidebar_lines():
    from tam.sidebar import lines

    def row(s, w, name, harness="", status=""):
        return {
            "session_name": s,
            "window_index": w,
            "window_name": name,
            "@tam_harness": harness,
            "@tam_status": status,
        }

    rows = [
        row("api", "1", "api:claude", "claude", "working"),
        row("api", "1", "api:claude", "claude", "waiting"),  # split: most urgent wins
        row("api", "2", "zsh"),
        row("web", "1", "web:codex", "codex", ""),
    ]
    rows[0] |= {"pane_title": "✳ Fix the login form", "window_activity": "1000"}
    rows[2] |= {"pane_current_command": "vim", "pane_active": "1"}
    out, selected = lines(rows, ("api", "2"), now=1000 + 20 * 60, commands={})
    targets = [item.split("\t")[0] for item in out]
    assert targets == ["=api:", "=api:1", "=api:2", "=web:", "=web:1"]
    cards = [item for item, t in zip(out, targets, strict=True) if not t.endswith(":")]
    assert [len(c.splitlines()) for c in cards] == [3, 3, 3]
    name, what, meta = out[1].split("\t", 1)[1].splitlines()
    # An agent's card is named after its topic; the agent is on the second line.
    assert "Fix the login form" in name and what.strip().startswith("claude")
    assert "waiting" in meta and "2 panes" in meta and "20m ago" in meta
    assert "terminal" in out[2] and "vim" in out[2] and "panes" not in out[2]
    assert "running" in out[4]
    assert selected == 2


def test_sidebar_terminal_card_names_directory_and_command():
    from tam.sidebar import card, short_path

    home = str(Path.home())
    pane = {
        "pane_current_path": f"{home}/git/tam/src",
        "pane_current_command": "zsh",
        "pane_tty": "/dev/ttys007",
    }
    w = {"name": "zsh", "auto_named": True, "statuses": [], "pane": pane, "agent_pane": None}
    name, what, _ = card(w, 0, {"ttys007": "-zsh"}).splitlines()
    assert "src" in name and "zsh" not in name  # the shell's name says nothing
    assert what.strip() == "~/git/tam/src"  # a waiting shell shows its directory
    _, what, _ = card(w, 0, {"ttys007": "/opt/homebrew/bin/node vite --port 3000"}).splitlines()
    assert what.strip() == "node vite --port 3000"
    named = {**w, "name": "zsh", "auto_named": False}  # named by the user: kept
    assert "zsh" in card(named, 0, {}).splitlines()[0]

    assert short_path(f"{home}/a/b/c", 40) == "~/a/b/c"
    assert short_path("/very/long/path/to/some/project/dir", 20) == "…/some/project/dir"


def test_pr_refresh_and_lookup_use_a_cache(tmp_path, monkeypatch):
    from tam import pr

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'echo "$@" >> "$(dirname "$0")/calls"\n'
        'echo \'[{"number": 42, "url": "https://example.com/pr/42", "isDraft": false}]\'\n'
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    started = []
    monkeypatch.setattr(pr, "_refresh_in_background", lambda *a: started.append(a[:2]))

    assert pr.lookup("/repo", "main") is None and not started  # no PRs from main
    assert pr.lookup("/repo", "feat/x") is None  # nothing cached: a refresh starts
    assert started == [("/repo", "feat/x")]
    pr.refresh(str(tmp_path), "feat/x")  # what the background process runs
    assert "--head feat/x --state open" in (bin_dir / "calls").read_text()
    started.clear()
    found = pr.lookup(str(tmp_path), "feat/x")
    assert found == {"number": 42, "url": "https://example.com/pr/42", "draft": False}
    assert not started  # fresh cache: no new refresh
    pr.lookup(str(tmp_path), "feat/x", now=time.time() + pr.TTL + 1)
    assert started == [(str(tmp_path), "feat/x")]  # stale: refresh, still answers

    gh.write_text("#!/bin/sh\nexit 1\n")  # gh fails: cached as no PR
    pr.refresh(str(tmp_path), "feat/y")
    assert pr.lookup(str(tmp_path), "feat/y") is None


def test_pr_lookup_without_gh(tmp_path, monkeypatch):
    from tam import pr

    monkeypatch.setenv("PATH", str(tmp_path))
    assert pr.lookup("/repo", "feat/x") is None


def test_sidebar_card_links_the_pr(tmp_path):
    from tam.sidebar import card

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/feat/cards\n")
    pane = {"pane_current_path": str(repo), "pane_current_command": "vim"}
    w = {"name": "w", "statuses": [], "pane": pane, "agent_pane": None}
    seen = []

    def pr_of(root, branch):
        seen.append((root, branch))
        return {"number": 7, "url": "https://example.com/pr/7", "draft": False}

    lines = card(w, 0, {}, pr_of).splitlines()
    assert seen == [(str(repo), "feat/cards")]
    assert "feat/cards" in lines[2]
    # A fourth line with the link: Cmd+click opens it.
    assert lines[3].strip().startswith("PR: ")
    # Underlined, so it reads as a link.
    assert "\033]8;;https://example.com/pr/7\033\\\033[4m#7\033[24m\033]8;;\033\\" in lines[3]
    assert len(card(w, 0, {}).splitlines()) == 3  # no pr_of: no links line


def test_sidebar_agent_card_links_open_issues_and_prs_and_follows_the_topic():
    from tam.sidebar import card

    agent = {
        "pane_id": "%5",
        "pane_title": "✳ Fix the login form",
        "pane_current_path": str(Path.home() / "git" / "app"),
        "@tam_harness": "claude",
    }
    w = {"name": "app:claude", "statuses": ["waiting"], "pane": agent, "agent_pane": agent}
    refs = [
        {"url": "https://github.com/o/r/pull/12", "number": 12, "kind": "pr"},
        {"url": "https://github.com/o/r/issues/40", "number": 40, "kind": "issue"},
        {"url": "https://github.com/o/r/issues/41", "number": 41, "kind": "issue"},
        {"url": "https://github.com/o/r/issues/42", "number": 42, "kind": "issue"},
    ]
    asked = []

    def refs_of(pane):
        asked.append(pane)
        return refs

    name, what, _, links = card(w, 0, {}, None, False, refs_of).splitlines()
    assert asked == ["%5"]
    assert "Fix the login form" in name and "app:claude" not in name  # the topic names it
    assert what.strip() == "claude · ~/git/app"
    plain = re.sub(r"\033\]8;;[^\033]*\033\\|\033\[[0-9;]*m", "", links).strip()
    assert plain == "Issue: #40, #41  PR: #12"  # up to three, issues first
    # A reference the links line has is dropped from the name.
    titled = {**agent, "pane_title": "✳ App-platform-k8s sak 40"}
    name = card({**w, "pane": titled, "agent_pane": titled}, 0, {}, None, False, refs_of)
    assert "App-platform-k8s" in name.splitlines()[0] and "sak" not in name.splitlines()[0]
    other = {**agent, "pane_title": "✳ App-platform-k8s sak 99"}
    name = card({**w, "pane": other, "agent_pane": other}, 0, {}, None, False, refs_of)
    assert "sak 99" in name.splitlines()[0]  # not linked: kept
    # Renamed with Ctrl+r: the name stays, the topic moves to the second line.
    name, what, *_ = card({**w, "named": True}, 0, {}, None, False, refs_of).splitlines()
    assert "app:claude" in name and what.strip() == "Fix the login form"
    # A title that is only the program's name is not a topic yet.
    fresh = {**agent, "pane_title": "claude"}
    name, *_ = card({**w, "pane": fresh, "agent_pane": fresh}, 0, {}).splitlines()
    assert "app:claude" in name


def test_sidebar_a_claude_started_by_hand_gets_an_agent_card(monkeypatch):
    from tam import sidebar

    monkeypatch.setattr(sidebar, "_PROGRAMS", {"claude": "claude"})
    rows = [
        {
            "session_name": "inc",
            "window_index": "2",
            "window_name": "claude",
            "pane_current_command": "claude",
            "pane_title": "INC0016411 i ServiceNow",
            "pane_current_path": str(Path.home() / "kenneth" / "inc"),
            "@tam_harness": "",
            "@tam_status": "waiting",
        }
    ]
    out, _ = sidebar.lines(rows, ("inc", "9"), commands={}, pr_of=lambda *_: None)
    name, what, meta = out[1].split("\t", 1)[1].splitlines()
    assert "INC0016411 i ServiceNow" in name
    assert what.strip() == "claude · ~/kenneth/inc"
    assert "waiting" in meta and "terminal" not in meta


def test_harness_programs_map_commands_to_agents():
    from tam.harness import programs

    found = programs()
    assert found["claude"] == "claude" and found["cursor-agent"] == "cursor"


def test_refs_from_scrollback_keep_only_open_ones(env, monkeypatch):  # noqa: F811
    from tam import refs

    bin_dir = env / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    # Issue 2 and PR 3 are open; issue 1 is closed. (GitHub serves PRs under issues/ too.)
    gh.write_text(
        "#!/bin/sh\n"
        'case "$2" in *issues/1) echo "closed issue";; *issues/3) echo "open pr";;'
        ' *) echo "open issue";; esac\n'
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    pane = tmux(
        "new-session",
        "-d",
        "-P",
        "-F",
        "#{pane_id}",
        "printf 'see https://github.com/o/r/issues/1 and https://github.com/o/r/issues/2\\n"
        "opened https://github.com/o/r/pull/3\\n'; sleep 100",
    ).strip()
    wait_for(lambda: "pull/3" in tmux("capture-pane", "-p", "-t", pane))
    started = []
    monkeypatch.setattr(refs, "_refresh_in_background", lambda *a: started.append(a[0]))
    assert refs.lookup(pane) == [] and started == [pane]  # nothing cached yet
    refs.refresh(pane)
    found = refs.lookup(pane)
    assert [(r["kind"], r["number"]) for r in found] == [("pr", 3), ("issue", 2)]  # newest first
    assert found[0]["url"] == "https://github.com/o/r/pull/3"


def test_refs_of_a_claude_pane_come_from_its_transcript(env, monkeypatch):  # noqa: F811
    from tam import refs

    # Claude Code draws on the alternate screen: the pane has no scrollback to scan.
    claude = env / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    project = claude / "projects" / "-x"
    project.mkdir(parents=True)
    (project / "s1.jsonl").write_text(
        json.dumps(
            {"type": "assistant", "message": {"content": "see https://github.com/o/r/issues/7"}}
        )
        + "\n"
        + json.dumps({"type": "pr-link", "prUrl": "https://github.com/o/r/pull/8", "prNumber": 8})
        + "\n"
    )
    pane = tmux("new-session", "-d", "-P", "-F", "#{pane_id}", "sleep 100").strip()
    tmux("set-option", "-p", "-t", pane, "@tam_harness", "claude")
    tmux("set-option", "-p", "-t", pane, "@tam_session_id", "s1")
    monkeypatch.setattr(refs, "_state", lambda o, r, n, now: ("open", "pr" if n == 8 else "issue"))
    refs.refresh(pane)
    found = refs._read(refs._pane_file(pane))["refs"]
    assert [(r["kind"], r["number"]) for r in found] == [("pr", 8), ("issue", 7)]  # newest first


def test_a_claude_card_keeps_links_from_early_in_a_long_session(env, monkeypatch):  # noqa: F811
    from tam import refs

    claude = env / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    project = claude / "projects" / "-x"
    project.mkdir(parents=True)
    transcript = project / "s1.jsonl"
    transcript.write_text(json.dumps({"text": "see https://github.com/o/r/issues/7"}) + "\n")
    pane = tmux("new-session", "-d", "-P", "-F", "#{pane_id}", "sleep 100").strip()
    tmux("set-option", "-p", "-t", pane, "@tam_harness", "claude")
    tmux("set-option", "-p", "-t", pane, "@tam_session_id", "s1")
    monkeypatch.setattr(refs, "_state", lambda o, r, n, now: ("open", "issue"))
    refs.refresh(pane)
    # Megabytes of tool output later, and a line still being written.
    with transcript.open("a") as f:
        f.write(json.dumps({"text": "x" * 3_000_000}) + "\n")
        f.write(json.dumps({"text": "and https://github.com/o/r/issues/9"}) + "\n")
        f.write('{"text": "half a line https://github.com/o/r/issues/1')
    refs.refresh(pane)
    data = refs._read(refs._pane_file(pane))
    assert [r["number"] for r in data["refs"]] == [9, 7]
    with transcript.open("a") as f:
        f.write('0"}\n')
    refs.refresh(pane)
    assert [r["number"] for r in refs._read(refs._pane_file(pane))["refs"]] == [10, 9, 7]


def test_refs_from_the_agents_title(env, monkeypatch):  # noqa: F811
    from tam import refs

    assert refs.title_refs("App-platform-k8s sak 16941") == [("App-platform-k8s", 16941)]
    assert refs.title_refs("Ail-unimicro PR 169 og utviklingsmiljø") == [("Ail-unimicro", 169)]
    assert refs.title_refs("fix tam#12, then issue 7") == [("tam", 12), ("then", 7)]
    assert refs.title_refs("INC0016411 i ServiceNow") == []

    # A repo whose remote names the owner; the title names another repo of that owner.
    repo = env / "a"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:acme/tools.git"],
        check=True,
    )
    assert refs.github_repos([str(repo), str(env / "b")]) == [("acme", "tools")]
    bin_dir = env / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    # Only acme/platform has issue 16941.
    gh.write_text(
        '#!/bin/sh\ncase "$2" in repos/acme/platform/issues/16941) echo "open issue";;'
        " *) exit 1;; esac\n"
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    pane = tmux("new-session", "-d", "-P", "-F", "#{pane_id}", "-c", str(repo), "sleep 100")
    pane = pane.strip()
    tmux("select-pane", "-t", pane, "-T", "✳ platform sak 16941")
    refs.refresh(pane)
    found = refs.lookup(pane)
    assert found == [
        {"url": "https://github.com/acme/platform/issues/16941", "number": 16941, "kind": "issue"}
    ]


def test_sidebar_foreground_commands_reads_ps():
    import os

    from tam.sidebar import foreground_commands

    tty = os.ttyname(0) if os.isatty(0) else None
    commands = foreground_commands()
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in commands.items())
    if tty:
        assert os.path.basename(tty) in commands


def test_adopt_reads_claude_code_session_files(tmp_path, monkeypatch):
    from tam import adopt

    claude = tmp_path / "claude"
    sessions = claude / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (sessions / "111.json").write_text(
        json.dumps(
            {"pid": 111, "sessionId": "sid-a", "cwd": "/w", "name": "fix login", "status": "busy"}
        )
    )
    (sessions / "222.json").write_text("{not json")
    (sessions / "333.json").write_text(json.dumps({"pid": 333, "cwd": "/w"}))  # no sessionId
    registry = adopt.claude_registry()
    assert registry == {
        111: {"session_id": "sid-a", "cwd": "/w", "name": "fix login", "status": "busy"}
    }
    # The session file wins over tam's own seen file.
    seen = tmp_path / "state" / "tam" / "seen"
    seen.mkdir(parents=True)
    (seen / "111").write_text(json.dumps({"session_id": "sid-old", "cwd": "/old"}))
    assert adopt._session_of(111) == ("sid-a", "/w")
    (seen / "444").write_text(json.dumps({"session_id": "sid-seen", "cwd": "/s"}))
    assert adopt._session_of(444) == ("sid-seen", "/s")  # no session file: as before


def test_adopt_without_claude_session_files(tmp_path, monkeypatch):
    from tam import adopt

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "missing"))
    assert adopt.claude_registry() == {}


def test_version_in_a_checkout_names_the_commit(tmp_path):
    from tam import __version__
    from tam.paths import tam_version

    assert tam_version(tmp_path) == __version__  # no .git: a release install

    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "f").write_text("1")
    git("add", "f")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c")
    commit = subprocess.run(
        ["git", "-C", str(tmp_path), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert tam_version(tmp_path) == f"{__version__}+dev.{commit}"
    (tmp_path / "f").write_text("2")
    assert tam_version(tmp_path) == f"{__version__}+dev.{commit}.dirty"


def test_option_q_detaches(env):  # noqa: F811
    tmux("new-session", "-d", "-s", "q")
    subprocess.run([TAM, "tmux-init"], check=True)
    assert "detach-client" in tmux("list-keys", "-T", "root", "M-q")


def test_sidebar_title():
    from tam.sidebar import title

    assert title("✳ Fix the login form", "mac") == "Fix the login form"
    assert title("⠂ Fix the login form", "mac") == "Fix the login form"
    assert title("mac", "mac") == "" and title("mac.local", "mac") == ""
    assert title("me@mac:~/git/tam", "mac") == ""
    assert title("A plain title", "mac") == "A plain title"


def test_sidebar_branch(tmp_path):
    from tam.sidebar import branch

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/feat/cards\n")
    (repo / "src").mkdir()
    assert branch(str(repo / "src")) == "feat/cards"
    worktree = tmp_path / "wt"
    worktree.mkdir()
    gitdir = repo / ".git" / "worktrees" / "wt"
    gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text("0123456789abcdef\n")
    (worktree / ".git").write_text(f"gitdir: {gitdir}\n")
    assert branch(str(worktree)) == "0123456"  # detached
    assert branch(str(tmp_path)) == ""


def test_sidebar_rename(env, monkeypatch):  # noqa: F811
    from tam import sidebar

    tmux("new-session", "-d", "-s", "s1", "-n", "old")
    start = sidebar.rename_start("=s1:0")
    assert "disable-search" in start and start.endswith("change-query:old")
    monkeypatch.delenv("FZF_PROMPT", raising=False)
    assert sidebar.enter("c", "=s1:0", "x", "tam") == "accept"  # not renaming: switch
    assert sidebar.escape() == "abort"
    monkeypatch.setenv("FZF_PROMPT", sidebar.RENAME_PROMPT)
    assert "reload-sync(" in sidebar.enter("c", "=s1:0", "new", "tam")
    assert tmux("list-windows", "-t", "s1", "-F", "#{window_name}").split() == ["new"]
    sidebar.enter("c", "=s1:", "api", "tam")
    assert tmux("list-sessions", "-F", "#{session_name}").split() == ["api"]
    assert "enable-search" in sidebar.escape()


def test_sidebar_plus_terminal_opens_a_terminal_where_the_agent_is(env, monkeypatch):  # noqa: F811
    from tam import sidebar

    # Window 0: a shell in a (current). Window 1: an agent in b. Window 2: a shell in c.
    tmux("new-session", "-d", "-s", "s1", "-c", str(env / "a"))
    agent = tmux("new-window", "-d", "-t", "s1:", "-c", str(env / "b"), "-P", "-F", "#{pane_id}")
    tmux("set-option", "-p", "-t", agent.strip(), "@tam_harness", "fake")
    tmux("new-window", "-d", "-t", "s1:", "-c", str(env / "c"))
    line = sidebar.session_line("s1")
    assert line.endswith(sidebar.TERMINAL_BUTTON)
    shown = "S1" + line.split("S1", 1)[1].replace(sidebar.RESET, "")  # as tmux has it

    def count():
        return len(tmux("list-windows", "-t", "s1", "-F", "x").split())

    # A click elsewhere on the session's line does nothing.
    assert sidebar.line_click("", "=s1:", "tam") == ""
    monkeypatch.setattr(sidebar, "marked", lambda pane: "=s1:")  # fzf's cursor after the click
    sidebar.mouse("%9", "S1", shown)
    assert count() == 3
    # On the button. The line as tmux reads it starts with fzf's pointer when marked.
    sidebar.mouse("%9", "terminal", f"▌ {shown}")
    windows = tmux("list-windows", "-t", "s1", "-F", "#{pane_current_path}").split()
    # Right after the agent's window, in the agent's directory.
    assert [os.path.realpath(p) for p in windows] == [
        os.path.realpath(env / d) for d in ("a", "b", "b", "c")
    ]


def test_sidebar_actions_without_a_focused_line(env):  # noqa: F811
    # fzf passes '' for {1} when no line matches the query.
    tmux("new-session", "-d", "-s", "s1")
    for flags in (["--footer", ""], ["--click", ""], ["--rename", ""]):
        out = subprocess.run(
            [TAM, "sidebar", *flags, "--client", "c"], capture_output=True, text=True, check=True
        )
        assert out.stdout.strip() == "", flags
    out = subprocess.run(
        [TAM, "sidebar", "--enter", "", "--name=x", "--client", "c"],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "FZF_PROMPT": "> "},
    )
    assert out.stdout.strip() == "accept"


def test_sidebar_rename_to_a_name_starting_with_a_dash(env):  # noqa: F811
    tmux("new-session", "-d", "-s", "s1", "-n", "old")
    from tam.sidebar import RENAME_PROMPT

    subprocess.run(
        [TAM, "sidebar", "--enter", "=s1:0", "--name=-wip", "--client", "c"],
        check=True,
        env={**os.environ, "FZF_PROMPT": RENAME_PROMPT},
    )
    assert tmux("list-windows", "-t", "s1", "-F", "#{window_name}").split() == ["-wip"]


def _mcp(*messages: dict, pane: str = "") -> list[dict]:
    """Run `tam mcp` with these messages on stdin; its responses."""
    environ = {**os.environ, "TMUX_PANE": pane} if pane else dict(os.environ)
    out = subprocess.run(
        [TAM, "mcp"],
        input="".join(json.dumps(m) + "\n" for m in messages),
        capture_output=True,
        text=True,
        check=True,
        env=environ,
    ).stdout
    return [json.loads(line) for line in out.splitlines()]


def _tool(tool: str, /, pane: str = "", **arguments) -> tuple[dict | str, bool]:
    (response,) = _mcp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        pane=pane,
    )
    result = response["result"]
    text = result["content"][0]["text"]
    return (text if result["isError"] else json.loads(text)), result["isError"]


def test_mcp_protocol_lists_the_tools():
    init, tools = _mcp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},  # no response
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    )
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert init["result"]["serverInfo"]["name"] == "tam"
    names = {t["name"] for t in tools["result"]["tools"]}
    assert names == {
        "list_windows",
        "new_agent",
        "new_terminal",
        "close_window",
        "close_session",
        "rename",
        "switch_to",
        "send_text",
        "search_sessions",
        "reopen",
    }


def test_mcp_tools_work_on_tams_windows(env):  # noqa: F811
    tmux("new-session", "-d", "-s", "w", "-n", "me", "-c", str(env / "a"))
    tmux("new-window", "-d", "-t", "w:", "-n", "other", "-c", str(env / "b"), "cat")
    me = tmux("list-panes", "-t", "=w:0", "-F", "#{pane_id}").strip()

    listed, _ = _tool("list_windows", pane=me)
    by_name = {w["name"]: w for w in listed["windows"]}
    assert by_name["me"]["self"] and not by_name["other"]["self"]
    other = by_name["other"]["window"]

    started, error = _tool("new_agent", pane=me, agent="fake", dir=str(env / "c"), name="bot")
    assert not error and started["started"] == "fake"
    names = tmux("list-windows", "-t", "w", "-F", "#{window_name}").split()
    assert any(n.endswith(":bot") for n in names)
    assert tmux("display-message", "-p", "-t", "w:", "#{window_name}").strip() == "me"  # stays

    sent, _ = _tool("send_text", pane=me, window=other, text="hello from mcp")
    wait_for(lambda: "hello from mcp" in tmux("capture-pane", "-p", "-t", other))

    message, error = _tool("close_window", pane=me, window=by_name["me"]["window"])
    assert error and "self=true" in message  # your own window needs self=true
    closed, error = _tool("close_window", pane=me, window=other)
    assert not error
    assert "other" not in tmux("list-windows", "-t", "w", "-F", "#{window_name}")

    renamed, _ = _tool("rename", pane=me, name="mine")
    assert tmux("show-options", "-wqv", "-t", "=w:0", "@tam_named").strip() == "1"
    message, error = _tool("new_agent", pane=me, agent="nope")
    assert error and "unknown agent" in message


def test_option_slash_runs_a_tam_command_in_a_popup(env):  # noqa: F811
    tmux("new-session", "-d", "-s", "p")
    subprocess.run([TAM, "tmux-init"], check=True)
    # M-S-/: ⌥ / where / needs Shift (Norwegian keyboard) and keys are extended.
    for name in ("M-/", "M-S-/"):
        key = tmux("list-keys", "-T", "root", name)
        assert "command-prompt" in key and "display-popup" in key and "prompt %%%" in key
    # What the popup runs: the typed words as a tam command (no terminal: no wait).
    out = subprocess.run(
        [TAM, "prompt", "agent"], capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    assert "fake" in out.stdout and "press a key" in out.stdout
    out = subprocess.run(
        [TAM, "prompt", "tam", "agent"], capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    assert "fake" in out.stdout  # "tam" in front is dropped


def test_mcp_install_uses_each_agents_own_command(tmp_path, monkeypatch):
    from tam import mcp

    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    claude_md = tmp_path / "claude" / "CLAUDE.md"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_md.parent))
    monkeypatch.setattr(mcp.shutil, "which", lambda name: name if name == "claude" else None)
    monkeypatch.setattr(mcp.subprocess, "run", run)
    monkeypatch.setattr(mcp.paths, "tam_executable", lambda: "/bin/tam")
    assert mcp.install() == 0  # not a terminal: no question, no note
    # An earlier registration is removed first, then tam is added, only for claude.
    assert calls == [
        ["claude", "mcp", "remove", "--scope", "user", "tam"],
        ["claude", "mcp", "add", "--scope", "user", "tam", "--", "/bin/tam", "mcp"],
    ]
    assert not claude_md.exists()
    assert mcp.install(note=True) == 0  # tam mcp install --note
    assert mcp.NOTE in claude_md.read_text()
    calls.clear()
    assert mcp.install(uninstall=True) == 0
    assert calls == [["claude", "mcp", "remove", "--scope", "user", "tam"]]
    assert mcp.NOTE not in claude_md.read_text()


def test_tams_note_keeps_the_rest_of_the_instruction_file(tmp_path):
    from tam.mcp import NOTE, set_note

    f = tmp_path / "AGENTS.md"
    assert set_note(f, False) is False and not f.exists()  # nothing to remove
    f.write_text("# Mine\n\nBe brief.\n")
    assert set_note(f, True) is True
    assert f.read_text().startswith("# Mine\n\nBe brief.\n\n<!-- tam mcp -->\n" + NOTE)
    assert set_note(f, True) is False  # once
    f.write_text(f.read_text() + "\nMore of mine.\n")
    assert set_note(f, False) is True
    assert f.read_text() == "# Mine\n\nBe brief.\n\nMore of mine.\n"


def test_mcp_server_tells_agents_when_to_use_it():
    (init,) = _mcp(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "x"}}
    )
    text = init["result"]["instructions"]
    assert "tam" in text and "search_sessions" in text and "send_text" in text


def test_tmux_default_binding_is_replaced(env):  # noqa: F811
    tmux("new-session", "-d", "-s", "d")
    assert "choose-tree" in tmux("list-keys", "-T", "prefix", "s")
    subprocess.run([TAM, "tmux-init"], check=True)
    assert "tam: sessions" in tmux("list-keys", "-N", "-T", "prefix", "s")


def test_option_shortcuts_in_root_table(env):  # noqa: F811
    tmux("new-session", "-d", "-s", "o")
    tmux("bind-key", "-n", "M-a", "display-message", "mine")
    subprocess.run([TAM, "tmux-init"], check=True)
    assert "tam: sessions" in tmux("list-keys", "-N", "-T", "root", "M-s")
    assert "display-message mine" in tmux("list-keys", "-T", "root", "M-a")
    sheet = subprocess.run(
        [TAM, "help", "--print"],
        capture_output=True,
        text=True,
        check=True,
        env={k: v for k, v in os.environ.items() if k != "TMUX"},
    ).stdout
    assert "⌥ s · Ctrl+b → s" in sheet
    assert "Open this sheet again: ⌥ h · Ctrl+b → h" in sheet
    assert "⌥ a ·" not in sheet  # the user's own M-a binding is kept


def test_sidebar_ctrl_x_closes_on_the_second_press(env, monkeypatch):  # noqa: F811
    from tam import sidebar

    tmux("new-session", "-d", "-s", "s1")
    tmux("new-window", "-t", "s1:", "-n", "victim")
    tmux("new-session", "-d", "-s", "s2")
    monkeypatch.setattr(sidebar, "_current", lambda client: ("s1", "0"))
    target = "=s1:1"

    armed = sidebar.click("c", target, "tam")
    assert armed.startswith("change-footer(") and "victim" in armed
    assert "victim" in tmux("list-windows", "-t", "s1", "-F", "#{window_name}")
    # Moving to another line disarms it.
    sidebar.footer("=s2:")
    assert sidebar.click("c", target, "tam").startswith("change-footer(")
    sidebar.footer(target)  # focus on the same line keeps it armed
    assert sidebar.click("c", target, "tam").startswith("reload-sync(")
    assert "victim" not in tmux("list-windows", "-t", "s1", "-F", "#{window_name}")

    assert "session s2 (1 window)" in sidebar.click("c", "=s2:", "tam")
    sidebar.click("c", "=s2:", "tam")
    assert tmux("list-sessions", "-F", "#{session_name}").split() == ["s1"]


def test_option_w_closes_the_marked_window_after_asking(env, monkeypatch):  # noqa: F811
    from tam import config, paths, sidebar

    monkeypatch.setattr(paths, "tam_executable", lambda: TAM)
    tmux("new-session", "-d", "-s", "w", "-n", "here")
    tmux("new-window", "-d", "-t", "w:", "-n", "marked")
    subprocess.run([TAM, "tmux-init"], check=True)
    assert "--close-marked" in tmux("list-keys", "-T", "root", "M-w")

    asked = []
    real_tmux = sidebar.tmux

    def fake_tmux(*args, **kw):
        if args[0] == "confirm-before":
            asked.append(args)
            return ""
        return real_tmux(*args, **kw)

    monkeypatch.setattr(sidebar, "tmux", fake_tmux)
    monkeypatch.setattr(sidebar, "_current", lambda client: ("w", "0"))
    # Hidden sidebar: no marked line, so the current window.
    sidebar.close_marked("")
    assert "close here? (y/n)" in asked[-1] and "--close =w:0" in asked[-1][-1]
    # With a sidebar: the line marked in it.
    config.set("sidebar", "shown")
    sidebar.ensure()
    monkeypatch.setattr(sidebar, "marked", lambda pane: "=w:1")
    monkeypatch.setattr(
        sidebar, "_by_window", lambda: {"@0": {"panes": [], "sidebars": [{"pane_id": "%1"}]}}
    )
    monkeypatch.setattr(sidebar, "_client", lambda client: ["-t", "=w:0"])
    sidebar.close_marked("")
    assert "close marked? (y/n)" in asked[-1] and "--close =w:1" in asked[-1][-1]
    # What the confirmed prompt runs.
    sidebar.close("", "=w:1")
    assert real_tmux("list-windows", "-t", "w", "-F", "#{window_name}").split() == ["here"]


def test_sidebar_marks_the_active_window():
    from tam.sidebar import ACCENT, card

    w = {"name": "w", "statuses": [], "pane": {"pane_current_command": "vim"}, "agent_pane": None}
    active = card(w, 0, {}, None, active=True).splitlines()
    assert all(ln.startswith(f"{ACCENT}┃") for ln in active)
    assert not card(w, 0, {}).startswith(ACCENT)


def test_sidebar_click_on_a_card_switches(env, monkeypatch):  # noqa: F811
    from tam import sidebar

    tmux("new-session", "-d", "-s", "s1")
    calls = []
    monkeypatch.setattr(sidebar, "_go", lambda client, target: calls.append(target))
    assert sidebar.line_click("c", "=s1:0", "tam") == ""
    assert calls == ["=s1:0"]
    monkeypatch.setenv("FZF_PROMPT", sidebar.RENAME_PROMPT)
    assert sidebar.line_click("c", "=s1:0", "tam") == ""  # renaming: only moves the cursor
    assert calls == ["=s1:0"]


def _panes(window: str) -> list[tuple[str, bool]]:
    """(width, is sidebar) for each pane in window, left to right."""
    from tam.sidebar import is_sidebar

    out = tmux("list-panes", "-t", window, "-F", "#{pane_width}\t#{pane_start_command}")
    return [(w, is_sidebar(cmd)) for w, cmd in (ln.split("\t", 1) for ln in out.splitlines())]


def test_sidebar_ensure_toggle_and_cleanup(env):  # noqa: F811
    from tam import config, sidebar

    config.set("sidebar", "shown")
    tmux("new-session", "-d", "-s", "s1", "-x", "160", "-y", "40")
    tmux("new-window", "-t", "s1:")
    sidebar.ensure()
    sidebar.ensure()  # idempotent
    for window in ("=s1:0", "=s1:1"):
        assert _panes(window) == [(str(sidebar.WIDTH), True), (_panes(window)[1][0], False)]

    sidebar.toggle()
    assert config.get("sidebar") == "hidden"
    assert tmux("show-options", "-gv", sidebar.SHOWN_OPTION).strip() == "0"
    assert [s for _, s in _panes("=s1:0")] == [False]

    sidebar.toggle()
    assert [s for _, s in _panes("=s1:1")] == [True, False]
    # A window with only its sidebar left is closed.
    tmux("kill-pane", "-t", "=s1:1.1")
    sidebar.ensure()
    assert tmux("list-windows", "-t", "s1", "-F", "#{window_index}").split() == ["0"]


def test_tmux_init_restarts_sidebars_started_by_an_older_tam(env, monkeypatch):  # noqa: F811
    from tam import config, paths, sidebar

    monkeypatch.setattr(paths, "tam_executable", lambda: TAM)
    config.set("sidebar", "shown")
    tmux("new-session", "-d", "-s", "s1", "-x", "160", "-y", "40")
    subprocess.run([TAM, "tmux-init"], check=True)

    def sidebar_pid():
        out = tmux("list-panes", "-t", "=s1:0", "-F", "#{pane_pid} #{pane_start_command}")
        return next(ln.split()[0] for ln in out.splitlines() if sidebar.PANE_COMMAND in ln)

    before = sidebar_pid()
    subprocess.run([TAM, "tmux-init"], check=True)
    assert sidebar_pid() != before
    assert _panes("=s1:0")[0] == (str(sidebar.WIDTH), True)


def _refreshes_done() -> None:
    """Wait until no `tam sidebar --refresh` from a tmux hook runs."""
    wait_for(lambda: subprocess.run(["pgrep", "-f", f"{TAM} sidebar --refresh"]).returncode != 0)
    time.sleep(0.2)  # fzf applies the last reload


def test_every_sidebar_gets_the_new_list_also_where_nobody_looks(env, monkeypatch):  # noqa: F811
    from tam import config, paths, sidebar

    monkeypatch.setattr(paths, "tam_executable", lambda: TAM)
    config.set("sidebar", "shown")
    tmux("new-session", "-d", "-s", "s1", "-x", "160", "-y", "40", "-n", "one")
    tmux("new-window", "-d", "-t", "s1:", "-n", "two")
    subprocess.run([TAM, "tmux-init"], check=True)
    wait_for(lambda: len(_panes("=s1:1")) == 2)
    side = tmux("list-panes", "-t", "=s1:0", "-F", "#{pane_id}").split()[0]

    def shows(name: str) -> bool:
        return name in tmux("capture-pane", "-p", "-t", side)

    wait_for(lambda: shows("two"))
    # No client is attached, so no sidebar is visible and none ticks: the hooks
    # and close() refresh them.
    tmux("new-window", "-d", "-t", "s1:", "-n", "three")
    wait_for(lambda: shows("three"), timeout=3)
    subprocess.run([TAM, "sidebar", "--close", "=s1:1"], check=True)
    wait_for(lambda: not shows("two"), timeout=3)

    list_file, _ = sidebar._tick_files(side)
    window = tmux("display-message", "-p", "-t", "=s1:0", "#{window_id}").strip()
    assert f"\0{window}\t" in list_file.read_text()  # cards name windows by id
    _refreshes_done()  # those the hooks started would change the lists
    sent = []
    monkeypatch.setattr(sidebar, "_post", lambda sock, actions: sent.append(actions) or True)
    monkeypatch.setattr(sidebar, "foreground_commands", lambda: {})
    sidebar.refresh()
    sent.clear()
    sidebar.refresh()
    assert sent == []  # unchanged lists are not sent again
    args = " ".join(sidebar.fzf_args("tam", 0, ""))
    assert "bg-transform:" in args and "focus:bg-transform-footer:" in args


def test_sidebar_marks_its_own_window_after_a_switch(env, monkeypatch):  # noqa: F811
    from tam import config, paths

    monkeypatch.setattr(paths, "tam_executable", lambda: TAM)
    config.set("sidebar", "shown")
    tmux("new-session", "-d", "-s", "s1", "-x", "160", "-y", "40", "-n", "one")
    tmux("new-window", "-t", "s1:", "-n", "two")
    subprocess.run([TAM, "tmux-init"], check=True)
    side = tmux("list-panes", "-t", "=s1:1", "-F", "#{pane_id}").split()[0]

    def marked() -> str:
        shot = tmux("capture-pane", "-p", "-t", side).splitlines()
        return " ".join(ln for ln in shot if ln.startswith("▌"))

    wait_for(lambda: "two" in marked())
    _refreshes_done()  # a reload arriving with the key would put the cursor back
    tmux("send-keys", "-t", side, "Up")  # the cursor moves to window one's card
    wait_for(lambda: "one" in marked(), show=side)
    tmux("select-window", "-t", "=s1:0")
    tmux("select-window", "-t", "=s1:1")
    wait_for(lambda: "two" in marked(), show=side)


def test_sidebar_keeps_its_width_when_the_window_grows(env):  # noqa: F811
    from tam import config, sidebar

    config.set("sidebar", "shown")
    # Like tam adopt: created with no client, so tmux uses its default size.
    tmux("new-session", "-d", "-s", "s1", "-x", "80", "-y", "24")
    subprocess.run([TAM, "tmux-init"], check=True)
    assert _panes("=s1:0")[0] == (str(sidebar.WIDTH), True)
    tmux("set-option", "-w", "-t", "=s1:0", "window-size", "manual")
    tmux("resize-window", "-t", "=s1:0", "-x", "250", "-y", "50")
    wait_for(lambda: _panes("=s1:0")[0] == (str(sidebar.WIDTH), True))


def test_sidebar_panes_are_not_listed_and_are_saved_as_sidebars(env, monkeypatch):  # noqa: F811
    from tam import config, paths, sidebar, state

    # Under pytest, sys.argv[0] is pytest; the pane has to run the real tam, or it exits.
    monkeypatch.setattr(paths, "tam_executable", lambda: TAM)
    config.set("sidebar", "shown")
    tmux("new-session", "-d", "-s", "s1", "-x", "160", "-y", "40")
    sidebar.ensure()
    out, _ = sidebar.lines(sidebar.pane_rows(), ("s1", "0"))
    window = tmux("display-message", "-p", "-t", "=s1:0", "#{window_id}").strip()
    assert [item.split("\t")[0] for item in out] == ["=s1:", window]
    assert "terminal" in out[1]
    panes = state.capture()["sessions"][0]["windows"][0]["panes"]
    assert [p.get("sidebar", False) for p in panes] == [True, False]
    assert state._pane_command(panes[0], "tam", None) == ["tam", "sidebar", "--pane"]


def test_claude_started_by_hand_in_a_pane_is_saved_and_resumed(env, monkeypatch):  # noqa: F811
    from tam import state

    # A program called claude, typed in a terminal pane: Claude's session file has its id.
    bin_dir = env / "bin"
    bin_dir.mkdir()
    (bin_dir / "claude").symlink_to(shutil.which("sleep"))
    claude = env / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    tmux("new-session", "-d", "-s", "s1", f"{bin_dir}/claude 100")
    tmux("split-window", "-t", "=s1:0", "sleep 100")  # a terminal stays a terminal
    pid = tmux("display-message", "-p", "-t", "=s1:0.0", "#{pane_pid}").strip()
    (claude / "sessions").mkdir(parents=True)
    (claude / "sessions" / f"{pid}.json").write_text(
        json.dumps({"pid": int(pid), "sessionId": "abc", "cwd": str(env)})
    )
    panes = state.capture()["sessions"][0]["windows"][0]["panes"]
    assert panes[0]["agent"] == {
        "harness": "claude",
        "name": "claude",
        "args": ["100"],
        "session_id": "abc",
        "started": True,
    }
    assert panes[1]["agent"] is None
    command = state._pane_command(panes[0], "tam", None)
    assert command[command.index("--session-id") + 1] == "abc" and "--started" in command


def test_claude_arguments_without_those_that_pick_the_session():
    from tam.adopt import without_resume

    assert without_resume(["--model", "opus", "--resume", "abc", "-c"]) == ["--model", "opus"]
    assert without_resume(["--resume", "--model", "opus"]) == ["--model", "opus"]
    assert without_resume(["-r", "abc", "--session-id=x", "--verbose"]) == ["--verbose"]


def test_sidebar_pane_marks_itself_and_keeps_the_window_name(env, monkeypatch):  # noqa: F811
    from tam import config, paths, sidebar

    # Under pytest, sys.argv[0] is pytest; the pane has to run the real tam.
    monkeypatch.setattr(paths, "tam_executable", lambda: TAM)
    config.set("sidebar", "shown")
    tmux("new-session", "-d", "-s", "s1", "-x", "160", "-y", "40", "-n", "work")
    sidebar.ensure()
    sidebar_pane = tmux("list-panes", "-t", "=s1:0", "-F", "#{pane_id}").split()[0]
    wait_for(lambda: tmux("show-options", "-pqv", "-t", sidebar_pane, "@tam_sidebar").strip())

    def fmt():
        return tmux("show-options", "-wqv", "-t", "=s1:0", "automatic-rename-format")

    wait_for(lambda: fmt().startswith("#{?#{@tam_sidebar},#{window_name},"))


def test_move_window(env, monkeypatch):  # noqa: F811
    from tam import move

    tmux("new-session", "-d", "-s", "src")
    tmux("new-window", "-t", "src:", "-n", "mover")
    tmux("new-session", "-d", "-s", "dst")
    win = tmux("display-message", "-p", "-t", "src:mover", "#{window_id}").strip()

    move.move("c", win, "dst")
    assert "mover" in tmux("list-windows", "-t", "dst", "-F", "#{window_name}")

    # A new destination name creates the session, without an extra empty window.
    move.move("c", win, "fresh")
    assert tmux("list-windows", "-t", "fresh", "-F", "#{window_name}").split() == ["mover"]

    assert move.resolve("", "dst") == "dst"
    assert move.resolve("my.new", "") == "my_new"
    assert move.resolve("", "") is None


def test_default_agent_detection_and_switch(tmp_path, monkeypatch):
    from tam import config, harness

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("codex", "aider"):
        (bin_dir / name).write_text("#!/bin/sh\n")
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    assert harness.installed_names() == ["codex", "aider"]
    assert harness.default_agent() == "codex"  # claude is not installed
    config.set("default_agent", "aider")
    assert harness.default_agent() == "aider"
    config.set("default_agent", "claude")  # not installed: fall back
    assert harness.default_agent() == "codex"


def test_picker_tab_cycles_installed_agents(tmp_path, monkeypatch):
    from tam import dirs, harness

    monkeypatch.setattr(harness, "installed_names", lambda: ["claude", "codex"])
    state = tmp_path / "agent"
    state.write_text("claude")
    assert dirs.cycle_agent(str(state)) == "change-prompt(new codex in> )"
    assert dirs.cycle_agent(str(state)) == "change-prompt(new claude in> )"


def test_picker_split_keys(tmp_path, monkeypatch):
    from tam import dirs

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(dirs, "candidates", lambda current: [current])
    target = tmp_path / "proj"
    target.mkdir()

    def fzf_output(text):
        class Proc:
            returncode = 0
            stdout = text

        return lambda *a, **k: Proc()

    for key, split in (("", None), ("ctrl-v", "h"), ("ctrl-s", "v")):
        monkeypatch.setattr(dirs.subprocess, "run", fzf_output(f"\n{key}\n{target}\n"))
        assert dirs.pick(str(tmp_path), None) == (str(target), None, split)


def test_term_opens_shell_window_and_split(env):  # noqa: F811
    tmux("new-session", "-d", "-s", "t", "-c", str(env / "a"))
    pane = tmux("list-panes", "-t", "t:", "-F", "#{pane_id}").strip()
    subprocess.run([TAM, "term", "-C", str(env / "b"), "--target", pane], check=True)
    subprocess.run([TAM, "term", "--split", "v", "--target", pane], check=True, cwd=env / "c")
    panes = tmux("list-panes", "-s", "-t", "t", "-F", "#{window_index} #{@tam_harness}").split("\n")
    assert len([p for p in panes if p]) == 3  # shell, split shell, new window shell
    assert all(not p.split(" ", 1)[1:] or not p.split(" ", 1)[1] for p in panes if p)
    windows = tmux("list-windows", "-t", "t", "-F", "#{window_panes}").split()
    assert windows == ["2", "1"]


def test_terminal_title_shows_session(env):  # noqa: F811
    tmux("new-session", "-d", "-s", "api")
    subprocess.run([TAM, "tmux-init"], check=True)
    assert tmux("show-options", "-gv", "set-titles").strip() == "on"
    title = tmux("show-options", "-gv", "set-titles-string").strip()
    assert tmux("display-message", "-p", "-t", "api:", title).strip() == "tam:api"


def test_iterm_option_keys(tmp_path):
    import plistlib

    from tam.setup import iterm_option_keys

    plist = tmp_path / "iterm.plist"
    plist.write_bytes(
        plistlib.dumps(
            {
                "Default Bookmark Guid": "b",
                "New Bookmarks": [
                    {"Name": "Default", "Guid": "a", "Option Key Sends": 2},
                    {
                        "Name": "Mine",
                        "Guid": "b",
                        "Option Key Sends": 0,
                        "Right Option Key Sends": 2,
                    },
                ],
            }
        )
    )
    assert iterm_option_keys(plist, "Default") == ("Default", True, False)
    assert iterm_option_keys(plist, None) == ("Mine", False, True)  # default profile
    assert iterm_option_keys(tmp_path / "missing.plist", None) is None
    assert iterm_option_keys(plist, "Dynamic") is None  # not in the plist


def test_iterm_profile_follows_the_session(env):  # noqa: F811
    from tam.setup import iterm_profile

    tmux("new-session", "-d", "-s", "api")
    subprocess.run([TAM, "tmux-init"], check=True)
    assert "ITERM_PROFILE" in tmux("show-options", "-gv", "update-environment").split()
    assert iterm_profile("api") is None  # no client has attached from iTerm2
    tmux("set-environment", "-t", "api", "ITERM_PROFILE", "Mine")
    assert iterm_profile("api") == "Mine"
    tmux("set-environment", "-t", "api", "-r", "ITERM_PROFILE")  # client outside iTerm2
    assert iterm_profile("api") is None


def _state(*panes: dict) -> dict:
    """A saved state with one window per pane (session, cwd, agent fields)."""
    sessions: dict[str, dict] = {}
    for i, p in enumerate(panes):
        s = sessions.setdefault(p["session"], {"name": p["session"], "windows": []})
        agent = {"harness": p["agent"], "name": p["agent"], "args": [], "session_id": p["id"]}
        s["windows"].append(
            {"index": i, "name": f"x:{p['agent']}", "panes": [{"cwd": p["cwd"], "agent": agent}]}
        )
    return {"version": 1, "sessions": list(sessions.values())}


def test_closed_agent_windows_are_recorded(tmp_path, monkeypatch):
    from tam import history, state

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    a = {"session": "api", "agent": "claude", "id": "s1", "cwd": "/code/api"}
    b = {"session": "api", "agent": "codex", "id": "", "cwd": "/code/api"}
    state.write(_state(a, b))
    state.write(_state(a, b))  # unchanged: nothing closed
    assert not history.closed_file().exists()
    state.write(_state({**a, "session": "web"}, b))  # moved to another session: still open
    assert not history.closed_file().exists()

    state.write(_state({**a, "id": "s2"}))  # /clear gave s2; the codex window closed
    closed = [json.loads(line) for line in history.closed_file().read_text().splitlines()]
    assert {(c["agent"], c["session_id"]) for c in closed} == {("claude", "s1"), ("codex", "")}
    assert all(c["closed_at"] and c["cwd"] == "/code/api" for c in closed)


def _claude_transcript(claude: Path, cwd: str, sid: str, *records: dict) -> Path:
    d = claude / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{sid}.jsonl"
    path.write_text("".join(json.dumps({"cwd": cwd, **r}) + "\n" for r in records))
    return path


def _history_env(tmp_path, monkeypatch) -> tuple[Path, Path]:
    from tam import history

    claude, codex = tmp_path / "claude", tmp_path / "codex"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(history, "_live", lambda: ({}, {}))
    return claude, codex


def test_search_finds_claude_and_codex_sessions(tmp_path, monkeypatch):
    from tam import history

    claude, codex = _history_env(tmp_path, monkeypatch)
    user = {"type": "user", "message": {"role": "user", "content": "fix the upload test"}}
    answer = {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "The retry loop never waits."}]},
    }
    _claude_transcript(
        claude, "/code/api", "c1", user, answer, {"type": "ai-title", "aiTitle": "Upload test"}
    )
    _claude_transcript(
        claude,
        "/code/web",
        "c2",
        {"type": "user", "message": {"content": [{"type": "text", "text": "dark mode"}]}},
        {"type": "ai-title", "aiTitle": "Dark mode"},
        {"type": "custom-title", "customTitle": "Settings theme"},  # /rename wins
    )
    rollout = codex / "sessions" / "2026" / "11" / "19" / "rollout-x.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(
        "".join(
            json.dumps(r) + "\n"
            for r in (
                {"type": "session_meta", "payload": {"id": "x1", "cwd": "/code/api"}},
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "<environment_context>"}],
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "rate limit the login"}],
                    },
                },
            )
        )
    )

    titles = {s.id: s.title for s in history.search()}
    assert titles == {
        "claude:c1": "Upload test",
        "claude:c2": "Settings theme",
        "codex:x1": "rate limit the login",
    }
    assert [s.id for s in history.search(dir="/code/api", agent="codex")] == ["codex:x1"]
    assert history.search("retry") == []  # only in the messages
    (hit,) = history.search("retry upload", content=True)
    assert hit.id == "claude:c1" and "retry loop" in hit.snippet

    # A window closed in tam adds where it was to the transcript's session.
    history.closed_file().parent.mkdir(parents=True)
    history.closed_file().write_text(
        json.dumps(
            {
                "agent": "claude",
                "session_id": "c1",
                "cwd": "/code/api",
                "name": "claude",
                "session": "api",
                "window": "api:claude",
                "closed_at": 2_000_000_000,
            }
        )
        + "\n"
    )
    first = history.search()[0]
    assert first.id == "claude:c1" and first.tmux_session == "api" and first.title == "Upload test"
    assert first.as_dict()["closed_in_tam"]


def test_resume_id_resumes_one_exact_session():
    h = Harness("codex", "codex", "codex resume --last", "codex resume {id}")
    assert h.command(name="n", session_id="x1", started=True, args=[]) == (
        ["codex", "resume", "x1"],
        True,
    )
    assert h.command(name="n", session_id="", started=True, args=[]) == (
        ["codex", "resume", "--last"],
        True,
    )
    assert load()["codex"].resume_id == "codex resume {id}"


def test_mcp_finds_and_reopens_a_closed_session(env, monkeypatch):  # noqa: F811
    from tam import history

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(env / "codex"))
    tmux("new-session", "-d", "-s", "w", "-n", "me", "-c", str(env / "a"))
    tmux("new-session", "-d", "-s", "api", "-c", str(env / "a"))
    me = tmux("list-panes", "-t", "=w:0", "-F", "#{pane_id}").strip()
    history.closed_file().parent.mkdir(parents=True, exist_ok=True)
    history.closed_file().write_text(
        json.dumps(
            {
                "agent": "fake",
                "session_id": "abc",
                "cwd": str(env / "b"),
                "name": "bot",
                "session": "api",
                "window": "b:bot",
                "closed_at": int(time.time()),
            }
        )
        + "\n"
    )

    found, error = _tool("search_sessions", pane=me, query="bot")
    assert not error and [s["id"] for s in found["sessions"]] == ["fake:abc"]

    opened, error = _tool("reopen", pane=me, id="fake:abc")
    assert not error and opened["session"] == "api"  # the session it was closed in
    window = tmux("list-windows", "-t", "=api", "-F", "#{window_id} #{window_name}")
    assert "b:bot" in window
    wid = [line.split()[0] for line in window.splitlines() if "b:bot" in line][0]
    wait_for(lambda: "RESUMED abc" in tmux("capture-pane", "-p", "-t", wid))
    assert tmux("display-message", "-p", "-t", "w:", "#{window_name}").strip() == "me"

    again, error = _tool("reopen", pane=me, id="fake:abc")
    assert not error and again == {"open_in_window": wid}  # not opened twice
    message, error = _tool("reopen", pane=me, id="fake:nope")
    assert error and "no session" in message


def _doctor_result(results, words):
    return next(r for r in results if words in r.text)


def test_doctor_loads_tams_keys_in_a_tmux_without_them(env, monkeypatch):  # noqa: F811
    from tam import doctor, paths

    monkeypatch.setattr(paths, "tam_executable", lambda: TAM)
    tmux("new-session", "-d", "-s", "s1")
    keys = _doctor_result(doctor.check_server(), "keys and hooks")
    assert keys.level == doctor.FAIL and keys.fix == "tam tmux-init"
    keys.action()
    assert _doctor_result(doctor.check_server(), "keys and hooks").level == doctor.OK
    assert "tam prompt" in tmux("list-keys", "-T", "root", "M-/")


def test_doctor_puts_fzf_in_the_tmux_servers_path(env):  # noqa: F811
    from tam import doctor
    from tam.setup import _tmux_conf, add_tmux_conf_line

    add_tmux_conf_line(_tmux_conf())
    tmux("new-session", "-d", "-s", "s1")
    tmux("set-environment", "-g", "PATH", "/usr/bin:/bin")  # tmux started without a login shell
    found = _doctor_result(doctor.check_server(), "PATH")
    assert found.level == doctor.FAIL and "fzf" in found.text
    found.action()
    assert _doctor_result(doctor.check_server(), "finds tam and fzf").level == doctor.OK
    lines = _tmux_conf().read_text().splitlines()
    assert lines[0].startswith("set-environment -g PATH") and "tam tmux-init" in lines[1]


def test_doctor_finds_an_fzf_too_old_for_the_sidebar(env, monkeypatch):  # noqa: F811
    from tam import doctor

    bin_dir = env / "old"
    bin_dir.mkdir()
    (bin_dir / "fzf").write_text("#!/bin/sh\necho '0.60.0 (brew)'\n")
    (bin_dir / "fzf").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    [result] = doctor.check_fzf()
    assert result.level == doctor.FAIL and "0.60.0" in result.text and "0.73.0" in result.text


def test_doctor_lists_the_steps_and_fails_on_errors(env, monkeypatch, capsys):  # noqa: F811
    from tam import doctor

    ran = []
    monkeypatch.setattr(
        doctor,
        "CHECKS",
        [
            lambda: [doctor.Result(doctor.OK, "fine")],
            lambda: [doctor.Result(doctor.FAIL, "broken", "do this", lambda: ran.append(1))],
            lambda: [doctor.Result(doctor.WARN, "odd", "look at that")],
        ],
    )
    assert doctor.doctor() == 1
    out = capsys.readouterr().out
    assert (
        "✓ fine" in out and "✗ broken" in out and "1. do this" in out and "2. look at that" in out
    )
    assert not ran
    doctor.doctor(fix=True)  # stdin is no terminal: every step runs
    assert ran == [1]


def test_doctor_reads_where_an_agent_starts_tams_mcp_server(env, monkeypatch):  # noqa: F811
    from tam import doctor

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env / "claude"))
    assert doctor.mcp_registration("claude") == ""
    (env / "claude").mkdir()
    (env / "claude" / ".claude.json").write_text(
        json.dumps({"mcpServers": {"tam": {"command": "/gone/tam", "args": ["mcp"]}}})
    )
    assert doctor.mcp_registration("claude") == "/gone/tam"
    [result] = doctor._check_mcp(["claude"])
    assert result.level == doctor.FAIL and result.fix == "tam mcp install"
