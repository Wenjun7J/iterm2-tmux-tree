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
  - **agy Integration**: Configures agy's native title command to expose its real working/idle state, including windows with no title spinner by default. Waiting for tool approval displays `ATTN` instead of `WORK`.
  - **Codex Integration**: Configures native title state items, detects WORK even with animations disabled, and recognizes both blinking phases of `Action Required` as ATTN.
  - **Needs Attention (`ATTN N`)**: Detects tmux `window_bell_flag`, `@agent_notify_groups` unread notifications, prompt-waiting titles, and live iTerm2 per-pane `bellCount` increments on unfocused tabs, with a one-click **`Next Attn`** jump button.
  - **Completion Notifications**: Owns Codex completion callbacks, BEL hooks, deduplication, silent macOS banners, seen acknowledgements and scheduled expiry. Existing `agent-dev` notification entrypoints are migrated in place.
- **Compact `choose-tree` Layout & Single-Active-Window Mode**: Single-pane windows render on **one concise line** (`1: ssh · task title`), expanding child pane rows only for multi-pane splits (`[2p]`). Only the currently active tmux window stays visible in your iTerm2 window; inactive tmux windows are automatically hidden in the background so your tab bar stays clean.
- **`choose-tree` Keyboard Navigation (`Ctrl+b w` / `Ctrl+b s`)**:
  - Works **out-of-the-box (`^B:ON`)** with synchronous modal `KeystrokeFilter` acquisition and zero stray character replay:
    - `Ctrl+b w` — open `choose-tree` expanded windows view with `(0)`–`(9)` quick-jump indices
    - `Ctrl+b s` — open `choose-tree` collapsed sessions view
    - `Ctrl+b c` — create and focus a new tmux window in the active session (auto-hiding the previous tab)
    - `Ctrl+b ,` — rename the active tmux window via a native iTerm2 input sheet
    - `Ctrl+b $` — rename the active tmux session via a native iTerm2 input sheet
    - `Ctrl+b a` — jump immediately to the oldest unread `ATTN` window (preferring unfocused windows over the current window; flashes a footer notice when none are pending)
    - `Ctrl+b A` — open `choose-tree` filtered to `ATTN` sessions/windows only
    - `Ctrl+b Ctrl+b` — forward a literal `Ctrl+b` (`\x02`) to the active terminal pane
  - Click `^B:ON` in the Toolbelt footer to toggle `Ctrl+b` capture at any time, or optionally bind the registered `@iterm2.RPC` Script Functions (`tmux_tree_choose_windows()`, `tmux_tree_choose_sessions()`, `tmux_tree_new_window()`, `tmux_tree_rename_window()`, `tmux_tree_rename_session()`, `tmux_tree_next_attention()`, `tmux_tree_choose_attention()`) in **Settings → Keys → Key Bindings**.
  - Inside choose-tree navigation: `j`/`k` or `↑`/`↓` move, `h`/`l` or `←`/`→` or `Space` fold/unfold, `s`/`w`/`A` switch views, `a` jump to next `ATTN`, `,`/`r`/`$` rename highlighted target, `0`–`9` instant jump, `/` live filter, `Enter` select, `q`/`Esc` cancel.
- **Fixed Session Order with Drag-to-Reorder**: Sessions keep their position instead of jumping to the top when activated or when their status changes; new sessions are appended at the bottom. Drag a session row to move it — the order is stored per session in the tmux option `@tmux_tree_order`, so the sidebar, keyboard navigation and `0`–`9` shortcuts all follow it.
- **Quick Tree Controls**: Search/filter input, `s`/`w` collapse/expand buttons, `All` / `Work` / `Attn` filter pills, show/hide native tabs (`◉`/`◎`), create new window (`+`), and inline rename (`✎`).
- **Unified Agent Configuration**: Includes agy footer metrics/estimates, Codex footer and input settings, optional native tmux presets, and conflict-safe recovery of legacy `agent-dev` checkpoints. See [configuration management](docs/installation.md).

## Requirements

- macOS with **iTerm2** (Python API enabled)
- `tmux` (local and/or remote over SSH)
- Python 3.11+ for installation/uninstallation (stdlib TOML parsing). The sidebar and agy title helper still support Python 3.9+; the sidebar uses iTerm2's bundled runtime.

