import asyncio
from contextlib import closing, redirect_stderr, redirect_stdout
import importlib.metadata
import importlib.util
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
from unittest.mock import patch
from datetime import datetime

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"plugin"))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MonitorTests(unittest.TestCase):
    def setUp(self):
        # Keep plain test workspaces outside the source Git repository, on the same drive.
        self.temp = tempfile.TemporaryDirectory(dir=ROOT.parent)
        self.path = Path(self.temp.name)
        home = patch.object(Path, "home", return_value=self.path)
        home.start()
        self.addCleanup(home.stop)
        self.env = patch.dict(os.environ, {'CODEX_HOME': str(self.path),
                                           'ANTIGRAVITY_MONITOR_RUNTIME_DIR': str(self.path / 'runtime'),
                                           'ANTIGRAVITY_MONITOR_HOST': 'antigravity'})
        self.env.start()
        # Dashboard unit tests own short-lived project trees. Native CLI reads are
        # exercised separately; keep subprocesses out of these mocked host tests.
        import model_catalog
        speed = patch.object(model_catalog, "configured_fast", return_value=False)
        self.speed = speed.start()
        self.addCleanup(speed.stop)
        self.dashboard = load('dashboard_server', ROOT/'plugin/dashboard_server.py')

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_home_and_session_parsing(self):
        d = self.dashboard
        self.assertEqual(d.CODEX_HOME, self.path)
        day = datetime.now()
        folder = self.path/'sessions'/day.strftime('%Y/%m/%d')
        folder.mkdir(parents=True)
        transcript = folder/'rollout-test.jsonl'
        stamp = '2026-11-26T10:00:00Z'
        events = [
            {'type':'session_meta','payload':{'id':'s1','source':'exec','cwd':'/workspace/demo'}},
            {'type':'turn_context','payload':{'turn_id':'t1','cwd':'/workspace/demo','model':'codex','effort':'high'}},
            {'type':'event_msg','payload':{'type':'item_completed','turn_id':'t1','item':{'type':'UserMessage','content':[{'text':'Inspect cache'}]}}},
            {'type':'event_msg','payload':{'type':'item_completed','turn_id':'t1','item':{'type':'CommandExecution','command':['test'],'exit_code':0,'aggregated_output':'passed'}}},
            {'type':'event_msg','payload':{'type':'item_completed','turn_id':'t1','item':{'type':'FileChange','changes':{'src/a.py':{'type':'edit','unified_diff':'-old\n+new'}}}}},
            {'type':'event_msg','payload':{'type':'token_count','info':{'last_token_usage':{'input_tokens':100,'cached_input_tokens':40,'output_tokens':20,'total_tokens':120}}}},
            {'type':'event_msg','payload':{'type':'task_complete','turn_id':'t1','last_agent_message':'Done'}}]
        transcript.write_text('\n'.join(json.dumps(dict(x,timestamp=stamp)) for x in events),encoding='utf-8')
        (self.path/'codex-worker-dispatches.json').write_text(json.dumps([{'direction':'ag_to_codex','session_id':'s1','dispatcher_model':'dispatcher','started_at':stamp}]),encoding='utf-8')
        state = d.build_state()
        self.assertEqual(len(state['sessions']),1)
        turn = state['sessions'][0]['turns'][0]
        self.assertEqual(turn['prompt'],'Inspect cache')
        self.assertEqual(turn['dispatcher_model'],'dispatcher')
        self.assertEqual(turn['tokens']['cached'],40)
        self.assertEqual(turn['events'][0]['output'],'passed')
        self.assertIn('+new',turn['events'][1]['changes'][0]['diff'])
        self.assertEqual(turn['status'],'completed')
        self.assertTrue(d.compute_fingerprint())

    def test_excludes_other_direction(self):
        (self.path/'codex-worker-dispatches.json').write_text(json.dumps([{'direction':'other','status':'running'}]))
        self.assertEqual(self.dashboard.build_state()['sessions'],[])

    def write_rollout(self, session_id, *events, cwd='/workspace/demo'):
        folder = self.path/'sessions'/datetime.now().strftime('%Y/%m/%d')
        folder.mkdir(parents=True, exist_ok=True)
        transcript = folder/f'rollout-{session_id}.jsonl'
        header = ('2026-11-26T10:00:00Z', 'session_meta', {'id':session_id, 'source':'exec', 'cwd':str(cwd)})
        transcript.write_text('\n'.join(
            json.dumps(dict(timestamp=stamp, type=kind, payload=payload))
            for stamp, kind, payload in (header, *events)
        ), encoding='utf-8')
        return transcript

    def test_completed_launcher_stops_partial_rollout_and_uses_recorded_end(self):
        start, end = '2026-11-26T10:00:00Z', '2026-11-26T10:00:20Z'
        prompt = dict(type='UserMessage', content=[{'text': 'sample'}])
        command = dict(type='CommandExecution', id='cmd', command=['sample'])
        reply = dict(type='AgentMessage', phase='final_answer', content=[{'text': 'Done'}])
        self.write_rollout(
            'direct', (start, 'turn_context', {'turn_id': 'turn'}),
            (start, 'event_msg', dict(type='item_completed', turn_id='turn', item=prompt)),
            (start, 'event_msg', dict(type='item_started', turn_id='turn', item=command)),
            (end, 'event_msg', dict(type='item_completed', turn_id='turn', item=reply)),
        )
        entry = dict(dispatch_id='job', session_id='direct', prompt_preview='sample', started_at=start, status='running')
        server = self.load_server()
        log = self.dashboard.DISPATCH_LOG
        log.write_text(json.dumps([entry]))
        live = server.get_codex_state(all_history=True).structuredContent
        self.assertEqual(live['sessions'][0]['status'], 'running')  # A final message alone is not a process exit.
        entry.update(status='completed', exit_code=0, ended_at=end)
        log.write_text(json.dumps([entry]))
        result = server.get_codex_state(all_history=True, last_fingerprint=live['fingerprint']).structuredContent
        self.assertTrue(result['changed'])
        for state in (result, self.dashboard.build_state(query='sample')):
            session, = state['sessions']
            turn, = session['turns']
            self.assertEqual((session['status'], turn['status'], turn['dispatch_id']), ('completed', 'completed', 'job'))
            self.assertEqual((turn['ended_at'], turn['ended_fmt'], turn['duration_s']), (end, self.dashboard.fmt_ts(end), 20))
            self.assertEqual(turn['final_message'], 'Done')
            self.assertEqual(turn['events'][0]['phase'], 'interrupted')
        # Old launchers recorded a successful exit but often had no finish timestamp.
        del entry['ended_at']
        log.write_text(json.dumps([entry]))
        recovered = self.dashboard.build_state()['sessions'][0]['turns'][0]
        self.assertEqual(recovered['status'], 'completed')
        self.assertIsNone(recovered['duration_s'])

    def test_completed_launcher_never_closes_a_different_resumed_turn(self):
        launched, ended, resumed = '2026-11-26T10:00:00Z', '2026-11-26T10:00:20Z', '2026-11-26T10:00:25Z'
        def turn(stamp, tid, text):
            message = dict(type='UserMessage', content=[{'text': text}])
            return [(stamp, 'turn_context', {'turn_id': tid}),
                    (stamp, 'event_msg', dict(type='item_completed', turn_id=tid, item=message))]

        first = turn(launched, 'first', 'same request')
        second = turn(resumed, 'second', 'same request')
        row = dict(dispatch_id='old', session_id='shared', status='completed', exit_code='0',
                   started_at=launched, ended_at=ended, prompt_preview='same request')
        self.dashboard.DISPATCH_LOG.write_text(json.dumps([row]))
        self.write_rollout('shared', *first, *second)
        session, = self.dashboard.build_state()['sessions']
        self.assertEqual(session['status'], 'running')
        self.assertEqual([(t['turn_id'], t['status']) for t in session['turns']], [('first', 'completed'), ('second', 'running')])
        # Only the later native turn is available, and even the prompts are identical.
        self.write_rollout('shared', *second)
        self.assertEqual(self.dashboard.build_state()['sessions'][0]['turns'][0]['status'], 'running')
        # The older format has no end timestamp. A conflicting prompt or two indistinguishable turns is not a match.
        del row['ended_at']
        self.dashboard.DISPATCH_LOG.write_text(json.dumps([row]))
        self.write_rollout('shared', *turn(resumed, 'other', 'different request'))
        self.assertEqual(self.dashboard.build_state()['sessions'][0]['turns'][0]['status'], 'running')
        del row['started_at']
        self.dashboard.DISPATCH_LOG.write_text(json.dumps([row]))
        self.write_rollout('shared', *first, *second)
        self.assertEqual([t['status'] for t in self.dashboard.build_state()['sessions'][0]['turns']], ['unverified', 'unverified'])

    def test_completed_launcher_preserves_native_terminal_status_and_timestamps(self):
        start, native_end, exit_time = '2026-11-26T10:00:00Z', '2026-11-26T10:00:05Z', '2026-11-26T10:00:20Z'
        self.dashboard.DISPATCH_LOG.write_text(json.dumps([dict(dispatch_id='job', session_id='terminal', started_at=start,
                                                               ended_at=exit_time, status='completed', exit_code=0)]))
        for expected, event in [('aborted', {'type': 'turn_aborted'}), ('failed', {'type': 'task_complete', 'status': 'failed'}),
                                ('completed', {'type': 'task_complete'})]:
            with self.subTest(expected=expected):
                self.write_rollout('terminal', (start, 'turn_context', {'turn_id': 't'}),
                                   (native_end, 'event_msg', dict(event, turn_id='t')))
                turn = self.dashboard.build_state()['sessions'][0]['turns'][0]
                self.assertEqual((turn['status'], turn['ended_at'], turn['duration_s']), (expected, native_end, 5))

    def test_explicit_new_turn_interrupts_unfinished_command(self):
        start = '2026-11-26T10:00:00Z'
        cmd = dict(type='CommandExecution', id='cmd', command=['test'])
        path = self.write_rollout('native', (start, 'turn_context', {'turn_id':'first'}),
                                  (start, 'event_msg', dict(type='item_started', turn_id='first', item=cmd)),
                                  (start, 'turn_context', {'turn_id':'second'}))
        first, second = self.dashboard.parse_rollout(str(path))
        self.assertEqual((first['status'], first['events'][0]['phase'], second['status']),
                         ('unverified', 'interrupted', 'running'))

    def test_ambiguous_native_turn_stops_only_when_session_has_no_live_owner(self):
        start = '2026-11-26T10:00:00Z'
        ms = self.dashboard.to_epoch_ms(start)
        events = [(start, 'turn_context', {'turn_id':'native'}),
                  (start, 'event_msg', dict(type='item_started', turn_id='native',
                                            item=dict(type='CommandExecution', id='cmd', command=['test'])))]
        self.write_rollout('shared', *events)
        independent = self.write_rollout('local', *events)
        with self.dashboard.routing.connection(True) as db:
            for did, status in [('a','completed'), ('b','aborted')]:
                db.execute("""INSERT INTO jobs(id,conversation,executor,prompt,cwd,mode,effort,resume,status,
                    created,started,updated,trace) VALUES (?,'room','codex','same','','read-only','low','shared',
                    ?,?,?,?,'{"session_id":"shared"}')""", (did,status,ms,ms,ms+1000))
        def native(sid):
            return next(s for s in self.dashboard.build_state()['sessions'] if s['session_id'] == sid)
        shared = native('shared')
        self.assertEqual((shared['status'], shared['turns'][0]['status'], shared['turns'][0]['events'][0]['phase']),
                         ('unverified', 'unverified', 'interrupted'))
        self.assertFalse(shared['turns'][0].get('dispatch_id'))
        self.assertEqual(native('local')['status'], 'running')
        os.utime(independent, (ms/1000, ms/1000))
        with patch.object(self.dashboard.routing, 'now_ms', return_value=ms + 16*60_000):
            self.assertEqual(native('local')['status'], 'unverified')
        with self.dashboard.routing.connection(True) as db:
            db.execute("UPDATE jobs SET status='running' WHERE id='a'")
        self.assertEqual(native('shared')['status'], 'running')

    def test_failed_launcher_and_terminal_trace_close_commands(self):
        start, end = '2026-11-26T10:00:00Z', '2026-11-26T10:00:05Z'
        ms = self.dashboard.to_epoch_ms(start)
        self.write_rollout('native', (start, 'turn_context', {'turn_id':'t'}),
                           (start, 'event_msg', dict(type='item_started', turn_id='t',
                                item=dict(type='CommandExecution', id='cmd', command=['sample']))))
        self.dashboard.DISPATCH_LOG.write_text(json.dumps([dict(dispatch_id='job', session_id='native',
            status='failed', started_at=start, ended_at=end)]))
        def check(call_id):
            session, = self.dashboard.build_state()['sessions']
            turn, = session['turns']
            self.assertEqual((session['status'], turn['ended_at'], turn['ended_fmt'], turn['duration_s']),
                             ('failed', end, self.dashboard.fmt_ts(end), 5))
            command, = turn['events']
            self.assertEqual((command['call_id'], command['phase']), (call_id, 'interrupted'))
        check('cmd')
        with self.dashboard.routing.connection(True) as db:
            trace = json.dumps(dict(session_id='native', events=[dict(kind='command', call_id='trace', phase='waiting')]))
            db.execute("""INSERT INTO jobs(id,conversation,executor,prompt,cwd,mode,effort,resume,status,created,started,updated,trace)
                VALUES ('job','room','codex','test','','read-only','low','','failed',?,?,?,?)""", (ms,ms,ms+5000,trace))
        check('trace')

    def test_native_completion_keeps_live_supervisor_stoppable(self):
        import socket
        import dispatch_log
        start = dispatch_log.stamp()
        ms = self.dashboard.to_epoch_ms(start)
        path = self.dashboard.DISPATCH_LOG
        row = dict(dispatch_id='job', session_id='native', status='running', started_at=start,
                   attempt_id=uuid.uuid4().hex, run_token=uuid.uuid4().hex, run_host=socket.gethostname())
        self.write_rollout('native', (start, 'turn_context', {'turn_id':'t'}),
                           (start, 'event_msg', {'type':'task_complete','turn_id':'t'}))
        with self.dashboard.routing.connection(True) as db:
            db.execute("""INSERT INTO jobs(id,conversation,executor,prompt,cwd,mode,effort,resume,status,created,started,updated,attempt_id,trace)
                VALUES ('job','room','codex','test','','read-only','low','','running',?,?,?,?,'{"session_id":"native"}')""",
                       (ms,ms,ms,row['attempt_id']))
        lease = dispatch_log.lease_path(path, row)
        lease.parent.mkdir()
        with dispatch_log.locked(lease):
            dispatch_log.write(path, [row])
            turn = self.dashboard.build_state()['sessions'][0]['turns'][0]
            self.assertEqual((turn['status'], turn['worker_running'], turn['cancel_token']),
                             ('completed', True, row['attempt_id']))
            with self.assertRaises(ValueError):
                self.dashboard.stop_dispatch('job', turn['cancel_token'], 'foreign')
            self.assertFalse(lease.with_suffix('.cancel').exists())
            self.assertTrue(self.dashboard.stop_dispatch('job', turn['cancel_token'], 'room')['requested'])
            self.assertTrue(lease.with_suffix('.cancel').exists())

    def test_completed_launcher_preserves_durable_job_result(self):
        start = '2026-11-26T10:00:00Z'
        start_ms = self.dashboard.to_epoch_ms(start)
        self.write_rollout('native', (start, 'turn_context', {'turn_id': 't'}))
        entry = dict(dispatch_id='job', session_id='native', started_at=start, status='completed', exit_code=0)
        self.dashboard.DISPATCH_LOG.write_text(json.dumps([entry]))
        for status in ('completed', 'failed', 'aborted'):
            with self.subTest(status=status):
                with self.dashboard.routing.connection(write=True) as db:
                    db.execute("""INSERT OR REPLACE INTO jobs
                        (id, conversation, prompt, cwd, mode, effort, resume, executor, status, created, started, updated)
                        VALUES ('job', 'chat', 'sample', '', 'read-only', 'low', '', 'codex', ?, ?, ?, ?)""",
                        (status, start_ms, start_ms, start_ms + 9000))
                session, = self.dashboard.build_state(conversation='chat')['sessions']
                turn, = session['turns']
                self.assertEqual((session['status'], turn['status'], turn['duration_s']), (status, status, 9))

    def test_aborted_and_errored_rollouts_are_terminal(self):
        start, end = '2026-11-26T10:00:00Z', '2026-11-26T10:00:25Z'
        outcomes = (
            ('aborted', {'type':'turn_aborted'}),
            ('failed', {'type':'task_complete', 'error':{'message':'run failed'}}),
            ('failed', {'type':'task_complete', 'status':'failed'}),
        )
        dispatches = []
        for idx, (expected, event) in enumerate(outcomes):
            sid = f's{idx}'
            self.write_rollout(sid, (start, 'turn_context', {'turn_id':'t1'}),
                               (end, 'event_msg', dict(event, turn_id='t1')))
            dispatches.append({'session_id':sid, 'started_at':start, 'status':'running', 'dispatch_id':f'd{idx}'})
        self.dashboard.DISPATCH_LOG.write_text(json.dumps(dispatches), encoding='utf-8')
        sessions = {s['session_id']:s for s in self.dashboard.build_state()['sessions']}
        for idx, (expected, _) in enumerate(outcomes):
            session = sessions[f's{idx}']
            turn = session['turns'][0]
            with self.subTest(session=idx):
                self.assertEqual(session['status'], expected)
                self.assertEqual(turn['status'], expected)
                self.assertEqual(turn['dispatch_id'], f'd{idx}')
                self.assertEqual(turn['duration_s'], 25)

    @patch("routing.now_ms", lambda: int(datetime.fromisoformat("2026-11-26T10:02:00+00:00").timestamp() * 1000))
    def test_dispatch_migrates_and_resumes_with_a_new_id(self):
        start, resumed = '2026-11-26T10:00:00Z', '2026-11-26T10:01:00Z'
        first = {'dispatch_id':'first', 'status':'running', 'started_at':start, 'target_root':'/workspace/demo',
                 'prompt_preview':'Inspect cache', 'dispatcher_model':'dispatcher'}
        log = self.dashboard.DISPATCH_LOG
        log.write_text(json.dumps([first]), encoding='utf-8')
        pending, = self.dashboard.build_state()['sessions']
        self.assertEqual((pending['session_id'], pending['dispatch_ids']), ('first', ['first']))
        self.assertEqual(pending['turns'][0]['dispatch_id'], 'first')

        message = {'type':'item_completed', 'turn_id':'t1',
                   'item':{'type':'UserMessage', 'content':[{'text':'Inspect cache'}]}}
        self.write_rollout('sid', (start, 'turn_context', {'turn_id':'t1'}), (start, 'event_msg', message))
        inferred, = self.dashboard.build_state()['sessions']
        self.assertEqual((inferred['session_id'], inferred['turns'][0]['dispatch_id']), ('sid', 'first'))

        first.update(session_id='sid', status='completed')
        second = dict(first, dispatch_id='second', status='running', started_at=resumed, dispatcher_model='new-dispatcher')
        log.write_text(json.dumps([second, first]), encoding='utf-8')
        self.write_rollout('sid', (start, 'turn_context', {'turn_id':'t1'}),
                           (start, 'event_msg', {'type':'task_complete', 'turn_id':'t1'}))
        session, = self.dashboard.build_state()['sessions']
        self.assertEqual([(t['dispatch_id'], t['status']) for t in session['turns']],
                         [('first', 'completed'), ('second', 'running')])

        self.write_rollout('sid', (start, 'turn_context', {'turn_id':'t1'}),
                           (start, 'event_msg', {'type':'task_complete', 'turn_id':'t1'}),
                           (resumed, 'turn_context', {'turn_id':'t2'}))
        session, = self.dashboard.build_state()['sessions']
        self.assertCountEqual(session['dispatch_ids'], ['first', 'second'])
        self.assertEqual([(t['turn_id'], t['dispatch_id'], t['dispatcher_model']) for t in session['turns']],
                         [('t1', 'first', 'dispatcher'), ('t2', 'second', 'new-dispatcher')])

    def test_same_directory_pending_dispatches_stay_distinct(self):
        old, start = '2026-11-26T09:59:59Z', '2026-11-26T10:00:00Z'
        message = {'type':'item_completed', 'turn_id':'t1',
                   'item':{'type':'UserMessage', 'content':[{'text':'Inspect cache'}]}}
        self.write_rollout('older', (old, 'turn_context', {'turn_id':'t1'}), (old, 'event_msg', message))
        self.write_rollout('new', (start, 'turn_context', {'turn_id':'t1'}), (start, 'event_msg', message))
        common = {'started_at':start, 'target_root':'/workspace/demo', 'status':'running', 'prompt_preview':'Inspect cache'}
        entries = [dict(common, dispatch_id='a'), dict(common, dispatch_id='b'),
                   dict(common, dispatch_id='unknown-sid', session_id='not-written')]
        self.dashboard.DISPATCH_LOG.write_text(json.dumps(entries), encoding='utf-8')
        sessions = {s['session_id']:s for s in self.dashboard.build_state()['sessions']}
        self.assertEqual(set(sessions), {'a', 'b', 'older', 'new', 'not-written'})
        self.assertEqual(sessions['older']['dispatch_ids'], [])
        self.assertEqual(sessions['new']['dispatch_ids'], [])
        for sid, dispatch in [('a', 'a'), ('b', 'b'), ('not-written', 'unknown-sid')]:
            self.assertEqual(sessions[sid]['turns'][0]['dispatch_id'], dispatch)
        entries[0]['session_id'] = 'new'
        self.dashboard.DISPATCH_LOG.write_text(json.dumps(entries), encoding='utf-8')
        sessions = {s['session_id']:s for s in self.dashboard.build_state()['sessions']}
        self.assertNotIn('a', sessions)
        self.assertEqual(sessions['new']['dispatch_ids'], ['a'])
        self.assertEqual(sessions['b']['dispatch_ids'], ['b'])

    def linked_worktree(self):
        repo = self.path/'repo'
        gitdir = repo/'.git/worktrees/linked'
        gitdir.mkdir(parents=True)
        worktree = self.path/'worktrees/task/linked'
        worktree.mkdir(parents=True)
        relative_gitdir = Path(os.path.relpath(gitdir, worktree)).as_posix()
        (worktree/'.git').write_text(f'gitdir: {relative_gitdir}\n', encoding='utf-8')
        (gitdir/'commondir').write_text('../..\n', encoding='utf-8')
        return repo, worktree

    def write_project_rollout(self, session_id, cwd, stamp):
        message = {'type':'item_completed', 'turn_id':'t1',
                   'item':{'type':'UserMessage', 'content':[{'text':'Inspect cache'}]}}
        return self.write_rollout(session_id, (stamp, 'turn_context', {'turn_id':'t1', 'cwd':str(cwd)}),
                                  (stamp, 'event_msg', message), cwd=cwd)

    def write_exec_thread_db(self, rows):
        path = self.path/'state_5.sqlite'
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE threads (id PRIMARY KEY, rollout_path, cwd, created_at, '
                       'updated_at, model, reasoning_effort, tokens_used, source)')
            db.executemany('INSERT INTO threads VALUES (?, ?, ?, ?, ?, "", "", 0, "exec")', rows)
        return path

    @patch("routing.now_ms", lambda: int(datetime.fromisoformat("2026-11-26T10:02:00+00:00").timestamp() * 1000))
    def test_pending_dispatch_matches_with_more_than_default_limit_of_historical_threads(self):
        dashboard = self.dashboard
        cwd = '/workspace/demo'
        old = '2026-11-26T09:30:00Z'
        start = '2026-11-26T10:00:00Z'
        old_s = dashboard.to_epoch_ms(old) // 1000
        start_s = dashboard.to_epoch_ms(start) // 1000
        rows = []
        for index in range(27):
            sid = f'history-{index}'
            path = self.write_rollout(sid, (old, 'event_msg', {'type':'task_complete', 'turn_id':'t1'}))
            os.utime(path, (old_s, old_s))
            rows.append((sid, str(path), cwd, old_s, old_s))
        rollout = self.write_project_rollout('active', cwd, start)
        os.utime(rollout, (start_s, start_s))
        rows.append(('active', str(rollout), cwd, start_s, start_s))
        db_path = self.write_exec_thread_db(rows)
        dashboard.DISPATCH_LOG.write_text(json.dumps([
            {'dispatch_id':'job', 'status':'running', 'target_root':cwd,
             'started_at':start, 'prompt_preview':'Inspect cache'}
        ]), encoding='utf-8')

        with patch.object(dashboard, 'STATE_DB', db_path):
            sessions = dashboard.build_state()['sessions']
        self.assertEqual(len(sessions), 25)
        running, = [session for session in sessions if session['status'] == 'running']
        self.assertEqual((running['session_id'], running['dispatch_ids']), ('active', ['job']))
        turn, = running['turns']
        self.assertEqual((turn['turn_id'], turn['status'], turn['dispatch_id']), ('t1', 'running', 'job'))
        self.assertNotIn('job', {session['session_id'] for session in sessions})

    @patch("routing.now_ms", lambda: int(datetime.fromisoformat("2026-11-26T10:02:00+00:00").timestamp() * 1000))
    def test_pending_dispatch_checks_rollout_truncation_per_dispatch(self):
        dashboard = self.dashboard
        start = '2026-11-26T10:00:00Z'
        visible_start = '2026-11-26T10:00:02Z'
        later = '2026-11-26T10:00:03Z'
        cwd, other_cwd = '/workspace/demo', '/workspace/other'
        history = self.write_rollout('history', (start, 'event_msg', {'type':'task_complete', 'turn_id':'t1'}))
        rollouts = [
            (self.write_project_rollout('omitted', cwd, start), start),
            (history, '2026-11-26T10:00:01Z'),
            (self.write_project_rollout('visible', cwd, visible_start), visible_start),
            (self.write_project_rollout('later', other_cwd, later), later),
        ]
        for path, stamp in rollouts:
            updated = dashboard.to_epoch_ms(stamp) / 1000
            os.utime(path, (updated, updated))
        dispatch = {'status':'running', 'prompt_preview':'Inspect cache'}
        entries = [
            dict(dispatch, dispatch_id='job', target_root=cwd, started_at=start),
            dict(dispatch, dispatch_id='later-job', target_root=other_cwd, started_at=later),
        ]
        dashboard.DISPATCH_LOG.write_text(json.dumps(entries), encoding='utf-8')

        sessions = {s['session_id']:s for s in dashboard.build_state(limit=3)['sessions']}
        self.assertEqual(set(sessions), {'job', 'visible', 'later'})
        self.assertEqual(sessions['job']['turns'][0]['turn_id'], 'pending')
        self.assertEqual(sessions['visible']['dispatch_ids'], [])
        self.assertEqual(sessions['later']['dispatch_ids'], ['later-job'])

        entries[1].update(target_root=cwd, started_at=visible_start)
        dashboard.DISPATCH_LOG.write_text(json.dumps(entries), encoding='utf-8')
        sessions = {s['session_id']:s for s in dashboard.build_state(limit=3)['sessions']}
        self.assertEqual(sessions['visible']['dispatch_ids'], [])
        self.assertEqual(sessions['later-job']['turns'][0]['turn_id'], 'pending')

    def test_pending_dispatch_refuses_match_when_sqlite_truncates_same_second(self):
        dashboard = self.dashboard
        cwd = '/workspace/demo'
        start = '2026-11-26T10:00:00.250Z'
        start_s = dashboard.to_epoch_ms(start) // 1000
        visible = self.write_project_rollout('visible', cwd, '2026-11-26T10:00:02Z')
        os.utime(visible, (start_s + 2, start_s + 2))
        hidden = self.write_project_rollout('hidden', cwd, '2026-11-26T10:00:00.500Z')
        old_dir = self.path/'sessions/2020/01/01'
        old_dir.mkdir(parents=True)
        hidden = hidden.rename(old_dir/hidden.name)
        os.utime(hidden, (start_s + 0.5, start_s + 0.5))
        rows = [
            ('visible', str(visible), cwd, start_s + 2, start_s + 2),
            ('hidden', str(hidden), cwd, start_s, start_s),
        ]
        for index in range(2):
            sid = f'history-{index}'
            old = '2026-11-26T09:30:00Z'
            path = self.write_rollout(sid, (old, 'event_msg', {'type':'task_complete', 'turn_id':'t1'}))
            os.utime(path, (start_s - 1, start_s - 1))
            rows.append((sid, str(path), cwd, dashboard.to_epoch_ms(old) // 1000, start_s + 1))
        db_path = self.write_exec_thread_db(rows)
        dashboard.DISPATCH_LOG.write_text(json.dumps([
            {'dispatch_id':'job', 'status':'running', 'target_root':cwd,
             'started_at':start, 'prompt_preview':'Inspect cache'}
        ]), encoding='utf-8')

        with patch.object(dashboard, 'STATE_DB', db_path):
            sessions = {s['session_id']:s for s in dashboard.build_state(limit=2)['sessions']}
        self.assertEqual(set(sessions), {'job', 'visible'})
        self.assertEqual(sessions['job']['turns'][0]['turn_id'], 'pending')
        self.assertEqual(sessions['visible']['dispatch_ids'], [])

    def test_linked_worktree_reconciles_pending_dispatch(self):
        repo, worktree = self.linked_worktree()
        cwd = worktree/'src'
        cwd.mkdir()
        stamp = '2026-11-26T10:00:00Z'
        self.write_project_rollout('linked', cwd, stamp)
        self.dashboard.DISPATCH_LOG.write_text(json.dumps([
            {'dispatch_id':'job', 'session_id':'', 'status':'running', 'target_root':str(repo),
             'started_at':stamp, 'prompt_preview':'Inspect cache'}
        ]), encoding='utf-8')

        session, = self.dashboard.build_state()['sessions']
        self.assertEqual((session['session_id'], session['dispatch_ids']), ('linked', ['job']))
        self.assertEqual(session['turns'][0]['dispatch_id'], 'job')
        self.assertEqual(session['cwd'], str(cwd))
        identity = (self.dashboard.path_key(repo.resolve()), str(repo.resolve()), 'repo', True)
        self.assertEqual((session['project_key'], session['project_root'], session['project']), identity[:3])
        (repo/'.git/worktrees/linked/commondir').unlink()
        self.assertEqual(self.dashboard._resolve_repo_identity(cwd), identity)

    def test_same_basename_repos_do_not_cross_match_pending_dispatch(self):
        first, second = self.path/'a/repo', self.path/'b/repo'
        for repo in (first, second):
            (repo/'.git').mkdir(parents=True)
        stamp = '2026-11-26T10:00:00Z'
        self.write_project_rollout('second', second, stamp)
        self.dashboard.DISPATCH_LOG.write_text(json.dumps([
            {'dispatch_id':'job', 'session_id':'', 'status':'running', 'target_root':str(first),
             'started_at':stamp, 'prompt_preview':'Inspect cache'}
        ]), encoding='utf-8')

        sessions = {s['session_id']:s for s in self.dashboard.build_state()['sessions']}
        self.assertEqual(set(sessions), {'job', 'second'})
        for sid, repo in (('job', first), ('second', second)):
            self.assertEqual(sessions[sid]['project'], 'repo')
            self.assertEqual(sessions[sid]['project_root'], str(repo.resolve()))
            self.assertEqual(sessions[sid]['project_key'], self.dashboard.path_key(repo.resolve()))
        self.assertNotEqual(sessions['job']['project_key'], sessions['second']['project_key'])
        self.assertEqual(sessions['second']['dispatch_ids'], [])
        self.assertEqual(sessions['job']['dispatch_ids'], ['job'])

    def test_concurrent_pending_dispatches_do_not_claim_linked_worktree(self):
        repo, worktree = self.linked_worktree()
        stamp = '2026-11-26T10:00:00Z'
        self.write_project_rollout('linked', worktree, stamp)
        entries = [
            {'dispatch_id':name, 'session_id':'', 'status':'running', 'target_root':str(repo),
             'started_at':stamp, 'prompt_preview':'Inspect cache'}
            for name in ('a', 'b')
        ]
        self.dashboard.DISPATCH_LOG.write_text(json.dumps(entries), encoding='utf-8')
        sessions = {s['session_id']:s for s in self.dashboard.build_state()['sessions']}
        self.assertEqual(set(sessions), {'a', 'b', 'linked'})
        self.assertEqual(sessions['linked']['dispatch_ids'], [])

        entries[0]['session_id'] = 'linked'
        self.dashboard.DISPATCH_LOG.write_text(json.dumps(entries), encoding='utf-8')
        sessions = {s['session_id']:s for s in self.dashboard.build_state()['sessions']}
        self.assertEqual(set(sessions), {'b', 'linked'})
        self.assertEqual(sessions['linked']['dispatch_ids'], ['a'])
        self.assertEqual(sessions['b']['dispatch_ids'], ['b'])

    def test_dispatch_session_id_published_mid_scan_binds_immediately(self):
        d = self.dashboard
        stamp = '2026-11-26T10:00:00Z'
        older = self.write_project_rollout('linked', '/workspace/demo', stamp)
        newer = self.write_project_rollout('recent', '/workspace/demo', stamp)
        os.utime(older, (1, 1))
        os.utime(newer, (2, 2))
        queued = {'dispatch_id':'job', 'session_id':'', 'status':'running', 'started_at':stamp,
                  'target_root':'/workspace/demo', 'prompt_preview':'Different preview', 'dispatcher_model':'dispatcher'}
        parse_rollout = d.parse_rollout

        def parse_and_publish(path):
            turns = parse_rollout(path)
            if Path(path) == newer:
                entries = [dict(queued, session_id='linked')]
                d.DISPATCH_LOG.write_text(json.dumps(entries), encoding='utf-8')
            return turns

        for kwargs in ({}, {'limit':1, 'include_dispatch_id':'job'}):
            with self.subTest(kwargs=kwargs):
                d.DISPATCH_LOG.write_text(json.dumps([queued]), encoding='utf-8')
                with patch.object(d, 'parse_rollout', side_effect=parse_and_publish):
                    sessions = {s['session_id']:s for s in d.build_state(**kwargs)['sessions']}
                self.assertNotIn('job', sessions)
                turn, = sessions['linked']['turns']
                self.assertEqual((turn['turn_id'], turn['dispatch_id'], turn['dispatcher_model']),
                                 ('t1', 'job', 'dispatcher'))

    def test_pruned_worktree_inherits_exact_dispatch_project(self):
        repo, worktree = self.linked_worktree()
        stamp = '2026-11-26T10:00:00Z'
        self.write_project_rollout('linked', worktree, stamp)
        shutil.rmtree(worktree)
        self.dashboard.DISPATCH_LOG.write_text(json.dumps([
            {'dispatch_id':'job', 'session_id':'linked', 'status':'completed',
             'target_root':str(repo), 'started_at':stamp}
        ]), encoding='utf-8')

        session, = self.dashboard.build_state()['sessions']
        self.assertEqual((session['session_id'], session['dispatch_ids']), ('linked', ['job']))
        self.assertEqual(session['cwd'], str(worktree))
        self.assertEqual(session['project'], 'repo')
        self.assertEqual(session['project_root'], str(repo.resolve()))
        self.assertEqual(session['project_key'], self.dashboard.path_key(repo.resolve()))

    def test_failed_dispatches_update_the_matching_turn(self):
        first, second = '2026-11-26T10:00:00Z', '2026-11-26T10:01:00Z'
        self.write_rollout(
            's1', (first, 'turn_context', {'turn_id':'t1'}),
            (first, 'event_msg', {'type':'task_complete', 'turn_id':'t1'}),
            (second, 'turn_context', {'turn_id':'t2'}),
            (second, 'event_msg', {'type':'task_complete', 'turn_id':'t2'}),
        )
        for failure in ({'status':'failed'}, {'status':'completed', 'exit_code':'1'}):
            with self.subTest(failure=failure):
                dispatches = [{'session_id':'s1', 'started_at':first, 'status':'completed', 'exit_code':'0'},
                              dict(failure, session_id='s1', started_at=second, dispatch_id='last'),
                              {'dispatch_id':'before-start', 'started_at':second, 'status':'failed'}]
                self.dashboard.DISPATCH_LOG.write_text(json.dumps(dispatches), encoding='utf-8')
                sessions = {s['session_id']:s for s in self.dashboard.build_state()['sessions']}
                self.assertEqual(sessions['s1']['status'], 'failed')
                self.assertEqual([t['status'] for t in sessions['s1']['turns']], ['completed', 'failed'])
                self.assertEqual(sessions['s1']['turns'][-1]['dispatch_id'], 'last')
                self.assertEqual(sessions['before-start']['turns'][0]['status'], 'failed')
                self.assertEqual(sessions['before-start']['turns'][0]['dispatch_id'], 'before-start')

        failed_resume = {'session_id':'s1', 'started_at':'2026-11-26T10:01:02Z', 'status':'failed'}
        self.dashboard.DISPATCH_LOG.write_text(json.dumps([failed_resume]), encoding='utf-8')
        session = self.dashboard.build_state()['sessions'][0]
        self.assertEqual(session['status'], 'failed')
        self.assertEqual([t['status'] for t in session['turns']], ['completed', 'completed', 'failed'])

    def test_sqlite_path_with_uri_metacharacters(self):
        home = self.path/'codex #% home'
        home.mkdir()
        with closing(sqlite3.connect(home/'state_1.sqlite')) as db, db:
            db.execute('CREATE TABLE threads (id, rollout_path, cwd, created_at, updated_at, model, reasoning_effort, tokens_used, source)')
            db.execute("INSERT INTO threads VALUES ('s1', '', '', 1, 2, '', '', 0, 'exec')")
        with patch.dict(os.environ, {'CODEX_HOME':os.path.relpath(home)}):
            dashboard = load('dashboard_relative_home', ROOT/'plugin/dashboard_server.py')
        self.assertEqual(dashboard.CODEX_HOME, home)
        self.assertEqual(dashboard.collect_exec_threads()[0]['session_id'], 's1')

    def test_http_requires_loopback_host_and_disables_caching(self):
        class QuietHandler(self.dashboard.DashboardHandler):
            def log_message(self, *_args):
                pass

        with self.dashboard.ThreadingHTTPServer(('127.0.0.1', 0), QuietHandler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            port = server.server_port
            try:
                for host, expected in ((f'127.0.0.1:{port}', 200), (f'localhost:{port}', 200),
                                       (f'example.test:{port}', 403), ('localhost', 403), (None, 403)):
                    with self.subTest(host=host):
                        connection = HTTPConnection('127.0.0.1', port, timeout=5)
                        try:
                            connection.putrequest('GET', '/api/state', skip_host=True)
                            if host is not None:
                                connection.putheader('Host', host)
                            connection.endheaders()
                            response = connection.getresponse()
                            response.read()
                            self.assertEqual(response.status, expected)
                            self.assertEqual(response.getheader('Cache-Control'), 'no-store')
                        finally:
                            connection.close()
            finally:
                server.shutdown()
                worker.join()

    def test_web_preview_keeps_the_selected_conversations_cards(self):
        with self.dashboard.routing.connection(True) as db:
            db.executemany("""INSERT INTO jobs (id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated)
                VALUES (?,?,?,'','read-only','low','','dsh','completed',?,?,?)""",
                [(f"j{i}", "older" if i < 2 else "latest", f"task {i}", i,i,i) for i in range(30)])
        class Quiet(self.dashboard.DashboardHandler):
            def log_message(self, *_args):
                pass
        with self.dashboard.ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as http:
            worker = threading.Thread(target=http.serve_forever, daemon=True)
            worker.start()
            try:
                for params, expected in (("", "latest"), ("?conversation_id=older", "older"), ("?conversation_id=", "")):
                    connection = HTTPConnection("127.0.0.1", http.server_port, timeout=5)
                    try:
                        connection.request("GET", "/api/state" + params)
                        data = json.loads(connection.getresponse().read())
                    finally:
                        connection.close()
                    self.assertEqual(data["conversation_id"], expected)
                    if expected == "older":
                        self.assertEqual(len(data["history_session_ids"]), 25)
                        self.assertEqual({s["session_id"] for s in data["sessions"] if s["conversation_id"]=="older"}, {"j0","j1"})
            finally:
                http.shutdown()
                worker.join()

    def test_path_case(self):
        d = self.dashboard
        with patch.object(d.os, 'name', 'nt'):
            self.assertEqual(d.path_key('A/B'),d.path_key('a/b'))
        with patch.object(d.os, 'name', 'posix'):
            self.assertNotEqual(d.path_key('A/B'),d.path_key('a/b'))

    def server_modules(self, calls=None, *, sdk='fastmcp'):
        class FastMCP:
            def __init__(self, name, instructions=None, **kwargs):
                self.name = name
                self.instructions = instructions
                self.tools = {}
                self.resources = {}

            def tool(self, *, name, title, description, meta, annotations=None):
                self.tools[name] = (title, description, meta)
                return lambda handler: handler

            def resource(self, uri, *, name, mime_type, meta):
                self.resources[uri] = (name, mime_type, meta)
                return lambda handler: handler

            def run(self):
                if calls is not None:
                    calls.append('mcp')

        class MCPServer(FastMCP):
            pass

        class V2CallToolResult:
            def __init__(self, *, content, structuredContent, isError=False):
                self.content = content
                self.structured_content = structuredContent
                self.is_error = isError

        modules = {name: types.ModuleType(name) for name in (
            'mcp', 'mcp.server', 'mcp.server.fastmcp', 'mcp.server.mcpserver', 'mcp.types',
        )}
        modules['dashboard_server'] = self.dashboard
        modules['mcp.server.fastmcp'].FastMCP = FastMCP
        modules['mcp.types'].CallToolResult = types.SimpleNamespace
        modules['mcp.types'].TextContent = types.SimpleNamespace
        if sdk != 'fastmcp':
            modules[sdk].MCPServer = MCPServer
            modules['mcp.types'].CallToolResult = V2CallToolResult
        return modules

    def load_server(self):
        with patch.dict(sys.modules, self.server_modules()):
            return load('monitor_server', ROOT/'plugin/server.py')

    def test_dispatch_receipt_after_panel_switch_and_replay(self):
        import dispatch_workspace
        server = self.load_server()
        spec = dict(conversation_id='chat-a', prompt='Read the same file', cwd=str(self.path), mode='read-only')
        with patch.object(server.routing, 'executable', return_value='available'), \
             patch.object(dispatch_workspace, 'git_root', return_value=None), \
             patch.object(subprocess, 'Popen') as worker:
            worker.return_value.pid = os.getpid()
            def submit(job):
                reply = server.open_codex_monitor(dispatch_id=job, **spec)
                self.assertFalse(getattr(reply, 'isError', False), reply.content[0].text)
                return reply
            pending = submit('original').structuredContent['dispatch_receipt']
            self.assertEqual((pending['status'], pending['executor'], pending['replayed']), ('pending', None, False))
            confirmed = server.confirm_monitor_dispatch('original', 'codex', 'chat-a', codex_speed='fast').structuredContent
            self.assertEqual(confirmed['dispatch_receipt']['executor'], 'codex')
            repeated = server.confirm_monitor_dispatch('original', 'codex', 'chat-a', codex_speed='standard').structuredContent
            self.assertTrue(repeated['dispatch_receipt']['replayed'])
            with server.routing.connection(True) as db:
                self.assertEqual(db.execute("SELECT codex_speed FROM jobs WHERE id='original'").fetchone()[0], 'fast')
                db.execute("UPDATE jobs SET status='completed' WHERE id='original'")
            server.set_monitor_executor('dsh', 'chat-a')
            replay = submit('original')
            self.assertEqual(replay.structuredContent['dispatch_receipt'], dict(
                dispatch_id='original', executor='codex', status='completed', replayed=True, parent_dispatch_id=None, origin='agent',
                attempt_id=confirmed['dispatch_receipt']['attempt_id'], native_session_id=None, resume_session_id=None, can_resume=False))
            self.assertEqual(replay.structuredContent['route_executor'], 'dsh')
            self.assertIn('Codex · 已完成', replay.content[0].text)
            self.assertIn('没有启动新任务', replay.content[0].text)
            self.assertEqual(worker.call_count, 1)
            fresh = submit('new-round')
            attempt = fresh.structuredContent['dispatch_receipt']['attempt_id']
            self.assertTrue(attempt and attempt != confirmed['dispatch_receipt']['attempt_id'])
            self.assertEqual(fresh.structuredContent['dispatch_receipt'], dict(
                dispatch_id='new-round', executor='dsh', status='running', replayed=False, parent_dispatch_id=None, origin='agent',
                attempt_id=attempt, native_session_id=None, resume_session_id=None, can_resume=False))
            self.assertIn('DSH · 执行中', fresh.content[0].text)
            self.assertEqual(worker.call_count, 2)
            blocked = server.open_codex_monitor(dispatch_id='overlap', **dict(spec, mode='write'))
            self.assertTrue(blocked.isError)
            self.assertEqual(blocked.structuredContent['code'], 'resource_conflict')
            conflict, = blocked.structuredContent['conflicts']
            self.assertEqual((conflict['dispatch_id'], conflict['kind'], conflict['access_mode']),
                             ('new-round', 'workspace', 'shared'))
            self.assertEqual(worker.call_count, 2)

    def test_sdk_server_loading_and_metadata(self):
        app_uri = 'ui://antigravity-codex-monitor/app.html'
        for sdk in ('fastmcp', 'mcp.server', 'mcp.server.mcpserver'):
            with self.subTest(sdk=sdk), patch.dict(sys.modules, self.server_modules(sdk=sdk)):
                server = load('monitor_server', ROOT/'plugin/server.py')
                implementation = (sys.modules['mcp.server.fastmcp'].FastMCP if sdk == 'fastmcp'
                                  else sys.modules[sdk].MCPServer)
                self.assertIs(type(server.mcp), implementation)
                self.assertEqual(server.mcp.name, 'antigravity-codex-monitor')
                self.assertIn('conversation_id', server.mcp.instructions)
                title, description, meta = server.mcp.tools['open_codex_monitor']
                self.assertEqual(title, 'antigravity-codex-monitor')
                self.assertTrue(description)
                self.assertEqual(meta, {
                    'ui': {'resourceUri': app_uri},
                    'com.google.antigravity/ui': {'entrypoints': [
                        {'type': 'aux_pane', 'title': 'antigravity-codex-monitor'},
                        {'type': 'global', 'title': 'antigravity-codex-monitor'},
                    ]},
                })
                title, description, meta = server.mcp.tools['get_codex_state']
                self.assertEqual(title, 'Poll Codex State')
                self.assertTrue(description)
                self.assertEqual(meta, {'ui': {'visibility': ['app']}})
                for name in ("save_new_chat_models", "save_dsh_model_settings", "save_codex_model_settings", "set_codex_model_policy", "set_default_codex_model", "set_next_codex_effort", "cancel_pending_dispatch", "get_monitor_text", "compact_codex_context"):
                    self.assertEqual(server.mcp.tools[name][2], {"ui": {"visibility": ["app"]}})
                for name in ("continue_monitor_dispatch", "steer_monitor_dispatch", "cancel_monitor_dispatch", "list_dsh_models", "list_codex_models"):
                    self.assertEqual(server.mcp.tools[name][2], {"ui": {"visibility": ["model", "app"]}})
                self.assertEqual(server.mcp.resources[app_uri], (
                    'Codex Monitor UI', 'text/html;profile=mcp-app', {'ui': {'prefersBorder': False}},
                ))

    def test_mcp_tool_input_schema_metadata(self):
        server = load('monitor_server_schema', ROOT/'plugin/server.py')
        tools = asyncio.run(server.mcp.list_tools())
        self.assertEqual(len(tools), 30)
        for tool in tools:
            wire = tool.model_dump(by_alias=True)
            with self.subTest(tool=wire['name']):
                self.assertTrue((wire.get('description') or '').strip())
                annotations = wire.get('annotations') or {}
                for hint in ('readOnlyHint', 'destructiveHint', 'idempotentHint', 'openWorldHint'):
                    self.assertIs(type(annotations.get(hint)), bool)
                properties = wire['inputSchema']['properties']
                self.assertTrue(properties)
                for name, schema in properties.items():
                    with self.subTest(parameter=name):
                        self.assertTrue(schema.get('description', '').strip())

    def test_continue_tool_focuses_child_and_names_its_artifact(self):
        server = self.load_server()
        with server.routing.connection(True) as db:
            db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,
                started,updated,trace) VALUES('parent','chat','inspect',?,'read-only','low','','dsh','completed',
                10,10,20,?)""", (str(self.path), json.dumps({"session_id": "native", "workdir": str(self.path)})))
        with patch.object(subprocess, "Popen") as worker, patch.object(server.routing, "executable", return_value=sys.executable):
            worker.return_value.pid = os.getpid()
            result = server.continue_monitor_dispatch("parent", "reply", conversation_id="chat").structuredContent
            did = result["focus_dispatch_id"]
            self.assertTrue(did.isascii())
            self.assertEqual(result["dispatch_receipt"]["dispatch_id"], did)
            self.assertEqual(result["followup_artifact"], server.receipt_filename(did))
            child, = [t for s in result["sessions"] for t in s["turns"] if t.get("dispatch_id") == did]
            self.assertEqual((child["parent_dispatch_id"], child["origin"], child["can_continue"]), ("parent", "agent", False))

    def test_unbound_panel_opens_polls_and_saves_without_a_job(self):
        server = self.load_server()
        opened = server.open_codex_monitor().structuredContent
        self.assertTrue(opened["new_chat_defaults"])
        self.assertEqual(opened["sessions"], [])
        saved = server.save_new_chat_models("codex", policy="allow_override", model="local/test")
        self.assertEqual(saved.structuredContent["default_codex_model"], "local/test")
        self.assertTrue(server.get_codex_state(all_history=True).structuredContent["new_chat_defaults"])
        self.assertEqual(server.open_codex_monitor().structuredContent["default_codex_model"], "local/test")
        self.assertEqual(server.open_codex_monitor(conversation_id="new").structuredContent["default_codex_model"], "local/test")
        self.assertEqual(server.routing.overview_conversation(), "")

    def test_open_panel_supplies_selected_project_to_first_model_lookup(self):
        import asyncio
        server = self.load_server()
        project = self.path / "project"
        project.mkdir()
        with patch.object(server.routing, "executable", return_value=sys.executable):
            opened = server.open_codex_monitor(conversation_id="A", cwd=str(project)).structuredContent
        self.assertEqual(opened["catalog_cwd"], str(project))
        self.speed.assert_called_with("A", str(project), None, cli=sys.executable)
        self.assertNotIn(sys.executable, str(opened["executors"]))
        async def query(command, cwd, env):
            return {"models": [{"model": cwd.name}]}
        with patch.object(server.model_catalog, "query", query), \
                patch.object(server.model_catalog.executables, "executable", return_value=sys.executable):
            reply = asyncio.run(server.list_codex_models("A", cwd=opened["catalog_cwd"]))
            self.assertEqual(reply.structuredContent["models"], [{"model": project.name}])
            self.assertTrue(asyncio.run(server.list_codex_models("A", cwd="relative")).isError)
        self.assertNotIn("catalog_cwd", server.open_codex_monitor(conversation_id="B").structuredContent)
        self.assertFalse(server.routing.database().exists())

    def test_parallel_identical_resumes_keep_only_proven_result_in_task_cards(self):
        server = self.load_server()
        stamp = "2026-11-26T10:00:03Z"
        self.write_rollout("shared", (stamp, "turn_context", {"turn_id":"B-turn","model":"native-B"}),
            (stamp, "event_msg", {"type":"item_completed","turn_id":"B-turn","item":{"type":"UserMessage","content":[{"text":"same"}]}}),
            (stamp, "event_msg", {"type":"task_complete","turn_id":"B-turn","last_agent_message":"B answer"}))
        start = self.dashboard.to_epoch_ms(stamp) - 3000
        with server.routing.connection(True) as db:
            for did, status, duration, reply in (("B","completed",5000,"B answer"), ("A","failed",5500,"")):
                db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated,trace)
                    VALUES(?, 'chat', 'same', '', 'read-only', 'low', 'shared', 'codex', ?, ?, ?, ?, ?)""",
                    (did, status, start, start, start + duration, json.dumps({"session_id":"shared","final_message":reply})))
        def turns(**args):
            return {t["dispatch_id"]: t for s in self.dashboard.build_state(conversation="chat", **args)["sessions"]
                    for t in s["turns"] if t.get("dispatch_id")}
        for result in (turns(), turns(limit=1, include_dispatch_id="A"), turns(query="same")):
            self.assertEqual((result["A"]["status"], result["A"]["final_message"], result["A"]["model"]), ("failed", "", ""))
        self.assertEqual(turns()["B"]["final_message"], "B answer")
        with server.routing.connection(True) as db:
            db.execute("UPDATE jobs SET conversation='other' WHERE id='B'")
        scoped = turns(limit=1)
        self.assertEqual(list(scoped), ["A"])
        self.assertEqual(scoped["A"]["final_message"], "")
        with server.routing.connection(True) as db:
            db.execute("UPDATE jobs SET prompt='different' WHERE id='B'")
        self.assertEqual(turns()["A"]["model"], "native-B")

    def test_append_checkpoint_matches_full_parse_after_partial_records_and_replacement(self):
        dashboard = self.dashboard
        log = self.path / "rollout-check.jsonl"
        def line(kind, payload):
            return (json.dumps(dict(timestamp="2026-01-01T00:00:00Z", type=kind, payload=payload)) + "\n").encode()
        start = line("turn_context", {"turn_id":"one", "model":"before"})
        call = line("response_item", {"type":"function_call", "name":"exec_command", "call_id":"c",
                                      "arguments":json.dumps({"cmd":"echo hello"})})
        response = line("response_item", {"type":"function_call_output", "call_id":"c", "output":"hello"})
        final = line("event_msg", {"type":"task_complete", "turn_id":"one", "last_agent_message":"complete"})
        log.write_bytes(start + call)
        initial = dashboard.parse_rollout(log)
        initial[0]["events"].clear()
        def compare():
            result = dashboard.parse_rollout(log)
            with log.open("rb") as stream:
                full = dashboard._parse_rollout(log, stream)
            self.assertEqual(result, full)
            return result
        with log.open("ab") as stream:
            stream.write(response[:22])
        compare()
        with log.open("ab") as stream:
            stream.write(response[22:] + final)
        starts = []
        lines = dashboard.rollout_lines
        def count(stream, summary):
            starts.append(stream.tell())
            yield from lines(stream, summary)
        with patch.object(dashboard, "rollout_lines", side_effect=count):
            result = compare()
        self.assertEqual(starts, [len(start + call), 0])
        self.assertEqual(result[0]["events"][0]["output"], "hello")
        self.assertEqual(result[0]["final_message"], "complete")
        log.write_bytes(start.replace(b"before", b"edited") + call + response + final + final)
        self.assertEqual(compare()[0]["model"], "edited")
        log.write_bytes(start)
        self.assertFalse(compare()[0]["events"])
        temp = self.path / "replacement"
        temp.write_bytes(start.replace(b"before", b"change") + call)
        temp.replace(log)
        self.assertEqual(compare()[0]["model"], "change")

    def test_opt_in_history_preview_restores_detail_when_focused(self):
        server = self.load_server()
        stamp = "2026-11-26T10:00:00Z"
        for sid in ("one", "two"):
            data = [(stamp,"turn_context",{"turn_id":sid})]
            for i in range(30):
                data.append((stamp,"event_msg",{"type":"item_completed","turn_id":sid,"item":{
                    "type":"CommandExecution","id":str(i),"command":["echo",str(i)],"exit_code":0,"aggregated_output":"x"*2000}}))
            data.append((stamp,"event_msg",{"type":"task_complete","turn_id":sid,"last_agent_message":"done"}))
            path = self.write_rollout(sid, *data)
            with server.routing.connection(True) as db:
                when = self.dashboard.to_epoch_ms(stamp)
                db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,
                    updated,native_session_id,native_rollout_path,native_turn_id)
                    VALUES (?, 'owner','task','','read-only','low','','codex','completed',?,?,?,?,?,?)""",
                    (sid,when,when,when,sid,str(path),sid))
        def fetch(sid, preview):
            result = server.get_codex_state(conversation_id="owner", session_id=sid, preview_history=preview)
            return {s["session_id"]:s for s in result.structuredContent["sessions"]}
        full = fetch("one", False)
        first = fetch("one", True)
        self.assertTrue(first["two"]["history_preview"])
        self.assertEqual(first["one"]["turns"],full["one"]["turns"])
        self.assertEqual(fetch("two", True)["two"]["turns"],full["two"]["turns"])

    def test_scoped_poll_ignores_foreign_rollout_and_reuses_parsed_history(self):
        server = self.load_server()
        dashboard = self.dashboard
        stamp = "2026-11-26T10:00:00Z"
        ts = dashboard.to_epoch_ms(stamp)
        with server.routing.connection(True) as db:
            for sid, cid in (("one","A"), ("two","A"), ("foreign","B")):
                path = self.write_rollout(sid, (stamp, "turn_context", {"turn_id":sid}))
                db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,executor,status,
                    created,started,updated,native_session_id,native_rollout_path,native_turn_id)
                    VALUES (?,?,'inspect','','read-only','low','','codex','completed',?,?,?,?,?,?)""",
                           (sid,cid,ts,ts,ts,sid,str(path),sid))
        def poll(fp=""):
            result = server.get_codex_state(conversation_id="A", last_fingerprint=fp)
            self.assertFalse(result.isError if hasattr(result, "isError") else False)
            return result.structuredContent
        with patch.object(dashboard, "rollout_files", side_effect=AssertionError("global scan")), \
                patch.object(dashboard, "_parse_rollout", wraps=dashboard._parse_rollout) as parse:
            first = poll()
            self.assertEqual({Path(call.args[0]).stem for call in parse.call_args_list}, {"rollout-one","rollout-two"})
            self.write_rollout("foreign", (stamp, "event_msg", {"type":"task_complete","last_agent_message":"foreign"}))
            self.assertFalse(poll(first["fingerprint"])["changed"])
            self.write_rollout("one", (stamp, "turn_context", {"turn_id":"one"}),
                (stamp, "event_msg", {"type":"task_complete","turn_id":"one","last_agent_message":"new answer"}))
            updated = poll(first["fingerprint"])
            self.assertTrue(updated["changed"])
            self.assertIn("new answer", str(updated["sessions"]))
            self.assertEqual(parse.call_count, 3)
            self.assertEqual(Path(parse.call_args.args[0]).stem, "rollout-one")

    def test_scoped_history_filters_native_turns_before_return_and_labels_independent_runs(self):
        server = self.load_server()
        stamps = ["2026-11-26T10:00:00Z", "2026-11-26T10:01:00Z"]
        events = []
        for cid, stamp in zip(("A","B"), stamps):
            events += [(stamp, "turn_context", {"turn_id":cid,"cwd":"/workspace/"+cid}),
                       (stamp, "event_msg", {"type":"item_completed","turn_id":cid,"item":{"type":"UserMessage","content":[{"text":"task-"+cid}]}}),
                       (stamp, "event_msg", {"type":"task_complete","turn_id":cid,"last_agent_message":"reply-"+cid})]
        self.write_rollout("shared", *events)
        self.write_rollout("independent", (stamps[0], "turn_context", {"turn_id":"solo"}))
        with server.routing.connection(True) as db:
            for cid, stamp in zip(("A","B"), stamps):
                ts = self.dashboard.to_epoch_ms(stamp)
                db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated,trace)
                              VALUES (?,?,?,?,'read-only','low','','codex','completed',?,?,?,?)""",
                           ("job-"+cid,cid,"task-"+cid,"/workspace/"+cid,ts,ts,ts,json.dumps({"session_id":"shared"})))
        scoped = server.open_codex_monitor(conversation_id="A").structuredContent
        self.assertEqual([(s["session_id"], s["dispatch_ids"]) for s in scoped["sessions"]], [("shared", ["job-A"])])
        self.assertEqual([t["final_message"] for t in scoped["sessions"][0]["turns"]], ["reply-A"])
        self.assertNotIn("reply-B", json.dumps(scoped))
        self.assertEqual(server.open_codex_monitor().structuredContent["sessions"], [])
        self.assertEqual(server.get_codex_state().structuredContent["sessions"], [])
        all_runs = server.get_codex_state(all_history=True).structuredContent["sessions"]
        self.assertEqual(next(s for s in all_runs if s["session_id"] == "independent")["direction"], "local_codex")
        self.assertEqual(len(next(s for s in all_runs if s["session_id"] == "shared")["turns"]), 2)
        self.assertTrue(server.get_monitor_events("shared", "B", 1, conversation_id="A").isError)

    def test_search_reaches_old_native_and_routed_jobs_and_hydrates_only_hits(self):
        server = self.load_server()
        stamp = "2026-11-26T10:00:00Z"
        for i in range(18):
            text = "用户的第一份素材" if not i else "recent"
            path = self.write_rollout(f"native-{i}", (stamp, "turn_context", {"turn_id":str(i)}),
                 (stamp, "event_msg", {"type":"item_completed", "turn_id":str(i),
                                      "item":{"type":"CommandExecution","command":["test"],"exit_code":0}}),
                 (stamp, "event_msg", {"type":"task_complete", "turn_id":str(i), "last_agent_message":text}))
            os.utime(path, (10000+i,10000+i))
        with server.routing.connection(True) as db:
            for i in range(21):
                trace = json.dumps({"final_message":"独有旧回复" if not i else "recent", "events":[{"kind":"commentary","text":"step"}]})
                db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated,trace)
                           VALUES (?,'room','task','','read-only','low','','dsh','completed',?,?,?,?)""", (f"job-{i}",i+1,i+1,i+1,trace))
        native = server.get_codex_state(all_history=True, query="第一份素材").structuredContent["sessions"]
        self.assertEqual([s["session_id"] for s in native], ["native-0"])
        self.assertEqual(native[0]["turns"][0]["cmd_count"], 1)
        jobs = server.get_codex_state(conversation_id="room", query="独有旧回复").structuredContent["sessions"]
        self.assertEqual([s["session_id"] for s in jobs], ["job-0"])
        self.assertEqual(jobs[0]["turns"][0]["events"][0]["text"], "step")
        self.assertEqual(server.get_codex_state(conversation_id="elsewhere", query="独有旧回复").structuredContent["sessions"], [])

    def test_cancel_tool_checks_visible_run_and_marked_legacy_records_lose_the_running_badge(self):
        import socket
        import dispatch_log as ledger
        server = self.load_server()
        path = self.dashboard.DISPATCH_LOG
        row = dict(dispatch_id="owned", session_id="", run_token=uuid.uuid4().hex, run_host=socket.gethostname(),
                   started_at=ledger.stamp(), status="running", target_root=str(self.path))
        lease = ledger.lease_path(path, row)
        lease.parent.mkdir()
        old = dict(dispatch_id="old", status="running", started_at="2020-01-01T00:00:00Z")
        with ledger.locked(lease):
            ledger.write(path, [row, old])
            with server.routing.connection(True) as db:
                db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated,trace)
                          VALUES ('owned','A','sample','','read-only','low','','codex','running',1,1,1,'{}')""")
            self.assertTrue(server.cancel_monitor_dispatch("owned", row["run_token"], "B").isError)
            self.assertFalse(lease.with_suffix(".cancel").exists())
            self.assertTrue(server.cancel_monitor_dispatch("owned", row["run_token"], "A").structuredContent["requested"])
            self.assertTrue(lease.with_suffix(".cancel").exists())
            self.assertTrue(server.cancel_monitor_dispatch("owned", "wrong", "A").isError)
        snapshots = self.dashboard.build_state()["sessions"]
        self.assertEqual(next(s for s in snapshots if s["session_id"] == "old")["status"], "unverified")
        ledger.mark_legacy_ended("old", path)
        self.assertEqual(next(r for r in ledger.read(path) if r["dispatch_id"] == "old")["status"], "aborted")

    def test_panel_stops_only_the_selected_silent_dsh_process_tree(self):
        server = self.load_server()
        project = self.path / "project"
        project.mkdir()
        fixture = self.path / "dsh_fixture.py"
        fixture.write_text("""import json, os, pathlib, subprocess, sys, time
