# iterm2-tmux-tree

A native **iTerm2 Toolbelt** sidebar plugin that displays a live, collapsible **`Session ▸ Window ▸ Pane`** tree for **`tmux -CC`** (iTerm2 tmux Control Mode) — while keeping 100% native iTerm2 terminal ergonomics (mouse text selection, `Cmd+C`/`Cmd+V`, native scrollbars, `Cmd+F` search, and native splits).

Zero external PyPI dependencies: runs directly inside iTerm2's bundled Python API runtime using Python's standard library (`asyncio`).

## Features

- **100% Native iTerm2 Terminal UX**: Built for `tmux -CC` so every tmux window is a native iTerm2 tab and every tmux pane is a native iTerm2 split pane — no tmux copy-mode workarounds.
- **Single-Window In-Place Navigation**:
  - Click any **Window** or **Pane** in the active session to jump directly to that exact tab and split pane (automatically restoring hidden windows if buried).
  - Click any node in another **Session** on the same tmux server to switch in-place via `switch-client` inside the same iTerm2 window without cluttering your tab bar.
  - When no `tmux -CC` connection is active yet, automatically discovers detached local tmux sessions so clicking any item attaches via `tmux -CC` in the current window.
- **Works Locally and Over SSH**: Queries tmux state directly over iTerm2's active `TmuxConnection` channel, supporting both local macOS tmux servers and remote servers connected via `ssh -t host 'tmux -CC new -A -s main'`.
- **Live Session Status Badges (`WORK` & `ATTN`)**:
  - **Working (`WORK N`)**: Detects active AI coding agent spinners (Codex, Claude Code, etc. via non-blank Braille spinners in `pane_title`) as well as running foreground commands (`ninja`, `make`, `cargo`, `pytest`, `python3`, etc.), rolling counts up to both window and session rows.
  - **Needs Attention (`ATTN N`)**: Detects tmux `window_bell_flag`, `@agent_notify_groups` unread notifications, prompt-waiting titles, and live iTerm2 per-pane `bellCount` increments on unfocused tabs, with a one-click **`Next Attn`** jump button.
- **Compact `choose-tree` Layout & Single-Active-Window Mode**: Single-pane windows render on **one concise line** (`1: ssh · task title`), expanding child pane rows only for multi-pane splits (`[2p]`). Only the currently active tmux window stays visible in your iTerm2 window; inactive tmux windows are automatically hidden in the background so your tab bar stays clean.
- **`choose-tree` Keyboard Navigation (`Ctrl+b w` / `Ctrl+b s`)**:
  - **Recommended (Zero-Race Native iTerm2 Leader Key)**: Configure iTerm2's native **Leader** shortcut (`Settings → Keys → Key Bindings → Leader = Ctrl+B`) and map Leader sequences to **Invoke Script Function**:
    - `Leader + w` → `tmux_tree_choose_windows()` (`choose-tree -Zw`, expanded windows with `(0)`–`(9)` quick-jump indices)
    - `Leader + s` → `tmux_tree_choose_sessions()` (`choose-tree -Zs`, collapsed sessions)
    - `Leader + a` → `tmux_tree_next_attention()` (jump immediately to oldest unread attention window)
    - `Leader + A` → `tmux_tree_choose_attention()` (attention-only tree view)
  - Because iTerm2 handles **Leader** synchronously inside its native event loop, fast two-key chords can never leak characters into active terminal or AI agent prompts (`^B:OFF` is therefore the safe default for Python-side `Ctrl+b` capture).
  - Inside tree navigation (or when the Toolbelt panel is focused): `j`/`k` or `↑`/`↓` move, `h`/`l` or `←`/`→` or `Space` fold/unfold, `0`–`9` instant jump, `/` live filter, `Enter` select, `q`/`Esc` cancel.
- **Quick Tree Controls**: Search/filter input, `s`/`w` collapse/expand buttons, `All` / `Work` / `Attn` filter pills, show/hide native tabs (`◉`/`◎`), create new window (`+`), and inline rename (`✎`).

## Requirements

- macOS with **iTerm2** (Python API enabled)
- `tmux` (local and/or remote over SSH)

## Installation

