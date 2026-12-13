"""End-to-end tests for Issue #42 DSH & Monitor control enhancements."""
import asyncio
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"
sys.path.insert(0, str(PLUGIN))

import codex_app_server
import dashboard_server
import dispatch_status
import dispatch_worker
import dsh_bridge
import routing
import server as mcp_server

REAL_DSH = routing.executable("dsh")


def dump_result(result):
    return result.model_dump(by_alias=True)


class MockDshMessagesHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        reply = dict(id="test", type="message", role="assistant", model=request["model"], content=[],
                     stop_reason=None, stop_sequence=None, usage=dict(input_tokens=5, output_tokens=0))
        if self.path.endswith("/count_tokens"):
            body = b'{"input_tokens":5}'
            mime = "application/json"
        elif request.get("stream"):
            self.server.requests.append(request)
            if self.server.on_stream is not None:
                text = self.server.on_stream(self.server, request)
            else:
                text = "OK"
            if isinstance(text, dict) and text.get("tool_use"):
                tool_use = text["tool_use"]
                events = [
                    ("message_start", dict(message=reply)),
                    ("content_block_start", dict(index=0, content_block=dict(
                        type="tool_use", id=tool_use["id"], name=tool_use["name"], input={}))),
                    ("content_block_delta", dict(index=0, delta=dict(
                        type="input_json_delta", partial_json=json.dumps(tool_use["input"])))),
                    ("content_block_stop", dict(index=0)),
                    ("message_delta", dict(delta=dict(stop_reason="tool_use", stop_sequence=None),
                                           usage=dict(output_tokens=1))),
                    ("message_stop", {}),
                ]
            else:
                events = [
                    ("message_start", dict(message=reply)),
                    ("content_block_start", dict(index=0, content_block=dict(type="text", text=""))),
                    ("content_block_delta", dict(index=0, delta=dict(type="text_delta", text=str(text)))),
                    ("content_block_stop", dict(index=0)),
                    ("message_delta", dict(delta=dict(stop_reason="end_turn", stop_sequence=None),
                                           usage=dict(output_tokens=1))),
                    ("message_stop", {}),
                ]
            body = "".join(f"event: {name}\ndata: {json.dumps(dict(type=name, **data))}\n\n"
                           for name, data in events).encode()
            mime = "text/event-stream"
        else:
            reply.update(content=[dict(type="text", text="OK")], stop_reason="end_turn")
            body = json.dumps(reply).encode()
            mime = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Issue42ControlsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        for mock in (
            patch.dict(os.environ, CODEX_HOME=str(self.root), DSH_HOME=str(self.root),
                       ANTIGRAVITY_MONITOR_HOST="antigravity"),
            patch.object(Path, "home", return_value=self.root),
            patch.multiple(dashboard_server, CODEX_HOME=self.root, STATE_DB=self.root / "state.sqlite",
                           SESSIONS_DIR=self.root / "sessions", DISPATCH_LOG=self.root / "codex-worker-dispatches.json"),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        real_popen = subprocess.Popen
        self.launches = []

        def launch(args, **kwargs):
            if str(PLUGIN / "dispatch_worker.py") in args:
                self.launches.append(args[2])
                return SimpleNamespace(pid=os.getpid())
            return real_popen(args, **kwargs)

        popen_patch = patch.object(subprocess, "Popen", launch)
        popen_patch.start()
        self.addCleanup(popen_patch.stop)

    def seed_job(self, did="p1", *, conversation="chat", executor="dsh", sid="session-1",
                 status="completed", resume="", parent_dispatch_id=None, workdir=None, mode="read-only"):
        trace = {"events": [], "final_message": "done"}
        if sid is not None:
            trace["session_id"] = sid
        if workdir is not False:
            trace["workdir"] = str(workdir or self.cwd)
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs (id,conversation,prompt,cwd,mode,effort,resume,executor,status,
                created,started,updated,ended_ms,parent_dispatch_id,trace)
                VALUES (?,?,?,?,?,'high',?,?,?,?,?,?,?,?,?)""",
                (did, conversation, "task " + did, str(self.cwd), mode, resume, executor, status,
                 10, 10, 20, 20 if status != "running" else None, parent_dispatch_id, json.dumps(trace)))

    def test_feature1_dsh_per_dispatch_model_policy_and_catalog_visibility(self):
        with patch.object(routing, "executable", side_effect=lambda name: name == "dsh" and "dsh" or None):
            # Default policy is inherit_only -> explicit dsh_model must be rejected.
            locked = dump_result(mcp_server.open_codex_monitor(
                dispatch_id="d1", conversation_id="chat", prompt="hello", cwd=str(self.cwd),
                dsh_model="magpie/claude-opus-4",
            ))
            self.assertTrue(locked["isError"])
            self.assertEqual(locked["structuredContent"]["code"], "model_override_locked")

            routing.save_dsh_model_settings("chat", policy="allow_override", effort="low")
            ok = dump_result(mcp_server.open_codex_monitor(
                dispatch_id="d2", conversation_id="chat", prompt="hello", cwd=str(self.cwd),
                effort="high", dsh_model="magpie/claude-opus-4",
            ))
            self.assertFalse(ok["isError"])
            with routing.connection() as db:
                row = db.execute("SELECT model, effort FROM dsh_launch_settings WHERE id='d2'").fetchone()
                self.assertEqual(tuple(row), ("magpie/claude-opus-4", None))

        # Requesting dsh_model on Codex raises model_requires_dsh.
        with patch.object(routing, "executable", side_effect=lambda name: name == "codex" and "codex" or None):
            wrong = dump_result(mcp_server.open_codex_monitor(
                dispatch_id="c1", conversation_id="chat-codex", prompt="hello", cwd=str(self.cwd),
                dsh_model="deepseek-v4-pro",
            ))
            self.assertTrue(wrong["isError"])
            self.assertEqual(wrong["structuredContent"]["code"], "model_requires_dsh")

        # list_dsh_models and list_codex_models return JSON text for model consumption.
        sample = [{"provider": "magpie", "model": "magpie/claude-opus-4", "efforts": ["low", "high"]}]
        with patch.object(mcp_server.model_catalog, "dsh_models", return_value=sample):
            res = dump_result(asyncio.run(mcp_server.list_dsh_models()))
            self.assertFalse(res["isError"])
            self.assertEqual(json.loads(res["content"][0]["text"]), {"models": sample})
            self.assertEqual(res["structuredContent"], {"models": sample})

    @unittest.skipUnless(shutil.which("node"), "requires node")
    def test_feature1_node_dsh_catalog_and_effort_cross_provider(self):
        script = r"""
import assert from 'node:assert/strict';
const catalogUrl = process.argv[1];
const effortUrl = process.argv[2];

let exitCode;
let stdout = '';
const origWrite = process.stdout.write.bind(process.stdout);
process.stdout.write = (chunk) => { stdout += String(chunk); return true; };

const providers = [
  { id: 'deepseek-official', name: 'DeepSeek' },
  { id: 'magpie', name: 'Magpie' },
];
const modelsByProvider = {
  'deepseek-official': [{ id: 'deepseek-flash', name: 'Flash' }, { id: 'org/custom', name: 'Org' }],
  'magpie': [{ id: 'claude-opus-4', name: 'Claude Opus' }],
};
const { apply: applyCatalog } = await import(catalogUrl);
applyCatalog({
  get: name => name === 'appExit' ? (code => { exitCode = code; }) : { await: async () => {} },
  agentDefaultModel: { currentSelection: () => ({ provider: 'deepseek-official', model: 'deepseek-flash' }) },
  llm: {
    listProviders: () => providers,
    listModels: async pid => modelsByProvider[pid] || [],
    resolveModelInfo: async (pid, id) => ({
      name: id,
      reasoning: { efforts: pid === 'magpie' ? [{ id: 'high' }] : [{ id: 'low' }, { id: 'high' }], defaultEffort: 'high' },
    }),
  },
});
await new Promise(r => setTimeout(r, 40));
process.stdout.write = origWrite;
assert.equal(exitCode, 0);
const rows = JSON.parse(stdout);
assert.equal(rows.find(r => r.provider === 'magpie').model, 'magpie/claude-opus-4');
assert.equal(rows.find(r => r.model_id === 'org/custom').model, 'org/custom');

const { apply: applyEffort } = await import(effortUrl);
let selected;
let handler;
process.env.ANTIGRAVITY_MONITOR_DSH_EFFORT = 'high';
process.env.ANTIGRAVITY_MONITOR_DSH_MODEL_OVERRIDE = 'magpie/claude-opus-4';
delete process.env.ANTIGRAVITY_MONITOR_DSH_EFFORT_OVERRIDE;
const resolvedCalls = [];
applyEffort({
  on: (ev, fn) => { if (ev === 'agent/created') handler = fn; },
  llm: {
    listProviders: () => providers,
    resolveModelInfo: async (pid, id) => {
      resolvedCalls.push([pid, id]);
      return { reasoning: { efforts: [{ id: 'high' }], defaultEffort: 'high' } };
    },
  },
});
await handler({
  agent: {
    session: { header: { origin: 'root' } },
    model: {
      current: () => ({ provider: 'deepseek-official', model: 'deepseek-flash', reasoningEffort: 'low' }),
      select: val => { selected = val; },
    },
  },
  signal: new AbortController().signal,
});
assert.deepEqual(selected, { provider: 'magpie', model: 'claude-opus-4', reasoningEffort: 'high' });

// Slash inside model ID on default provider must NOT split when prefix is not a provider.
process.env.ANTIGRAVITY_MONITOR_DSH_MODEL_OVERRIDE = 'org/custom';
await handler({
  agent: {
    session: { header: { origin: 'root' } },
    model: {
      current: () => ({ provider: 'deepseek-official', model: 'deepseek-flash', reasoningEffort: 'low' }),
      select: val => { selected = val; },
    },
  },
  signal: new AbortController().signal,
});
assert.deepEqual(selected, { provider: 'deepseek-official', model: 'org/custom', reasoningEffort: 'high' });
assert.deepEqual(resolvedCalls, [['magpie', 'claude-opus-4'], ['deepseek-official', 'org/custom']]);
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script,
             (PLUGIN / "scripts/dsh-catalog.mjs").as_uri(),
             (PLUGIN / "scripts/dsh-effort.mjs").as_uri()],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_feature2_model_cancel_pending_and_running_scoped(self):
        with patch.object(routing, "executable", return_value=None):
            pass
        # Pending cancellation via cancel_monitor_dispatch without run_token.
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,status,created,updated)
                VALUES ('pend-1','chat','wait','','read-only','low','','pending',1,1)""")
        # Reject cross-conversation or all_history without run_token.
        self.assertTrue(dump_result(mcp_server.cancel_monitor_dispatch("pend-1", conversation_id="chat", all_history=True))["isError"])
        self.assertTrue(dump_result(mcp_server.cancel_monitor_dispatch("pend-1", conversation_id="other"))["isError"])
        res = dump_result(mcp_server.cancel_monitor_dispatch("pend-1", conversation_id="chat", reason="不再需要"))
        self.assertFalse(res["isError"])
        with routing.connection() as db:
            row = db.execute("SELECT status, cancel_reason FROM jobs WHERE id='pend-1'").fetchone()
            self.assertEqual(tuple(row), ("aborted", "不再需要"))

        # Running DSH job cancellation without run_token records cancel_reason and triggers dsh_control.
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs(id,conversation,executor,prompt,cwd,mode,effort,resume,status,
                created,started,updated,attempt_id,trace) VALUES ('run-1','chat','dsh','run','','read-only',
                'low','','running',1,1,1,'att-1',?)""", (json.dumps({"dsh_control": {"run_token": "tok-1"}}),))
        with patch.object(dashboard_server.dsh_control, "request_stop") as req_stop:
            stopped = dump_result(mcp_server.cancel_monitor_dispatch("run-1", conversation_id="chat", reason="超时中止"))
            self.assertFalse(stopped["isError"])
            req_stop.assert_called_once_with("tok-1")
        with routing.connection() as db:
            row = db.execute("SELECT cancel_requested, cancel_reason FROM jobs WHERE id='run-1'").fetchone()
            self.assertEqual(tuple(row), (1, "超时中止"))

    def test_feature3_steer_lifecycle_fallback_and_codex_live_rpc(self):
        self.seed_job("done-job", executor="dsh", sid="nat-1", status="completed")
        # Terminal + fallback='fail' rejects.
        fail_res = dump_result(mcp_server.steer_monitor_dispatch("done-job", "too late", steer_id="s-fail",
                                                                 conversation_id="chat", fallback="fail"))
        self.assertTrue(fail_res["isError"])

        # Terminal + fallback='continue' starts child continuation.
        cont_res = dump_result(mcp_server.steer_monitor_dispatch("done-job", "continue please", steer_id="s-cont",
                                                                 conversation_id="chat", fallback="continue"))
        self.assertFalse(cont_res["isError"])
        receipt = cont_res["structuredContent"]["steer_receipt"]
        self.assertEqual(receipt["delivery_state"], "continued")
        self.assertTrue(receipt["child_dispatch_id"])
        # Idempotent retry returns the same receipt.
        replay = dump_result(mcp_server.steer_monitor_dispatch("done-job", "continue please", steer_id="s-cont",
                                                               conversation_id="chat", fallback="continue"))
        self.assertTrue(replay["structuredContent"]["steer_receipt"]["replayed"])

    def test_feature3_codex_live_steer_and_http_endpoint(self):
        fake_codex = self.root / "fake_codex.py"
        fake_codex.write_text("""import json, sys
def rd(): return json.loads(sys.stdin.readline())
def wr(obj): print(json.dumps(obj), flush=True)
init = rd(); wr({"id": init["id"], "result": {}})
assert rd()["method"] == "initialized"
th = rd()
if th["method"] == "project/list":
    wr({"id": th["id"], "result": {"data": []}})
    th = rd()
elif th["method"] == "config/read":
    wr({"id": th["id"], "result": {"config": {"model": "fixture-default"}}})
    th = rd()
wr({"id": th["id"], "result": {"thread": {"id": "native", "turns": []}}})
st = rd(); wr({"id": st["id"], "result": {"turn": {"id": "turn-1"}}})
steer = rd()
assert steer["method"] == "turn/steer" and steer["params"]["input"][0]["text"] == "focus on tests"
wr({"id": steer["id"], "result": {"turnId": "turn-1"}})
wr({"method": "turn/completed", "params": {"threadId": "native", "turn": {"id": "turn-1", "status": "completed", "items": [{"type": "agentMessage", "id": "m1", "text": "steered OK"}]}}})
""", encoding="utf-8")
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs(id,conversation,executor,prompt,cwd,mode,effort,resume,status,
                created,started,updated,attempt_id,trace) VALUES ('codex-run2','chat','codex','go',?,'read-only',
                'low','native','running',1,1,1,'att-codex2','{}')""", (str(self.cwd),))
        mcp_server.steer_monitor_dispatch("codex-run2", "focus on tests", steer_id="s-live2", conversation_id="chat")
        with routing.connection() as db:
            job = dict(db.execute("SELECT * FROM jobs WHERE id='codex-run2'").fetchone())
        trace = {"events": []}
        with patch.object(codex_app_server, "codex_command", return_value=[sys.executable, str(fake_codex)]), \
             tempfile.TemporaryFile() as diag:
            status = codex_app_server.run(sys.executable, job, trace, diag, dispatch_worker)
        self.assertEqual(status, "completed")
        self.assertEqual(trace["final_message"], "steered OK")
        self.assertTrue(any("插队指令已送达：focus on tests" in e.get("text", "") for e in trace["events"]))
        with routing.connection() as db:
            self.assertEqual(db.execute("SELECT state FROM dispatch_steers WHERE steer_id='s-live2'").fetchone()[0], "delivered")

        # HTTP /api/dispatch/steer test.
        self.seed_job("http-run", executor="dsh", sid="s-http", status="running")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET attempt_id='att-http' WHERE id='http-run'")
        class Quiet(dashboard_server.DashboardHandler):
            def log_message(self, *args):
                pass
        with dashboard_server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as httpd:
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            try:
                conn = HTTPConnection("127.0.0.1", httpd.server_port, timeout=8)
                auth = dashboard_server.panel_auth
                ticket, _ = auth.PANEL_AUTH.issue(
                    host_instance="issue42-http", ledger_id=auth.ledger_id(),
                    profile_id=auth.profile_id(), conversation_id="chat", scope_generation=1)
                conn.request("POST", "/api/dispatch/steer",
                             json.dumps({"dispatch_id": "http-run", "steer_id": "s-http", "message": "check edge case"}),
                             {"Origin": f"http://127.0.0.1:{httpd.server_port}",
                              "Content-Type": "application/json", "X-Monitor-Action": "steer",
                              "X-Monitor-Token": ticket})
                resp = conn.getresponse()
                payload = json.load(resp)
                conn.close()
                self.assertEqual(resp.status, 200)
                self.assertEqual(payload["steer_receipt"]["delivery_state"], "accepted")
            finally:
                httpd.shutdown()

    @unittest.skipUnless(shutil.which("node"), "requires node")
    def test_feature3_dsh_steer_bridge_and_plugin(self):
        with tempfile.TemporaryDirectory() as qdir:
            with routing.connection(True) as db:
                db.execute("""INSERT INTO jobs(id,conversation,executor,prompt,cwd,mode,effort,resume,status,
                    created,started,updated,attempt_id,trace) VALUES ('dsh-s','chat','dsh','go',?,'read-only',
                    'low','','running',1,1,1,'att-dsh','{}')""", (str(self.cwd),))
            mcp_server.steer_monitor_dispatch("dsh-s", "switch focus", steer_id="steer:1", conversation_id="chat")
            job = {"id": "dsh-s", "attempt_id": "att-dsh"}
            bridge = dsh_bridge.SteerBridge(qdir, job)
            trace = {"events": []}
            bridge.poll("native-dsh", trace)
            self.assertTrue((Path(qdir) / "steer-steer%3A1.json").is_file())
            runner = r"""