## Installation

Unified profile management, read-only checks, dry-runs and checkpoint recovery are documented in [Configuration management](docs/installation.md).

1. Run the installer script from this repository:

   ```bash
   chmod +x install.sh uninstall.sh
   ./install.sh
   ```

   `install.sh` delegates to `tmux_tree.py install`:
   - Configures recommended iTerm2 preferences (`OpenTmuxWindowsIn=2`, `AutoHideTmuxClientSession=true`, `TmuxDashboardLimit=100`, `OpenTmuxDashboardIfHiddenWindows=false`) so `tmux -CC` opens as tabs inside your existing window instead of spawning popups.
   - Symlinks `tmux_tree_autolaunch.py` into `~/Library/Application Support/iTerm2/Scripts/AutoLaunch/iterm2_tmux_tree.py`.
   - Configures native working-state titles for the Codex and agy directories in `profiles.json`, preserving status lines, notification callbacks, permissions and other settings.
   - Installs notification callbacks and tmux hooks through the existing compatibility paths, and takes over the existing notification-expiry LaunchAgent. Custom third-party Codex callbacks are preserved.
   - Migrates agy's footer and Codex's display/input templates while preserving account policy. Known legacy tmux base-config links are migrated automatically; custom configurations retain their content and precedence.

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

### agy Working-State Integration

This project owns `iterm2_tmux_tree/agy_title.py`; it does not depend on `agent-dev`.
agy invokes the helper with its native JSON state and publishes the returned terminal title:

| agy state | Title prefix | Sidebar |
| --- | --- | --- |
| `working`, `tool_use`, or legacy `thinking` | `⠋ agy` | WORK |
| `tool_confirmation_pending=true` | `[?] agy` | ATTN |
| `idle`, other states, or missing state | `agy` | No WORK marker |

The helper reads only the supplied state, conversation title and working directory. It does
not inspect transcripts or terminal output, and a persistent agy process alone is not treated
as working. Window and session badges use the existing sidebar aggregation.

To configure titles separately, including on a remote tmux host, run:

```bash
python3 /path/to/iterm2-tmux-tree/iterm2_tmux_tree/agy_title.py --install
```

Existing agy processes may need to exit and resume after their current task to load the new
configuration. No iTerm2 or sidebar restart is required. Keep this repository at its installed
path. Add custom profile directories to `profiles.json`, or use `tmux_tree.py install --component agy --profile /path/to/profile`.

Installation replaces an older `agent-dev` title command with this project's helper, while
leaving its status line and notifications unchanged. The prior title setting is saved in
`.iterm2-tmux-tree-title.json` next to each profile's `settings.json` (not the full account
configuration). Reinstallation is idempotent; uninstallation restores only title settings
that still match what this project installed and preserves subsequent user edits. During
migration, old `agent-dev` entrypoints forward to this project's manager. The original
`agy` component remains title-only; `agy-footer` manages the bottom status line separately.

