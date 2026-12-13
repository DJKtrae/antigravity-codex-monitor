import concurrent.futures
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

import test_continue_dispatch as continuation
import test_monitor as monitor_tests
from test_multitask_ui import ResultParser, chromium

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path.insert(0, str(PLUGIN))
import dashboard_server as dashboard
import dispatch_status
import dispatch_worker
import followup_hook
from question_detect import detect_text_question
import routing


class DecisionTextTests(unittest.TestCase):
    decision = "接下来继续只读检查，还是停止任务？"
    issue = ("初始化误操作创建了目录，自动审批器拒绝删除。是否授权我仅删除刚创建的空目录？\n"
             "A：授权，仅删除该空目录\nB：保留目录，继续只读检查")

    def test_tail_and_choices(self):
        question = detect_text_question(self.issue)
        self.assertEqual(question["question"], "是否授权我仅删除刚创建的空目录？")
        self.assertEqual(question["options"], [{"label": "授权，仅删除该空目录", "description": ""},
                                                {"label": "保留目录，继续只读检查", "description": ""}])
        self.assertTrue(question["allow_free_text"])
        for markers in (("- ", "- "), ("* ", "* "), ("1. ", "2. "), ("A. ", "B. ")):
            text = "请选择哪项？\n" + markers[0] + "甲\n" + markers[1] + "乙"
            self.assertEqual([o["label"] for o in detect_text_question(text)["options"]], ["甲", "乙"])
        self.assertEqual([o["label"] for o in detect_text_question(self.decision)["options"]], ["继续只读检查", "停止任务"])

    def test_excluded_content(self):
        for body in ("```text\n" + self.issue + "\n```", "> " + self.decision,
                     "命令输出如下：\n\n" + self.issue, "引用 Issue 原文：\n" + self.issue,
                     "用户之前问：\n" + self.decision, "用户之前问我" + self.decision, "例如：\n" + self.issue,
                     "如需我继续请告诉我？", self.issue + "\n以上是当时的记录。"):
            with self.subTest(body=body):
                self.assertIsNone(detect_text_question(body))

    def test_source_gate(self):
        trace = {"events": []}
        for event in ({"type": "tool_result", "result": self.issue}, {"type": "text", "text": self.issue},
                      {"type": "reasoning", "text": self.issue}, {"type": "final", "text": self.issue, "is_replay": True},
                      {"type": "final", "text": self.issue, "parent_agent_id": "other"}):
            dispatch_worker.project_event(trace, event, 1)
            self.assertNotIn("_text_question", trace)
        dispatch_worker.project_event(trace, {"type": "final", "text": self.issue}, 2)
        self.assertEqual(trace["_text_question"], detect_text_question(self.issue))


