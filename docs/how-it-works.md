# How it works

```mermaid
flowchart LR
    A["⌥ a"] --> P["tmux pane<br/>tam run → agent"]
    P -- "hook: session id" --> O["pane options"]
    T["tmux hooks"] --> S["tam snapshot<br/>~/.local/state/tam/state.json"]
    O --> S
    S -- "reboot, then tam" --> R["sessions, windows,<br/>splits restored"]
    R -- "Enter" --> X["agent resumes<br/>the same session"]
```

## Why not tmux-resurrect

tmux keeps sessions, windows and running programs in the memory of its server process. It writes nothing to disk, so a reboot ends all of it. [tmux-resurrect](https://github.com/tmux-plugins/tmux-resurrect) and [tmux-continuum](https://github.com/tmux-plugins/tmux-continuum) fill that gap for layouts, and for the layout alone they would be enough. For agents they are not:

- **The conversation.** resurrect restarts a program with the command line it was started with. A pane started with `claude` gets `claude` again: an empty conversation. The session id is not on the command line, and it changes during a session (`/clear`, `/resume`). tam gets the id from the agent's hook and stores it on the pane.
- **Timing.** continuum saves every 15 minutes, so a window opened since the last save is lost. tam saves on every change.
- **Start-up.** resurrect starts every saved program at once. tam's agent panes wait for Enter.
- **Shutdown.** Panes that close before tmux exits could be saved as removed. tam ignores those closes (see [Shutdown](#shutdown)).

Saving and restoring the layout is about 250 lines in tam ([state.py](../src/tam/state.py)). The agent part is what no existing tool covers.

## Saving

`tam setup` adds `run-shell "tam tmux-init"` to `~/.tmux.conf`. `tam tmux-init` registers tmux hooks (new window, split, close, rename, layout change, switching, moving windows between sessions). Each runs `tam snapshot`, which writes the whole tmux server to `~/.local/state/tam/state.json`: sessions, windows with their layouts, and for each pane its directory and agent. The previous version is kept as `state.prev.json`.

An agent pane runs `tam run`, which starts the agent and stores on the pane:

| Pane option | Holds |
|---|---|
| `@tam_harness` | The agent |
| `@tam_session_id` | The agent's session id, set by its hook |
| `@tam_status` | `running`, `working`, `waiting`, `idle`, `exited` or `stopped` |

When the agent exits, `tam run` keeps the pane and waits: Enter resumes, `q` closes.

## Sidebar

The sidebar is a pane running `tam sidebar --pane` (fzf) on the left of every window, 44 columns wide. tam recognises it by that start command. It is saved and restored like any pane, so the saved layout keeps its column.

Showing or hiding is one setting for all windows: `sidebar = "shown"` or `"hidden"` in `config.toml`, copied to the tmux option `@tam_sidebar_shown`. After a new window, a new session, a resize or a closed pane, a tmux hook runs `tam sidebar --ensure`: it adds the sidebar to windows without one, sets its width back to 44 columns, removes it everywhere when hidden, and closes a window with only its sidebar left. The hooks check the option in tmux first, so with the sidebar hidden no Python runs. After a closed pane, `--ensure` waits two seconds, for the same reason as saving does (see [Shutdown](#shutdown)).

Each window has its own sidebar, because a tmux pane belongs to one window. `tam sidebar --refresh` keeps them all current, also those in windows nobody looks at: it gathers the data once and renders each sidebar's list, with its own window as the current one, and sends it over the sidebar's socket (`reload-sync` from a file in `~/.local/state/tam/sidebar/`) only when it changed. A window you switch to therefore already shows the current list. Tmux hooks run it after a window or pane opens or closes, a rename, and a window moving between sessions. Closing from the sidebar or `⌥ w` refreshes the other sidebars before the window closes, so the window tmux moves you to does not show it. One refresh runs at a time; requests meanwhile make it run once more. With six sidebars it takes about 0.2 s. Every 2 seconds the visible sidebar runs it too (fzf's `bg-transform`, which does not block clicks and keys), for what no hook reports: agent status, titles and time since activity. A sidebar in a window no client shows skips that with one tmux call. The command a terminal pane runs comes from one `ps` call per list, because tmux gives only the program's name. `tam tmux-init` restarts every sidebar (`respawn-pane`), because fzf reads its bindings only when it starts.

Each sidebar's fzf listens on a unix socket next to tmux's own socket, in a directory only the user can open. When a window becomes the current one, a tmux hook runs `tam sidebar --refocus`, which sends `pos(n)` there so the sidebar marks the window's own card. `⌥ w` reads the marked line over the same socket (`GET`).

fzf reports which line a click hits, not where on it. A click in a sidebar therefore goes to tmux's `MouseDown1Pane` binding too: it passes the click on to fzf and runs `tam sidebar --mouse` with the word under the mouse (`#{mouse_word}`), so a click on `+ terminal` opens a terminal and a click elsewhere on the line does not. Other panes keep tmux's default binding, and a binding the user set is not replaced.

An agent's card is named after the pane title the agent sets, unless the window was renamed with `Ctrl+r` (window option `@tam_named`, saved in `state.json`). A pane counts as an agent when tam started it or when a known agent's program runs in it, so a `claude` started by hand gets an agent's card as well. While it runs, such a Claude is also saved as an agent, with the session id of the Claude process on the pane's tty (Claude Code's `~/.claude/sessions/<pid>.json`, else tam's `seen` file) and its arguments without `--resume`, `--continue` and `--session-id`, so it is resumed after a reboot. Once it exits, the pane is saved as a terminal again. The links line has the branch's open PR (`gh pr list`) and the open issues and PRs among the GitHub links in the last 3000 lines of the agent pane (`gh api …/issues/<n>`). Claude Code draws on the alternate screen, which has no scrollback, so for a Claude pane tam reads its transcript instead: the links Claude wrote and the PRs it opened. It remembers how far it has read and the links found so far, so each scan reads only what was added, and a link from early in a long session stays on the card. The session is the pane's own, or that of the Claude process on the pane's tty. Both run in a background process and are cached in `~/.local/state/tam/pr/` and `~/.local/state/tam/refs/`, so a reload never waits for GitHub.

## Restoring

After a reboot no tmux server runs. `tam` starts one and recreates every saved session that does not exist, with its windows, splits and directories, then attaches. Shell panes get a shell. Agent panes run `tam run --wait` and resume only when you press Enter in them.

Until `tam` has restored, saving is off. A tmux started some other way after a reboot therefore cannot overwrite the saved state.

## Shutdown

macOS sends SIGTERM to every process at shutdown, not only to tmux. `tam run` ignores SIGTERM so agent panes stay open until tmux exits, and saving after a pane closes waits two seconds and does nothing if tmux is gone by then. Without this, the panes closing first would be saved as removed.

## Claude Code

`tam setup` adds these hooks to `~/.claude/settings.json`:

| Event | Effect |
|---|---|
| `SessionStart` | Records the session id on the pane (and for `tam adopt`); status `idle` |
| `UserPromptSubmit`, `PostToolUse`, `PostToolUseFailure`, `ElicitationResult` | Status `working` |
| `PermissionRequest`, `Elicitation`, `PreToolUse` for `AskUserQuestion` and `ExitPlanMode` | Status `waiting`: Claude cannot go on without you |
| `Stop` | Status `waiting` if the turn's last line ends with `?`, else `idle` |
| `StopFailure` | Status `idle` |

`waiting` means Claude needs an answer from you: a permission, a question or a plan to approve. A finished turn is `idle`. After you allow a tool, no hook fires until the tool has run, so a long command you allowed shows `waiting` until it is done.

The status hooks are plain shell commands that set a tmux option, because `PostToolUse` runs on every tool call. Only `Stop` runs tam (`tam hook claude-stop`, about 0.05 s per turn), to read the turn's last message. Outside tmux they do nothing. `tam setup` replaces the hooks of an earlier tam version, and leaves your own hooks alone.

## Adopting a session

`tam adopt` lists Claude processes outside tmux, and recent conversations. The chosen one is stopped and resumed in a tam window.

The session id of a running Claude comes, in this order, from Claude Code's own session file (`~/.claude/sessions/<pid>.json`, written by recent versions), from tam's `seen` file, or from the newest transcript in the process's directory. The session file also gives the name and status the list shows. Its format is not documented, so tam skips files it cannot read.

Typed inside Claude Code as `! tam adopt`, it moves that session: it reads `CLAUDE_CODE_SESSION_ID`, starts a helper outside Claude's process group, prints a message, and exits. The helper stops Claude, opens the window with `claude --resume`, and the next `tam` attaches to it.

## Earlier sessions

`tam reopen` and the MCP tools `search_sessions` and `reopen` list earlier agent sessions from three places, merged by agent and session id:

- `~/.local/state/tam/closed.jsonl`: agent panes that left tam's saved state while tmux kept running, with the directory, tam's session and window name, and when. Saving runs only while tmux runs, so panes closed by a shutdown are not added. A window moved to another session is not closed. A Claude pane that gets a new session id (`/clear`) adds the earlier conversation.
- Claude Code's transcripts in `~/.claude/projects/`, also for conversations started outside tam. The title is Claude's own (`/rename`, else its generated title).
- Codex's transcripts in `$CODEX_HOME/sessions/` (default `~/.codex`).

Every word searched for must be in the title, directory or tam's names; `--content` also searches the messages. Reopening starts the agent with the exact session (`claude --resume <id>`, `codex resume <id>`) in its directory, in the tmux session it was closed in or the project's. A session that is open in tam already is not opened twice. A Claude started by hand counts as open when its process runs on a tmux pane's tty, which Claude Code's `~/.claude/sessions/<pid>.json` tells. A Claude running outside tmux is left alone: `tam adopt` moves it.

## MCP server

`tam mcp` is an MCP server on stdin and stdout (JSON-RPC, one message per line), written with the standard library. An agent starts it as a child process from its tmux pane, so it reaches the same tmux server and knows the caller's pane (`$TMUX_PANE`). Its tools use the same functions as the sidebar and the CLI: `list_windows`, `new_agent`, `new_terminal`, `close_window`, `close_session`, `rename`, `switch_to`, `send_text`, `search_sessions` and `reopen`. New windows are created with `-d`, so the user's view does not move. Closing the caller's own window or session, or typing into its own pane, needs `self=true`.

`tam mcp install` runs each installed agent's own command (`claude mcp add --scope user`, `codex mcp add`, `gemini mcp add --scope user`) with the path of the tam that runs it, after removing an earlier registration.

The `initialize` response has `instructions`: when to use the tools and which one for what. Claude Code puts a server's instructions in the system prompt. For agents that do not, `tam mcp install` asks whether to add a short note to each registered agent's user-wide instruction file (`CLAUDE.md` in `$CLAUDE_CONFIG_DIR` or `~/.claude`, `AGENTS.md` in `$CODEX_HOME` or `~/.codex`, `~/.gemini/GEMINI.md`). The note sits between `<!-- tam mcp -->` and `<!-- /tam mcp -->`, so a later install replaces it, and `tam mcp uninstall` removes it and leaves the rest of the file as it was.

## Command prompt

`⌥ /` opens tmux's `command-prompt`. The text is put in `display-popup … "tam prompt %%%"` (`%%%` escapes quotes), so it runs as `tam <text>` in a popup, which has a terminal for interactive commands and waits for a key at the end. The prompt keeps its own history.

## Doctor

`tam doctor` runs a list of read-only checks, in this order: tam and the `tam` on PATH, tmux (3.3 or newer), fzf (0.73.0 or newer, for `every(N)` in the sidebar's bindings), the tmux config line, the tmux server's global PATH (`show-environment -g PATH`, which `run-shell`, hooks and the sidebar panes use), tam's keys (`M-/`) and hooks, `@tam_restored` and a sidebar in every window, `state.json`, the agents, Claude Code's hooks (`install_claude_hook` as a dry run), each agent's MCP registration (`.claude.json`, Codex's `config.toml`, Gemini's `settings.json`) and whether its command exists, `gh auth token`, and the iTerm2 Option keys. A check that fails or warns has a step that fixes it; the steps are listed in that order. `--fix` asks before each step that tam can run itself (`brew install` or `brew upgrade`, the tmux config line, the server's PATH, `tmux-init`, `sidebar --ensure`, the Claude hooks, `tam mcp install`), runs it, and checks again. The server's PATH is fixed in the running server with `set-environment -g PATH` and in tmux.conf with a `set-environment` line before tam's line. Without a terminal on stdin, every step runs. The exit code is 1 when a check fails.

## Files

| Path | Contents |
|---|---|
| `~/.local/state/tam/state.json` | Saved tmux layout and agents |
| `~/.local/state/tam/closed.jsonl` | Agent windows closed in tam, for `tam reopen` |
| `~/.local/state/tam/seen/` | Claude sessions seen by the hook, for `tam adopt` |
| `~/.config/tam/config.toml` | `default_agent`, `sidebar` |
| `~/.config/tam/harnesses.toml` | Your own agents and overrides ([Agents](agents.md)) |