if '--version' in sys.argv:
    print('dsh 1.0.0')
    sys.exit()
if sys.argv[1] == 'child':
    name = sys.argv[2]
else:
    name = sys.stdin.read().strip()
    child = subprocess.Popen([sys.executable, __file__, 'child', name])
    pathlib.Path(name + '.pids').write_text(f'{os.getpid()} {child.pid}')
deadline = time.monotonic() + 25
while time.monotonic() < deadline and not pathlib.Path(name + '.finish').exists():
    time.sleep(.05)
if sys.argv[1] != 'child':
    child.wait(timeout=5)
    print(json.dumps({'type':'final','reason':{'kind':'completed'},'text':'done'}))
""", encoding="utf-8")
        cli = self.path / ("dsh.cmd" if os.name == "nt" else "dsh")
        script = ('@"%DSH_TEST_PYTHON%" "%DSH_TEST_FIXTURE%" %*' if os.name == "nt" else
                  '#!/bin/sh\nexec "$DSH_TEST_PYTHON" "$DSH_TEST_FIXTURE" "$@"')
        cli.write_text(script + "\n", encoding="utf-8")
        cli.chmod(0o755)
        def wait(check):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if result := check():
                    return result
                time.sleep(.05)
            self.fail("Timed out waiting for the DSH test dispatch")

        def turn(name):
            state = self.dashboard.build_state(1, include_dispatch_id=name, conversation="owner")
            return next(t for s in state["sessions"] for t in s["turns"] if t["dispatch_id"] == name)

        popen = subprocess.Popen
        workers = []
        def launch(args, **kwargs):
            process = popen(args, **kwargs)
            if len(args) > 1 and str(args[1]).endswith("dispatch_worker.py"):
                workers.append(process)
            return process

        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_DSH_PATH=str(cli),
                        ANTIGRAVITY_MONITOR_CODEX_PATH=str(self.path/"missing"),
                        DSH_TEST_PYTHON=sys.executable, DSH_TEST_FIXTURE=str(fixture)), patch.object(subprocess, "Popen", launch):
            try:
                for name in ("first", "other"):
                    receipt = server.routing.prepare("owner", name, name, str(project), "read-only")
                    self.assertEqual(receipt["status"], "running")
                for name in ("first", "other"):
                    wait(lambda: (project / (name + ".pids")).is_file() and (project / (name + ".pids")).stat().st_size)
                token, other = (turn(n)["cancel_token"] for n in ("first", "other"))
                self.assertTrue(server.cancel_monitor_dispatch("first", token, "wrong").isError)
                self.assertTrue(server.cancel_monitor_dispatch("first", other, "owner").isError)
                result = server.cancel_monitor_dispatch("first", token, "owner")
                self.assertTrue(result.structuredContent["requested"])
                wait(lambda: turn("first")["status"] == "aborted")
                self.assertTrue(server.cancel_monitor_dispatch("first", token, "owner").isError)
                for pid in map(int, (project / "first.pids").read_text().split()):
                    wait(lambda: not server.routing.worker_alive(pid))
                self.assertEqual(turn("other")["status"], "running")
                self.assertTrue(all(server.routing.worker_alive(int(pid)) for pid in (project / "other.pids").read_text().split()))
                (project / "other.finish").touch()
                wait(lambda: turn("other")["status"] == "completed")
            finally:
                for name in ("first", "other"):
                    (project / (name + ".finish")).touch()
                for process in workers:
                    process.wait(timeout=15)

    def test_long_trace_retains_recent_events_and_can_read_earlier_pages(self):
        server = self.load_server()
        events = [{"kind":"commentary", "text":str(i)+"测"*2700, "ts":""} for i in range(210)]
        def state(*args, **kwargs):
            return {"sessions":[{"session_id":"s","turns":[{"turn_id":"t","status":"running","events":list(events)}]}]}
        with patch.object(self.dashboard, "build_state", side_effect=state):
            payload = server.get_codex_state(all_history=True).structuredContent
            turn = payload["sessions"][0]["turns"][0]
            omitted = turn["omitted_events"]
            self.assertEqual(turn["events"], events[omitted:])
            self.assertGreater(len(turn["events"]), 0)
            self.assertLessEqual(server._payload_size(payload), server.MAX_PAYLOAD_BYTES)
            page = server.get_monitor_events("s","t",omitted,all_history=True).structuredContent
            self.assertEqual(page["events"],events[page["start"]:omitted])

    def test_utf16_desktop_profile_preserves_bom_and_rollback_after_publish_error(self):
        import codecs
        installer = load("installer", ROOT / "install.py")
        profile = self.path / "dsh/profiles/desktop"
        profile.mkdir(parents=True)
        patchfile = profile / "cordis.patch.yml"
        target = self.path / "installed"
        target.mkdir()
        (target / "plugin.json").write_text('{"name":"antigravity-codex-monitor","version":"old"}', encoding="utf-8")
        args = types.SimpleNamespace(target_dir=target, python=None, force=True)
        with patch.dict(os.environ, DSH_HOME=str(self.path / "dsh")), patch.object(installer, "DEFAULT_TARGET", target), \
             patch.dict(os.environ, CODEX_HOME=str(self.path/"history")), \
             patch.object(installer, "check_target", return_value=target), patch.object(installer, "doctor", return_value={
                 "python":{"path":sys.executable}, "standalone_skill_conflict":False}):
            for bom, codec in ((codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be")):
                raw = bom + "# 用户设置\r\n[]\r\n".encode(codec)
                patchfile.write_bytes(raw)
                with patch.object(installer.dsh_groups, "atomic_write", side_effect=OSError("profile busy")):
                    with self.assertRaisesRegex(OSError, "profile busy"):
                        installer.install(args)
                self.assertEqual(json.loads((target/"plugin.json").read_text())["version"], "old")
                self.assertEqual(patchfile.read_bytes(), raw)
                self.assertTrue(installer.dsh_groups.configure_desktop(target))
                self.assertTrue(patchfile.read_bytes().startswith(bom))
                self.assertIn("# 用户设置\r\n", patchfile.read_bytes()[len(bom):].decode(codec))
                self.assertTrue(installer.dsh_groups.configure_desktop(target, enable=False))
                self.assertNotIn("antigravity-monitor-workspaces", patchfile.read_bytes()[len(bom):].decode(codec))

    def test_v2_result_uses_wire_aliases(self):
        with patch.dict(sys.modules, self.server_modules(sdk='mcp.server')):
            server = load('monitor_server', ROOT/'plugin/server.py')
        opened = server.open_codex_monitor()
        self.assertTrue(opened.structured_content['changed'])
        self.assertFalse(opened.is_error)
        updated = server.get_codex_state()
        unchanged = server.get_codex_state(updated.structured_content['fingerprint'])
        self.assertFalse(unchanged.structured_content['changed'])
        self.assertEqual(unchanged.content[0].text, 'unchanged')
        with patch.object(self.dashboard, 'build_state', side_effect=OSError):
            for result in (server.open_codex_monitor(conversation_id='A'), server.get_codex_state(all_history=True)):
                self.assertTrue(result.is_error)
                self.assertEqual(result.structured_content, {'error': result.content[0].text})

    def test_compact_and_resource(self):
        server = self.load_server()
        huge = {'sessions':[{'turns':[{'events':[{'kind':'command','output':'x'*1000000}]}]}]}
        with patch.object(self.dashboard,'build_state',return_value=huge):
            state = server._compact_state()
        self.assertLess(len(json.dumps(state).encode()),750000)
        self.assertIn('<html',server.codex_monitor_html().lower())

    def test_server_targets_rollout_outside_default_window(self):
        stamp = '2026-11-26T10:00:00Z'
        self.write_rollout('target', (stamp, 'turn_context', {'turn_id':'t1'}))
        old_dir = self.path/'sessions/2020/01/01'
        old_dir.mkdir(parents=True)
        rollout = next(self.path.glob('sessions/*/*/*/rollout-target.jsonl')).rename(old_dir/'rollout-target.jsonl')
        db_path = self.path/'state_1.sqlite'
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute('CREATE TABLE threads (id PRIMARY KEY, rollout_path, cwd, created_at, updated_at, model, reasoning_effort, tokens_used, source)')
            for i in range(16):
                path = self.write_rollout(f'recent-{i}', (stamp, 'turn_context', {'turn_id':'t1'}))
                db.execute('INSERT INTO threads VALUES (?, ?, ?, 1, ?, "", "", 0, "exec")',
                           (f'recent-{i}', str(path), '/workspace/demo', i+2))
            db.execute('INSERT INTO threads VALUES ("target", ?, ?, 1, 1, "", "", 0, "exec")',
                       (str(rollout), '/workspace/demo'))
        self.dashboard.DISPATCH_LOG.write_text(json.dumps([
            {'session_id':'target', 'dispatch_id':'queued', 'status':'completed', 'started_at':stamp}
        ]), encoding='utf-8')
        server = self.load_server()
        with patch.object(self.dashboard, 'STATE_DB', db_path):
            self.assertNotIn('target', {s['session_id'] for s in server.open_codex_monitor().structuredContent['sessions']})
            opened = server.open_codex_monitor(dispatch_id='queued').structuredContent
            self.assertEqual(opened['focus_dispatch_id'], 'queued')
            self.assertIsInstance(opened['opened_at_ms'], int)
            self.assertEqual(opened['sessions'], [])  # The global app reads its explicit selection separately.
            state = server.get_codex_state(limit=1, session_id='target', all_history=True).structuredContent
            target = next(s for s in state['sessions'] if s['session_id'] == 'target')
            self.assertEqual(target['turns'][0]['dispatch_id'], 'queued')
            self.assertFalse(server.get_codex_state(state['fingerprint'], limit=1, session_id='target', all_history=True).structuredContent['changed'])
            with rollout.open('a', encoding='utf-8') as f:
                f.write('\n' + json.dumps(dict(timestamp=stamp, type='event_msg', payload={'type':'task_complete', 'turn_id':'t1'})))
            updated = server.get_codex_state(state['fingerprint'], limit=1, session_id='target', all_history=True).structuredContent
            self.assertTrue(updated['changed'])
            target = next(s for s in updated['sessions'] if s['session_id'] == 'target')
            self.assertEqual(target['turns'][0]['status'], 'completed')

    def test_long_parallel_logs_keep_both_cards_and_page_boundaries(self):
        server = self.load_server()
        logs = [{"kind":"command","cmd":str(i),"output":"normal output " * 80} for i in range(600)]
        state = {"sessions":[{"session_id":sid,"status":"running","turns":[
            {"turn_id":sid,"dispatch_id":sid,"events":[dict(item) for item in logs]}]} for sid in ("one", "two")]}
        fitted = server._fit_state(state, server.MAX_PAYLOAD_BYTES, dispatch_id="two")
        self.assertLessEqual(server._payload_size(fitted), server.MAX_PAYLOAD_BYTES)
        self.assertEqual([s["session_id"] for s in fitted["sessions"]], ["one", "two"])
        for session in fitted["sessions"]:
            turn, = session["turns"]
            self.assertEqual(turn["events"][-1]["cmd"], "599")
            self.assertEqual(turn.get("omitted_events", 0) + len(turn["events"]), len(logs))

    def test_compaction_prioritizes_dispatch_session_and_running(self):
        server = self.load_server()
        def state():
            return {'sessions':[
                {'session_id':sid, 'status':status, 'dispatch_ids':[did], 'cwd':'p'*830, 'turns':[{'prompt':'x'*1000}]}
                for sid, status, did in [('recent', 'completed', 'a'), ('run', 'running', 'b'),
                                         ('session-focus', 'completed', 'c'), ('dispatch-focus', 'completed', 'd')]
            ]}
        for max_bytes, ids in ((1200, ['dispatch-focus']), (2300, ['session-focus', 'dispatch-focus']),
                               (3400, ['run', 'session-focus', 'dispatch-focus'])):
            with self.subTest(max_bytes=max_bytes):
                compact = server._fit_state(state(), max_bytes, 'session-focus', 'd')
                self.assertEqual([s['session_id'] for s in compact['sessions']], ids)

    def test_compaction_keeps_latest_answer_and_counts_older_replies(self):
        server = self.load_server()
        replies = [{"reply_id": str(i), "delivery_state": "delivered",
                    "answer_items": [{"question": "选什么？", "values": ["红色"]}]}
                   for i in range(30)]
        replies[-1]["answer_items"][0]["values"] = ["长回复🙂" * 1000]
        def state():
            return {"sessions": [{"session_id": "focused", "turns": [{
                "turn_id": "turn", "cancel_token": "keep", "question_replies": replies,
                "latest_question_reply": replies[-1], "pending_questions": []}]}]}

        full = server._fit_state(state(), server.MAX_PAYLOAD_BYTES)
        self.assertEqual(full["sessions"][0]["turns"][0]["latest_question_reply"], replies[-1])
        limited = server._fit_state(state(), 1600)
        self.assertLessEqual(server._payload_size(limited), 1600)
        turn, = limited["sessions"][0]["turns"]
        latest = turn["latest_question_reply"]
        self.assertEqual((turn["cancel_token"], latest["reply_id"]), ("keep", "29"))
        self.assertTrue(latest["answer_items_truncated"])
        self.assertTrue(latest["answer_items"][0]["values"][0].endswith("…"))
        self.assertEqual(turn["question_replies"], replies[turn["omitted_question_replies"]:-1])

    def test_compaction_preserves_target_turn_and_final_utf8_budget(self):
        start, resume = '2026-11-26T10:00:00Z', '2026-11-26T10:01:00Z'
        huge = '测🙂\ud800' * 140_000
        self.write_rollout('target', (start, 'turn_context', {'turn_id':'t1'}),
                           (start, 'event_msg', {'type':'task_complete', 'turn_id':'t1', 'last_agent_message':huge}),
                           (resume, 'turn_context', {'turn_id':'t2'}))
        self.dashboard.DISPATCH_LOG.write_text(json.dumps([
            {'session_id':'target', 'dispatch_id':'first', 'status':'completed', 'started_at':start},
            {'session_id':'target', 'dispatch_id':'second', 'status':'running', 'started_at':resume},
        ]), encoding='utf-8')
        server = self.load_server()
        full = server._compact_state(session_id='target', dispatch_id='first', opened_at_ms=1)
        self.assertLessEqual(len(json.dumps(full, ensure_ascii=False).encode('utf-8')), 750_000)
        self.assertEqual((full['focus_session_id'], full['focus_dispatch_id'], full['changed']), ('target', 'first', True))
        # The focused turn and the snapshot now also carry the v9 interaction fields.
        with patch.object(server, 'MAX_PAYLOAD_BYTES', 1100):
            small = server._compact_state(session_id='target', dispatch_id='first', opened_at_ms=1)
        self.assertLessEqual(len(json.dumps(small, ensure_ascii=False).encode('utf-8')), 1100)
        session, = small['sessions']
        turn, = session['turns']
        self.assertEqual((session['session_id'], turn['turn_id'], turn['dispatch_id']), ('target', 't1', 'first'))
        self.assertEqual(set(session), set(full['sessions'][0]))
        self.assertEqual(set(turn), set(full['sessions'][0]['turns'][0]))
        for key in ('project_key', 'project_root'):
            self.assertTrue(full['sessions'][0][key])
            self.assertEqual(session[key], '')

    def test_server_fingerprint_and_recovery(self):
        server = self.load_server()
        old = server.get_codex_state().structuredContent['fingerprint']
        self.assertFalse(server.get_codex_state(old).structuredContent['changed'])
        for args in ({'session_id':'target'}, {'dispatch_id':'target'}, {'limit':1}):
            with self.subTest(args=args):
                payload = server.get_codex_state(old, **args).structuredContent
                self.assertTrue(payload['changed'])
                self.assertNotEqual(payload['fingerprint'], old)
                self.assertFalse(server.get_codex_state(payload['fingerprint'], **args).structuredContent['changed'])
        with patch.object(server, 'MAX_PAYLOAD_BYTES', 2):
            for result in (server.open_codex_monitor('a', 'b'), server.get_codex_state(), server.get_codex_state(old)):
                self.assertTrue(result.isError)
                self.assertIn('byte budget', result.structuredContent['error'])
        with patch.object(self.dashboard, 'build_state', side_effect=OSError('read failed')):
            self.assertTrue(server.open_codex_monitor(conversation_id='A').isError)
            self.assertTrue(server.get_codex_state(all_history=True).isError)
        self.assertTrue(server.open_codex_monitor().structuredContent['changed'])
        self.assertTrue(server.get_codex_state().structuredContent['changed'])

    def test_mcp_http_is_opt_in(self):
        import monitor_context
        import monitor_runtime
        path = ROOT/'plugin/server.py'
        for flags, env, expected in (([], {}, False), ([], {'CODEX_MONITOR_ENABLE_HTTP':'0'}, False),
                                     (['--enable-http'], {}, True), ([], {'CODEX_MONITOR_ENABLE_HTTP':'1'}, True)):
            with self.subTest(flags=flags, env=env):
                calls = []
                with patch.dict(sys.modules, self.server_modules(calls)), patch.dict(os.environ, env, clear=True), \
                        patch.object(sys, 'argv', [str(path), *flags]), \
                        patch.object(monitor_runtime, 'ensure_running',
                                     return_value={'started': False, 'reused': True, 'pid': 1}) as http, \
                        patch.object(monitor_context, 'register_from_environment', return_value=None):
                    runpy.run_path(str(path), run_name='__main__')
                self.assertEqual(http.called, expected)
                self.assertEqual(calls, ['mcp'])

    def test_installer_receipts_on_legacy_code_pages(self):
        installer = load('installer', ROOT/'install.py')
        reason = '未找到执行器 🌱'
        for command, flags in [('doctor', ['--json']), ('verify', ['--json']), ('doctor', [])]:
            with self.subTest(command=command, flags=flags), patch.object(installer, command, return_value={'reason': reason}):
                with io.TextIOWrapper(io.BytesIO(), encoding='cp1252', write_through=True) as stream, redirect_stdout(stream):
                    self.assertEqual(installer.main([command, *flags]), 0)
                    self.assertEqual(json.loads(stream.buffer.getvalue()), {'reason': reason})
        with patch.object(installer, 'verify', side_effect=ValueError(reason)):
            with io.TextIOWrapper(io.BytesIO(), encoding='cp1252', write_through=True) as stream, redirect_stderr(stream):
                self.assertEqual(installer.main(['verify', '--json']), 1)
                self.assertEqual(json.loads(stream.buffer.getvalue()), {'error': reason})
        with patch.dict(os.environ, PYTHONIOENCODING='cp1252', PYTHONUTF8='0'):
            probe = installer.run_checked([sys.executable, '-c', 'print(' + ascii(reason) + ')'])
            self.assertEqual(probe.returncode, 0, probe.stderr)
            self.assertEqual(probe.stdout.strip(), reason)

    def test_installer_lifecycle_and_conflict(self):
        installer = load('installer', ROOT/'install.py')
        target = self.path/'installed'
        skill = self.path/'.gemini/config/skills/codex-worker'
        skill.mkdir(parents=True)
        args = types.SimpleNamespace(target_dir=target, python=sys.executable, force=False)
        with patch.dict(os.environ, CODEX_HOME=str(self.path/'history')), patch.object(installer.Path,'home',return_value=self.path), patch.object(installer,'discover_python',return_value={'path':sys.executable,'mcp_version':'test'}), patch.object(installer,'check_target',side_effect=lambda x:x):
            self.assertTrue(installer.doctor(args)['standalone_skill_conflict'])
            installer.install(args)
            config = json.loads((target/'mcp_config.json').read_text(encoding='utf-8'))
            self.assertEqual(config['mcpServers'], {'monitor': {
                'command':sys.executable, 'args':['${PLUGIN_ROOT}/server.py'],
            }})
            self.assertEqual((target/'LICENSE').read_bytes(), (ROOT/'LICENSE').read_bytes())
            config['mcpServers']['monitor'].update(env={'EXAMPLE_SETTING':'v'}, args=['${PLUGIN_ROOT}/server.py', '--enable-http'])
            (target/'mcp_config.json').write_text(json.dumps(config),encoding='utf-8')
            args.force = True
            installer.install(args)
            self.assertEqual(json.loads((target/'mcp_config.json').read_text(encoding='utf-8')), config)
            fake = self.path/'fake.py'
            panel_names = ["save_new_chat_models", "save_dsh_model_settings", "save_codex_model_settings", "set_codex_model_policy", "set_default_codex_model", "set_next_codex_effort", "cancel_pending_dispatch", "get_monitor_text", "manage_codex_cli_update", "compact_codex_context"]
            tools = [{"name": name} for name in ("open_codex_monitor", "get_codex_state", "get_dispatch_status", "get_monitor_events",
                     "cancel_monitor_dispatch", "delete_monitor_chat", "check_monitor_update", "install_monitor_update",
                     "dismiss_monitor_upgrade", "confirm_monitor_dispatch", "continue_monitor_dispatch", "steer_monitor_dispatch",
                     "reply_to_monitor_question", "set_monitor_executor", "set_codex_dispatch_speed", "list_dsh_models", "list_codex_models")]
            tools.extend({"name": name, "_meta": {"ui": {"visibility": ["app"]}}} for name in panel_names)
            listing = fake.with_suffix(".json")
            listing.write_text(json.dumps(tools), encoding="utf-8")
            fake.write_text('''import json, sys
from pathlib import Path
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg["method"]
    if method == "initialize":
        result = {}
    elif method == "tools/list":
        result = {"tools": json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))}
    elif method == "tools/call":
        assert msg["params"]["name"] == "get_codex_state"
        result = {"structuredContent":{"sessions":[]}}
    else:
        result = {"contents":[{"text":"<html>ok</html>"}]}
    print(json.dumps({"jsonrpc":"2.0","id":msg["id"],"result":result}),flush=True)
''', encoding="utf-8")
            config['mcpServers']['monitor']['args'] = [str(fake)]
            (target/'mcp_config.json').write_text(json.dumps(config),encoding='utf-8')
            args.panel_only = True  # The fake server supplies panel resources only.
            self.assertTrue(installer.verify(args)['verified'])
            for name in panel_names:
                others = [tool for tool in tools if tool["name"] != name]
                for extra in ([], [{"name": name}], [{"name": name, "_meta": {"ui": {"visibility": ["model", "app"]}}}]):
                    listing.write_text(json.dumps(others + extra), encoding="utf-8")
                    with self.subTest(name=name, extra=extra), self.assertRaisesRegex(RuntimeError, name):
                        installer.verify(args)
            listing.write_text(json.dumps(tools), encoding="utf-8")
            fake.write_text(fake.read_text(encoding='utf-8').replace('{"sessions":[]}', '{"error":"bad state"}'), encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, '任务状态'):
                installer.verify(args)
            installer.uninstall(args)
            self.assertFalse(target.exists())
            self.assertTrue(skill.exists())

    def test_installer_refuses_foreign_plugin_and_codex_home(self):
        installer = load('installer', ROOT/'install.py')
        foreign = self.path/'foreign'
        foreign.mkdir()
        manifest = foreign/'plugin.json'
        manifest.write_text('{"name":"foreign-plugin"}', encoding='utf-8')
        codex_home = self.path/'codex-home'
        args = types.SimpleNamespace(target_dir=foreign, python=None, force=True)
        with patch.object(installer, 'ROOT', self.path/'source'), patch.object(installer.Path, 'home', return_value=self.path/'home'), patch.dict(
            os.environ, {'CODEX_HOME':os.path.relpath(codex_home)}
        ):
            for operation in (installer.install, installer.uninstall):
                with self.subTest(operation=operation.__name__):
                    with self.assertRaisesRegex(ValueError, '目标目录缺少.*插件清单'):
                        operation(args)
                    self.assertEqual(json.loads(manifest.read_text(encoding='utf-8'))['name'], 'foreign-plugin')
            for target in (codex_home, codex_home/'nested'):
                with self.subTest(target=target), self.assertRaisesRegex(ValueError, '目标目录'):
                    installer.check_target(target)
            self.assertEqual(installer.check_target(foreign), foreign)

    def test_explicit_python_only_and_virtualenv_path_preserved(self):
        installer = load('installer', ROOT/'install.py')
        invalid = str(self.path/'missing-python')
        with patch.object(installer, 'run_checked', side_effect=FileNotFoundError) as probe:
            self.assertIsNone(installer.discover_python(invalid))
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args[0][0], invalid)
        interpreter = self.path/'venv'/'bin'/'python'
        result = types.SimpleNamespace(returncode=0, stdout=f'{interpreter}\n1.0\n')
        with patch.object(installer, 'run_checked', return_value=result), patch.object(
            installer.Path, 'is_file', return_value=True
        ), patch.object(installer.Path, 'resolve', return_value=Path(sys.executable)):
            self.assertEqual(installer.discover_python(str(interpreter))['path'], str(interpreter))

    def test_installer_probes_both_sdk_versions(self):
        installer = load('installer', ROOT/'install.py')

        def run_probe(args):
            with redirect_stdout(io.StringIO()) as stdout:
                try:
                    exec(args[-1], {})
                except ImportError:
                    return types.SimpleNamespace(returncode=1, stdout=stdout.getvalue())
            return types.SimpleNamespace(returncode=0, stdout=stdout.getvalue())

        for sdk, version in (('fastmcp', '1.30.0'), ('mcp.server', '2.3.0'), ('mcp.server.mcpserver', '2.3.0')):
            modules = self.server_modules(sdk=sdk)
            with self.subTest(sdk=sdk), patch.dict(sys.modules, modules), patch(
                'importlib.metadata.version', return_value=version
            ), patch.object(installer, 'run_checked', side_effect=run_probe):
                self.assertEqual(installer.discover_python(sys.executable), {
                    'path': sys.executable, 'mcp_version': version,
                })
                with patch.dict(modules['mcp.types'].__dict__):
                    del modules['mcp.types'].CallToolResult
                    self.assertIsNone(installer.discover_python(sys.executable))
                del modules['mcp.types'].TextContent
                self.assertIsNone(installer.discover_python(sys.executable))

    def test_locked_folder_upgrade_restores_files_if_a_replacement_fails(self):
        installer = load('installer', ROOT/'install.py')
        stage, target = self.path/'stage', self.path/'installed'
        stage.mkdir()
        target.mkdir()
        for name in ('plugin.json', 'worker.py'):
            (stage/name).write_bytes(b'new')
            (target/name).write_bytes(b'old')
        (stage/'new-file').touch()
        replace = Path.replace
        def locked(path, dest):
            if path == stage/'plugin.json':
                raise PermissionError('locked manifest')
            return replace(path, dest)
        with patch.object(Path, 'replace', locked), self.assertRaises(PermissionError):
            installer.replace_locked_install(stage, target)
        self.assertFalse((target/'new-file').exists())
        self.assertEqual((target/'worker.py').read_bytes(), b'old')
        self.assertEqual((target/'plugin.json').read_bytes(), b'old')

    def test_upgrade_keeps_configured_python_and_user_settings(self):
        installer = load('installer', ROOT/'install.py')
        target = self.path/'installed'
        target.mkdir()
        (target/'plugin.json').write_text('{"name":"antigravity-codex-monitor"}', encoding='utf-8')
        previous = str(self.path/'venv'/'python')
        config = {'mcpServers': {'monitor': {'command': previous,
                  'args': ['-u', '${PLUGIN_ROOT}/server.py', '--enable-http'], 'env': {'EXAMPLE': 'keep'}},
                  'other': {'command': 'other'}}}
        (target/'mcp_config.json').write_text(json.dumps(config), encoding='utf-8')
        policy = (ROOT/'plugin/workspace-names.json').read_bytes().replace(b'32', b'48')
        (target/'workspace-names.json').write_bytes(policy)
        args = types.SimpleNamespace(target_dir=target, python=None, force=True)
        info = {'python': {'path': sys.executable}, 'standalone_skill_conflict': False}
        with patch.object(installer, 'check_target', return_value=target), patch.object(installer, 'doctor', return_value=info), \
             patch.object(installer, 'discover_python', return_value={'path': previous}) as probe, \
             patch.object(installer, 'ensure_log_reader') as check_reader, \
             patch.dict(os.environ, CODEX_HOME=str(self.path/'history')):
            installer.install(args)
            probe.assert_called_once_with(previous)
            check_reader.assert_called_once_with(previous)
        self.assertEqual(json.loads((target/'mcp_config.json').read_bytes()), config)
        self.assertEqual((target/'workspace-names.json').read_bytes(), policy)

    def test_failed_upgrade_restores_existing_install(self):
        installer = load('installer', ROOT/'install.py')
        target = self.path/'installed'
        target.mkdir()
        (target/'plugin.json').write_text('{"name":"antigravity-codex-monitor"}', encoding='utf-8')
        marker = target/'previous.txt'
        marker.write_text('previous install', encoding='utf-8')
        args = types.SimpleNamespace(target_dir=target, python=None, force=True)
        rename = Path.rename

        def fail_publish(source, destination):
            if source.name == 'plugin' and destination == target:
                raise OSError('publish failed')
            return rename(source, destination)

        with patch.object(installer, 'check_target', return_value=target), patch.object(
            installer, 'doctor', return_value={'python':{'path':sys.executable}, 'standalone_skill_conflict':False}
        ), patch.object(Path, 'rename', fail_publish), tempfile.TemporaryDirectory() as history, patch.dict(os.environ, CODEX_HOME=history):
            with self.assertRaisesRegex(OSError, 'publish failed'):
                installer.install(args)
        self.assertEqual(marker.read_text(encoding='utf-8'), 'previous install')
        # The stable OS lock must remain at the same path for concurrent installers.
        self.assertEqual(set(self.path.iterdir()), {target, target.parent / ".installed.install.lock"})
        with installer.updates.install_lock(target):
            self.assertTrue(marker.is_file())

    def test_static_and_shell_syntax(self):
        manifest = json.loads((ROOT/'plugin/plugin.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['version'],'2.8.0')
        ps = (ROOT/'plugin/scripts/run-codex.ps1').read_text(encoding='utf-8')
        sh = (ROOT/'plugin/scripts/run-codex.sh').read_bytes().decode('utf-8')
        self.assertNotIn('\r', sh)
        self.assertNotRegex(ps, r'File\]::Replace\([^\n]*,\s*\$null\s*\)')
        self.assertIn('supervise_codex.py', ps)
        self.assertIn('supervise_codex.py', sh)
        self.assertRegex(ps, r'if \(-not \$ResumeSessionId[^)\n]*\)[^\n]*--worktree')
        self.assertRegex(sh, r'(?m)^if .* -z "\$resume" .*--worktree')
        self.assertNotRegex(sh, r'(?m)^\s*export\b[^\n]*\bMONITOR_PROMPT\b')
        forbidden = ['codex_'+'to_ag','gpt-6.2'+'-sol','antigravity-'+'official.png',
                     '<meta name='+'"generator"']
        for parent in ('plugin','ui-src'):
            for file in (ROOT/parent).rglob('*'):
                if file.is_file() and 'node_modules' not in file.parts and '__pycache__' not in file.parts:
                    if file.suffix == '.woff2':
                        self.assertEqual(file.read_bytes()[:4], b'wOF2', str(file))
                        continue
                    text = file.read_text(encoding='utf-8')
                    for term in forbidden: self.assertNotIn(term.lower(),text.lower(),str(file))
        bash = shutil.which('bash')
        if bash:
            subprocess.run([bash,'-n','plugin/scripts/run-codex.sh'],cwd=ROOT,check=True,stdin=subprocess.DEVNULL,timeout=15)
        shell = shutil.which('powershell') or shutil.which('pwsh')
        if shell:
            command = '$e=$null; $t=$null; [System.Management.Automation.Language.Parser]::ParseFile($env:MONITOR_SCRIPT,[ref]$t,[ref]$e) | Out-Null; if ($e.Count) { $e | Out-String | Write-Error; exit 1 }'
            env = dict(os.environ, MONITOR_SCRIPT=str(ROOT/'plugin/scripts/run-codex.ps1'))
            subprocess.run([shell,'-NoProfile','-Command',command],check=True,stdin=subprocess.DEVNULL,env=env,timeout=15)

    def launcher_fixture(self):
        bin_dir = self.path/'test bin'
        bin_dir.mkdir()
        target = self.path/'target dir'
        target.mkdir()
        prompt = self.path/'prompt.txt'
        prompt.write_text('p' * 140_000, encoding='utf-8')
        result = self.path/'argv.json'
        stub = self.path/'codex_stub.py'
        stub.write_text('''import json, os, pathlib, sys, time
prompt = sys.stdin.read()
thread_id = os.environ.get("TEST_THREAD_ID", "test-session")
dispatch_id = os.environ.get("TEST_DISPATCH_ID")
if os.environ.get("TEST_EXIT_BEFORE_START"):
    sys.exit(int(os.environ["TEST_EXIT_BEFORE_START"]))
print(json.dumps({"type":"thread.started", "thread_id":thread_id}), flush=True)
if os.environ.get("TEST_REQUIRE_LIVE") == "1":
    log = pathlib.Path(os.environ["CODEX_HOME"])/"codex-worker-dispatches.json"
    for _ in range(100):
        try:
            rows = json.loads(log.read_text(encoding="utf-8-sig"))
        except OSError:
            rows = []
        if any(row.get("session_id") == thread_id and row.get("status") == "running"
               and (dispatch_id is None or row.get("dispatch_id") == dispatch_id) for row in rows):
            break
        time.sleep(0.05)
    else:
        sys.exit(91)
pathlib.Path(os.environ["TEST_RESULT"]).write_text(json.dumps({
    "args":sys.argv[1:], "prompt_size":len(prompt.lstrip("\\ufeff").rstrip("\\r\\n")),
    "metadata":[key for key in os.environ if key.startswith("MONITOR_")],
}), encoding="utf-8")
sys.exit(int(os.environ.get("TEST_EXIT", "0")))
''', encoding='utf-8')
        env = {key:value for key, value in os.environ.items() if not key.startswith('MONITOR_')}
        env.pop('ANTIGRAVITY_MONITOR_WRITE_SANDBOX', None)
        env.update(TEST_PYTHON=Path(sys.executable).as_posix(), TEST_STUB=stub.as_posix(),
                   TEST_BIN=bin_dir.as_posix(), TEST_RESULT=result.as_posix(), TEST_GIT_ROOT=target.as_posix())
        return bin_dir, target, prompt, result, env

    def check_launcher(self, command, result, env, expected_args, expected_exit=0, dispatch_id=None):
        completed = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env=env, cwd=ROOT, timeout=20, encoding='utf-8', errors='replace')
        self.assertEqual(completed.returncode, expected_exit, completed.stdout + completed.stderr)
        captured = json.loads(result.read_text(encoding='utf-8'))
        actual_args = captured['args']
        if '-C' in expected_args:
            self.assertEqual(actual_args[:2], expected_args[:2])
            if expected_args[2] is not None:
                self.assertEqual(Path(actual_args[2]).resolve(), Path(expected_args[2]).resolve())
            actual_args, expected_args = actual_args[3:], expected_args[3:]
        self.assertEqual(actual_args, expected_args)
        self.assertEqual(captured['prompt_size'], 140_000)
        self.assertEqual(captured['metadata'], [])
        ids = [line.split(': ', 1)[1] for line in completed.stdout.splitlines() if line.startswith('DISPATCH_ID: ')]
        self.assertEqual(len(ids), 2)
        self.assertEqual(ids[0], ids[1])
        if dispatch_id:
            self.assertEqual(ids[0], dispatch_id)
        else:
            self.assertEqual(uuid.UUID(ids[0]).version, 4)
        return ids[0]

    def check_scratch_and_sandbox_launches(self, command, result, env, flags, target_error):
        target_flag, mode_flag, sandbox_flag = flags
        scratch = self.path/'scratch [dir]'
        decoy = self.path/'scratch d'/'codex-tasks'
        decoy.mkdir(parents=True)
        env = dict(env, ANTIGRAVITY_SCRATCH_DIR=str(scratch), TEST_EXIT='0')
        log = self.dashboard.DISPATCH_LOG
        config = ['-c', 'model_reasoning_effort="medium"', '--skip-git-repo-check', '--json', '-']

        def launch(extra_args, expected_target, sandbox, sandbox_args, launch_env):
            dispatch_id = self.check_launcher(command + extra_args, result, launch_env,
                                              ['exec', '-C', expected_target, *sandbox_args, *config])
            entry = json.loads(log.read_bytes())[-1]
            self.assertEqual(entry['dispatch_id'], dispatch_id)
            self.assertEqual(entry['sandbox'], sandbox)
            target = Path(entry['target_root']).resolve()
            self.assertTrue(target.is_dir(), entry['target_root'])
            args = json.loads(result.read_bytes())['args']
            self.assertEqual(Path(args[2]).resolve(), target)
            return target

        generated = []
        for extra_args in ([], [target_flag, '', sandbox_flag, '']):
            with self.subTest(extra_args=extra_args):
                target = launch(extra_args, None, 'full-access', ['--dangerously-bypass-approvals-and-sandbox'], env)
                self.assertEqual(target.parent, (scratch/'codex-tasks').resolve())
                self.assertRegex(target.name, r'^task-\d{8}-\d{6}-[0-9a-f]{8}$')
                generated.append(target)
        self.assertEqual(len(set(generated)), 2)
        self.assertEqual(list(decoy.iterdir()), [])

        env['TEST_GIT_ROOT'] = ''
        repo = self.path/'unreadable repo'
        (repo/'.git').mkdir(parents=True)
        src = repo/'src'
        src.mkdir()
        unexpected = self.path/'unexpected-write.json'
        blocked = subprocess.run(command + [target_flag, src.as_posix()], capture_output=True,
                                 env=dict(env, TEST_RESULT=unexpected.as_posix()), cwd=ROOT, timeout=20)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn(b'Git', blocked.stderr)
        self.assertFalse(unexpected.exists())
        child = scratch/'new'/'nested'
        self.assertFalse(child.exists())
        launch([target_flag, child.as_posix(), sandbox_flag, 'full-access'], child, 'full-access',
               ['--dangerously-bypass-approvals-and-sandbox'], env)
        launch([target_flag, child.as_posix()], child, 'workspace-write', ['-s', 'workspace-write'],
               dict(env, ANTIGRAVITY_MONITOR_WRITE_SANDBOX='workspace-write'))
        exact = self.path/'new scratch root'
        launch([target_flag, exact.as_posix(), mode_flag, 'read-only'], exact, 'read-only',
               ['-s', 'read-only'], dict(env, ANTIGRAVITY_SCRATCH_DIR=str(exact)))

        sibling = scratch.with_name(scratch.name + '2')/'sub'
        failures = [
            ([target_flag, sibling.as_posix()], target_error),
            ([target_flag, child.as_posix(), mode_flag, 'read-only', sandbox_flag, 'full-access'], 'read-only'),
            ([target_flag, child.as_posix(), mode_flag, 'read-only', sandbox_flag, 'workspace-write'], 'read-only'),
            ([sandbox_flag, 'unknown'], 'sandbox'),
            ([sandbox_flag, 'FULL-ACCESS'], 'sandbox'),
        ]
        before = log.read_bytes()
        for extra_args, error in failures:
            with self.subTest(extra_args=extra_args):
                completed = subprocess.run(command + extra_args, capture_output=True, env=env, cwd=ROOT,
                                           timeout=20, encoding='utf-8', errors='replace')
                self.assertNotEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                self.assertIn(error, completed.stderr.lower())
        self.assertFalse(sibling.parent.exists())
        self.assertEqual(log.read_bytes(), before)

    def check_dispatch_log_concurrency(self, command, flag, env):
        def invoke(extra_args, **overrides):
            return subprocess.Popen(command + extra_args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env={**env, **overrides}, cwd=ROOT, encoding='utf-8', errors='replace')

        log = self.dashboard.DISPATCH_LOG
        before = log.read_bytes()
        for invalid in ('', ' \t', 'with space', 'with\x7fcontrol', 'x'*129):
            with self.subTest(invalid=invalid), invoke([flag, invalid]) as process:
                process.communicate(timeout=20)
                self.assertNotEqual(process.returncode, 0)
        self.assertEqual(log.read_bytes(), before)

        with invoke([flag, 'startup-failure'], TEST_EXIT_BEFORE_START='11') as process:
            out, err = process.communicate(timeout=20)
            self.assertEqual(process.returncode, 11, out + err)
            self.assertEqual(out.splitlines().count('DISPATCH_ID: startup-failure'), 2)
        failure = next(row for row in json.loads(log.read_bytes()) if row['dispatch_id'] == 'startup-failure')
        self.assertEqual((failure['session_id'], failure['status'], int(failure['exit_code'])), ('', 'failed', 11))

        runs = []
        try:
            for i, dispatch in enumerate(('Concurrent', 'concurrent', 'third')):
                runs.append((dispatch, f'thread-{i}', invoke([flag, dispatch], TEST_EXIT='0', TEST_REQUIRE_LIVE='1',
                             TEST_THREAD_ID=f'thread-{i}', TEST_DISPATCH_ID=dispatch, TEST_RESULT=str(self.path/f'argv-{i}.json'))))
            for dispatch, _, process in runs:
                out, err = process.communicate(timeout=30)
                self.assertEqual(process.returncode, 0, out + err)
                self.assertEqual(out.splitlines().count(f'DISPATCH_ID: {dispatch}'), 2)
        finally:
            for _, _, process in runs:
                if process.poll() is None:
                    process.kill()
                process.communicate()
        rows = {row['dispatch_id']:row for row in json.loads(log.read_bytes())}
        for dispatch, sid, _ in runs:
            self.assertEqual((rows[dispatch]['session_id'], rows[dispatch]['status'], rows[dispatch]['model']), (sid, 'completed', ''))

    @unittest.skipUnless(shutil.which('bash'), 'Bash is unavailable')
    def test_bash_launch_arguments_and_prompt_scope(self):
        bin_dir, target, prompt, result, env = self.launcher_fixture()
        old_lock = Path(env["CODEX_HOME"]) / "codex-worker-dispatches.json.lock"
        old_lock.parent.mkdir(parents=True, exist_ok=True)
        old_lock.touch()  # Left by a terminated pre-2.1 Bash launcher.
        scripts = {
            'python3':'exec "$TEST_PYTHON" "$@"',
            'codex':'exec "$TEST_PYTHON" "$TEST_STUB" "$@"',
            'git':'[[ -d "$2" && -n "$TEST_GIT_ROOT" ]] || exit 128\nprintf "%s\\n" "$TEST_GIT_ROOT"',
        }
        for name, script in scripts.items():
            path = bin_dir/name
            path.write_text('#!/usr/bin/env bash\n' + script + '\n', encoding='utf-8', newline='\n')
            path.chmod(0o755)
        env['TMPDIR'] = Path(os.path.relpath(self.path, ROOT)).as_posix()
        env['CODEX_HOME'] = env['TMPDIR']
        env['TEST_REQUIRE_LIVE'] = '1'
        launcher = [shutil.which('bash'), '-c',
                    'export PATH="$(CDPATH= cd "$TEST_BIN" && pwd -P):$PATH" CDPATH=.; '
                    'exec bash plugin/scripts/run-codex.sh "$@"',
                    'launcher', '--prompt-file', prompt.as_posix()]
        command = launcher + ['--target-path', Path(os.path.relpath(target, ROOT)).as_posix(), '--model', 'test-model']
        options = ['--dangerously-bypass-approvals-and-sandbox', '-c', 'model_reasoning_effort="medium"']
        generated = self.check_launcher(command, result, env,
                                        ['exec', '-C', str(target), *options, '--worktree', '-m', 'test-model', '--json', '-'])
        portable = self.path / 'outside PATH [codex]'
        portable.write_text('#!/usr/bin/env bash\nexport TEST_EXIT=0\nexec "$TEST_PYTHON" "$TEST_STUB" "$@"\n',
                            encoding='utf-8', newline='\n')
        portable.chmod(0o755)
        self.check_launcher(command+['--codex-path', portable.as_posix(), '--effort', 'ultra', '--speed', 'fast', '--resume', 'test-session',
                                     '--dispatch-id', '/explicit/bash'], result, dict(env, TEST_EXIT='91'),
                            ['exec', *options[:2], 'model_reasoning_effort="ultra"', '-c', 'service_tier=fast', '-m', 'test-model', 'resume', 'test-session', '--json', '-'],
                            dispatch_id='/explicit/bash')
        records = json.loads(self.dashboard.DISPATCH_LOG.read_text(encoding='utf-8'))
        self.assertEqual([d['dispatch_id'] for d in records], [generated, '/explicit/bash'])
        self.assertEqual([d['session_id'] for d in records], ['test-session', 'test-session'])
        self.assertEqual(records[-1]['prompt_preview'], 'p' * 4000)
        self.check_dispatch_log_concurrency(command[:-2], '--dispatch-id', env)
        self.check_scratch_and_sandbox_launches(launcher, result, env,
                                               ('--target-path', '--mode', '--sandbox'), 'target directory is required')

    @unittest.skipUnless(os.name == 'nt' and shutil.which('powershell'), 'Windows PowerShell is unavailable')
    def test_windows_powershell_launch_and_live_dispatch(self):
        bin_dir, target, prompt, result, env = self.launcher_fixture()
        (bin_dir/'codex.cmd').write_text('@"%TEST_PYTHON%" "%TEST_STUB%" %*\n', encoding='utf-8')
        (bin_dir/'git.cmd').write_text(
            '@if "%TEST_GIT_ROOT%"=="" (\n  @echo fatal: not a git repository 1>&2\n  @exit /b 128\n)\n'
            '@echo %TEST_GIT_ROOT%\n', encoding='utf-8',
        )
        env['PATH'] = str(bin_dir) + os.pathsep + env['PATH']
        env['TEST_REQUIRE_LIVE'] = '1'
        log = self.dashboard.DISPATCH_LOG
        log.write_text(json.dumps([{'dispatch_id':str(i)} for i in range(200)]), encoding='utf-8')
        launcher = [shutil.which('powershell'), '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                    str(ROOT/'plugin/scripts/run-codex.ps1'), '-PromptFile', str(prompt)]
        command = launcher + ['-TargetPath', str(target), '-Model', 'test-model']
        options = ['--dangerously-bypass-approvals-and-sandbox', '-c', 'model_reasoning_effort="medium"']
        self.check_launcher(command, result, env,
                            ['exec', '-C', str(target), *options, '--worktree', '-m', 'test-model', '--json', '-'])
        portable = self.path / 'outside PATH [codex].cmd'
        portable.write_text('@set "TEST_EXIT=0"\n@"%TEST_PYTHON%" "%TEST_STUB%" %*\n', encoding='utf-8')
        self.check_launcher(command+['-CodexPath', str(portable), '-Effort', 'max', '-Speed', 'standard', '-ResumeSessionId', 'test-session',
                                     '-DispatchId', 'ps:explicit'], result, dict(env, TEST_EXIT='91'),
                            ['exec', *options[:2], 'model_reasoning_effort="max"', '-c', 'service_tier=default', '-m', 'test-model', 'resume', 'test-session', '--json', '-'],
                            dispatch_id='ps:explicit')
        env.update(TEST_GIT_ROOT='', TEST_EXIT='9')
        self.check_launcher(command, result, env,
                            ['exec', '-C', str(target), *options, '--skip-git-repo-check', '-m', 'test-model', '--json', '-'],
                            expected_exit=9)
        entries = json.loads(log.read_text(encoding='utf-8'))
        self.assertEqual(len(entries), 200)
        self.assertEqual(entries[0]['dispatch_id'], '3')
        self.assertEqual([row['session_id'] for row in entries[-3:]], ['test-session'] * 3)
        self.assertEqual(entries[-2]['dispatch_id'], 'ps:explicit')
        self.assertEqual(entries[-1]['status'], 'failed')
        self.assertEqual(entries[-1]['exit_code'], 9)
        self.check_dispatch_log_concurrency(command[:-2], '-DispatchId', env)
        self.check_scratch_and_sandbox_launches(launcher, result, dict(env, TEST_GIT_ROOT=target.as_posix()),
                                               ('-TargetPath', '-Mode', '-Sandbox'), 'targetpath must be a directory')

    @unittest.skipUnless(shutil.which('node'), 'Node.js is unavailable')
    def test_rich_text_blank_bullets_and_turn_badges(self):
        script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { transformSync } = require('esbuild');
const source = fs.readFileSync('app.ts', 'utf8');
const start = source.indexOf('function esc(');
const end = source.indexOf('function applyIncoming(');
const { code } = transformSync(source.slice(start, end), { loader: 'ts' });
const languageModule = require('esbuild').buildSync({entryPoints:['language.ts'], bundle:true,
  format:'iife', globalName:'languageModule', write:false}).outputFiles[0].text;
const syntax = require('esbuild').buildSync({entryPoints:['highlighting.ts'], bundle:true,
  format:'iife', globalName:'syntax', write:false}).outputFiles[0].text;
const feed = {querySelectorAll: () => []};
const context = {
  window: {matchMedia: () => ({matches:true})},
  document: { getElementById: (id) => id === 'chat-feed' ? feed : null, querySelectorAll: () => [] },
  app: null, refreshConversationMenu: undefined, stopFeedback: new Map(), expandedKeys: new Set(), userToggledTraces: new Map(), earlierEvents: new Map(),
  GEMINI_SVG: '', OPENAI_SVG: '', DSH_SVG: '', autoFollow: false, searchQuery: '', selectedSid: null,
  pinnedTarget: null, runningAtPinRelease: null, isDshPanel: false, readOnly: false, forceReadOnly: false,
  readOnlySyncFailed: false, dispatchEnabled: () => true, showHiddenProjects: false,
};
vm.runInNewContext(languageModule + '\nObject.assign(this, languageModule);\n' + syntax + '\nObject.assign(this, syntax);\n' + code, context);
const fileRead = {tool:'read', is_shell:false, cmd:'read example.md'};
const readTurn = {prompt:'只读任务：读取项目说明', started_ms:1000, cmd_count:0, files:[]};
const largeTurn = {...readTurn, prompt:'重构跨模块的发布流程'};
const history = [{executor:'dsh', turns:[{...readTurn, status:'completed', duration_s:85, cmd_count:20}]}];
assert.ok(context.estimatedSeconds(readTurn, 'dsh', history) > context.estimatedSeconds(readTurn, 'codex', history));
assert.ok(context.estimatedSeconds(largeTurn, 'dsh', []) > context.estimatedSeconds(readTurn, 'dsh', []));
const first = context.observeRunningTurn('sample', readTurn, 'dsh', [], 1000);
assert.ok(context.meterPercent(first, 5000) < 25);
const busy = context.observeRunningTurn('sample', {...readTurn, cmd_count:21}, 'dsh', [], 42000);
assert.equal(context.meterPercent(first, 42000), context.meterPercent(busy, 42000));
assert.ok(busy.seconds > first.seconds);
assert.ok(context.meterPercent(busy, 81000) > context.meterPercent(busy, 42000));
assert.ok(context.meterPercent(busy, 3600000) < 100);
const readOutput = '<path>example.md</path>\n<type>file</type>\n<content>\n1: # Title\n2: **bold** <img src=x>\n</content>';
const readHtml = context.renderCommandOutput(fileRead, readOutput);
assert.match(readHtml, /class="read-line-number">1: <\/span><span class="hljs-section"># Title/);
assert.match(readHtml, /class="hljs-strong"/);
assert.doesNotMatch(readHtml, /<img/);
const shell = {tool:'pwsh', is_shell:true, cmd:'Get-ChildItem -Force'};
assert.match(context.highlightCommand(shell), /class="hljs-built_in">Get-ChildItem/);
assert.match(context.renderCommandOutput(shell,'@@ -1 +1 @@\n-old\n+new'), /class="diff-line diff-add"/);
assert.doesNotMatch(context.renderCommandOutput(shell,'- logging\n+ another log'), /diff-add/);
const longPrompt = 'a'.repeat(419) + '🌱' + 'b'.repeat(150);
const job = {turn_id:'t', dispatch_id:'job', cancel_token:'token', workspace_kind:'worktree',
  cwd:'/repo', status:'running', prompt:longPrompt, events:[], files:['Parser.py','parser.py'].map(path=>({path,kind:'update'}))};
context.state = {sessions:[{session_id:'s',status:'running',turns:[job]}]};
context.app = {};
context.document.querySelectorAll = selector => selector === 'details[data-key]' ?
  ['cancel:token','worktree'].map(k=>({dataset:{key:'dispatch:job:'+k},open:true})) : [];
job.launch_codex_model = 'Requested-B';
job.model = 'Observed-C';
context.render();
assert.ok(feed.innerHTML.includes('请求 Requested-B / 运行记录 Observed-C'));
delete job.model;
context.render();
assert.ok(feed.innerHTML.includes('请求 Requested-B'));
assert.ok(!feed.innerHTML.includes('Observed-C'));
assert.match(feed.innerHTML, /data-key="dispatch:job:cancel:token" open/);
assert.match(feed.innerHTML, /data-key="dispatch:job:worktree" open/);
assert.match(feed.innerHTML, /2 个文件/);
assert.ok(feed.innerHTML.includes('<p>' + 'a'.repeat(419) + '…</p>'));
assert.ok(feed.innerHTML.includes('<pre class="prompt-full">' + longPrompt + '</pre>'));
context.app = null;
context.document.querySelectorAll = () => [];
assert.equal(context.formatRichText('hello\n- \nnext'), '<p>hello<br />-<br />next</p>');
assert.equal(context.formatRichText('hello\n* \nnext'), '<p>hello<br />*<br />next</p>');
assert.match(context.formatRichText('hello\n- item\n  - sub\nnext'), /<li class="nested-li">sub<\/li><\/ul><p>next<\/p>/);
for (const [status, label, events] of [
  ['failed', '执行失败', []],
  ['aborted', '已中止', [{kind:'commentary', text:'Started'}]],
]) {
  context.state = {sessions:[{session_id:'s1', status, turns:[{turn_id:'t1', status, events}]}]};
  context.render();
  assert.ok(feed.innerHTML.includes(label));
  assert.doesNotMatch(feed.innerHTML, /正在执行|已完成执行/);
  assert.doesNotMatch(feed.innerHTML, /class="turn-progress/);
}
for (const [status, events] of [['running', []], ['completed', []],
    ['completed', [{kind:'command', cmd:'read', phase:'returned', exit_code:0, duration_s:0.24, output:'ok'}]]]) {
  for (const [executor, label] of [['codex', 'Codex'], ['dsh', 'DSH']]) {
    const turn = {turn_id:'t1', executor, status, events};
    context.state = {sessions:[{session_id:'s1', executor:executor === 'dsh' ? 'codex' : 'dsh', status, turns:[turn]}]};
    context.render();
    assert.match(feed.innerHTML, /class="trace-summary"[\s\S]*?class="turn-progress/);
    assert.ok(feed.innerHTML.includes('aria-label="' + label + ' 任务进度"'));
    assert.ok(feed.innerHTML.includes(status === 'running' ? 'aria-valuetext="执行中"' : 'aria-valuenow="100"'));
  }
}
const file = {kind:'write', path:'prior.txt', diff:''};
const written = {turn_id:'write-turn', executor:'dsh', status:'completed', events:[{kind:'file_change', changes:[file]}], files:[file]};
const session = {session_id:'uncertain-write', cwd:'/project', executor:'dsh', status:'completed', turns:[written]};
assert.equal(context.latestTaskActivity({...session, status:'running'}).text, '写入文件：prior.txt');
context.state = {sessions:[session]};
context.render();
assert.match(feed.innerHTML, /class="file-kind k-write">写入</);
assert.match(feed.innerHTML, /class="chip-mark k-write">写入</);
assert.match(feed.innerHTML, /DSH 未提供原文件状态，无法区分新建或覆盖。/);
'''
        subprocess.run([shutil.which('node'), '-e', script], cwd=ROOT/'ui-src', check=True, timeout=10)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is unavailable')
    def test_ui_groups_worktrees_by_project_key(self):
        script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { transformSync } = require('esbuild');
const source = fs.readFileSync('app.ts', 'utf8');
const contents = source.replace(/^import \{[\s\S]*?\} from '[^']+';/, '').replace('void boot();', '');
const code = require('esbuild').buildSync({stdin:{contents, loader:'ts', resolveDir:process.cwd()},
  bundle:true, format:'esm', treeShaking:false, write:false}).outputFiles[0].text;

const sidebar = {
  setAttribute(){}, classList:{toggle(){}},
  querySelectorAll() {
    this.buttons = Array.from(this.innerHTML.matchAll(/data-sid="([^"]+)"/g),
      ([, sid]) => ({ dataset: { sid } }));
    return this.buttons;
  },
};
const trigger = {focus(){}}, picker = {contains(){return true}, addEventListener(){}}, menu = {setAttribute(){}, classList:{toggle(){}}}, feed = {querySelectorAll: () => [], addEventListener(){}};
const meta = {removeAttribute(){}, setAttribute(){}, classList:{toggle(){}}};
const nodes = { 'side-list': sidebar, 'task-picker': picker, 'task-options': menu, 'task-trigger': trigger, 'chat-feed': feed, 'thread-meta': meta };
const window = {};
window.parent = window;
function session(session_id, project_key, cwd) {
  return { session_id, project_key, project_root: project_key, cwd, project: project_key.split('/').at(-1),
    model: 'default', status: 'completed', turns: [{
      turn_id: 't1', status: 'completed', prompt: session_id, events: [],
      files: [{ path: cwd + '/file.txt', kind: 'add' }],
    }] };
}
window.__INITIAL_STATE__ = { sessions: [
  session('linked', '/src/Repo', '/worktrees/linked'),
  session('main', '/src/Repo', '/src/Repo'),
] };
const context = vm.createContext({
  window, document: { getElementById: (id) => nodes[id], querySelectorAll: () => [], addEventListener(){} },
});
vm.runInContext(code + '\nwireControls(); render();', context);
const groups = () => Array.from(sidebar.innerHTML.matchAll(/<details class="proj-group"[\s\S]*?<\/details>/g), ([html]) => html);
const compactGroups = () => Array.from(menu.innerHTML.matchAll(/<details class="task-section"/g));
assert.equal(groups().length, 1);
assert.equal(compactGroups().length, 1);
assert.match(groups()[0], /class="proj-head" title="\/src\/Repo"/);
assert.ok(menu.innerHTML.includes('aria-label="Repo"'));
window.__INITIAL_STATE__.sessions[0].project = '示例项目 🌱';
window.__INITIAL_STATE__.sessions[0].display_title = '读取示例记录';
vm.runInContext('render()', context);
for (const el of [sidebar, menu]) {
  assert.ok(el.innerHTML.includes('示例项目 🌱'));
  assert.ok(el.innerHTML.includes('读取示例记录'));
}
assert.deepEqual(sidebar.buttons.map((button) => button.dataset.sid), ['linked', 'main']);
for (const sid of ['linked', 'main']) {
  assert.ok(menu.innerHTML.includes('data-sid="' + sid + '"'));
  sidebar.buttons.find((button) => button.dataset.sid === sid).onclick();
  assert.equal(vm.runInContext('selectedSid', context), sid);
}
menu.onclick({target:{closest:() => ({dataset:{sid:'linked'}})}});
assert.equal(vm.runInContext('selectedSid', context), 'linked');
assert.match(meta.innerHTML, /title="\/worktrees\/linked"/);
assert.match(feed.innerHTML, /<span>file\.txt<\/span>/);

window.__INITIAL_STATE__.sessions.push(session('separate', '/src/repo', '/src/repo'));
vm.runInContext('render()', context);
assert.equal(groups().length, 2);
assert.match(groups()[1], /data-key="proj:\/src\/repo"/);
assert.equal(compactGroups().length, 2);
assert.ok(menu.innerHTML.includes('aria-label="repo"'));
'''
        subprocess.run([shutil.which('node'), '-e', script], cwd=ROOT/'ui-src', check=True, timeout=10)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is unavailable')
    def test_ui_focus_and_poll_races(self):
        script = r'''
const assert = require('node:assert/strict');
const { randomUUID } = require('node:crypto');
const fs = require('node:fs');
const vm = require('node:vm');
const { transformSync } = require('esbuild');
const source = fs.readFileSync('app.ts', 'utf8');
assert.doesNotMatch(source, /\/api\/events/);
const contents = source.replace(/^import \{[\s\S]*?\} from '[^']+';/, '').replace('void boot();', '');
const code = require('esbuild').buildSync({stdin:{contents, loader:'ts', resolveDir:process.cwd()},
  bundle:true, format:'esm', treeShaking:false, write:false}).outputFiles[0].text;

function fixture({ web = false, search = '', controls = false } = {}) {
  const badge = {}, labels = {dataset:{}}, input = {}, scrolls = [], intervals = [], requests = [], fetches = [];
  const feed = { querySelectorAll: () => [], addEventListener(){}, children: { item: (index) => ({ scrollIntoView: () => scrolls.push(index) }) } };
  const follow = { classList: { toggle() {} }, setAttribute() {} };
  const nodes = {
    'live-pill': { classList: { toggle: (key, value) => { badge[key] = value; } } },
    'live-text': labels, 'side-search': input, 'follow-btn': follow,
    'chat-feed': feed, 'chat-scroll': { scrollTo: () => scrolls.push('bottom') },
  };
  const picks = [], policyButtons = [];
  let focused;
  const element = () => ({
    dataset:{}, attrs:{}, style:{}, events:{}, children:[], classList:{toggle(){}, add(){}, remove(){}},
    getBoundingClientRect:()=>({top:230,bottom:269,width:340,right:530}),
    addEventListener(name,fn){this.events[name]=fn}, focus(){focused=this}, closest(){return null}, matches(){return false},
    setAttribute(name,value){this.attrs[name]=value}, getAttribute(name){return this.attrs[name]},
    replaceChildren(){this.children=[]}, append(child){this.children.push(child)},
    querySelectorAll(){return this.children},
  });
  const root = element();
  const setRootAttribute = root.setAttribute.bind(root);
  root.setAttribute = (name, value) => {
    if (name.startsWith('data-')) root.dataset[name.slice(5)] = value;
    setRootAttribute(name, value);
  };
  if (controls) {
    for (const id of ['route-control','route-fast','menu-reset','full-access-note','first-choice','choice-summary','choice-speed','choice-fast',
                      'cancel-pending','reopen-choice','choice-notice','route-notice','route-message','mixed-route']) nodes[id] = element();
    Object.assign(nodes['first-choice'], {open: false, showModal() { this.open = true; }, close() { this.open = false; }});
    nodes['reopen-choice'].focus = () => {};
    nodes['route-control'].querySelector = () => null;
    for (const key of ['codex','dsh']) {
      picks.push({dataset: {routePick:key}, setAttribute() {}}, {dataset:{pick:key}, setAttribute() {}});
    }
    for (const id of ['model-title','model-entry-brand','choice-model','model-settings-btn','model-entry-value','model-entry-effort','model-preset','model-managed',
                      'model-policy','model-status','model-id','model-picker','model-picker-btn','model-preset-label',
                      'model-picker-value','model-manual','model-manual-toggle','catalog-status',
                      'model-options','model-settings','model-settings-body','model-confirm']) nodes[id] = element();
    policyButtons.push(...['inherit_only','allow_override'].map(modelPolicy => Object.assign(element(), {dataset:{modelPolicy}})));
    Object.assign(nodes['model-settings'], {
      showModal(){this.open=true}, close(){this.open=false;this.events.close()},
      querySelectorAll(){return policyButtons},
    });
    nodes.fast = {setAttribute(k,v) { this[k]=v; }, getAttribute(k) { return this[k]; }};
  }
  const bridge = { connect: async () => {}, close: async () => {}, getHostContext: () => ({}), callServerTool: (args) => new Promise((resolve) => requests.push({ args, resolve })) };
  for (const id of ['release-update','release-message','release-toast','release-action','major-upgrade','major-title','major-message','major-dismiss','check-update-btn','menu-check-update']) nodes[id] = {};
  for (const id of ['release-current','release-title','release-link','release-empty','release-major','release-later','release-install']) nodes[id] = {};
  nodes['release-dialog'] = {open:false, showModal() { this.open = true; }, close() { this.open = false; }};
  nodes['release-notes'] = {replaceChildren(...items) { this.items = items; }};
  const window = {addEventListener(){}, clearTimeout(){}, setTimeout(_fn, delay){intervals.push(delay);return 0}, setInterval: (_fn, delay) => intervals.push(delay)};
  window.parent = web ? window : {};
  const context = vm.createContext({
    window, location: { search }, URLSearchParams, AbortSignal, App: function () { return bridge; },
    fetch: async (url) => {
      fetches.push(url);
      return { ok: url.startsWith('/api/state?'), json: async () => ({ sessions: [] }) };
    },
    setTimeout: (fn) => fn(),
    setInterval: (_fn, delay) => intervals.push(delay),
    document: { addEventListener() {}, createElement: element, get activeElement() {return focused}, querySelector: () => null, getElementById: (id) => nodes[id], querySelectorAll: (s) => s.includes('#side-search') ? [input] : s.includes('[data-route-pick]') ? picks : controls && s === '[data-fast]' ? [nodes.fast] : [], documentElement: root },
  });
  vm.runInContext(code + '\nif(app){bindHost(app);connected=true;}', context);
  const read = (expression) => vm.runInContext(expression, context);
  const query = (value) => { input.value = value; input.oninput(); };
  return { read, bridge, query, input, follow, badge, feed, scrolls, intervals, requests, fetches, nodes, picks, policyButtons, element };
}

function turn(turn_id, status, dispatch_id) {
  return { turn_id, status, dispatch_id, prompt: `task ${turn_id}`, final_message: '', events: [], files: [] };
}
function session(session_id, project, turns) {
  return { session_id, project, cwd: project, model: 'default', status: turns.at(-1).status, turns };
}

(async () => {
  for (const web of [false, true]) {
    const clock = fixture({web});
    clock.read(`let tick = 1000; Date.now = () => tick;
      const timer = {dataset:{start:'0'},textContent:''};
      let animations = 0;
      const fill = {dataset:{meterKey:'clock'},style:{},getAnimations:()=>[], animate(){animations++}};
      window.matchMedia = () => ({matches:false});
      document.querySelectorAll = s => s === '.live-timer' ? [timer] : s.includes('.turn-fill') ? [fill] : [];
      observeRunningTurn('clock', undefined, 'codex', [], tick);
      let heartbeat = {changed:false,fingerprint:'same'};
      let failing = false;
      fetch = async () => ({ok:!failing, json:async()=>heartbeat});`);
    const pollClock = async (stamp, fail) => {
      clock.read('tick='+stamp+'; failing='+fail);
      const promise = clock.read('pollNow()');
      if (!web) clock.requests.at(-1).resolve({isError:fail, structuredContent:{changed:false,fingerprint:'same'}});
      await promise;
      clock.read('updateLiveTimers(); paintRunningMeters()');
    };
    await pollClock(5000, false);
    const width = clock.read('fill.style.width');
    const count = clock.read('animations');
    for (const stamp of [9000,45000]) {
      await pollClock(stamp, true);
      assert.equal(clock.read('timer.textContent'), '5秒');
      assert.equal(clock.read('fill.style.width'), width);
      assert.equal(clock.read('animations'), count);
    }
    await pollClock(48000, false);
    assert.equal(clock.read('timer.textContent'), '48秒');
    assert.ok(clock.read('animations') > count);
    assert.ok(parseFloat(clock.read('fill.style.width')) > parseFloat(width));

    const multi = fixture({web});
    const closing = {...turn('first','completed','closing'),worker_running:true,cancel_token:randomUUID()};
    const preparing = {...turn('second','running','prep'),cancel_token:randomUUID()};
    const done = turn('last','completed','done');
    const history = {sessions:[session('shared','test',[closing,preparing,done])]};
    multi.read(`window.matchMedia = () => ({matches:true}); applyIncoming(${JSON.stringify(history)})`);
    assert.match(multi.feed.innerHTML, new RegExp(String.raw`<details[^>]*:cancel:${closing.cancel_token}"[^>]*>\s*<summary>中止本单</summary><button[^>]+data-stop-job="closing" data-run="${closing.cancel_token}"`));
    assert.ok(multi.feed.innerHTML.includes(`data-stop-job="prep" data-run="${preparing.cancel_token}"`));
    assert.doesNotMatch(multi.feed.innerHTML, /data-stop-job="done"/);
  }
  const panel = fixture({controls: true});
  panel.read('wireControls()');
  const {nodes, picks} = panel;
  const bound = {sessions: [], conversation_id:'chat-A', write_sandbox:'full-access', configured_fast:true, codex_model_policy:'inherit_only',
                 capabilities:{dispatch:true}, executors:{codex:{available:true},dsh:{available:true}}};
  const pending = {...bound, pending_choice:{dispatch_id:'first',prompt:'Read project'}};
  {
    const ui = fixture({controls:true});
    ui.read('window.matchMedia = () => ({matches:true}); wireControls()');
    const push = data => ui.bridge.ontoolresult({structuredContent:data});
    const finish = async (request, data, isError=false) => {
      request.resolve({structuredContent:data,isError});
      await new Promise(resolve => setImmediate(resolve));
    };
    const dialog = ui.nodes['first-choice'], notice = ui.nodes['route-notice'];
    const choose = executor => ui.picks.find(b => b.dataset.pick === executor).onclick();
    const job = {...session('native','repo',[turn('run','running','first')]), conversation_id:'chat-A'};
    const running = {...bound,route_executor:'codex',sessions:[job]};
    // A restored host result is verified before an executor can be selected.
    push(pending);
    assert.equal(dialog.open,false);
    assert.equal(ui.requests.at(-1).args.arguments.dispatch_id,'first');
    await finish(ui.requests.at(-1), pending);
    assert.equal(dialog.open,true);
    ui.read('void pollNow()');
    const oldPoll = ui.requests.at(-1);
    choose('codex');
    const confirm = ui.requests.at(-1);
    assert.equal(confirm.args.name,'confirm_monitor_dispatch');
    assert.equal(dialog.open,false);
    assert.equal(notice.hidden,false);
    assert.match(ui.nodes['route-message'].textContent,/正在派给 Codex/);
    choose('codex'); choose('dsh');
    await finish(oldPoll, pending);
    push(pending);
    assert.equal(dialog.open,false);
    assert.equal(ui.requests.filter(r=>r.args.name==='confirm_monitor_dispatch').length,1);
    // Other pending tasks remain reachable while the chosen task is visible.
    const second = {...running,pending_choice:{dispatch_id:'second',prompt:'Other task'}};
    ui.read('void pollNow()');
    await finish(ui.requests.at(-1), second);
    assert.equal(ui.read('selectedSid'),'native');
    assert.equal(dialog.open,false);
    assert.equal(ui.nodes['reopen-choice'].hidden,false);
    await finish(confirm,{...running,focus_dispatch_id:'first'});
    push(pending);
    assert.equal(ui.read('state.pending_choice.dispatch_id'),'second');
    ui.nodes['reopen-choice'].onclick();
    choose('dsh');
    await finish(ui.requests.at(-1),{error:'DSH 暂时不可用'},true);
    assert.equal(ui.requests.at(-1).args.name,'get_codex_state');
    await finish(ui.requests.at(-1),{error:'暂时离线'},true);
    // A failed check, a replay and a fingerprint-only heartbeat cannot authorize a retry.
    push(second);
    assert.equal(dialog.open,false);
    assert.equal(ui.nodes['reopen-choice'].hidden,true);
    assert.match(ui.nodes['route-message'].textContent,/核实|确认/);
    const count = ui.requests.length;
    choose('codex');
    assert.equal(ui.requests.length,count);
    for (const unusable of [{changed:false,fingerprint:'cached'}, {...second,conversation_id:'chat-B'}]) {
      ui.read('void pollNow()');
      assert.equal(ui.requests.at(-1).args.arguments.dispatch_id,'second');
      assert.equal(ui.requests.at(-1).args.arguments.last_fingerprint,'');
      await finish(ui.requests.at(-1),unusable);
      assert.equal(dialog.open,false);
    }
    ui.read('void pollNow()');
    await finish(ui.requests.at(-1),second);
    assert.equal(dialog.open,true);
    assert.match(ui.nodes['choice-notice'].textContent,/DSH 暂时不可用/);
    choose('codex');
    const retried = ui.requests.at(-1);
    assert.equal(retried.args.arguments.dispatch_id,'second');
    ui.read("selectSession('native')");
    const other = {...session('other','repo',[turn('try','running','second')]),conversation_id:'chat-A'};
    await finish(retried,{...running,sessions:[job,other],focus_dispatch_id:'second'});
    assert.equal(ui.read('selectedSid'),'native');
    assert.equal(dialog.open,false);
    const restored = fixture({controls:true});
    restored.read('window.matchMedia = () => ({matches:true}); wireControls()');
    restored.bridge.ontoolresult({structuredContent:pending});
    assert.equal(restored.nodes['first-choice'].open,false);
    await finish(restored.requests.at(-1),running);
    assert.equal(restored.read('selectedSid'),'native');
    assert.equal(restored.nodes['first-choice'].open,false);
    const reading = fixture({controls:true});
    reading.read('window.matchMedia = () => ({matches:true}); wireControls()');
    const history = ['old-1','old-2'].map(id => ({...session(id,'repo',[turn(id,'completed',id)]),conversation_id:'chat-A'}));
    reading.bridge.ontoolresult({structuredContent:{...pending,sessions:history}});
    const beforeSelection = reading.requests.at(-1);
    reading.read("selectSession('old-2')");
    const afterSelection = reading.requests.at(-1);
    // The earlier, bounded page may omit the task the user just selected.
    await finish(beforeSelection,running);
    assert.equal(reading.read('selectedSid'),'old-2');
    assert.equal(afterSelection.args.arguments.session_id,'old-2');
    await finish(afterSelection,{...running,sessions:[job,...history]});
    assert.equal(reading.read('selectedSid'),'old-2');
    assert.equal(reading.nodes['first-choice'].open,false);
    // A lost acknowledgment can also resolve to an already running task.
    const lost = fixture({controls:true});
    lost.read('window.matchMedia = () => ({matches:true}); wireControls()');
    lost.bridge.ontoolresult({structuredContent:pending});
    await finish(lost.requests.at(-1),pending);
    lost.picks.find(b => b.dataset.pick === 'codex').onclick();
    await finish(lost.requests.at(-1),{error:'回执丢失'},true);
    await finish(lost.requests.at(-1),{error:'离线'},true);
    lost.read('void pollNow()');
    await finish(lost.requests.at(-1),second);
    assert.equal(lost.read('selectedSid'),'native');
    assert.equal(lost.nodes['first-choice'].open,false);
    assert.equal(lost.nodes['reopen-choice'].hidden,false);
    lost.bridge.ontoolresult({structuredContent:pending});
    assert.equal(lost.read('state.pending_choice.dispatch_id'),'second');
    assert.equal(lost.requests.filter(r => r.args.name === 'confirm_monitor_dispatch').length,1);
  }
  const reply = async (data) => {
    panel.requests.at(-1).resolve({structuredContent: data});
    await new Promise(resolve => setImmediate(resolve));
  };
  const pickerPanel = fixture({controls: true});
  pickerPanel.read('wireControls()');
  const openPickerProject = (conversation_id, catalog_cwd) => pickerPanel.bridge.ontoolresult({
    structuredContent: {...bound, conversation_id, catalog_cwd, codex_model_policy:'allow_override'}
  });
  openPickerProject('chat-A', '/projects/one');
  pickerPanel.read('pollNow()');
  assert.equal(pickerPanel.requests.at(-1).args.arguments.cwd, '/projects/one');
  pickerPanel.requests.at(-1).resolve({structuredContent: {...bound, codex_model_policy:'allow_override'}});
  await new Promise(resolve => setImmediate(resolve));
  pickerPanel.nodes['model-settings-btn'].onclick();
  const firstCatalog = pickerPanel.requests.at(-1);
  assert.equal(firstCatalog.args.arguments.cwd, '/projects/one');
  openPickerProject('chat-A', '/projects/two');
  const secondCatalog = pickerPanel.requests.at(-1);
  assert.equal(secondCatalog.args.arguments.cwd, '/projects/two');
  secondCatalog.resolve({structuredContent:{models:[{model:'project-two'}]}});
  firstCatalog.resolve({structuredContent:{models:[{model:'project-one'}]}});
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(pickerPanel.nodes['model-options'].children.map(e => e.dataset.model), ['project-two']);
  openPickerProject('chat-B', undefined);
  pickerPanel.nodes['model-settings-btn'].onclick();
  assert.equal(pickerPanel.requests.at(-1).args.arguments.conversation_id, 'chat-B');
  assert.equal(pickerPanel.requests.at(-1).args.arguments.cwd, undefined);
  panel.read('pollNow()');
  assert.equal(panel.requests.at(-1).args.arguments.conversation_id, undefined);
  await reply(bound);
  assert.equal(nodes['route-control'].hidden, false);
  assert.equal(nodes['route-fast'].hidden, true);
  assert.equal(nodes['model-settings-btn'].hidden, false);
  nodes['model-settings-btn'].onclick();
  assert.equal(nodes['model-settings'].open, true);
  nodes['model-settings'].close();
  panel.read('applyIncoming('+JSON.stringify(pending)+')');
  assert.equal(nodes['first-choice'].open, true);
  nodes['cancel-pending'].onclick();
  assert.equal(panel.requests.at(-1).args.name, 'cancel_pending_dispatch');
  assert.equal(panel.requests.at(-1).args.arguments.dispatch_id, 'first');
  assert.equal(panel.requests.at(-1).args.arguments.conversation_id, 'chat-A');
  await reply(bound);
  assert.equal(nodes['first-choice'].open, false);
  panel.read('applyIncoming('+JSON.stringify(pending)+')');
  nodes['first-choice'].oncancel({preventDefault(){}});
  panel.read('applyIncoming(state)');
  assert.equal(nodes['first-choice'].open, false);
  assert.equal(nodes['reopen-choice'].hidden, false);
  nodes['reopen-choice'].onclick();
  const firstFast = nodes['choice-fast'];
  assert.equal(firstFast.getAttribute('aria-checked'), 'false');
  assert.match(firstFast.title, /本单使用标准速度/);
  const beforeSpeed = panel.requests.length;
  firstFast.onclick();
  panel.read('applyIncoming(state)');
  assert.equal(firstFast.getAttribute('aria-checked'), 'true');
  assert.equal(panel.requests.length, beforeSpeed);
  picks.find(b => b.dataset.pick === 'dsh').onclick();
  assert.equal(panel.requests.at(-1).args.name, 'confirm_monitor_dispatch');
  assert.equal(panel.requests.at(-1).args.arguments.conversation_id, 'chat-A');
  assert.equal(panel.requests.at(-1).args.arguments.codex_speed, undefined);
  const saved = {...bound, next_codex_speed:'standard'};
  await reply({...saved, route_executor:'dsh', focus_dispatch_id:'first'});
  assert.equal(nodes['first-choice'].open, false);
  assert.equal(nodes['route-control'].hidden, false);
  assert.equal(nodes['route-fast'].hidden, true);
  assert.equal(nodes['menu-reset'].hidden, true);
  picks.find(b => b.dataset.routePick === 'codex').onclick();
  assert.equal(panel.requests.at(-1).args.name, 'set_monitor_executor');
  await reply({...saved, route_executor:'codex'});
  assert.equal(nodes['route-fast'].hidden, false);
  assert.equal(nodes['menu-reset'].hidden, false);
  assert.equal(nodes.fast['aria-checked'], 'false');
  nodes.fast.onclick();
  assert.equal(panel.requests.at(-1).args.arguments.speed, 'fast');
  assert.equal(panel.requests.at(-1).args.arguments.dispatch_id, undefined);
  await reply({...saved, route_executor:'codex', next_codex_speed:'fast'});

  function verifyFirstSpeed({configured, requested, queued, initial = false, clicks = 0, expected}) {
    const ui = fixture({controls:true});
    ui.read('wireControls()');
    ui.read('applyIncoming('+JSON.stringify({...pending, configured_fast:configured, next_codex_speed:queued,
      pending_choice:{...pending.pending_choice, codex_speed:requested}})+')');
    const toggle = ui.nodes['choice-fast'];
    assert.equal(toggle.getAttribute('aria-checked'), String(initial));
    for (let i = 0; i < clicks; i++) toggle.onclick();
    assert.equal(toggle.getAttribute('aria-checked'), String(expected === 'fast'));
    assert.equal(ui.requests.length, 0);
    ui.picks.find(b => b.dataset.pick === 'codex').onclick();
    assert.equal(ui.requests.length, 1);
    assert.equal(ui.requests[0].args.arguments.codex_speed, expected);
    assert.equal(ui.requests[0].args.arguments.conversation_speed, clicks ? expected : undefined);
    assert.equal(ui.requests[0].args.arguments.dispatch_id, 'first');
  }
  for (const configured of [true, false, null]) verifyFirstSpeed({configured, expected:'standard'});
  verifyFirstSpeed({configured:true, clicks:1, expected:'fast'});
  verifyFirstSpeed({configured:true, clicks:2, expected:'standard'});
  verifyFirstSpeed({configured:false, requested:'fast', initial:true, expected:'fast'});
  verifyFirstSpeed({configured:true, queued:'fast', initial:true, clicks:1, expected:'standard'});
  verifyFirstSpeed({configured:true, requested:'standard', queued:'fast', expected:'standard'});
  verifyFirstSpeed({configured:true, requested:'inherit', expected:'standard'});
  assert.equal(nodes['model-settings-btn'].hidden, false);
  nodes['model-settings-btn'].onclick();
  assert.equal(nodes['model-settings'].open, true);
  assert.equal(nodes['model-picker-btn'].disabled, true);
  assert.equal(nodes['model-manual-toggle'].hidden, true);
  assert.equal(panel.requests.at(-1).args.name, 'list_codex_models');
  await reply({models:[{model:'vendor/A',displayName:'Example A'},{model:'vendor/B',displayName:'Example B'}]});
  const allow = panel.policyButtons[1];
  const beforeEdits = panel.requests.length;
  nodes['model-policy'].events.click({target:{closest:()=>allow}});
  assert.equal(panel.requests.length, beforeEdits);
  const unlocked = {...saved, route_executor:'codex', codex_model_policy:'allow_override'};
  assert.equal(allow.attrs['aria-pressed'], 'true');
  const picker = nodes['model-picker-btn'];
  const list = nodes['model-options'];
  const [modelA, modelB] = list.children;
  assert.deepEqual(list.children.map(e=>[e.dataset.model,e.textContent]), [['vendor/A','vendor/A'],['vendor/B','vendor/B']]);
  const chooseModel = option => list.events.click({target:{closest:()=>option}});
  picker.onclick();
  assert.equal(list.hidden, false);
  chooseModel(modelA);
  assert.equal(panel.requests.length, beforeEdits);
  assert.equal(nodes['model-picker-value'].textContent, 'vendor/A');
  assert.equal(nodes['model-settings-btn'].title, '当前对话的 Codex 模型：跟随配置，思考强度：智能分档');
  picker.onclick();
  assert.equal(list.children.length, 2);
  assert.equal(modelA.attrs['aria-selected'], 'true');
  nodes['model-picker'].events.keydown({key:'ArrowDown',preventDefault(){},stopPropagation(){}});
  assert.equal(panel.read('document.activeElement.dataset.model'), 'vendor/B');
  chooseModel(modelB);
  assert.equal(panel.requests.length, beforeEdits);
  nodes['model-manual-toggle'].onclick();
  assert.equal(nodes['model-id'].value, 'vendor/B');
  nodes['model-id'].value = 'draft';
  panel.read("applyIncoming({...state,default_codex_model:'updated'})");
  assert.equal(nodes['model-id'].value, 'draft');
  nodes['model-manual-toggle'].onclick();
  nodes['model-manual-toggle'].onclick();
  assert.equal(nodes['model-id'].value, 'vendor/B');
  nodes['model-id'].value = '-invalid';
  nodes['model-confirm'].onclick();
  assert.equal(panel.read("document.activeElement === document.getElementById('model-id')"), true);
  assert.equal(nodes['model-id'].attrs['aria-invalid'], 'true');
  assert.match(nodes['model-status'].textContent, /模型 ID/);
  assert.match(fs.readFileSync('../plugin/ui/app.html','utf8'), /id="model-id"[^>]*aria-describedby="model-status"/);
  nodes['model-manual-toggle'].onclick();
  picker.onclick();
  nodes['model-picker'].events.keydown({key:'Escape',preventDefault(){},stopPropagation(){}});
  assert.equal(list.hidden, true);
  assert.equal(nodes['model-settings'].open, true);
  nodes['model-manual-toggle'].onclick();
  nodes['model-id'].value = '';
  nodes['model-id'].oninput();
  assert.equal(panel.requests.length, beforeEdits);
  nodes['model-confirm'].onclick();
  assert.equal(panel.requests.at(-1).args.name, 'save_codex_model_settings');
  assert.equal(panel.requests.at(-1).args.arguments.policy, 'allow_override');
  assert.equal(panel.requests.at(-1).args.arguments.model, '');
  await reply({...unlocked,default_codex_model:null});
  assert.equal(nodes['model-picker-value'].textContent, '选择模型');
  assert.equal(nodes['model-entry-value'].textContent, '自定义');
  assert.equal(nodes['model-settings'].open, false);
  nodes['model-settings-btn'].onclick();
  await reply({models:[],error:'offline'});
  assert.equal(nodes['model-manual'].hidden, false);
  nodes['model-id'].value = 'manual/A';
  nodes['model-confirm'].onclick();
  assert.equal(panel.requests.at(-1).args.arguments.model, 'manual/A');
  await reply({...unlocked,default_codex_model:'manual/A'});
  panel.read("applyIncoming({...state,codex_model_policy:'inherit_only'})");
  assert.equal(nodes['model-settings-btn'].title, '当前对话的 Codex 模型：跟随配置，思考强度：智能分档');
  panel.read("applyIncoming({...state,codex_model_policy:'allow_override',route_executor:'dsh'})");
  assert.equal(nodes['model-settings'].open, false);
  assert.equal(nodes['model-settings-btn'].hidden, true);
  panel.read("applyIncoming({...state,route_executor:'codex',executors:{codex:{available:false},dsh:{available:true}}})");
  assert.equal(nodes['model-settings-btn'].hidden, true);
  panel.read("applyIncoming({...state,route_executor:'dsh',executors:{codex:{available:true},dsh:{available:false}},model_policy_managed:true})");
  assert.equal(nodes['model-settings-btn'].hidden, false);
  nodes['model-settings-btn'].onclick();
  assert.equal(nodes['model-managed'].hidden, false);
  assert.equal(allow.disabled, true);
  await reply({models:[]});
  assert.equal(nodes['model-id'].value, 'manual/A');
  const f = fixture();
  f.read('wireControls()');
  const send = (sessions, extra = {}) => f.bridge.ontoolresult({ structuredContent: { sessions, ...extra } });
  const stale = f.read('pollNow()');
  const existing = session('existing', 'existing project', [turn('old', 'running')]);
  const queued = session('job', 'cache', [turn('pending', 'running', 'job')]);
  send([existing]);
  f.query('existing');
  send([existing, queued], { focus_session_id: 'existing', focus_dispatch_id: 'job', fingerprint: 'opened' });
  assert.equal(f.read('selectedSid'), 'job');
  assert.equal(f.input.value, '');
  assert.equal(f.read('searchQuery'), '');
  assert.match(f.read('lastSessionTurnKey'), /^job:pending:/);
  f.requests[0].resolve({ structuredContent: { sessions: [existing], fingerprint: 'stale' } });
  await stale;
  assert.equal(f.read('selectedSid'), 'job');
  assert.equal(f.read('lastFingerprint'), 'opened');

  const poll = async (content, isError = false) => {
    const result = f.read('pollNow()');
    const request = f.requests.at(-1);
    request.resolve({ structuredContent: content, isError });
    await result;
    return request.args.arguments;
  };
  const real = session('real', 'cache', [turn('target-turn', 'running', 'job'), turn('other-turn', 'running', 'other')]);
  const detect = fixture();
  const oldPoll = detect.read('pollNow()');
  detect.read('refreshExecutors = true; void pollNow()');
  detect.requests[0].resolve({structuredContent: {sessions: []}});
  await oldPoll;
  for (const expected of [true, true, false]) {
    const request = detect.read('pollNow()');
    const pending = detect.requests.at(-1);
    assert.equal(pending.args.arguments.refresh_executors, expected);
    if (detect.requests.length === 2) detect.read('refreshExecutors = true; void pollNow()');
    pending.resolve({structuredContent: {sessions: []}});
    await request;
  }
  const focusedArgs = await poll({ sessions: [existing, real], fingerprint: 'migrated' });
  assert.equal(focusedArgs.session_id, 'existing');
  assert.equal(focusedArgs.dispatch_id, 'job');
  assert.equal(f.read('selectedSid'), 'real');
  assert.equal(f.scrolls.at(-1), 0);

  f.query('cache');
  send([existing, real], { focus_dispatch_id: 'job' });
  assert.equal(f.input.value, 'cache');
  f.query('existing');
  await poll({ sessions: [existing, real] });
  assert.equal(f.input.value, 'existing');
  send([existing], { focus_dispatch_id: 'future' });
  assert.equal(f.input.value, 'existing');
  const future = session('future-real', 'other project', [turn('future-turn', 'running', 'future')]);
  await poll({ sessions: [existing, future] });
  assert.equal(f.input.value, '');
  assert.equal(f.read('selectedSid'), 'future-real');

  const done = session('future-real', 'other project', [turn('future-turn', 'aborted', 'future')]);
  await poll({ sessions: [existing, done] });
  assert.equal(f.read('pinnedTarget'), null);
  assert.equal(f.read('selectedSid'), 'future-real');
  await poll({ sessions: [existing, done] });
  assert.equal(f.read('selectedSid'), 'future-real');
  const manual = session('manual', 'CLI', [turn('new', 'running')]);
  const heldArgs = await poll({ sessions: [existing, manual, done] });
  assert.equal(heldArgs.session_id, 'future-real');
  assert.equal(heldArgs.dispatch_id, '');
  assert.equal(f.read('selectedSid'), 'manual');

  send([existing, real], { focus_dispatch_id: 'job' });
  f.read("selectSession('existing')");
  assert.equal(f.read('pinnedTarget'), null);
  assert.equal(f.read('selectedSid'), 'existing');
  send([existing, real], { focus_dispatch_id: 'job' });
  f.follow.onclick();
  assert.equal(f.read('pinnedTarget'), null);
  assert.equal(f.read('autoFollow'), false);
  const html = f.feed.innerHTML;
  f.bridge.ontoolresult({ isError: true, structuredContent: { sessions: [] } });
  assert.equal(f.badge.offline, true);
  assert.equal(f.read('autoFollow'), false);
  assert.equal(f.read('selectedSid'), 'real');
  assert.equal(f.feed.innerHTML, html);
  await poll({ sessions: [] }, true);
  assert.equal(f.feed.innerHTML, html);
  await poll({ sessions: 'invalid', fingerprint: 'malformed' });
  await poll({ sessions: [{ ...real, turns: [{ ...real.turns[0], events: 'invalid' }] }], fingerprint: 'malformed' });
  assert.equal(f.feed.innerHTML, html);
  assert.notEqual(f.read('lastFingerprint'), 'malformed');
  assert.equal(f.badge.offline, true);

  const updates = fixture();
  const toast = updates.nodes['release-toast'], bar = updates.nodes['release-update'];
  toast.textContent = '';
  const timers = new Map();
  const clock = updates.read('window');
  let timerId = 0;
  clock.setTimeout = (run, delay) => { timers.set(++timerId, {run, delay}); return timerId; };
  clock.clearTimeout = id => timers.delete(id);

  const updatePanel = updates.read('wireUpdates(updateRequest)');
  const settleCheck = async (state) => {
    updates.requests.at(-1).resolve({structuredContent: {installed_version: '2.1.1', ...state}});
    await new Promise(resolve => setImmediate(resolve));
  };
  updatePanel.opened();
  await settleCheck({});
  assert.equal(toast.textContent, '');
  assert.equal(bar.hidden, true);

  const wide = updates.nodes['check-update-btn'], narrow = updates.nodes['menu-check-update'];
  for (const button of [wide, narrow]) {
    const before = updates.requests.length;
    assert.equal(button.hidden, false);
    button.onclick();
    assert.equal(updates.requests.length, before + 1);
    const request = updates.requests.at(-1);
    assert.equal(request.args.name, 'check_monitor_update');
    assert.equal(wide.disabled, true);
    assert.equal(narrow.disabled, true);
    wide.onclick();
    assert.equal(updates.requests.length, before + 1);
    assert.equal(toast.textContent, '正在检查 GitHub 正式版…');
    assert.equal(bar.hidden, true);
    await settleCheck({latest_release_version:'2.1.1'});
    assert.equal(toast.textContent, '已经是最新版 v2.1.1');
    assert.equal(bar.hidden, true);
    assert.equal(timers.size, 1); // Checking again replaces the preceding toast's timeout.
    assert.equal(wide.disabled, false);
    assert.equal(narrow.disabled, false);
  }
  const expiry = timers.values().next().value;
  assert.equal(expiry.delay, 3000);
  expiry.run();
  assert.equal(toast.textContent, '');
  wide.onclick();
  await settleCheck({installed_version:'2.3.5', latest_release_version:'2.3.4'});
  assert.equal(toast.textContent, '已经是最新版 v2.3.5');
  narrow.onclick();
  await settleCheck({installed_version:'2.3.5'});
  assert.equal(toast.textContent, '已经是最新版 v2.3.5');

  wide.onclick();
  await settleCheck({check_error: '暂时无法检查 GitHub 版本'});
  assert.equal(toast.textContent, '暂时无法检查 GitHub 版本');
  assert.equal(bar.hidden, true);
  narrow.onclick();
  const offer = {available_version: '2.1.4', release_highlights:['工作副本支持 Git 子模块']};
  await settleCheck(offer);
  assert.equal(toast.textContent, '');
  assert.equal(timers.size, 0);
  assert.equal(bar.hidden, true);
  const dialog = updates.nodes['release-dialog'];
  assert.equal(dialog.open, true);
  assert.equal(updates.nodes['release-notes'].items[0].textContent, offer.release_highlights[0]);
  assert.equal(updates.nodes['release-install'].textContent, '更新到 v2.1.4');
  const requestsBeforeDefer = updates.requests.length;
  updates.nodes['release-later'].onclick();
  assert.equal(dialog.open, false);
  assert.equal(updates.requests.length, requestsBeforeDefer);
  wide.onclick();
  await settleCheck(offer);
  assert.equal(dialog.open, true);
  updates.nodes['release-install'].onclick();
  assert.equal(dialog.open, false);
  assert.equal(updates.requests.at(-1).args.name, 'install_monitor_update');
  assert.equal(updates.requests.at(-1).args.arguments.version, '2.1.4');
  await settleCheck({installed_version:'2.1.4', reload_required:true});
  assert.equal(bar.hidden, false);

  const demo = fixture({ web: true, controls: true, search: '?demo=1&theme=dark&lang=en' });
  const languageButton = Object.assign(demo.element(), {dataset:{language:'zh-CN'}});
  Object.assign(demo.nodes, {
    'theme-btn': demo.element(),
    'refresh-btn': demo.element(),
    'language-dialog': {open:true, querySelectorAll: () => [languageButton], close() { this.open = false; }},
  });
  await demo.read('boot()');
  assert.equal(demo.read('state.sessions.length'), 2);
  assert.equal(demo.read('state.sessions.map(s => s.executor).join()'), 'codex,dsh');
  assert.equal(demo.read('language'), 'en');
  assert.equal(demo.read('document.documentElement.dataset.theme'), 'dark');
  assert.equal(demo.nodes['route-control'].hidden, false);
  assert.equal(demo.nodes['model-entry-value'].textContent, 'gpt-6.2-astra');
  demo.nodes.fast.onclick();
  assert.equal(demo.nodes.fast.getAttribute('aria-checked'), 'false');
  demo.picks.find(b => b.dataset.routePick === 'dsh').onclick();
  assert.equal(demo.read('state.route_executor'), 'dsh');
  assert.equal(demo.nodes['model-entry-value'].textContent, 'deepseek/deepseek-chat');
  languageButton.onclick();
  assert.equal(demo.read('language'), 'zh-CN');
  demo.nodes['theme-btn'].onclick();
  assert.equal(demo.read('document.documentElement.dataset.theme'), 'light');
  demo.query('session cookie');
  assert.equal(demo.read('selectedSid'), 'demo-2');
  demo.nodes['refresh-btn'].onclick();
  await demo.read('pollNow()');
  assert.equal(demo.read('state.sessions.length'), 2);
  assert.equal(demo.intervals.length, 0);
  assert.deepEqual(demo.fetches, []);
  const web = fixture({ web: true });
  await web.read('boot()');
  assert.ok(web.intervals.includes(800));
  assert.ok(web.intervals.includes(6 * 60 * 60 * 1000));
  assert.equal(web.badge.offline, false);
})().catch((error) => { console.error(error); process.exitCode = 1; });
'''
        subprocess.run([shutil.which('node'), '--input-type=commonjs', '-'], input=script,
                       encoding='utf-8', cwd=ROOT/'ui-src', check=True, timeout=10)

if __name__ == '__main__': unittest.main()
