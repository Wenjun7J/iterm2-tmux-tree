#!/usr/bin/env python3
"""Bridge native tmux bells across sessions; tmux owns the unread state."""

import argparse
import fcntl
import getpass
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import zlib
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

if __package__:
    from .notification_ipc import open_in_tree, server_id_args, valid_server_id
else:
    # The compatibility entrypoint is a symlink in ~/.config/tmux.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from notification_ipc import open_in_tree, server_id_args, valid_server_id

LOG = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "iterm2-tmux-tree/agent-notify.log"
LOG_LIMIT = 64 * 1024
# Generic bells from one window within this many seconds produce one message.
THROTTLE_SECONDS = 3
BELL_TIME = "@agent_notify_at"
EVENTS = "@agent_notify_events"
SEEN = "@agent_notify_codex_seen"
GROUPS = "@agent_notify_groups"
# Desktop banners nobody updated or visited for this long are withdrawn.
EXPIRY_SECONDS = 24 * 3600
NOTIFIER = shutil.which("terminal-notifier") or "/opt/homebrew/bin/terminal-notifier"


@contextmanager
def event_lock():
    # Native hooks and Codex callbacks may arrive together for one window.
    with open(__file__) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read_records(value):
    try:
        records = json.loads(value)
        return records if isinstance(records, list) else []
    except (ValueError, TypeError):
        return []


def clean_title(value):
    return " ".join("".join(c for c in value if c.isprintable() or c.isspace()).split())[:120]


def codex_title(home, thread_id):
    # Read only the matching thread's metadata, never its messages or transcript.
    databases = sorted(home.glob("state_*.sqlite"),
                       key=lambda p: int(p.stem.split("_")[-1])
                       if p.stem.split("_")[-1].isdigit() else -1, reverse=True)
    for path in databases:
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
                fields = [field for field in ("name", "title") if field in columns]
                if not fields:
                    continue
                row = db.execute("SELECT " + ", ".join(fields) + " FROM threads WHERE id = ?",
                                 (thread_id,)).fetchone()
                if row:
                    for value in row:
                        if isinstance(value, str) and clean_title(value):
                            return clean_title(value)
        except (OSError, sqlite3.Error):
            continue
    # Temporary /btw threads may not have a persistent database record.
    return "Codex 会话 " + thread_id[-8:]


