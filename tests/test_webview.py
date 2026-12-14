"""Behavioral parity tests executing `web/index.html`'s script in Node.js."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Any, Dict, List

from iterm2_tmux_tree.models import NodeStatus, PaneNode, SessionNode, TreeSnapshot, WindowNode
from iterm2_tmux_tree.nav import TreeNavController

INDEX_HTML = Path(__file__).resolve().parent.parent / "iterm2_tmux_tree" / "web" / "index.html"


def _make_many_rows_snapshot() -> TreeSnapshot:
    sessions: List[SessionNode] = []
    for idx in range(7):
        working = 1 if idx == 0 else 0
        attn = 1 if idx == 1 else 0
        status = (
            NodeStatus.ATTENTION.value
            if attn
            else NodeStatus.WORKING.value
            if working
            else NodeStatus.IDLE.value
        )
        win_id = f"@{idx + 1}"
        pane_id = f"%{idx + 1}"
        sessions.append(
            SessionNode(
                session_id=f"${idx}",
                name=f"sess-{idx}",
                attached=(idx == 0),
                iterm_attached=(idx == 0),
                connection_id="local",
                status=status,
                working_count=working,
                attention_count=attn,
                windows=[
                    WindowNode(
                        window_id=win_id,
                        window_index=1,
                        session_id=f"${idx}",
                        name=f"win-{idx}",
                        tmux_active=True,
                        iterm_visible=(idx == 0),
                        status=status,
                        working_count=working,
                        attention_count=attn,
                        panes=[
                            PaneNode(
                                pane_id=pane_id,
                                pane_index=1,
                                window_id=win_id,
                                session_id=f"${idx}",
                                command="zsh",
                                path="/tmp",
                                title=f"title-{idx}",
                                display_title=f"title-{idx}",
                                status=status,
                                tmux_active=True,
                                iterm_focused=(idx == 0),
                            )
                        ],
                    )
                ],
            )
        )
    return TreeSnapshot(
        source="tmux-cc",
        connection_ids=["local"],
        total_sessions=len(sessions),
        working_sessions=1,
        attention_sessions=1,
        total_attention_windows=1,
        sessions=sessions,
    )


def _with_nav(snap: TreeSnapshot, nav: TreeNavController) -> Dict[str, Any]:
    data = snap.to_dict()
    data["nav"] = nav.to_dict(snap)
    return data


def _extract_script() -> str:
    html = INDEX_HTML.read_text(encoding="utf-8")
    match = re.search(r"<script>(.*)</script>", html, flags=re.DOTALL)
    if not match:
        raise AssertionError("Could not locate inline <script> in index.html")
    return match.group(1)


def _run_node_harness(scenario_js: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("Node.js is required for WebView DOM parity tests")
    script = _extract_script()
    harness = r"""
const scriptSrc = process.env.WEBVIEW_SCRIPT;
const payload = JSON.parse(process.env.WEBVIEW_PAYLOAD);

class FakeClassList {
  constructor(el) {
    this._el = el;
    this._set = new Set();
  }
  _syncFrom(str) {
    this._set = new Set((str || "").split(/\s+/).filter(Boolean));
  }
  add(...names) { names.forEach((n) => this._set.add(n)); }
  remove(...names) { names.forEach((n) => this._set.delete(n)); }
  toggle(name, force) {
    if (force === undefined) {
      if (this._set.has(name)) { this._set.delete(name); return false; }
      this._set.add(name); return true;
    }
    if (force) this._set.add(name); else this._set.delete(name);
    return Boolean(force);
  }
  contains(name) { return this._set.has(name); }
  toString() { return Array.from(this._set).join(" "); }
}