1. Run the installer script from this repository:

   ```bash
   chmod +x install.sh uninstall.sh
   ./install.sh
   ```

   `install.sh` performs two actions:
   - Configures recommended iTerm2 preferences (`OpenTmuxWindowsIn=2`, `AutoHideTmuxClientSession=true`, `TmuxDashboardLimit=100`) so `tmux -CC` opens as tabs inside your existing window instead of spawning popups.
   - Symlinks `tmux_tree_autolaunch.py` into `~/Library/Application Support/iTerm2/Scripts/AutoLaunch/iterm2_tmux_tree.py`.

2. Enable iTerm2's Python API:
   - Open **iTerm2 → Settings (`Cmd+,`) → General → Magic → Enable Python API**.
   - If prompted, allow iTerm2 to download its built-in Python runtime.

3. Start the plugin and open the sidebar:
   - In the menu bar, click **Scripts → AutoLaunch → `iterm2_tmux_tree.py`** (or restart iTerm2).
   - Toggle the Toolbelt via **View → Toolbelt → Show Toolbelt** (`Shift+Cmd+B`), then check **View → Toolbelt → Tmux Tree**.

4. Attach to tmux in Control Mode:

   ```bash
   # Local
   tmux -CC new -A -s main

   # Remote over SSH
   ssh -t your-host 'tmux -CC new -A -s main'
   ```

## Architecture

```text
tmux_tree_autolaunch.py      Thin iTerm2 AutoLaunch entrypoint
iterm2_tmux_tree/
├── models.py                Typed dataclasses for Pane, Window, Session, TreeSnapshot
├── parser.py                tmux format parser, ID normalizer, WORKING & ATTN rollup logic
├── nav.py                   Pure-Python `choose-tree` cursor, collapse, filter, and `0-9` state machine
├── keyboard.py              iTerm2 KeystrokeMonitor/KeystrokeFilter + `@iterm2.RPC` handlers
├── local_tmux.py            Local tmux CLI fallback when no -CC connection is attached
├── bridge.py                iTerm2 Python API <-> tmux -CC controller & bellCount tracker
├── server.py                Pure-stdlib asyncio localhost HTTP + Server-Sent Events server
├── daemon.py                iTerm2 Toolbelt registration, focus monitor, and poll loop
└── web/index.html           Self-contained compact Toolbelt WebView UI (dark & light mode)
```

### Keyboard Shortcuts Setup (Native iTerm2 Leader Key + RPC)

To avoid any async keystroke race when typing fast `Ctrl+b s` / `Ctrl+b w` chords inside active AI agent prompts, Python-side `Ctrl+b` interception defaults to **`^B:OFF`**. Instead, bind the plugin's registered `@iterm2.RPC` Script Functions using iTerm2's native **Leader** key (**Settings → Keys → Key Bindings**):

1. Set **Leader** to `Ctrl+B` (or any preferred prefix).
2. Add Key Bindings with Action **Invoke Script Function**:
   - `Leader + w` → `tmux_tree_choose_windows()`
   - `Leader + s` → `tmux_tree_choose_sessions()`
   - `Leader + a` → `tmux_tree_next_attention()`
   - `Leader + A` → `tmux_tree_choose_attention()`

*(Optional: clicking `^B:OFF` in the Toolbelt footer enables experimental Python-side `Ctrl+b` capture without configuring Key Bindings.)*

### Known iTerm2 Constraints

- **Sidebar Position**: iTerm2 docks the Toolbelt strictly on the **right edge** of the window; there is no iTerm2 preference to move the Toolbelt to the left side.
- **Session Switching**: Switching between sessions on the same tmux server issues `switch-client` on the active `-CC` connection, replacing the current window's native tabs in-place while leaving previous sessions running cleanly in the background.

## Troubleshooting & Logs

The daemon writes rotating runtime logs (all actions, session affinity pinning, stray tab consolidation, and errors) to:

```bash
tail -f ~/.local/state/iterm2-tmux-tree/daemon.log
```

You can also view live script output inside iTerm2 under **Scripts → Manage → Console** (`iterm2_tmux_tree.py`).

## Development & Tests

Run the unit test suite with standard Python (no virtual environment required):

```bash
python3 -m unittest discover -s tests -v
```

## Uninstall

```bash
./uninstall.sh
```

## License

MIT License. See [LICENSE](LICENSE).
