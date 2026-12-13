import json
import os
import threading
import unittest
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class PanelRegressions(unittest.TestCase):
    def setUp(self):
        from test_monitor import MonitorTests
        self.host = MonitorTests()
        self.host.setUp()
        self.addCleanup(self.host.doCleanups)
        self.addCleanup(self.host.tearDown)
        self.server = self.host.load_server()

    def job(self, job_id, conversation, prompt, stamp, **trace):
        with self.server.routing.connection(True) as db:
            db.execute("""INSERT INTO jobs
                (id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated,trace)
                VALUES (?,?,?,'','read-only','low','','dsh','completed',?,?,?,?)""",
                       (job_id, conversation, prompt, stamp, stamp, stamp, json.dumps(trace)))

    @contextmanager
    def web(self):
        class Quiet(self.host.dashboard.DashboardHandler):
            def log_message(self, *args):
                pass
        with ThreadingHTTPServer(('127.0.0.1', 0), Quiet) as http:
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            def get(path, headers=None, **params):
                request = Request(f'http://127.0.0.1:{http.server_port}/api/{path}?' + urlencode(params),
                                  headers=headers or {})
                with urlopen(request, timeout=10) as response:
                    return json.load(response)
            try:
                yield get
            finally:
                http.shutdown()
                thread.join()

    def test_state_publishes_effective_sandbox_and_compact_capability(self):
        auth = self.host.dashboard.panel_auth
        ticket, _ = auth.PANEL_AUTH.issue(
            host_instance="panel-state", ledger_id=auth.ledger_id(),
            profile_id=auth.profile_id(), conversation_id="chat", scope_generation=1)
        token = {"X-Monitor-Token": ticket}
        with self.web() as get:
            get('state')  # Let the first request settle its ledger writes.
            state = get('state', headers=token)
            unchanged = get('state', headers=token, last_fingerprint=state['fingerprint'])
        self.assertEqual(state['capabilities']['compact'], True)
        self.assertEqual(state['write_sandbox'], self.server.routing.dispatch_sandbox('write'))
        self.assertEqual(state['sandbox']['write'], state['write_sandbox'])
        self.assertTrue(state['sandbox']['executors']['codex']['workspace_write'])
        self.assertTrue(state['sandbox']['executors']['dsh']['workspace_write'])
        self.assertFalse(state['sandbox']['executors']['claude']['workspace_write'])
        self.assertFalse(state['sandbox']['executors']['agy']['workspace_write'])
        # The unchanged fast path must publish the same policy for the UI.
        self.assertEqual(unchanged['changed'], False)
        self.assertEqual(unchanged['sandbox'], state['sandbox'])
        self.assertEqual(unchanged['capabilities']['compact'], True)

    def test_full_text_pages_keep_unicode_and_match_the_current_turn(self):
        prompt = '请检查🙂。' * 1200
        reply = '答复🙂\n' * 37_000 + '最终结论'
        self.job('report', 'room', prompt, 3, final_message=reply)
        self.job('other', 'room', '另一笔任务', 2, events=[{'kind':'commentary','text':'日志内容。' * 800}] * 70)
        state = self.server.get_codex_state(conversation_id='room').structuredContent
        turn = next(s for s in state['sessions'] if s['session_id'] == 'report')['turns'][0]
        with self.web() as get:
            for field, expected in [('prompt', prompt), ('final_message', reply)]:
                self.assertLess(len(turn[field]), len(expected))
                args = dict(session_id='report', turn_id='report', field=field, revision=turn[field + '_revision'],
                            dispatch_id='report', start=0)
                self.assertTrue(self.server.get_monitor_text(**args, conversation_id='foreign').isError)
                self.assertTrue(self.server.get_monitor_text(**{**args, 'dispatch_id':'other'}, conversation_id='room').isError)
                self.assertTrue(self.server.get_monitor_text(**{**args, 'revision':'stale'}, conversation_id='room').isError)
                parts = []
                while True:
                    page = self.server.get_monitor_text(**args, conversation_id='room').structuredContent
                    self.assertEqual(page, get('text', **args))
                    self.assertLessEqual(self.server._payload_size(page), self.server.MAX_PAYLOAD_BYTES)
                    parts.append(page['text'])
                    if page['next'] is None:
                        break
                    self.assertGreater(page['next'], args['start'])
                    args['start'] = page['next']
                self.assertEqual(''.join(parts), expected)
                if field == 'final_message':
                    self.assertGreater(len(parts), 1)

    def test_web_search_preserves_cards_before_the_first_manual_selection(self):
        self.job('a1', 'current', 'current one', 4)
        second = 'current-dispatch-for-history-filter-only'
        self.job(second, 'current', 'current two', 3)
        self.job('b1', 'old', 'unique older hit', 2)
        self.job('b2', 'old', 'another task', 1)
        with self.web() as get:
            self.assertEqual(get('state')['conversation_id'], 'current')
            for query, expected in [('unique older hit', ['b1']), ('no matching task', [])]:
                data = get('state', query=query)
                self.assertEqual(data['conversation_id'], 'current')
                self.assertEqual(data['history_session_ids'], expected)
                self.assertEqual({s['session_id'] for s in data['sessions'] if s['conversation_id'] == 'current'}, {'a1', second})
            selected = get('state', query=second, conversation_id='old')
            self.assertEqual(selected['history_session_ids'], [second])
            self.assertEqual({s['session_id'] for s in selected['sessions'] if s['conversation_id'] == 'old'}, {'b1','b2'})

    def test_web_history_scope_contract(self):
        self.job('a1', 'current', 'shared keyword in current', 4)
        self.job('b1', 'old', 'shared keyword in old', 2)
        self.job('b2', 'old', 'unrelated old task', 1)
        with self.web() as get:
            default = get('state', conversation_id='current')
            self.assertEqual(default['history_scope'], 'all')
            everything = get('state', conversation_id='current', history_scope='all')
            current = get('state', conversation_id='current', history_scope='current')
            self.assertEqual(everything['history_scope'], 'all')
            self.assertEqual(current['history_scope'], 'current')
            self.assertNotEqual(everything['fingerprint'], current['fingerprint'])
            self.assertEqual(current['history_session_ids'], ['a1'])
            self.assertEqual({s['session_id'] for s in current['sessions'] if s['conversation_id'] == 'current'}, {'a1'})
            # The same query hits both chats globally but only the current chat in scope.
            global_hits = get('state', conversation_id='current', history_scope='all', query='shared keyword')
            scoped_hits = get('state', conversation_id='current', history_scope='current', query='shared keyword')
            self.assertEqual(set(global_hits['history_session_ids']), {'a1', 'b1'})
            self.assertEqual(scoped_hits['history_session_ids'], ['a1'])
            # An empty search keeps the current conversation cards available.
            empty = get('state', conversation_id='current', history_scope='current', query='no matching task')
            self.assertEqual(empty['history_session_ids'], [])
            self.assertEqual({s['session_id'] for s in empty['sessions'] if s['conversation_id'] == 'current'}, {'a1'})
            # Unchanged responses still echo the resolved scope. The first read
            # may create the state database's WAL, so settle it once first.
            stable = get('state', conversation_id='current', history_scope='current')
            again = get('state', conversation_id='current', history_scope='current',
                        last_fingerprint=stable['fingerprint'])
            self.assertFalse(again['changed'])
            self.assertEqual(again['history_scope'], 'current')
            for params in ({'conversation_id': 'current', 'history_scope': 'wrong'},
                           {'history_scope': 'current'},
                           {'conversation_id': 'not a valid id', 'history_scope': 'current'}):
                with self.assertRaises(HTTPError) as error:
                    get('state', **params)
                self.assertEqual(error.exception.code, 400)
                self.assertIn('error', json.loads(error.exception.read()))
            # Detail pages inherit the same scope and reject foreign turns.
            for endpoint, params in (
                    ('text', {'session_id': 'b1', 'turn_id': 'b1', 'field': 'prompt', 'revision': '', 'start': 0}),
                    ('history', {'session_id': 'b1', 'turn_id': 'b1', 'before': 0})):
                with self.assertRaises(HTTPError) as error:
                    get(endpoint, history_scope='current', conversation_id='current', **params)
                self.assertEqual(error.exception.code, 400)
            # Larger than the result window stays inside the current chat.
            for index in range(30):
                self.job(f'more-{index}', 'current', f'task {index}', 10 + index)
            page = get('state', conversation_id='current', history_scope='current')
            self.assertEqual(len(page['history_session_ids']), 25)
            self.assertTrue(all(s['conversation_id'] == 'current'
                                for s in page['sessions'] if s['session_id'] in page['history_session_ids']))

    def test_verification_read_only_rejects_every_registered_post(self):
        actions = {
            "/api/language": "language", "/api/conversation/delete": "delete",
            "/api/dispatch/stop": "stop", "/api/projects": "projects",
            "/api/dispatch/confirm": "confirm", "/api/dispatch/settings": "settings",
            "/api/dispatch/continue": "continue", "/api/dispatch/steer": "steer",
            "/api/dispatch/question/reply": "question_reply", "/api/dispatch/compact": "compact",
            "/api/update/install": "update", "/api/update/cli": "update",
            "/api/update/dismiss": "update",
        }
        dashboard = self.host.dashboard

        class Quiet(dashboard.DashboardHandler):
            def log_message(self, *args):
                pass

        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY="1"), \
                patch.object(dashboard, "save_language") as language, \
                patch.object(dashboard.conversation_delete, "monitor_only_result") as delete, \
                patch.object(dashboard, "stop_dispatch") as stop, \
                patch.object(dashboard, "project_action") as projects, \
                patch.object(dashboard.monitor_actions, "confirm_request") as confirm, \
                patch.object(dashboard.monitor_actions, "settings_request") as settings, \
                patch.object(dashboard.monitor_actions, "invoke") as invoke, \
                patch.object(dashboard.manual_compaction, "request") as compact, \
                patch.object(dashboard.updates, "update_result") as updates:
            callbacks = (language, delete, stop, projects, confirm, settings, invoke, compact, updates)
            with ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as http:
                thread = threading.Thread(target=http.serve_forever, daemon=True)
                thread.start()
                try:
                    port = http.server_port
                    conn = HTTPConnection("127.0.0.1", port, timeout=5)
                    # Read routes still load the panel state.
                    conn.request("GET", "/api/projects")
                    self.assertEqual(conn.getresponse().status, 200)
                    for path, action in actions.items():
                        conn.request("POST", path, "{}", {
                            "Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json",
                            "X-Monitor-Action": action,
                        })
                        response = conn.getresponse()
                        result = json.load(response)
                        self.assertEqual((response.status, result.get("code")), (403, "read_only"), path)
                    conn.close()
                finally:
                    http.shutdown()
                    thread.join()
            for callback in callbacks:
                callback.assert_not_called()

    def _ticket(self, conversation="room", generation=1, ttl_ms=None, ledger=None, host="panel-test"):
        auth = self.host.dashboard.panel_auth
        return auth.PANEL_AUTH.issue(
            host_instance=host, ledger_id=ledger if ledger is not None else auth.ledger_id(),
            profile_id=auth.profile_id(), conversation_id=conversation,
            scope_generation=generation, ttl_ms=ttl_ms)[0]

    def test_all_write_routes_require_bound_capability(self):
        dashboard = self.host.dashboard
        actions = {path: action for path, action in dashboard._POST_ACTIONS.items()
                   if action not in (dashboard.PANEL_HOST_ACTIONS | dashboard.RUNTIME_HOST_ACTIONS
                                     | dashboard.FOLLOWUP_HOST_ACTIONS | {"panel_self"})}
        conversation_actions = {path for path, action in actions.items()
                                if action in dashboard.panel_auth.CONVERSATION_ACTIONS or action == "settings"}

        class Quiet(dashboard.DashboardHandler):
            def log_message(self, *args):
                pass

        def post(port, path, action, token=None, body=None):
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                headers = {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json",
                           "X-Monitor-Action": action}
                if token:
                    headers["X-Monitor-Token"] = token
                conn.request("POST", path, json.dumps(body if body is not None else {}), headers)
                response = conn.getresponse()
                return response.status, json.load(response)
            finally:
                conn.close()

        with patch.object(dashboard, "save_language") as language, \
                patch.object(dashboard.conversation_delete, "monitor_only_result") as delete, \
                patch.object(dashboard, "stop_dispatch") as stop, \
                patch.object(dashboard, "project_action") as projects, \
                patch.object(dashboard.monitor_actions, "confirm_request",
                             return_value={"dispatch_id": "room"}) as confirm, \
                patch.object(dashboard.monitor_actions, "settings_request", return_value={"conversation_id": ""}) as settings, \
                patch.object(dashboard.monitor_actions, "invoke") as invoke, \
                patch.object(dashboard.manual_compaction, "request") as compact, \
                patch.object(dashboard.updates, "update_result") as updates, \
                patch.object(dashboard, "build_state", return_value={"sessions": []}), \
                patch.object(dashboard, "agy_quota_state", return_value=None):
            callbacks = (language, delete, stop, projects, confirm, settings, invoke, compact, updates)
            with ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as http:
                thread = threading.Thread(target=http.serve_forever, daemon=True)
                thread.start()
                try:
                    port = http.server_port
                    for path, action in actions.items():
                        status, result = post(port, path, action)
                        self.assertEqual((status, result.get("code")), (403, "panel_auth_required"), path)
                    for callback in callbacks:
                        callback.assert_not_called()

                    for path, action in actions.items():
                        # Validation consumes an expired ticket, so issue one per route.
                        expired = self._ticket(ttl_ms=0, host="panel-expired")
                        status, result = post(port, path, action, expired)
                        self.assertEqual((status, result.get("code")), (403, "panel_auth_expired"), path)

                    replaced = self._ticket(host="panel-replaced")
                    for path in conversation_actions:
                        status, result = post(port, path, actions[path], replaced, {"conversation_id": "other"})
                        self.assertEqual((status, result.get("code")), (403, "panel_forbidden"), path)

                    cross = self._ticket(ledger="another-ledger", host="panel-cross")
                    for path, action in actions.items():
                        status, result = post(port, path, action, cross)
                        self.assertEqual((status, result.get("code")), (403, "panel_forbidden"), path)

                    # A conversation-bound grant cannot write new-chat defaults.
                    status, result = post(port, "/api/dispatch/settings", "settings", replaced,
                                          {"conversation_id": ""})
                    self.assertEqual((status, result.get("code")), (403, "panel_forbidden"))
                    settings.assert_not_called()

                    # The DSH host cannot resolve the active chat yet, so an
                    # unbound host grant is ledger-wide: reply/continue keeps
                    # working while a bound grant stays conversation-scoped.
                    defaults = self._ticket(conversation="", host="panel-defaults")
                    status, result = post(port, "/api/dispatch/confirm", "confirm", defaults,
                                          {"conversation_id": "room"})
                    self.assertEqual(status, 200, result)
                    status, result = post(port, "/api/dispatch/settings", "settings", defaults,
                                          {"conversation_id": ""})
                    self.assertEqual(status, 200, result)

                    # Explicit verification read-only wins over a valid grant.
                    for callback in callbacks:
                        callback.reset_mock()
                    valid = self._ticket(host="panel-readonly")
                    with patch.dict(os.environ, ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY="1"):
                        for path, action in actions.items():
                            status, result = post(port, path, action, valid)
                            self.assertEqual((status, result.get("code")), (403, "read_only"), path)
                    for callback in callbacks:
                        callback.assert_not_called()
                finally:
                    http.shutdown()
                    thread.join()

    def test_state_capability_changes_invalidate_unchanged_snapshot(self):
        first = self._ticket(generation=1, host="state-first")
        with self.web() as get:
            get('state')  # Settle the first-read ledger writes.
            granted = get('state', headers={"X-Monitor-Token": first})
            unchanged = get('state', headers={"X-Monitor-Token": first},
                            last_fingerprint=granted['fingerprint'])
        self.assertTrue(granted['capabilities']['dispatch'])
        self.assertEqual(unchanged['changed'], False)
        self.assertTrue(unchanged['capabilities']['dispatch'])

        second = self._ticket(generation=2, host="state-first")
        with self.web() as get:
            changed = get('state', headers={"X-Monitor-Token": second},
                          last_fingerprint=granted['fingerprint'])
            anonymous = get('state', last_fingerprint=granted['fingerprint'])
        self.assertNotEqual(granted['fingerprint'], changed['fingerprint'])
        self.assertTrue(changed['changed'])
        self.assertTrue(changed['capabilities']['dispatch'])
        self.assertTrue(anonymous['changed'])
        self.assertFalse(anonymous['capabilities']['dispatch'])
        self.assertFalse(anonymous['capabilities']['compact'])