import assert from 'node:assert/strict';
import { setTimeout as delay } from 'node:timers/promises';
const { apply } = await import(process.argv[1]);
const steered = [];
let onCreated, onDispose;
const agent = {
  id: 'native-dsh',
  session: { header: { origin: 'root' } },
  steer: msg => steered.push(msg),
};
apply({
  get: name => name === 'agents' ? new Map([['native-dsh', agent]]) : undefined,
  on: (ev, fn) => { if (ev === 'agent/created') onCreated = fn; if (ev === 'dispose') onDispose = fn; },
});
onCreated({ agent });
for (let i = 0; i < 30 && !steered.length; i++) await delay(30);
assert.equal(steered.length, 1);
assert.equal(steered[0].content[0].text, 'switch focus');
onDispose();
"""
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", runner, (PLUGIN / "scripts/dsh-steer.mjs").as_uri()],
                env={**os.environ, "AGCM_DSH_STEER_DIR": qdir, "AGCM_DSH_ATTEMPT": "att-dsh", "AGCM_DSH_SESSION": "native-dsh"},
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(bridge.poll("native-dsh", trace, exiting=True))
            self.assertTrue(any("插队指令已送达：switch focus" in e.get("text", "") for e in trace["events"]))
            with routing.connection() as db:
                self.assertEqual(db.execute("SELECT state FROM dispatch_steers WHERE steer_id='steer:1'").fetchone()[0], "delivered")

    def test_feature4_multi_reply_and_failed_timeout_recovery(self):
        routing.save_dsh_model_settings("chat", policy="allow_override")
        self.seed_job("p1", executor="dsh", sid="native-dsh-1", status="completed")

        # First reply on p1 -> creates c1.
        r1 = dump_result(mcp_server.continue_monitor_dispatch("p1", "step 2", dispatch_id="c1", conversation_id="chat"))
        self.assertFalse(r1["isError"])
        # Simulate c1 failing due to Magpie timeout before receiving session_id or workdir!
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='failed', ended_ms=30, trace='{\"events\":[]}' WHERE id='c1'")

        # UI state & status summary should still allow continuing from c1!
        state = dashboard_server.build_state(limit=10, include_dispatch_id="c1", conversation="chat")
        turns = {t["dispatch_id"]: t for s in state["sessions"] for t in s["turns"] if t.get("dispatch_id")}
        self.assertTrue(turns["c1"]["can_continue"])
        self.assertFalse(turns["p1"]["can_continue"])
        self.assertTrue(dispatch_status.summary("chat", "c1")["can_resume"])

        # Second reply still passes original parent_dispatch_id='p1' and switches dsh_model!
        r2 = dump_result(mcp_server.continue_monitor_dispatch(
            "p1", "retry with fallback model", dispatch_id="c2", conversation_id="chat",
            dsh_model="deepseek-v4-pro", dsh_allow_subagents=False,
        ))
        self.assertFalse(r2["isError"])
        # Idempotent replay using p1 still succeeds even though stored parent was auto-advanced to c1.
        r2_replay = dump_result(mcp_server.continue_monitor_dispatch(
            "p1", "retry with fallback model", dispatch_id="c2", conversation_id="chat",
            dsh_model="deepseek-v4-pro", dsh_allow_subagents=False,
        ))
        self.assertTrue(r2_replay["structuredContent"]["dispatch_receipt"]["replayed"])
        with routing.connection() as db:
            c2 = db.execute("SELECT parent_dispatch_id, resume, cwd, requested_dsh_model, requested_dsh_allow_subagents FROM jobs WHERE id='c2'").fetchone()
            self.assertEqual(tuple(c2), ("c1", "native-dsh-1", str(self.cwd), "deepseek-v4-pro", 0))

        # Stale expected_parent_revision on p1 must reject when head moved on.
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='completed', ended_ms=40 WHERE id='c2'")
        rev = dispatch_status.summary("chat", "p1")["revision"]
        stale = dump_result(mcp_server.continue_monitor_dispatch(
            "p1", "stale", dispatch_id="c3", conversation_id="chat", expected_parent_revision=rev,
        ))
        self.assertTrue(stale["isError"])
        self.assertIn("最新", stale["content"][0]["text"])

        # Direct stale revision on latest head c2 raises stale_revision.
        rev_c2 = dispatch_status.summary("chat", "c2")["revision"]
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET updated=99 WHERE id='c2'")
        stale2 = dump_result(mcp_server.continue_monitor_dispatch(
            "c2", "stale2", dispatch_id="c4", conversation_id="chat", expected_parent_revision=rev_c2,
        ))
        self.assertTrue(stale2["isError"])
        self.assertEqual(stale2["structuredContent"]["code"], "stale_revision")

    def test_feature5_subagent_toggle_settings_and_worker_patch(self):
        # New chat defaults apply to subsequent conversations.
        mcp_server.save_new_chat_models("dsh", allow_subagents=False)
        self.assertFalse(routing.context_state("")["dsh_allow_subagents"])
        self.assertFalse(routing.context_state("fresh-chat")["dsh_allow_subagents"])

        # Per-dispatch override overrides conversation setting.
        with patch.object(routing, "executable", side_effect=lambda name: name == "dsh" and "dsh" or None):
            mcp_server.open_codex_monitor(dispatch_id="d-off", conversation_id="fresh-chat", prompt="off",
                                          cwd=str(self.cwd), mode="read-only")
            mcp_server.open_codex_monitor(dispatch_id="d-on", conversation_id="fresh-chat", prompt="on",
                                          cwd=str(self.cwd), mode="read-only", dsh_allow_subagents=True)
        with routing.connection() as db:
            self.assertEqual(db.execute("SELECT allow_subagents FROM dsh_launch_settings WHERE id='d-off'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT allow_subagents FROM dsh_launch_settings WHERE id='d-on'").fetchone()[0], 1)

        # Verify dispatch_worker.run_dsh appends --patch dsh-no-subagent.yml only when dsh_allow_subagents == 0.
        captured_cmds = []
        workdir_str = str(self.cwd)
        class FakeProc:
            def __init__(self, args, **kwargs):
                captured_cmds.append(args)
                self.stdout = iter([
                    json.dumps({"type": "session", "sessionId": "s-1", "cwd": workdir_str}) + "\n",
                    json.dumps({"type": "final", "text": "ok", "reason": {"kind": "completed"}}) + "\n",
                ])
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def poll(self): return 0
            def wait(self): return 0

        for allow_val, expect_patch in ((0, True), (1, False)):
            captured_cmds.clear()
            job = dict(id="j", conversation="fresh-chat", cwd=workdir_str, mode="read-only", effort="low",
                       resume="", prompt="hi", attempt_id="", dsh_model="", dsh_effort="",
                       dsh_allow_subagents=allow_val)
            with patch.object(routing, "executable", return_value="dsh"), \
                 patch.object(dispatch_worker, "save"), \
                 patch.object(dispatch_worker.subprocess, "Popen", FakeProc), \
                 tempfile.TemporaryFile() as diag:
                status = dispatch_worker.run_dsh(job, {"events": []}, diag)
            self.assertEqual(status, "completed")
            has_patch = str(PLUGIN / "dsh-no-subagent.yml") in captured_cmds[0]
            self.assertEqual(has_patch, expect_patch)

    @unittest.skipUnless(REAL_DSH, "requires DeepSeek Harness")
    def test_real_dsh_subagent_toggle_and_live_steer(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), MockDshMessagesHandler) as peer:
            peer.requests = []
            peer.on_stream = None
            threading.Thread(target=peer.serve_forever, daemon=True).start()
            settings = dict(
                DSH_HOME=str(self.root / "dsh"), CODEX_HOME=str(self.root),
                DEEPSEEK_BASE_URL=f"http://127.0.0.1:{peer.server_port}",
                DEEPSEEK_API_KEY=secrets.token_hex(16),
                ANTIGRAVITY_MONITOR_DSH_STORED_AUTH="0",
                NO_PROXY="127.0.0.1,localhost",
            )
            try:
                with patch.dict(os.environ, settings), patch.object(routing, "executable", return_value=REAL_DSH), \
                     patch.object(dispatch_worker, "save"):
                    # 1. Subagent toggle off -> subagent tools absent from real DSH request.
                    with tempfile.TemporaryFile() as diag:
                        trace = {"events": []}
                        job_off = dict(id="real-off", conversation="chat", cwd=str(self.cwd), mode="read-only",
                                       resume="", prompt="Reply OK.", effort="low", started=routing.now_ms(),
                                       status="running", dsh_model="", dsh_effort="",
                                       dsh_allow_subagents=0)
                        self.assertEqual(dispatch_worker.run_dsh(job_off, trace, diag), "completed")
                        # DSH also streams auxiliary requests without tools. Their arrival order varies.
                        agent_requests = [r for r in peer.requests if r.get("tools")]
                        self.assertTrue(agent_requests, "DSH did not send a tool-enabled agent request")
                        tools_off = {t["name"] for r in agent_requests for t in r["tools"]}
                        for forbidden in ("subagent", "subagent_fork", "send_message", "list_agents", "wait_agent", "agent_team", "workflow"):
                            self.assertNotIn(forbidden, tools_off)

                    # 2. Subagent toggle on -> subagent tool present in real DSH request.
                    peer.requests.clear()
                    with tempfile.TemporaryFile() as diag:
                        trace = {"events": []}
                        job_on = dict(job_off, id="real-on", dsh_allow_subagents=1)
                        self.assertEqual(dispatch_worker.run_dsh(job_on, trace, diag), "completed")
                        agent_requests = [r for r in peer.requests if r.get("tools")]
                        self.assertTrue(agent_requests, "DSH did not send a tool-enabled agent request")
                        tools_on = {t["name"] for r in agent_requests for t in r["tools"]}
                        self.assertIn("subagent", tools_on)

                # 3. Live steer during real DSH tool execution.
                with routing.connection(True) as db:
                    db.execute("""INSERT INTO jobs(id,conversation,executor,prompt,cwd,mode,effort,resume,status,
                        created,started,updated,attempt_id,trace) VALUES ('real-steer','chat','dsh','run tool',?,
                        'read-only','low','','running',1,1,1,'att-steer','{}')""", (str(self.cwd),))
                peer.requests.clear()
                steered_sent = threading.Event()
                def on_stream(srv, req):
                    if req.get("tools") and not steered_sent.is_set():
                        # Trigger a real built-in tool step while we submit a steer!
                        mcp_server.steer_monitor_dispatch("real-steer", "STEER_MARKER_42",
                                                          steer_id="s-real", conversation_id="chat")
                        steered_sent.set()
                        names = {t["name"] for t in req.get("tools", [])}
                        if "pwsh" in names:
                            return {"tool_use": {"id": "call_1", "name": "pwsh", "input": {"command": "Start-Sleep -Milliseconds 600; Write-Output hi", "description": "wait for steer"}}}
                        if "bash" in names:
                            return {"tool_use": {"id": "call_1", "name": "bash", "input": {"command": "sleep 0.6 && echo hi", "description": "wait for steer"}}}
                        if "glob" in names:
                            return {"tool_use": {"id": "call_1", "name": "glob", "input": {"pattern": "*"}}}
                        tool_name = next(iter(names))
                        return {"tool_use": {"id": "call_1", "name": tool_name, "input": {}}}
                    return "Observed steer"
                peer.on_stream = on_stream
                with patch.dict(os.environ, settings), patch.object(routing, "executable", return_value=REAL_DSH):
                    with routing.connection() as db:
                        job_row = dict(db.execute("SELECT * FROM jobs WHERE id='real-steer'").fetchone())
                    job_row.update(cwd=str(self.cwd), dsh_model="", dsh_effort="", dsh_allow_subagents=0)
                    trace = {"events": []}
                    with tempfile.TemporaryFile() as diag:
                        status = dispatch_worker.run_dsh(job_row, trace, diag)
                self.assertEqual(status, "completed")
                self.assertTrue(steered_sent.is_set())
                agent_requests = [r for r in peer.requests if r.get("tools")]
                self.assertGreaterEqual(len(agent_requests), 2)
                last_payload = json.dumps(agent_requests[-1]["messages"], ensure_ascii=False)
                self.assertIn("STEER_MARKER_42", last_payload)
                with routing.connection() as db:
                    self.assertEqual(db.execute("SELECT state FROM dispatch_steers WHERE steer_id='s-real'").fetchone()[0], "delivered")
            finally:
                peer.shutdown()

    def test_patch1_merge_dsh_same_session_turns(self):
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs(id,conversation,executor,prompt,cwd,mode,effort,resume,status,
                created,started,updated,ended_ms,native_session_id,trace)
                VALUES ('dsh-t1','chat-merge','dsh','turn 1',?,'read-only','low','','completed',
                1000,1001,2000,2000,'session-dsh-merged',?)""",
                (str(self.cwd), json.dumps({"session_id": "session-dsh-merged", "workdir": str(self.cwd),
                                            "model": "deepseek-flash", "final_message": "r1"})))
            db.execute("""INSERT INTO jobs(id,conversation,executor,parent_dispatch_id,prompt,cwd,mode,effort,resume,status,
                created,started,updated,ended_ms,native_session_id,trace)
                VALUES ('dsh-t2','chat-merge','dsh','dsh-t1','turn 2',?,'read-only','low','session-dsh-merged','completed',
                3000,3001,4000,4000,'session-dsh-merged',?)""",
                (str(self.cwd), json.dumps({"session_id": "session-dsh-merged", "workdir": str(self.cwd),
                                            "model": "deepseek-flash", "final_message": "r2"})))
            db.execute("""INSERT INTO jobs(id,conversation,executor,parent_dispatch_id,prompt,cwd,mode,effort,resume,status,
                created,started,updated,ended_ms,native_session_id,trace)
                VALUES ('dsh-t3','chat-merge','dsh','dsh-t2','turn 3',?,'read-only','low','session-dsh-merged','failed',
                5000,5001,6000,6000,NULL,?)""",
                (str(self.cwd), json.dumps({"workdir": str(self.cwd), "events": [{"kind": "commentary", "text": "err"}]})))
            db.execute("""INSERT INTO jobs(id,conversation,executor,prompt,cwd,mode,effort,resume,status,
                created,started,updated,ended_ms,native_session_id,trace)
                VALUES ('dsh-h0','chat-merge','dsh','pre-handoff',?,'write','low','','completed',
                6500,6501,6600,6600,'session-dsh-old',?)""",
                (str(self.cwd), json.dumps({"session_id": "session-dsh-old", "workdir": str(self.cwd),
                                            "model": "deepseek-flash", "final_message": "old"})))
            db.execute("""INSERT INTO jobs(id,conversation,executor,parent_dispatch_id,prompt,cwd,mode,effort,resume,status,
                created,started,updated,ended_ms,native_session_id,trace)
                VALUES ('dsh-h1','chat-merge','dsh','dsh-h0','handoff',?,'write','low','session-dsh-old','completed',
                7000,7001,8000,8000,'session-dsh-handoff',?)""",
                (str(self.cwd), json.dumps({"session_id": "session-dsh-handoff", "handoff_from": "session-dsh-old",
                                            "workdir": str(self.cwd), "model": "deepseek-flash", "final_message": "hw"})))
        sessions = []
        routing.merge_sessions(sessions, 1, ("session-dsh-merged",), lambda p: ("k", p, "proj", False), str, "chat-merge")
        merged = next(s for s in sessions if s["session_id"] == "session-dsh-merged")
        self.assertEqual(merged["direction"], "ag_to_dsh")
        self.assertEqual(merged["dispatch_ids"], ["dsh-t1", "dsh-t2", "dsh-t3"])
        self.assertEqual([t["dispatch_id"] for t in merged["turns"]], ["dsh-t1", "dsh-t2", "dsh-t3"])
        self.assertEqual(merged["status"], "failed")
        self.assertEqual(merged["model"], "deepseek-flash")
        self.assertTrue(merged["turns"][-1]["can_continue"])
        self.assertFalse(merged["turns"][0]["can_continue"])
        # Handoff session remains separate from pre-handoff session when listing all sessions.
        all_sessions = []
        routing.merge_sessions(all_sessions, 10, (), lambda p: ("k", p, "proj", False), str, "chat-merge")
        handoff_sessions = [s for s in all_sessions if s["session_id"] == "session-dsh-handoff"]
        old_sessions = [s for s in all_sessions if s["session_id"] == "session-dsh-old"]
        self.assertEqual(len(handoff_sessions), 1)
        self.assertEqual(handoff_sessions[0]["dispatch_ids"], ["dsh-h1"])
        self.assertEqual(len(old_sessions), 1)
        self.assertEqual(old_sessions[0]["dispatch_ids"], ["dsh-h0"])

    def test_patch2_steer_fallback_inherits_parent_overrides(self):
        routing.save_dsh_model_settings("chat-inh", policy="allow_override")
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs(id,conversation,executor,prompt,cwd,mode,effort,resume,status,
                created,started,updated,attempt_id,native_session_id,requested_dsh_model,requested_dsh_allow_subagents,trace)
                VALUES ('p-completed','chat-inh','dsh','done',?,'read-only','low','','completed',
                1,1,2,'att-1','sess-inh-1','deepseek-official/deepseek-flash',0,?)""",
                (str(self.cwd), json.dumps({"session_id": "sess-inh-1", "workdir": str(self.cwd)})))
            db.execute("""INSERT INTO jobs(id,conversation,executor,prompt,cwd,mode,effort,resume,status,
                created,started,updated,attempt_id,native_session_id,requested_dsh_model,requested_dsh_allow_subagents,trace)
                VALUES ('p-running','chat-inh','dsh','run',?,'read-only','low','','running',
                1,1,2,'att-2','sess-inh-2','deepseek-official/deepseek-flash',0,?)""",
                (str(self.cwd), json.dumps({"session_id": "sess-inh-2", "workdir": str(self.cwd)})))
        with patch.object(routing, "executable", side_effect=lambda name: name == "dsh" and "dsh" or None), \
             patch.object(routing.subprocess, "Popen") as popen_mock:
            popen_mock.return_value.pid = 4242
            r1 = routing.submit_steer("chat-inh", "p-completed", "st-inh-1", "steer after end", fallback="continue")
            self.assertEqual(r1["state"], "continued")
            routing.submit_steer("chat-inh", "p-running", "st-inh-2", "steer while running", fallback="continue")
            # Lock policy before running turn exits: allow_subagents still inherits, dsh_model is safely omitted.
            routing.save_dsh_model_settings("chat-inh", policy="inherit_only")
            with routing.connection(True) as db:
                db.execute("UPDATE jobs SET status='completed',updated=3 WHERE id='p-running'")
                routing.finish_question_attempt(db, "p-running", "att-2")
        with routing.connection() as db:
            row1 = db.execute("SELECT requested_dsh_model, requested_dsh_allow_subagents FROM jobs WHERE id=?",
                              (r1["child_dispatch_id"],)).fetchone()
            self.assertEqual(tuple(row1), ("deepseek-official/deepseek-flash", 0))
            st2 = db.execute("SELECT state, child_dispatch_id FROM dispatch_steers WHERE steer_id='st-inh-2'").fetchone()
            self.assertEqual(st2["state"], "continued")
            row2 = db.execute("SELECT requested_dsh_model, requested_dsh_allow_subagents FROM jobs WHERE id=?",
                              (st2["child_dispatch_id"],)).fetchone()
            self.assertEqual(tuple(row2), (None, 0))

    def test_patch3_ui_polish_build_and_i18n(self):
        html = (PLUGIN / "ui/app.html").read_text(encoding="utf-8")
        en = json.loads((ROOT / "ui-src/en.json").read_text(encoding="utf-8"))
        subagent_btn = html.split('id="dsh-allow-subagents"', 1)[1].split("</button>", 1)[0]
        self.assertIn("subagent-track", subagent_btn)
        self.assertNotIn("fast-particles", subagent_btn)
        self.assertIn('.reply-compose[data-mode="steer"]', html)
        self.assertIn(".step-note.step-steer", html)
        self.assertIn(".round-pair + .round-pair", html)
        self.assertIn("448px", html)
        self.assertNotIn('id="full-access-note"', html)
        self.assertNotIn('id="live-pill"', html)
        self.assertNotIn('id="menu-access-note"', html)
        self.assertIn("输入插队补充指令，将在下一步介入…", en)
        self.assertIn("插队已送达", en)
        self.assertIn('data-origin="', html)
        self.assertIn("dispatcher_model", html)
        self.assertNotIn('tr("面板回复")', (ROOT / "ui-src/app.ts").read_text(encoding="utf-8"))

    def test_patch4_dsh_write_lock_dedup_and_hint(self):
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs(id,conversation,executor,prompt,cwd,mode,effort,resume,status,
                created,started,updated,attempt_id,trace)
                VALUES ('j-lock','chat-lock','dsh','hi',?,'read-only','low','s-1','running',
                1,1,1,'att-lock',?)""",
                (str(self.cwd), json.dumps({"launch_pid": os.getpid()})))
        def fake_run_dsh(job, trace, diagnostics, control=None):
            trace["events"].append(dict(kind="commentary", ts="",
                text='session "s-1" is already owned by an active write handle'))
            diagnostics.write(b'dsh: session "s-1" is already owned by an active write handle\n')
            return "failed"
        plan = SimpleNamespace(record=lambda: {}, resume_source=None, parallel_source=None, repo=self.cwd, relative=".", target=None)
        with patch.object(dispatch_worker, "run_dsh", side_effect=fake_run_dsh), \
             patch.object(dispatch_worker.routing, "claim_job_resources", return_value=plan), \
             patch.object(dispatch_worker.dispatch_workspace, "working_directory", return_value=self.cwd), \
             patch.object(dispatch_worker.dsh_control, "live_run") as mock_live:
            mock_live.return_value.__enter__.return_value = ({}, None)
            mock_live.return_value.__exit__.return_value = False
            dispatch_worker.main("j-lock", "att-lock")
        with routing.connection() as db:
            trace = routing.job_trace(db, db.execute("SELECT * FROM jobs WHERE id='j-lock'").fetchone())
        texts = [e["text"] for e in trace["events"] if e.get("kind") == "commentary"]
        self.assertEqual(len(texts), 2)
        self.assertIn("already owned by an active write handle", texts[0])
        self.assertIn("DeepSeek Harness 桌面端", texts[1])


if __name__ == "__main__":
    unittest.main()
