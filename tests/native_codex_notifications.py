"""Verify installed Codex callbacks with a local mock model; no external model calls."""

import http.server
import json
import os
from pathlib import Path
import queue
import shutil
import sys
import subprocess
import threading
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from iterm2_tmux_tree.notification_setup import configure

if not shutil.which("codex") or not shutil.which("tmux"):
    raise SystemExit("This optional check requires codex and tmux")

TEMP = tempfile.TemporaryDirectory(prefix='tmux-tree-native-notify-', dir='/tmp')
ROOT = Path(TEMP.name)
TEST_CODEX_HOME = ROOT / '.codex'
TEST_CODEX_HOME.mkdir(exist_ok=True)
WORK = ROOT / 'work'
WORK.mkdir(exist_ok=True)

class Mock(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    def log_message(self, *args):
        pass
    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length', 0)))
        item = {'type':'message','id':'msg-test','role':'assistant','status':'completed',
                'content':[{'type':'output_text','text':'Synthetic notification check complete.','annotations':[]}]}
        response = {'id':'resp-test','object':'response','status':'completed','output':[item],
                    'usage':{'input_tokens':1,'output_tokens':1,'total_tokens':2}}
        events = [
            {'type':'response.created','response':{'id':'resp-test','object':'response','status':'in_progress'}},
            {'type':'response.output_item.done','output_index':0,'item':item},
            {'type':'response.completed','response':response},
        ]
        body = ''.join('event: '+e['type']+'\ndata: '+json.dumps(e)+'\n\n' for e in events).encode()
        self.send_response(200)
        self.send_header('Content-Type','text/event-stream')
        self.send_header('Content-Length',str(len(body)))
        self.end_headers()
        self.wfile.write(body)

server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Mock)
threading.Thread(target=server.serve_forever, daemon=True).start()
(TEST_CODEX_HOME / 'config.toml').write_text(
    'model = "mock-model"\nmodel_provider = "mock"\n'
    '[model_providers.mock]\nname = "Local synthetic responses"\n'
    f'base_url = "http://127.0.0.1:{server.server_port}/v1"\n'
    'wire_api = "responses"\nrequires_openai_auth = false\n'
)
configure(ROOT)
tmux_command = [shutil.which("tmux"), "-S", str(ROOT / "tmux.sock"), "-f", "/dev/null"]
def tmux(*args):
    return subprocess.check_output([*tmux_command, *args], text=True).strip()
tmux("new-session", "-d", "-s", "viewer", "sleep 120")
tmux("set-option", "-g", "monitor-bell", "on")
tmux("set-option", "-g", "bell-action", "any")
tmux("set-option", "-g", "visual-bell", "on")
tmux("set-option", "-g", "@agent_notify_desktop", "off")
tmux("new-session", "-d", "-s", "work", "sleep 120")
pane = tmux("display-message", "-p", "-t", "work:0", "#{pane_id}")
tmux("new-window", "-t", "work:1", "sleep 120")
client = subprocess.Popen([*tmux_command, "-C", "attach-session", "-t", "viewer"],
                          stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
stderr = (ROOT / 'server.stderr').open('w')
env = {key: os.environ[key] for key in ("PATH", "HOME", "USER", "LANG") if key in os.environ}
env.update(CODEX_HOME=str(TEST_CODEX_HOME), TMUX=str(ROOT / "tmux.sock") + ",0,0", TMUX_PANE=pane,
           XDG_STATE_HOME=str(ROOT / "state"))
proc = subprocess.Popen([shutil.which("codex"),'app-server','--stdio'],
                        env=env, cwd=WORK,
                        stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=stderr,text=True)
incoming = queue.Queue()
def read():
    for line in proc.stdout:
        try:
            incoming.put(json.loads(line))
        except ValueError:
            continue
threading.Thread(target=read, daemon=True).start()
seq = 0
completed = set()
def collect(msg):
    if msg.get('method') == 'turn/completed':
        completed.add(msg['params']['threadId'])

def request(method, params):
    global seq
    seq += 1
    ident = seq
    proc.stdin.write(json.dumps({'id':ident,'method':method,'params':params})+'\n')
    proc.stdin.flush()
    end = time.monotonic()+25
    while time.monotonic()<end:
        msg = incoming.get(timeout=max(0.1,end-time.monotonic()))
        collect(msg)
        if msg.get('id') == ident:
            if 'error' in msg:
                raise RuntimeError(json.dumps(msg['error']))
            return msg['result']
    raise TimeoutError(method)

def turn(thread):
    request('turn/start',{'threadId':thread,'input':[{'type':'text','text':'Synthetic check only.'}]})
    end=time.monotonic()+25
    while thread not in completed and time.monotonic()<end:
        collect(incoming.get(timeout=max(0.1,end-time.monotonic())))
    assert thread in completed

try:
    request('initialize',{'clientInfo':{'name':'notification-check','version':'1'},
                          'capabilities':{'experimentalApi':True}})
    proc.stdin.write(json.dumps({'method':'initialized'})+'\n'); proc.stdin.flush()
    main=request('thread/start',{'cwd':str(WORK),'model':'mock-model','modelProvider':'mock',
                                  'approvalPolicy':'never','sandbox':'read-only'})['thread']['id']
    turn(main)
    branch=request('thread/fork',{'threadId':main,'ephemeral':False,'attachToSource':True})['thread']['id']
    side=request('thread/fork',{'threadId':main,'ephemeral':True,'excludeTurns':True})['thread']['id']
    turn(branch)
    turn(side)
    end=time.monotonic()+10
    while time.monotonic()<end:
        raw = tmux("show-options", "-pqv", "-t", pane, "@agent_notify_codex_seen")
        rows = json.loads(raw) if raw else []
        if len(rows) >= 3 and tmux("display-message", "-p", "-t", "work:0", "#{window_bell_flag}") == "1":
            break
        time.sleep(0.05)
    assert {row[0] for row in rows} == {main,branch,side}, rows
    assert tmux("display-message", "-p", "-t", "work:0", "#{window_bell_flag}") == "1"
    assert tmux("show-options", "-wqv", "-t", "work:0", "@agent_notify_at")
    assert not tmux("show-options", "-wqv", "-t", "work:0", "@agent_notify_groups")
    print(json.dumps({'native_callbacks':len(rows),'main':True,'attached_fork':True,
                      'temporary_fork':True,'migrated_handler':True,'native_bell':True}))

finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill(); proc.wait(timeout=5)
    stderr.close()
    server.shutdown()
    server.server_close()
    proc.stdin.close()
    proc.stdout.close()
    client.terminate()
    client.wait(timeout=5)
    client.stdin.close()
    subprocess.run([*tmux_command, "kill-server"], capture_output=True)
    TEMP.cleanup()
