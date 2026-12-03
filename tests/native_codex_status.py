"""Optional native Codex title check using isolated tmux and a local mock model.

Run: python3 tests/native_codex_status.py
No real account credentials, external models, or existing tmux sessions are used.
"""

import http.server
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from iterm2_tmux_tree.installation import apply
from iterm2_tmux_tree.manage import build_plan
from iterm2_tmux_tree.parser import classify_pane_status


@unittest.skipUnless(shutil.which("codex") and shutil.which("tmux"), "Requires Codex and tmux")
class NativeCodexStatus(unittest.TestCase):
    def test_ready_working_and_approval_without_animations(self):
        with tempfile.TemporaryDirectory(prefix="codex-title-", dir="/tmp") as temporary:
            root = Path(temporary)
            profile = root / ".codex"
            profile.mkdir()
            work = root / "work"
            work.mkdir()
            started = threading.Event()
            finish = threading.Event()
            request_approval = threading.Event()

            class MockModel(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_POST(self):
                    request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                    started.set()
                    if request_approval.is_set():
                        request_approval.clear()
                        names = {tool.get("name") for tool in request.get("tools", [])}
                        name = "exec_command" if "exec_command" in names else "shell_command"
                        arguments = {
                            "cmd" if name == "exec_command" else "command": "printf synthetic-test",
                            "sandbox_permissions": "require_escalated",
                            "justification": "Synthetic title test; do not approve.",
                        }
                        item = {"type": "function_call", "id": "fc-test", "call_id": "call-test",
                                "name": name, "arguments": json.dumps(arguments), "status": "completed"}
                    else:
                        finish.wait(20)
                        item = {"type": "message", "id": "msg-test", "role": "assistant", "status": "completed",
                                "content": [{"type": "output_text", "text": "Synthetic check complete.", "annotations": []}]}
                    events = [
                        {"type": "response.created", "response": {"id": "resp-test", "status": "in_progress"}},
                        {"type": "response.output_item.done", "output_index": 0, "item": item},
                        {"type": "response.completed", "response": {
                            "id": "resp-test", "object": "response", "status": "completed", "output": [item],
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        }},
                    ]
                    body = "".join("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n"
                                   for event in events).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    try:
                        self.wfile.write(body)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockModel)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            (profile / "config.toml").write_text(
                'model = "mock-model"\nmodel_provider = "mock"\n'
                'check_for_update_on_startup = false\napproval_policy = "on-request"\nsandbox_mode = "read-only"\n'
                '[tui]\nanimations = false\ndisable_paste_burst = true\nnotifications = false\n'
                '[analytics]\nenabled = false\n[feedback]\nenabled = false\n'
                '[model_providers.mock]\nname = "Local synthetic responses"\n'
                f'base_url = "http://127.0.0.1:{server.server_port}/v1"\n'
                'wire_api = "responses"\nrequires_openai_auth = false\n'
                f'[projects.{json.dumps(str(work))}]\ntrust_level = "trusted"\n'
            )
            apply(build_plan(root, components=("codex",)))
            tmux = [shutil.which("tmux"), "-S", str(root / "tmux.sock"), "-f", "/dev/null"]
            env = {key: os.environ[key] for key in ("PATH", "HOME", "USER", "LANG") if key in os.environ}
            env.update(CODEX_HOME=str(profile), TERM="tmux-256color")

            def run(*args):
                return subprocess.check_output([*tmux, *args], env=env, text=True, stderr=subprocess.STDOUT, timeout=5).strip()

            def wait_status(expected):
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    title = run("display-message", "-p", "-t", "check:0.0", "#{pane_title}")
                    actual = classify_pane_status("codex", title, False, False)
                    if actual[0] == expected and ("codex" in title or "Action Required" in title):
                        return title
                    time.sleep(0.05)
                screen = run("capture-pane", "-p", "-t", "check:0.0")
                self.fail(f"Expected {expected}, title={title!r}; synthetic screen:\n{screen}")

            def send_prompt(text):
                run("send-keys", "-t", "check:0.0", "-l", text)
                run("send-keys", "-t", "check:0.0", "Enter")

            try:
                run("new-session", "-d", "-s", "check", "-x", "120", "-y", "40", "-c", str(work),
                    shlex.join([shutil.which("codex"), "--no-alt-screen"]))
                ready = wait_status("idle")
                send_prompt("Synthetic status check only.")
                self.assertTrue(started.wait(20), "Local mock model did not receive the turn")
                working = wait_status("working")
                self.assertNotRegex(working, r"[\u2801-\u28ff]")
                finish.set()
                completed = wait_status("idle")
                request_approval.set()
                send_prompt("Synthetic approval check only.")
                blocked = wait_status("attention")
                print(json.dumps({"ready": ready, "working": working, "completed": completed,
                                  "blocked": blocked}, ensure_ascii=False))
            finally:
                finish.set()
                subprocess.run([*tmux, "kill-server"], env=env, capture_output=True, timeout=5)
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