class Tmux:
    def __init__(self, socket):
        self.socket = socket
        self.command = [shutil.which("tmux") or "/opt/homebrew/bin/tmux", "-S", socket]

    def run(self, *args):
        result = subprocess.run(
            [*self.command, *args], capture_output=True, text=True, timeout=5
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip())
        return result.stdout.rstrip("\n")

    def windows(self):
        fields = ("session_id", "window_id", "window_bell_flag", BELL_TIME,
                  "window_index", "session_name")
        output = self.run("list-windows", "-a", "-F", "\t".join("#{" + f + "}" for f in fields))
        return [dict(zip(fields, line.split("\t", len(fields) - 1)))
                for line in output.splitlines()]

    def clients(self):
        output = self.run("list-clients", "-F", "#{client_name}\t#{window_id}\t#{pane_id}")
        return [line.split("\t", 2) for line in output.splitlines()]

    def server_id(self):
        identity = self.run(*server_id_args()).strip()
        if not valid_server_id(identity):
            raise RuntimeError("Invalid tmux server identity")
        return identity

    def window_title(self, window_id):
        # A bell identifies a window, not its emitting pane. Use the agent's
        # pane title only for a single-pane window; otherwise use the window name.
        title = self.run(
            "display-message", "-p", "-t", window_id,
            "#{?#{==:#{window_panes},1},"
            "#{?#{==:#{pane_title},#{host}},#{window_name},#{pane_title}},#{window_name}}",
        )
        title = " ".join(title.split())
        title = re.sub(r"^[\u2800-\u28ff]\s*", "", title)
        title = title.removesuffix(f" | {getpass.getuser()}")
        title = title.removesuffix(" - GitHub Copilot")
        if title in {"agy", "codex", "copilot", "node", "sh", "zsh", "bash", "fish", "tmux", "[tmux]"}:
            return ""
        return title

    def message(self, client, text):
        # display-message expands tmux formats; names must remain literal text.
        text = text.replace("#", "##")
        self.run("display-message", "-c", client, "-d", "5000", text)

    def refresh_status(self, clients):
        # Other sessions' status lines are otherwise redrawn only every
        # status-interval, leaving the badge stale.
        for client in clients:
            try:
                self.run("refresh-client", "-S", "-t", client)
            except RuntimeError:
                pass

    def take_events(self, window_id):
        # Drain all thread events together. Unlike generic bells, completions
        # from different threads must not be swallowed by window throttling.
        with event_lock():
            events = read_records(self.run("show-options", "-wqv", "-t", window_id, EVENTS))
            if events:
                self.run("set-option", "-wu", "-t", window_id, EVENTS)
            now = time.time()
            last = bell_time(self.run("show-options", "-wqv", "-t", window_id, BELL_TIME))
            if not events and 0 <= now - last < THROTTLE_SECONDS:
                return []
            self.run("set-option", "-w", "-t", window_id, BELL_TIME, f"{now:.3f}")
            return events or [None]

    def codex_complete(self, payload, home):
        if payload.get("type") != "agent-turn-complete":
            return
        thread_id, turn_id = payload.get("thread-id"), payload.get("turn-id")
        if not isinstance(thread_id, str) or not re.fullmatch(r"[\w-]{1,128}", thread_id):
            return
        if not isinstance(turn_id, str) or not turn_id or len(turn_id) > 256:
            return
        pane = os.environ.get("TMUX_PANE", "")
        if not re.fullmatch(r"%\d+", pane):
            return
        window_id, tty = self.run("display-message", "-p", "-t", pane,
                                  "#{window_id}\t#{pane_tty}").split("\t", 1)
        event = {"thread": thread_id, "turn": turn_id, "title": codex_title(home, thread_id), "pane": pane}
        # Writing to the pane's PTY is terminal output, not keyboard input.
        # tmux then owns the bell flag and clears it on visiting the window.
        if not tty.startswith("/dev/"):
            return
        fd = os.open(tty, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            if not os.isatty(fd):
                return
            with event_lock():
                key = [thread_id, turn_id]
                seen = read_records(self.run("show-options", "-pqv", "-t", pane, SEEN))
                if key in seen:
                    return
                events = read_records(self.run("show-options", "-wqv", "-t", window_id, EVENTS))
                events.append(event)
                self.run("set-option", "-w", "-t", window_id, EVENTS,
                         json.dumps(events, ensure_ascii=False))
                os.write(fd, b"\a")
                self.run("set-option", "-p", "-t", pane, SEEN,
                         json.dumps((seen + [key])[-256:]))
        finally:
            os.close(fd)
        # Also drain directly: this works while the window is already visible
        # and with tmux configurations that do not run alert-bell in that case.
        # The lock and bell throttle make the concurrent native hook a no-op.
        self.bell(window_id)

    def bell(self, window_id):
        matches = [w for w in self.windows() if w["window_id"] == window_id]
        if not matches:
            return
        events = self.take_events(window_id)
        if not events:
            return
        places = ", ".join(label(w) for w in matches)
        clients = self.clients()
        self.refresh_status(client for client, _, _ in clients)
        for event in events:
            title = event["title"] if event else self.window_title(window_id)
            heading = places + (" · " + title if title else "")
            state = "本轮已完成" if event else "需要查看"
            for client, current_window, _ in clients:
                if current_window != window_id:
                    self.message(client, f"{state} {heading} · Ctrl-b a 跳转 / Ctrl-b A 列表")
            body = (f"本轮已完成（会话 {event['thread'][-8:]}）。回到 tmux，按 Ctrl-b a 跳转；"
                    "若有多个内部标签，请按名称选择。" if event else
                    "有新结果或需要你的反馈。回到 tmux，按 Ctrl-b a 跳转，或 Ctrl-b A 选择窗口。")
            # One group per window and thread: a newer banner replaces the
            # older one, while other windows and threads keep their own.
            group = "agent-notify-{:08x}-{}-{}".format(
                zlib.crc32(self.socket.encode()), window_id, event["thread"] if event else "bell")
            if not os.access(NOTIFIER, os.X_OK) or self.run("show-options", "-gqv", "@agent_notify_desktop") != "on":
                continue
            with event_lock():
                # Arm the visit hook before submitting to Notification Center.
                groups = read_records(self.run("show-options", "-wqv", "-t", window_id, GROUPS))
                added = group not in groups
                if added:
                    self.set_groups(window_id, groups + [group])
                if not desktop_notification(self, heading, body, window_id, group,
                                            pane_id=event.get("pane") if event else None) and added:
                    self.set_groups(window_id, groups)

    def set_groups(self, window_id, groups):
        if groups:
            self.run("set-option", "-w", "-t", window_id, GROUPS, json.dumps(groups))
        else:
            self.run("set-option", "-wu", "-t", window_id, GROUPS)

    def seen(self, window_id):
        # Visiting a window acknowledges it in tmux; withdraw its banners too
        # so Notification Center does not accumulate handled notifications.
        with event_lock():
            groups = read_records(self.run("show-options", "-wqv", "-t", window_id, GROUPS))
            for group in groups:
                if isinstance(group, str) and group.startswith("agent-notify-") and os.access(NOTIFIER, os.X_OK):
                    subprocess.run([NOTIFIER, "-remove", group], capture_output=True, timeout=5, check=True)
            if groups:
                self.set_groups(window_id, [])

    def open_window(self, window_id, *, pane_id=None, expected_server_id=None):
        identity = self.server_id()
        if expected_server_id and identity != expected_server_id:
            log_line(f"open {window_id}: notification belongs to a previous tmux server")
            return
        result = open_in_tree(identity, window_id, pane_id)
        if result is not None:
            if not result.get("ok"):
                log_line(f"open {window_id}: {result.get('error', 'Tree activation failed')}")
            return
        terminal = self.run("show-options", "-gqv", "@agent_notify_terminal")
        matches = [w for w in self.windows() if w["window_id"] == window_id]
        if not matches:
            log_line(f"open {window_id}: window no longer exists")
            focus_terminal(terminal, "")
            return
        output = self.run("list-clients", "-F",
                          "#{client_activity}\t#{client_flags}\t#{session_id}\t#{client_name}\t#{client_tty}")
        clients = [line.split("\t") for line in output.splitlines()]
        interactive = [row for row in clients if "control-mode" not in row[1].split(",")]
        if not clients:
            focus_terminal(terminal, "")
            return
        _, _, current, client, tty = max(
            interactive or clients, key=lambda row: ("focused" in row[1].split(","), bell_time(row[0])))
        sessions = [w["session_id"] for w in matches]
        session = current if current in sessions else sessions[0]
        target = f"{session}:{window_id}"
        self.run("switch-client", "-c", client, "-t", target, ";", "select-window", "-t", target)
        if pane_id and re.fullmatch(r"%\d+", pane_id):
            actual_window = self.run("display-message", "-p", "-t", pane_id, "#{window_id}")
            if actual_window == window_id:
                self.run("select-pane", "-t", pane_id)
        locations = self.run("list-clients", "-F", "#{client_name}\t#{session_id}:#{window_id}")
        if f"{client}\t{target}" not in locations.splitlines():
            log_line(f"open {window_id}: {client} did not reach {target}")
            return
        focus_terminal(terminal, tty)
        # Also handles a repeated click on the already-selected window: no change hook fires.
        self.seen(window_id)
        self.refresh_status(row[3] for row in clients)


def focus_terminal(terminal, tty):
    if not terminal:
        return
    if terminal == "com.googlecode.iterm2" and tty.startswith("/dev/"):
        # Opening the app alone leaves the previously visible iTerm tab selected.
        script = Path(__file__).resolve().with_name("focus-iterm.applescript")
        try:
            result = subprocess.run(["/usr/bin/osascript", str(script), tty],
                                    capture_output=True, text=True, timeout=5)
            if result.returncode == 0 and result.stdout.strip() == "selected":
                return
            log_line(f"open: could not select iTerm tab for {tty}")
        except subprocess.TimeoutExpired:
            log_line(f"open: iTerm tab selection timed out for {tty}")
    subprocess.run(["/usr/bin/open", "-b", terminal], capture_output=True, timeout=5)


def bell_time(value):
    try:
        return float(value)
    except ValueError:
        return 0.0


def label(window):
    return f"{window['session_name']}:{window['window_index']}"


def log_line(text):
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if LOG.exists() and LOG.stat().st_size > LOG_LIMIT:
            LOG.unlink()
        with LOG.open("a") as log:
            log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}: {text}\n")
    except OSError:
        pass