References: [agy title command](https://antigravity.google/docs/cli/title/),
[native state fields](https://antigravity.google/docs/cli/statusline/#available-json-fields),
[official title example](https://github.com/google-antigravity/antigravity-cli/blob/main/examples/title/title.sh).

### Codex Working-State Integration

The installer manages only `[tui].terminal_title`, using Codex's own live state:

```toml
[tui]
terminal_title = ["spinner", "app-name", "status", "thread", "project"]
```

| Native title | Sidebar |
| --- | --- |
| `codex \| Starting/Working/Thinking \| …` (with or without a spinner) | WORK |
| `codex \| Waiting \| …` | WORK: Codex is waiting for a background command |
| `[ ! ] Action Required \| …` or `[ . ] Action Required \| …` | ATTN: approval or user input is required |
| `codex \| Ready \| …` | No WORK marker; existing unread bell/notification signals still apply |

This uses native title metadata, not process lifetime, screen scraping or conversation logs.
It works across detached sessions and SSH because titles are queried through tmux. Completion
notifications use the notification integration below. The title-only installer does not
replace callbacks or add another sender. Native title state follows
the thread displayed by each Codex TUI, not every internal background thread independently.

Configure titles separately on the host running Codex, or select a custom `CODEX_HOME`:

```bash
python3 /path/to/iterm2-tmux-tree/iterm2_tmux_tree/codex_title.py --install
python3 /path/to/iterm2-tmux-tree/iterm2_tmux_tree/codex_title.py --install --profile /path/to/codex-home
```

The original title setting alone is saved in `.iterm2-tmux-tree-title.json` beside each
`config.toml`. Reinstallation is idempotent; uninstall restores the previous title if it has
not since been edited by the user. Comments and unrelated TOML settings are retained. The
installer rejects unsupported layouts rather than rewriting unrelated settings.

Existing Codex processes load the title configuration when restarted/resumed after their
current task. Restart the Tmux Tree script via iTerm2 Scripts to load the updated parser.
No tmux server restart is needed. Validated with Codex CLI 0.175.0, including a real TUI
with animations disabled, an isolated tmux server and a local mock model.

References: [Codex title configuration](https://developers.openai.com/codex/config-reference/#tui-terminal-title),
[0.175.0 native title rendering](https://github.com/openai/codex/blob/rust-v0.175.0/codex-rs/tui/src/chatwidget/status_surfaces.rs),
[native run-state definitions](https://github.com/openai/codex/blob/rust-v0.175.0/codex-rs/tui/src/chatwidget/statusline_state.rs).

### Notification Chain (Migrated from agent-dev)

`iterm2_tmux_tree/notifications.py` owns Codex completion callbacks, per-thread/turn
deduplication, ordinary BEL notifications, desktop banner grouping, seen acknowledgements
and expiry. The tmux option names and notification group IDs are retained, so existing
unread state and banners remain compatible with the sidebar.

- Codex completion callbacks write BEL to the originating pane's terminal output. They read
  only matching thread metadata for the title. Different internal threads receive separate
  banners; repeated thread/turn callbacks are suppressed. Generic bells are throttled for
  three seconds per window.
- Waiting-for-input notifications continue through native BEL. Codex's completion BEL is
  excluded from its TUI notification list to avoid duplicating the callback. Existing disabled
  notification settings are respected. Account credentials and permission policies are unchanged.
- `terminal-notifier` sends silent macOS banners. Visiting a window withdraws its banner
  groups; expiry runs every ten minutes and removes notices before they exceed 24 hours.
  If `terminal-notifier` is unavailable, tmux unread flags and sidebar ATTN still work.
- Notification clicks first use Tree's native activation API, including hidden-window reveal,
  session switching and the originating pane when the callback supplied it. If Tree is not
  running or has no connection to that server, the previous tmux/AppleScript fallback remains.

Install notifications independently with:

```bash
python3 iterm2_tmux_tree/notification_setup.py --install
```

This retargets `~/.config/tmux/agent-notify.py` and `agent-notify.conf` to this repository.
Already-running agents that cached the old callback path use the new implementation on
their next callback, without a restart. The existing `~/.tmux.conf` notification source
line is reused; a marked source block is added only when missing. Native tmux base settings
and footer scripts are handled by their separate preset/display components.

The LaunchAgent keeps the compatibility label `local.agent-dev.notification-expiry` and
is replaced in place, avoiding duplicate jobs. Its implementation and installation are now
owned by this project. Existing banners may retain old absolute click commands until they
are viewed or expire; keep the old repository during this transition.

The notification ownership record stores only owned settings and compatibility resources in
`~/.local/state/iterm2-tmux-tree/notifications-install.json` (respecting `XDG_STATE_HOME`).
The unified manager additionally creates private operation checkpoints storing only reverse
deltas for managed changes and SHA-256 fingerprints (never full copies of unrelated account
settings or tokens), and prunes completed checkpoints beyond the 10 most recent runs. It
validates the entire plan before writes and rolls back earlier components if a later step fails.
Repeat installation is idempotent. Uninstallation restores prior notification settings while
preserving later edits to other profile settings. A custom `notify` callback is skipped rather
than overwritten.

Use `--home /temporary/home --skip-runtime` for isolated installation checks. For a custom
home, live tmux/launchd activation is always skipped. On the real macOS home, installation
reloads notification hooks and replaces the LaunchAgent; it does not switch live windows or
send test notifications. Errors are logged to `~/.local/state/iterm2-tmux-tree/agent-notify.log`.
The companion `agent-dev` retirement update (`3241f9a`) forwards old commands to this
project. Do not rerun an older checkout that still contains the independent installer.

### Notification Clicks and Read Acknowledgements

The daemon publishes its current localhost port and a private capability token in
`~/.local/state/iterm2-tmux-tree/notification-endpoint.json` (mode `0600`, respecting
`XDG_STATE_HOME`). This also supports an ephemeral HTTP port when the default port is busy.
Notification clicks use the authenticated `/api/notification` endpoint; the token is not
included in the sidebar snapshot or command logs.

Each tmux server gets an in-memory `@iterm2_tmux_tree_server_id` UUID, set atomically only
when absent. Banners record that server generation along with their window and optional pane.
Tree matches the UUID before navigating and rechecks it before activation, so local/SSH
servers with the same `$0`, `@7`, `%7`, PID or socket path cannot be confused. A banner from
a restarted server is rejected instead of opening a reused window ID. Do not copy this
runtime option into persistent tmux configuration.

Sidebar clicks, keyboard navigation and desktop-notification clicks share the bridge's native
activation/acknowledgement path. After a native target is available and activated, Tree syncs
tmux selection and explicitly calls the migrated `seen` handler through that connection.
This withdraws banner groups even when the target window was already selected and no tmux
change hook fires. The handler is idempotent with the existing hooks; the daemon then refreshes
the sidebar. Failed target materialization skips Tree's explicit acknowledgement; native tmux
window/session-change hooks retain their existing acknowledgement behavior.

Acknowledgement retains the existing window-level semantics. Pane IDs improve terminal-pane
selection; they do not select Codex's internal conversation tabs. Remote servers with notification
groups need the compatible `~/.config/tmux/agent-notify.py` handler installed there as well.
If a sent Tree request times out, the click does not additionally execute legacy navigation,
because the first request may still finish. Failures are logged; an unread notification can
be clicked again to retry.

Restart the Tree script once after upgrading to enable the endpoint. Already-running agents
pick up the new notification handler on their next callback without a restart. Older banners
that invoke this project's handler still work, but only newly emitted banners carry the server
generation and originating pane metadata.

## Architecture

```text
tmux_tree.py                 Unified check/install/uninstall/restore/reload CLI
tmux_tree_autolaunch.py      Thin iTerm2 AutoLaunch entrypoint
iterm2_tmux_tree/
├── installation.py          Shared read-only plans, checkpoints and transactional rollback
├── manage.py                Profiles, AutoLaunch, iTerm2 preferences and lifecycle commands
├── models.py                Typed dataclasses for Pane, Window, Session, TreeSnapshot
├── parser.py                tmux format parser, ID normalizer, WORKING & ATTN rollup logic
├── agy_title.py             Native agy state -> terminal title, profile install/uninstall
├── agy_footer.py            agy bottom status-line configuration and old-path migration
├── codex_title.py           Native Codex title configuration, profile install/uninstall
├── codex_display.py         Codex footer/input template and field-level ownership
├── tmux_preset.py           Optional native tmux settings and legacy config migration
├── legacy_backup.py         Conflict-safe legacy archive recovery with inverse checkpoints
├── notifications.py         Completion/BEL callbacks, desktop banners, seen/expiry handling
├── notification_setup.py    Notification profiles, compatibility links and LaunchAgent
├── notification_ipc.py      Private click handoff, daemon discovery and server identity
├── focus-iterm.applescript  Existing notification-click fallback
├── nav.py                   Pure-Python `choose-tree` cursor, collapse, filter, and `0-9` state machine
├── keyboard.py              iTerm2 KeystrokeMonitor/KeystrokeFilter + `@iterm2.RPC` handlers
├── local_tmux.py            Local tmux CLI fallback when no -CC connection is attached
├── bridge.py                iTerm2 Python API <-> tmux -CC controller & bellCount tracker
├── server.py                Pure-stdlib asyncio localhost HTTP + Server-Sent Events server
├── daemon.py                iTerm2 Toolbelt registration, focus monitor, and poll loop
└── web/index.html           Self-contained compact Toolbelt WebView UI (dark & light mode)
```

### Keyboard Shortcuts (`Ctrl+b` Built-In & Optional Custom RPC Bindings)

`Ctrl+b w`, `Ctrl+b s`, `Ctrl+b c`, `Ctrl+b a`, and `Ctrl+b A` are enabled out-of-the-box (`^B:ON` in the Toolbelt footer). When `Ctrl+b` is pressed, the daemon synchronously acquires a modal `KeystrokeFilter` before updating UI state, holds it through window activation, and cancels cleanly without injecting characters on unrecognized follow-up keys (`Ctrl+b Ctrl+b` forwards a single literal `Ctrl+b` to the terminal).

If you prefer custom iTerm2 Key Bindings (**Settings → Keys → Key Bindings** → **Invoke Script Function**), you can click `^B:ON` in the footer to turn off built-in `Ctrl+b` capture and bind any shortcut to these registered `@iterm2.RPC` functions:

- `tmux_tree_choose_windows()`
- `tmux_tree_choose_sessions()`
- `tmux_tree_new_window()`
- `tmux_tree_next_attention()`
- `tmux_tree_choose_attention()`

### Known iTerm2 Constraints

- **Sidebar Position**: iTerm2 docks the Toolbelt strictly on the **right edge** of the window; there is no iTerm2 preference to move the Toolbelt to the left side.
- **Session Switching**: Switching between sessions on the same tmux server issues `switch-client` on the active `-CC` connection, replacing the current window's native tabs in-place while leaving previous sessions running cleanly in the background.

## Troubleshooting & Logs

All iTerm2 windows share WebKit's HTTP/1.1 connection pool. Tree keeps up to four
live event streams open so clicks and new sidebars can still connect. Additional
sidebars receive a snapshot and reconnect after 500 ms until a stream is free.

For local tmux clients, Tree matches the iTerm2 gateway tty to a control client
before using the tmux CLI. Remote connections keep using the iTerm2 control channel.
Window creation has a six-second deadline. If tmux creates a local window but
iTerm2 misses its tab, Tree tries to reopen it. A second `Ctrl+b c` retries
the same window while it is still current and missing. If the command times
out before tmux returns a window ID, check the tree before trying again.

To restart the running iTerm2 AutoLaunch daemon cleanly after updating code:

```bash
./restart.sh
```

The daemon writes rotating runtime logs (all actions, session affinity pinning, stray tab consolidation, and errors) to:

```bash
tail -f ~/.local/state/iterm2-tmux-tree/daemon.log
```

You can also view live script output inside iTerm2 under **Scripts → Manage → Console** (`iterm2_tmux_tree.py`).

## Development & Tests

After each change, run the full regression suite locally from the repository root.
For full coverage use macOS, Python 3.11+, Node.js, tmux and the Xcode Command Line Tools.

```bash
python3 -m unittest discover -s tests -v
```

Check the test summary for skips, especially on other systems or when dependencies
are missing. The suite uses private tmux sockets, temporary
directories and offscreen WebViews. It does not need a running iTerm2 instance.

| Regression test | Behavior protected |
| --- | --- |
| [WebKit](tests/test_webkit.py) | Eight sidebars load, accept clicks and display each other's updates using the real HTML and HTTP server. |
| [Window workflows](tests/test_window_workflow.py) | With a real tmux control client and simulated iTerm2 tabs, switching sessions, opening a window and returning to keyboard navigation work together. A lost tab can be retried without creating duplicates. Switching away cancels the retry. |
| [WebView](tests/test_webview.py) | Rapid clicks keep the last target through list reordering and request failure. Refreshes preserve inline edits. |
| [Keyboard](tests/test_keyboard.py) | The modal filter releases on success, cancellation and errors. Prefix keys do not leak into the shell. |
| [Notification flow](tests/test_notification_flow.py) | A notification activates its original pane and clears the unread state exactly once. |

For a new bug, first reproduce the user action in the closest workflow test.
Check the next action too, including focus, keyboard capture and window count
where applicable.

Optional native Codex integration check (requires local `codex` and `tmux`; no external model
calls, real credentials, notifications or existing tmux sessions):

```bash
python3 tests/native_codex_status.py
python3 tests/native_codex_notifications.py
```

The notification integration check runs real Codex main/fork/temporary-thread callbacks
against the migrated handler and an isolated tmux server; desktop notifications are disabled.

## Uninstall

```bash
./uninstall.sh
```

## License

MIT License. See [LICENSE](LICENSE).