class QuestionTests(unittest.TestCase):
    setUp = continuation.ContinueTests.setUp
    parent = continuation.ContinueTests.parent
    job = continuation.ContinueTests.job
    dashboard = dashboard
    server_modules = monitor_tests.MonitorTests.server_modules
    form = [{"id": "scope", "header": "检查范围", "question": "选择哪项？", "multi_select": True,
             "allow_free_text": True, "options": [{"label": "甲", "description": "只读检查"}]}]
    answers = {"scope": {"answers": ["甲"]}}

    def active(self, did="first", executor="codex"):
        self.parent(did, executor, "native-" + did, "running")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET attempt_id='attempt' WHERE id=?", (did,))

    def ask(self, did="first", qid="form", **kw):
        args = dict(attempt_id="attempt", kind="user_input", source="codex_rpc", source_event_key=qid,
                    reply_route="live_rpc", payload={"questions": self.form})
        return routing.record_question("chat", did, qid, **{**args, **kw})

    def submit(self, did="first", qid="form", rid="reply", **kw):
        args = dict(answers=self.answers)
        return routing.submit_question_reply("chat", did, qid, rid, **{**args, **kw})

    def test_real_v8_read_only_and_migration(self):
        self.active()
        with closing(sqlite3.connect(routing.database())) as db, db:
            for name in ("question_replies", "question_notifications", "questions"):
                db.execute("DROP TABLE " + name)
            for name in ("jobs_native_session", "interaction_changes"):
                db.execute("DROP INDEX " + name)
            for name in ("interaction_revision", "native_session_id", "native_rollout_path", "native_turn_id", "transport_kind"):
                db.execute("ALTER TABLE jobs DROP COLUMN " + name)
            db.execute("PRAGMA user_version=8")
        before = routing.database().read_bytes()
        self.assertEqual(dispatch_status.summary("chat", "first")["interaction_state"], "running")
        state = dashboard.build_state(conversation="chat")
        self.assertEqual(state["pending_questions"], [])
        self.assertEqual(state["sessions"][0]["turns"][0]["question_replies"], [])
        self.assertEqual(before, routing.database().read_bytes())
        self.ask()
        with routing.connection() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], routing.SCHEMA_VERSION)
            self.assertEqual(db.execute("SELECT interaction_revision FROM jobs").fetchone()[0], 1)

    def test_live_reply_projection_idempotency_and_delivery(self):
        self.active()
        before = dispatch_status.summary("chat", "first")
        q = self.ask()
        self.assertEqual(self.ask(qid="duplicate", source_event_key="form"), q)
        asked = dispatch_status.summary("chat", "first")
        self.assertNotEqual(before["revision"], asked["revision"])
        self.assertEqual(asked["pending_question"]["questions"], self.form)
        self.assertEqual(asked["interaction_state"], "awaiting_user")
        state = dashboard.build_state(conversation="chat")
        self.assertTrue(state["sessions"][0]["turns"][0]["awaiting_user"])
        notice, = state["pending_questions"]
        self.assertEqual((notice["conversation_id"], notice["question_id"], notice["header"]), ("chat", "form", "检查范围"))
        before_fp = dashboard.compute_fingerprint()
        with self.assertRaises(routing.ParentRevisionError):
            self.submit(expected_question_revision=0)
        with self.assertRaises(ValueError):
            self.submit(attempt_id="stale")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            first, second = pool.map(lambda _: self.submit(expected_question_revision=1), range(2))
        self.assertEqual(first, second)
        self.assertEqual(first["delivery_state"], "accepted")
        self.assertEqual(first["answer_items"], [{"question": "选择哪项？", "values": ["甲"]}])
        self.assertNotEqual(dashboard.compute_fingerprint(), before_fp)
        for args in ({"answers": ["乙"]}, {"rid": "second"}):
            with self.assertRaises(ValueError):
                self.submit(**args)
        self.assertIsNone(routing.claim_pending_reply("first", "stale"))
        self.assertEqual(routing.claim_pending_reply("first", "attempt")["state"], "claimed")
        self.assertIsNone(routing.claim_pending_reply("first", "attempt"))
        self.assertEqual(routing.mark_reply_delivered("reply", delivery_note="worker ack")["delivery_state"], "delivered")
        state = dashboard.build_state(conversation="chat")
        turn = state["sessions"][0]["turns"][0]
        self.assertEqual(turn["latest_question_reply"]["delivery_state"], "delivered")
        self.assertEqual(turn["latest_question_reply"]["answer_items"], first["answer_items"])
        self.assertEqual(turn["question_replies"], [turn["latest_question_reply"]])
        self.assertFalse(turn["awaiting_user"])
        self.assertEqual(state["pending_questions"], [])
        self.assertNotEqual(dispatch_status.summary("chat", "first")["revision"], asked["revision"])

    def test_answer_history_survives_reload_with_multiple_questions_and_retries(self):
        self.active()
        form = [{"id": "color", "title": "颜色？"}, {"id": "extra", "header": "备注"},
                {"id": "skip", "question": "选填"}]
        self.ask(payload={"questions": form})
        first = self.submit(answers={"color": {"answers": ["蓝", "绿"]}, "extra": "任意文本", "skip": []})
        self.assertEqual(first["answer_items"], [{"question": "颜色？", "values": ["蓝", "绿"]},
                                                {"question": "备注", "values": ["任意文本"]}])
        routing.claim_pending_reply("first", "attempt")
        first = routing.mark_reply_delivered("reply")
        self.ask(qid="text", source="text", reply_route="live_steer", payload=[{"question": "选哪项？"}])
        self.submit(qid="text", rid="previous", answers=["旧答案"])
        # A previously failed delivery may coexist with a later reply to the same question.
        with routing.connection(True) as db:
            db.execute("UPDATE question_replies SET state='failed' WHERE reply_id='previous'")
            db.execute("UPDATE questions SET state='open' WHERE question_id='text'")
        second = self.submit(qid="text", rid="next", answers=["自由回答", " "])
        self.assertEqual(second["answer_items"], [{"question": "选哪项？", "values": ["自由回答"]}])
        turn = dashboard.build_state(conversation="chat")["sessions"][0]["turns"][0]
        self.assertEqual(turn["question_replies"], [first, second])
        self.assertEqual(turn["latest_question_reply"], second)
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET attempt_id='new-attempt' WHERE id='first'")
        turn = dashboard.build_state(conversation="chat")["sessions"][0]["turns"][0]
        self.assertEqual(turn["question_replies"], [])
        self.assertIsNone(turn["latest_question_reply"])

    def test_user_typing_during_natural_end(self):
        self.active(executor="dsh")
        q = self.ask(reply_route="dsh_bridge", source="dsh_question")
        self.ask(qid="approval", kind="approval", source="codex_approval")
        trace = json.loads(self.job("first")["trace"])
        dispatch_worker.save(self.job("first"), trace, "completed")
        closed = dispatch_status.summary("chat", "first")
        self.assertEqual(closed["pending_question"]["reply_route"], "continue_session")
        self.assertEqual(closed["pending_question"]["questions"], self.form)
        with self.assertRaises(ValueError):
            self.submit(qid="approval", rid="expired")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            receipts = list(pool.map(lambda _: self.submit(expected_question_revision=q["revision"]), range(2)))
        self.assertEqual(receipts[0], receipts[1])
        child = receipts[0]["child_dispatch_id"]
        self.assertEqual(receipts[0]["delivery_state"], "continued")
        self.assertEqual(self.launches, [child])
        job = self.job(child)
        self.assertEqual((job["executor"], job["resume"], job["cwd"]), ("dsh", "native-first", str(self.cwd)))

    def test_worker_final_body_becomes_answerable_in_terminal_transaction(self):
        self.active(executor="dsh")
        job = self.job("first")
        trace = {**json.loads(job["trace"]), "events": []}
        dispatch_worker.project_event(trace, {"type": "final", "text": DecisionTextTests.issue}, 20)
        dispatch_worker.save(job, trace, "completed")
        result = dispatch_status.summary("chat", "first")
        self.assertEqual(result["interaction_state"], "awaiting_user")
        question = result["pending_question"]
        self.assertEqual((question["kind"], question["source"], question["reply_route"]),
                         ("text_question", "text", "continue_session"))
        self.assertEqual(question["questions"], [detect_text_question(DecisionTextTests.issue)])
        self.assertEqual(self.submit(qid=question["question_id"])["delivery_state"], "continued")

    def test_continue_route_reserves_live_parent_and_claimed_exit_is_uncertain(self):
        self.active()
        self.ask(reply_route="continue_session")
        receipt = self.submit()
        child = self.job(receipt["child_dispatch_id"])
        self.assertEqual((child["status"], child["resume"], child["cwd"]), ("running", "native-first", str(self.cwd)))
        self.assertEqual(json.loads(child["trace"])["wait_for_parent"], "first")
        self.assertEqual(self.submit(), receipt)
        self.active("another")
        self.ask("another")
        self.submit("another", rid="claimed")
        routing.claim_pending_reply("another", "attempt")
        dispatch_worker.save(self.job("another"), json.loads(self.job("another")["trace"]), "aborted")
        uncertain = self.submit("another", rid="claimed")
        self.assertEqual((uncertain["state"], uncertain["delivery_state"]), ("uncertain", "failed"))
        self.assertEqual(self.launches, [child["id"]])

    def test_failed_continuation_rolls_back(self):
        self.active()
        self.ask()
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='completed',trace=json_remove(trace,'$.workdir')")
        with self.assertRaisesRegex(ValueError, "工作目录"):
            self.submit()
        with routing.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM question_replies").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT state FROM question_notifications").fetchone()[0], "pending")
        self.assertFalse(self.launches)

    def test_worker_fallback_before_write_and_unclaimed_on_exit(self):
        for did, claim in (("steer", True), ("rpc", False)):
            self.active(did)
            self.ask(did, reply_route="live_steer" if claim else "live_rpc")
            self.assertEqual(self.submit(did, rid=did)["delivery_state"], "accepted")
            if claim:
                routing.claim_pending_reply(did, "attempt")
                child = routing.mark_reply_fallback_continue(did)["child_dispatch_id"]
                self.assertEqual(json.loads(self.job(child)["trace"])["wait_for_parent"], did)
            dispatch_worker.save(self.job(did), json.loads(self.job(did)["trace"]), "completed")
            receipt = self.submit(did, rid=did)
            self.assertEqual(receipt["delivery_state"], "continued")
            self.assertEqual(self.launches.count(receipt["child_dispatch_id"]), 1)

    def test_child_worker_waits_for_native_connection_release(self):
        self.active()
        self.ask(reply_route="continue_session")
        child_id = self.submit()["child_dispatch_id"]
        waiting, ran = threading.Event(), threading.Event()
        def run(job, trace, diagnostics):
            self.assertEqual(self.job("first")["status"], "completed")
            self.assertEqual((job["resume"], job["cwd"]), ("native-first", str(self.cwd)))
            ran.set()
            return "completed"
        with patch.object(routing, "reap_interrupted", side_effect=waiting.set), patch.object(dispatch_worker, "run_codex", run):
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                worker = pool.submit(dispatch_worker.main, child_id, self.job(child_id)["attempt_id"])
                try:
                    self.assertTrue(waiting.wait(3))
                    self.assertFalse(ran.is_set())
                finally:
                    dispatch_worker.save(self.job("first"), json.loads(self.job("first")["trace"]), "completed")
                worker.result(timeout=5)
        self.assertTrue(ran.is_set())
        self.assertEqual(self.job(child_id)["status"], "completed")

    def test_parallel_notifications_without_watch_and_answered_suppression(self):
        artifacts = self.root / "chat"
        artifacts.mkdir()
        wake = dict(conversationId="chat", artifactDirectoryPath=str(artifacts), hookEventName="PreInvocation")
        for did, executor in (("one", "codex"), ("two", "dsh"), ("three", "dsh")):
            self.active(did, executor)
            self.ask(did)
        self.submit("three")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: followup_hook.deliver(wake), range(2)))
        notices = [s["systemMessage"]["systemMessage"] for r in results for s in r.get("injectSteps", [])]
        self.assertEqual(len(notices), 2)
        for did, name in (("one", "Codex"), ("two", "DSH")):
            filename = followup_hook.receipt_filename(did)
            self.assertTrue(any(filename in n and name + " 等你回复" in n and "form" in n for n in notices))
            receipt = json.loads((artifacts / filename).read_text(encoding="utf-8"))
            self.assertEqual(receipt["pending_question"]["notification_state"], "notified")
        self.assertFalse((artifacts / followup_hook.receipt_filename("three")).exists())
        self.assertEqual(followup_hook.deliver(wake), {})
        self.assertFalse((artifacts / ".monitor-followup").exists())

    def test_owned_vscode_by_path_or_session(self):
        self.active()
        directory = self.root / "sessions/2020/01/01"
        directory.mkdir(parents=True)
        def rollout(sid):
            path = directory / ("rollout-" + sid + ".jsonl")
            rows = [("session_meta", {"id": sid, "source": "vscode", "cwd": str(self.cwd)}),
                    ("turn_context", {"turn_id": "turn"}), ("event_msg", {"type": "user_message", "message": "original"}),
                    ("event_msg", {"type": "task_complete", "turn_id": "turn", "last_agent_message": sid + " answer"})]
            path.write_text("".join(json.dumps(dict(type=t, payload=p, timestamp="2026-01-01T00:00:00Z")) + "\n"
                                    for t, p in rows), encoding="utf-8")
            return path
        owned = rollout("native-first")
        other = rollout("desktop")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET native_turn_id='turn',native_rollout_path=?,native_session_id='native-first'", (str(owned),))
        for path in (owned, None, other):
            with routing.connection(True) as db:
                db.execute("UPDATE jobs SET native_rollout_path=?", (str(path) if path else None,))
            sessions = dashboard.build_state(include_session_id="desktop")["sessions"]
            self.assertNotIn("desktop", [s["session_id"] for s in sessions])
            serialized = json.dumps(sessions)
            self.assertNotIn("desktop answer", serialized)
            self.assertIn("native-first answer", serialized)
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET trace=json_remove(trace,'$.session_id'),native_session_id=NULL,native_rollout_path=?", (str(owned),))
        self.assertIn("native-first answer", json.dumps(dashboard.build_state(conversation="chat")))

    def test_vscode_index_verifies_header_and_hides_unowned_turns(self):
        self.active()
        path = self.root / "indexed.jsonl"
        rows = [("session_meta", {"source": "vscode", "id": "native-first", "cwd": str(self.cwd)}),
                ("turn_context", {"turn_id": "selected"}), ("event_msg", {"type": "user_message", "message": "original"}),
                ("event_msg", {"type": "task_complete", "turn_id": "selected", "last_agent_message": "owned reply"}),
                ("turn_context", {"turn_id": "private"}), ("event_msg", {"type": "user_message", "message": "desktop prompt"})]
        def write_rollout():
            path.write_text("".join(json.dumps(dict(type=t, payload=p, timestamp="2026-01-01T10:00:00Z")) + "\n"
                                    for t, p in rows), encoding="utf-8")
        write_rollout()
        with closing(sqlite3.connect(dashboard.STATE_DB)) as db, db:
            db.execute("CREATE TABLE threads(id,rollout_path,cwd,created_at,updated_at,model,reasoning_effort,tokens_used,source)")
            db.execute("INSERT INTO threads VALUES(?,?,?,10,20,'','',0,'vscode')", ("native-first", str(path), str(self.cwd)))
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET native_turn_id='selected',native_session_id='native-first'")
        result = json.dumps(dashboard.build_state())
        self.assertIn("owned reply", result)
        self.assertNotIn("desktop prompt", result)
        rows[0][1]["id"] = "somebody-else"
        write_rollout()
        self.assertNotIn("owned reply", json.dumps(dashboard.build_state()))

    @unittest.skipUnless(chromium(), "Chromium browser is unavailable")
    def test_standalone_panel_stays_read_only_without_a_host_grant(self):
        self.active()
        self.ask()
        self.active("peer", "dsh")
        self.ask("peer", reply_route="dsh_bridge", source="dsh_question")
        page = (PLUGIN / "ui/app.html").read_bytes()
        exercise = """<script>
        async function exercise() {
          const q=s=>document.querySelector(s), all=s=>[...document.querySelectorAll(s)];
          const check=(ok,why)=>{if(!ok)throw Error(why)};
          const until=async(fn,why)=>{
            for(let i=0;i<500;i++){if(fn())return;await new Promise(r=>setTimeout(r,20))}
            throw Error(why+' '+q('#chat-feed').textContent.slice(-500));
          };
          await until(()=>q('#chat-feed')&&q('#chat-feed').textContent.trim(),'panel history');
          check(document.documentElement.dataset.readonly==='true','standalone panel is not read-only');
          check(!all('#question-notices button').length,'read-only panel exposed question notices');
          check(!q('form[data-parent=peer]'),'read-only panel exposed a reply form');
          document.body.dataset.result='passed';
        }
        exercise().catch(error=>document.body.dataset.result=error.message);
        </script>""".encode()
        parent = self.job("peer")
        posts = []

        class Preview(dashboard.DashboardHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(page.replace(b"</body>", exercise + b"</body>"))
                elif self.path == "/api/update":
                    self.update_json({"installed_version": "2.3.0"})
                else:
                    super().do_GET()

            def do_POST(self):
                if self.path == "/test-worker-ack":
                    claimed = routing.claim_pending_reply("first", "attempt")
                    self.update_json(routing.mark_reply_delivered(claimed["reply_id"]))
                elif self.path == "/test-natural-end":
                    dispatch_worker.save(parent, json.loads(parent["trace"]), "completed")
                    self.update_json({})
                else:
                    posts.append((self.path, self.headers.get("X-Monitor-Action"), self.headers.get_content_type()))
                    super().do_POST()

        with dashboard.ThreadingHTTPServer(("127.0.0.1", 0), Preview) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                proc = subprocess.run([chromium(), "--headless", "--disable-gpu", "--disable-background-networking",
                    "--no-first-run", "--no-sandbox", "--no-proxy-server", "--user-data-dir=" + str(self.root/"profile"),
                    "--virtual-time-budget=30000", "--dump-dom", f"http://127.0.0.1:{server.server_port}/"],
                    capture_output=True, encoding="utf-8", errors="replace", timeout=60, check=True)
            finally:
                server.shutdown()
                thread.join()
        parser = ResultParser()
        parser.feed(proc.stdout)
        self.assertEqual(parser.result, "passed", parser.result or proc.stderr[-3000:])
        self.assertEqual(self.launches, [])
        self.assertEqual(posts, [])

    def test_http_and_mcp(self):
        self.active()
        self.ask()
        server = monitor_tests.MonitorTests.load_server(self)
        name = "reply_to_monitor_question"
        self.assertIn(name, server.mcp.tools)
        self.assertLessEqual(len("mcp_antigravity-codex-monitor_monitor_" + name), 64)
        self.assertEqual(server.mcp.tools[name][2]["ui"]["visibility"], ["model", "app"])
        matcher = json.loads((PLUGIN / "hooks.json").read_text())["monitor-conversation"]["PreToolUse"][0]["matcher"]
        self.assertTrue(re.search(matcher, "mcp_antigravity-codex-monitor_monitor_" + name))
        bind = monitor_tests.load("bind_question_tool", PLUGIN / "scripts/conversation.py").bind
        overwritten = bind({"conversationId": "chat", "toolCall": {"name": "call_mcp_tool",
            "args": {"ServerName": "antigravity-codex-monitor_monitor", "ToolName": name, "Arguments": {"conversation_id": "other"}}}})
        self.assertEqual(overwritten["overwrite"]["Arguments"]["conversation_id"], "chat")
        body = dict(conversation_id="chat", dispatch_id="first", question_id="form", reply_id="reply", answers=self.answers)
        self.assertTrue(server.reply_to_monitor_question(**dict(body, conversation_id="other")).isError)
        class Quiet(dashboard.DashboardHandler):
            def log_message(self, *args):
                pass
        with dashboard.ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as httpd:
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            auth = dashboard.panel_auth
            ticket, _ = auth.PANEL_AUTH.issue(
                host_instance="questions-http", ledger_id=auth.ledger_id(),
                profile_id=auth.profile_id(), conversation_id="chat", scope_generation=1)
            def post(data, **changes):
                headers = {"Origin": f"http://127.0.0.1:{httpd.server_port}", "X-Monitor-Action": "question_reply",
                           "Content-Type": "application/json", "X-Monitor-Token": ticket, **changes}
                with closing(HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)) as conn:
                    conn.request("POST", "/api/dispatch/question/reply", json.dumps(data), headers)
                    r = conn.getresponse()
                    return r.status, json.load(r)
            try:
                for changes in ({"Origin": "http://another"}, {"X-Monitor-Action": "continue"}, {"Content-Type": "text/plain"}):
                    self.assertEqual(post(body, **changes)[0], 403)
                self.assertEqual(post(dict(body, answers=["x"*262144]))[0], 413)
                self.assertEqual(post(dict(body, conversation_id="wrong"))[0], 403)
                status, result = post(body)
                self.assertEqual((status, result["reply_receipt"]["delivery_state"]), (200, "accepted"))
                self.assertEqual(server.reply_to_monitor_question(**body).structuredContent["reply_receipt"], result["reply_receipt"])
            finally:
                httpd.shutdown()
                thread.join()