def log_error(error):
    # Codex puts messages in its JSON argv; never copy argv into logs.
    log_line(f"{type(error).__name__}: {error}")


def remove_notifications_before(cutoff):
    if not os.access(NOTIFIER, os.X_OK):
        return 0
    with event_lock():
        listing = subprocess.run([NOTIFIER, "-list", "ALL"], capture_output=True,
                                 encoding="utf-8", errors="replace", timeout=5, check=True).stdout
        removed = 0
        for line in listing.splitlines():
            fields = line.split("\t")
            if len(fields) != 5 or fields[1] != "tmux Agent 提醒" or not fields[0].startswith("agent-notify-"):
                continue
            try:
                delivered = datetime.strptime(fields[-1].strip(), "%Y-%m-%d %H:%M:%S %z")
            except ValueError:
                continue
            if delivered.timestamp() <= cutoff:
                subprocess.run([NOTIFIER, "-remove", fields[0]], capture_output=True, timeout=5, check=True)
                removed += 1
        return removed


def desktop_notification(tmux, places, body, window_id, group, *, pane_id=None):
    command = [sys.executable, str(Path(__file__).resolve()),
               "--socket", tmux.socket, "--server-id", tmux.server_id()]
    if pane_id and re.fullmatch(r"%\d+", pane_id):
        command.extend(["--pane", pane_id])
    click = shlex.join([*command, "open", window_id])
    # A Script Editor fallback cannot route clicks or withdraw expired items.
    # Native tmux messages and unread flags have already been delivered.
    try:
        sent = subprocess.run([NOTIFIER, "-title", "tmux Agent 提醒", "-subtitle", places,
                               "-message", body, "-group", group, "-execute", click],
                              capture_output=True, timeout=5)
        if sent.returncode == 0:
            return True
        log_line(f"desktop {window_id}: terminal-notifier exited {sent.returncode}")
    except (OSError, subprocess.TimeoutExpired) as error:
        log_line(f"desktop {window_id}: {type(error).__name__}")
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", default=os.environ.get("TMUX", "").rsplit(",", 2)[0])
    parser.add_argument("--codex-home", type=Path,
                        default=Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))))
    parser.add_argument("--server-id", help="Server generation recorded when the banner was sent")
    parser.add_argument("--pane", help="Originating tmux pane, when supplied by the completion callback")
    parser.add_argument("action", choices=("bell", "next", "list", "codex", "open", "seen", "expire"))
    parser.add_argument("target", help="Window/client id, Codex notification JSON, or expiry sweep interval in minutes")
    args = parser.parse_args()
    if args.action == "expire":
        interval = int(args.target) * 60
        if interval <= 0 or 3600 % interval:
            parser.error("expiry interval must divide an hour")
        # Withdraw on the last scheduled sweep before a banner would exceed 24h.
        next_sweep = (int(time.time()) // interval + 1) * interval
        try:
            remove_notifications_before(next_sweep - EXPIRY_SECONDS)
        except (OSError, subprocess.SubprocessError) as error:
            log_error(error)
            sys.exit(1)
        return
    if not args.socket:
        return
    tmux = Tmux(args.socket)
    if args.action == "codex":
        payload = json.loads(args.target)
        if isinstance(payload, dict):
            tmux.codex_complete(payload, args.codex_home)
        return
    if args.action == "bell":
        tmux.bell(args.target)
        return
    if args.action == "open":
        tmux.open_window(args.target, pane_id=args.pane, expected_server_id=args.server_id)
        return
    if args.action == "seen":
        tmux.seen(args.target)
        return

    # Query the native flags each time: closed/renumbered windows cannot leave
    # stale records, and visiting a window acknowledges it in tmux itself.
    pending = [w for w in tmux.windows() if w["window_bell_flag"] == "1"]
    if not pending:
        tmux.message(args.target, "目前没有待查看的提醒")
        return
    if args.action == "next":
        # Longest-waiting notification first.
        window = min(pending, key=lambda w: bell_time(w[BELL_TIME]))
        tmux.run("switch-client", "-c", args.target, "-t",
                 f"{window['session_id']}:{window['window_id']}")
        tmux.refresh_status(client for client, _, _ in tmux.clients())
    else:
        for client, _, pane in tmux.clients():
            if client == args.target:
                tmux.run("choose-tree", "-Zw", "-t", pane, "-f", "#{window_bell_flag}")
                break


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.SubprocessError, OSError, ValueError) as error:
        # A client or window may disappear while a background bell hook runs.
        # Do not open tmux's output/view mode over an active agent on that race;
        # record the failure instead so real misconfiguration is diagnosable.
        log_error(error)