class FakeElement {
  constructor(tagName, id = "") {
    this.tagName = tagName.toUpperCase();
    this.id = id;
    this.children = [];
    this.parentNode = null;
    this.dataset = {};
    this.style = {};
    this.value = "";
    this.title = "";
    this.textContent = "";
    this.type = "";
    this.draggable = false;
    this.listeners = {};
    this.classList = new FakeClassList(this);
  }
  get childNodes() { return this.children; }
  get className() { return this.classList.toString(); }
  set className(v) { this.classList._syncFrom(v); }
  set innerHTML(_v) {
    for (const c of this.children) c.parentNode = null;
    this.children = [];
  }
  appendChild(child) {
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  dispatch(type, event = {}) {
    event.type = type;
    event.target = event.target || this;
    event.currentTarget = this;
    event.stopPropagation = event.stopPropagation || (() => {});
    event.preventDefault = event.preventDefault || (() => {});
    for (const fn of (this.listeners[type] || []).slice()) {
      fn(event);
    }
  }
  focus() { document.activeElement = this; }
  blur() {
    if (document.activeElement === this) document.activeElement = document.body;
    this.dispatch("blur");
  }
  select() {}
  scrollIntoView() {}
  _walk(out) {
    out.push(this);
    for (const c of this.children) c._walk(out);
    return out;
  }
  querySelectorAll(sel) {
    const all = this._walk([]).slice(1);
    if (sel.startsWith(".")) {
      const classes = sel.slice(1).split(".");
      return all.filter(el => classes.every(cls => el.classList.contains(cls)));
    }
    const attrMatch = sel.match(/^\[data-row-key="(.+)"\]$/);
    if (attrMatch) {
      return all.filter((el) => el.dataset.rowKey === attrMatch[1]);
    }
    return [];
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const byId = {};
for (const [id, tag, filter] of [
  ["treeContainer", "div", null],
  ["searchInput", "input", null],
  ["filterAll", "button", "all"],
  ["filterWork", "button", "working"],
  ["filterAttn", "button", "attention"],
  ["nextAttnBtn", "button", null],
  ["footer", "div", null],
  ["statusText", "span", null],
  ["prefixToggleBtn", "button", null],
  ["modeSessionsBtn", "button", null],
  ["modeWindowsBtn", "button", null],
  ["refreshBtn", "button", null],
]) {
  const el = new FakeElement(tag, id);
  if (filter) el.dataset.filter = filter;
  byId[id] = el;
}

const docListeners = {};
const winListeners = {};
global.CSS = { escape: (s) => s };
global.localStorage = { getItem: () => null, setItem: () => {} };
global.document = {
  body: new FakeElement("body"),
  activeElement: null,
  getElementById: (id) => byId[id] || null,
  createElement: (tag) => new FakeElement(tag),
  createTextNode: (t) => { const e = new FakeElement("#text"); e.textContent = t; return e; },
  addEventListener: (type, fn) => { (docListeners[type] = docListeners[type] || []).push(fn); },
  querySelectorAll: (sel) => byId.treeContainer.querySelectorAll(sel),
  querySelector: (sel) => byId.treeContainer.querySelector(sel),
};
document.activeElement = document.body;
global.window = {
  location: { search: "?token=test-token", reload: () => {} },
  addEventListener: (type, fn) => { (winListeners[type] = winListeners[type] || []).push(fn); },
};

let lastEventSource = null;
global.EventSource = class FakeEventSource {
  static CONNECTING = 0;
  static CLOSED = 2;
  constructor(url) {
    this.url = url;
    lastEventSource = this;
  }
  close() {}
};

const fetched = [];
let nextActionResponse = () => ({ ok: true });
global.fetch = async (url, opts) => {
  fetched.push({ url, opts });
  if (url.startsWith("/api/tree")) {
    return { ok: false, json: async () => ({}) };
  }
  const res = await nextActionResponse(url, opts);
  return { ok: true, json: async () => res };
};

function emitDoc(type, ev = {}) {
  for (const fn of (docListeners[type] || [])) fn(ev);
}
function emitWin(type, ev = {}) {
  for (const fn of (winListeners[type] || [])) fn(ev);
}
function pushSnap(snap) {
  lastEventSource.onmessage({ data: JSON.stringify(snap) });
}
function collectRows() {
  const rows = byId.treeContainer.querySelectorAll(".row");
  return rows.map((row) => {
    const keyEl = row.querySelector(".shortcut-tag");
    const raw = keyEl ? keyEl.textContent : null;
    return {
      rowKey: row.dataset.rowKey,
      shortcut: raw && raw.startsWith("(") && raw.endsWith(")") ? raw.slice(1, -1) : raw,
      isCursor: row.classList.contains("nav-cursor"),
      el: row,
    };
  });
}

eval(scriptSrc);

(async () => {
  const result = await (async () => {
""" + scenario_js + r"""
  })();
  process.stdout.write(JSON.stringify(result));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node, "-e", harness],
        env={
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
            "WEBVIEW_SCRIPT": script,
            "WEBVIEW_PAYLOAD": json.dumps(payload),
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node harness failed (rc={proc.returncode}):\n{proc.stderr}")
    return json.loads(proc.stdout)


class TestWebViewParity(unittest.TestCase):
    def test_rapid_clicks_keep_last_target_across_refresh_and_failed_request(self) -> None:
        result = _run_node_harness(
            """
            pushSnap(payload);
            const click = index => document.querySelectorAll(".window-row")[index].dispatch("click");
            const calls = () => fetched.filter(f => f.url.startsWith("/api/action"))
                                      .map(f => JSON.parse(f.opts.body));
            const tick = () => new Promise(resolve => setImmediate(resolve));
            let finish;
            nextActionResponse = () => new Promise(resolve => { finish = resolve; });
            click(0);
            click(1);
            click(2);
            const inFlight = calls().length;
            // A push replaces the DOM and changes row order while the first
            // request is still pending. The last click must keep its identity.
            payload.sessions.reverse();
            pushSnap(payload);
            nextActionResponse = () => ({ok: true});
            finish({ok: false, error: "Action timed out"});
            await tick();
            const stillActivating = document.querySelectorAll(".activating").length;
            click(0);
            await tick();
            return {inFlight, stillActivating, calls: calls()};
            """,
            _make_many_rows_snapshot().to_dict(),
        )
        self.assertEqual(result["inFlight"], 1)
        self.assertEqual(result["stillActivating"], 0)
        self.assertEqual(result["calls"], [
            {"action": "activate", "connection_id": "local", "session_id": f"${i}",
             "window_id": f"@{i + 1}", "pane_id": f"%{i + 1}"}
            for i in (0, 2, 6)
        ])

    def test_short_stream_keeps_native_retry_and_does_not_issue_extra_get(self) -> None:
        snap = _make_many_rows_snapshot().to_dict()
        result = _run_node_harness("""
const stream = lastEventSource;
const timers = [];
global.setTimeout = (fn, delay) => timers.push({fn, delay});
pushSnap(payload);
stream.readyState = EventSource.CONNECTING;
stream.onerror();
const reconnecting = timers.length;
payload.sessions = [];
pushSnap(payload);
const rows = collectRows().length;
stream.readyState = EventSource.CLOSED;
stream.onerror();
timers[0].fn();
return {reconnecting, rows, newSource: stream !== lastEventSource, fetches: fetched.length};
""", snap)
        self.assertEqual(result, {"reconnecting": 0, "rows": 0, "newSource": True, "fetches": 0})

    def test_choose_tree_rows_and_shortcuts_match_daemon_past_10_and_ignore_status_pill(
        self,
    ) -> None:
        snap = _make_many_rows_snapshot()
        nav = TreeNavController()
        nav.open_nav(snap, "windows")
        daemon_windows = nav.build_visible_items(snap)
        snap_windows = _with_nav(snap, nav)

        nav.open_nav(snap, "sessions")
        daemon_sessions = nav.build_visible_items(snap)
        snap_sessions = _with_nav(snap, nav)

        nav.open_nav(snap, "attention")
        # Collapse session $1 in attention mode to verify forceExpand obeys nav.collapsed_keys.
        nav.handle_nav_key(snap, "h")  # jump from w:@2 to s:$1
        nav.handle_nav_key(snap, "h")  # collapse s:$1
        daemon_attention = nav.build_visible_items(snap)
        snap_attention = _with_nav(snap, nav)

        res = _run_node_harness(
            """
            // Select the Work pill first (only 1 of 7 sessions is working).
            byId.filterWork.dispatch("click");
            pushSnap(payload.snap_windows);
            const winRows = collectRows().map(({ rowKey, shortcut }) => ({ rowKey, shortcut }));

            pushSnap(payload.snap_sessions);
            const sessRows = collectRows().map(({ rowKey, shortcut }) => ({ rowKey, shortcut }));

            pushSnap(payload.snap_attention);
            const attnRows = collectRows().map(({ rowKey, shortcut }) => ({ rowKey, shortcut }));
            return { winRows, sessRows, attnRows, sseUrl: lastEventSource.url };
            """,
            {
                "snap_windows": snap_windows,
                "snap_sessions": snap_sessions,
                "snap_attention": snap_attention,
            },
        )

        self.assertEqual(res["sseUrl"], "/api/events?token=test-token")
        # 14 rows total: rows 0..9 have "0".."9", rows 10..13 MUST have null (no duplicate "0").
        self.assertEqual(len(daemon_windows), 14)
        self.assertEqual(
            res["winRows"],
            [{"rowKey": it.key, "shortcut": it.shortcut} for it in daemon_windows],
        )
        self.assertEqual([r["shortcut"] for r in res["winRows"][10:]], [None, None, None, None])

        # Sessions mode ignores the Work pill and matches daemon rows + shortcuts identically.
        self.assertEqual(
            res["sessRows"],
            [{"rowKey": it.key, "shortcut": it.shortcut} for it in daemon_sessions],
        )

        # Attention mode obeys nav.collapsed_keys (session $1 collapsed -> only s:local:$1 visible).
        self.assertEqual(
            res["attnRows"],
            [{"rowKey": it.key, "shortcut": it.shortcut} for it in daemon_attention],
        )

    def test_search_input_syncs_around_nav_and_error_banner_displays_server_message(self) -> None:
        snap = _make_many_rows_snapshot()
        snap.message = "ssh: TimeoutError"
        nav = TreeNavController()
        snap_idle = _with_nav(snap, nav)

        nav.open_nav(snap, "windows")
        snap_nav_open = _with_nav(snap, nav)
        nav.handle_nav_key(snap, "/")
        for ch in "sess-2":
            nav.handle_nav_key(snap, ch)
        snap_nav_filtered = _with_nav(snap, nav)
        nav.close_nav()
        snap_nav_closed = _with_nav(snap, nav)

        res = _run_node_harness(
            """
            pushSnap(payload.snap_idle);
            const bannerText = byId.treeContainer.querySelector(".error-banner").textContent;

            // User filters search box manually to "sess-0".
            byId.searchInput.value = "sess-0";
            byId.searchInput.dispatch("input");
            const rowsBeforeNav = collectRows().map((r) => r.rowKey);

            // Opening choose-tree shows nav's filter_query (""), then "sess-2".
            pushSnap(payload.snap_nav_open);
            const inputWhileNavOpen = byId.searchInput.value;
            pushSnap(payload.snap_nav_filtered);
            const inputWhileNavFiltered = byId.searchInput.value;

            // Closing choose-tree restores the user's previous searchQuery ("sess-0") in the box.
            pushSnap(payload.snap_nav_closed);
            const inputAfterNavClosed = byId.searchInput.value;
            const rowsAfterNavClosed = collectRows().map((r) => r.rowKey);

            return {
              bannerText,
              rowsBeforeNav,
              inputWhileNavOpen,
              inputWhileNavFiltered,
              inputAfterNavClosed,
              rowsAfterNavClosed,
            };
            """,
            {
                "snap_idle": snap_idle,
                "snap_nav_open": snap_nav_open,
                "snap_nav_filtered": snap_nav_filtered,
                "snap_nav_closed": snap_nav_closed,
            },
        )

        self.assertEqual(res["bannerText"], "ssh: TimeoutError")
        self.assertEqual(res["rowsBeforeNav"], ["s:local:$0", "w:local:$0:@1"])
        self.assertEqual(res["inputWhileNavOpen"], "")
        self.assertEqual(res["inputWhileNavFiltered"], "sess-2")
        self.assertEqual(res["inputAfterNavClosed"], "sess-0")
        self.assertEqual(res["rowsAfterNavClosed"], ["s:local:$0", "w:local:$0:@1"])

    def test_inline_rename_defers_blur_and_error_rerenders(self) -> None:
        snap = _make_many_rows_snapshot()
        nav = TreeNavController()
        snap_idle = _with_nav(snap, nav)

        res = _run_node_harness(
            """
            pushSnap(payload.snap_idle);

            // 1. Trigger an action whose response arrives AFTER inline rename is opened.
            let resolveLateAction;
            nextActionResponse = () => new Promise((resolve) => { resolveLateAction = resolve; });
            byId.refreshBtn.dispatch("click");

            // Open inline rename on first session row (via the rename icon button).
            const firstRow = collectRows()[0].el;
            const renameBtn = firstRow.querySelectorAll(".icon-btn").find((b) => b.title.includes("Rename"));
            renameBtn.dispatch("click");
            const renameInput = byId.treeContainer.querySelector(".rename-input");
            const inputPresentBeforeError = Boolean(renameInput);

            // 2. The late failed action resolves while inline rename is open: must NOT wipe the input.
            resolveLateAction({ ok: false, error: "late error" });
            await new Promise((r) => setTimeout(r, 15));
            const inputStillSameAfterError =
              byId.treeContainer.querySelector(".rename-input") === renameInput;

            // 3. Clicking another row fires pointerdown BEFORE blur on the rename input.
            const targetRowBeforeBlur = collectRows()[2].el;
            emitDoc("pointerdown");
            renameInput.blur();
            const targetRowStillAttachedDuringClick =
              targetRowBeforeBlur.parentNode !== null &&
              byId.treeContainer.querySelectorAll(".row")[2] === targetRowBeforeBlur;

            // Dispatch click on the second row and release pointer.
            nextActionResponse = () => ({ ok: true });
            targetRowBeforeBlur.dispatch("click");
            emitWin("pointerup");
            await new Promise((r) => setTimeout(r, 15));

            const inputRemovedAfterRelease = !byId.treeContainer.querySelector(".rename-input");
            const activateCalls = fetched
              .filter((f) => f.url.startsWith("/api/action"))
              .map((f) => JSON.parse(f.opts.body));
            return {
              inputPresentBeforeError,
              inputStillSameAfterError,
              targetRowStillAttachedDuringClick,
              inputRemovedAfterRelease,
              activateCalls,
            };
            """,
            {"snap_idle": snap_idle},
        )

        self.assertTrue(res["inputPresentBeforeError"])
        self.assertTrue(res["inputStillSameAfterError"])
        self.assertTrue(res["targetRowStillAttachedDuringClick"])
        self.assertTrue(res["inputRemovedAfterRelease"])
        self.assertEqual(res["activateCalls"][-1]["action"], "activate")
        self.assertEqual(res["activateCalls"][-1]["session_id"], "$1")


if __name__ == "__main__":
    unittest.main()
