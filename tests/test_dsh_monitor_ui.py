import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]


def chromium():
    candidates = [shutil.which(name) for name in ('chromium', 'google-chrome', 'chrome', 'msedge')]
    for base in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
        for name in ('Google/Chrome/Application/chrome.exe', 'Microsoft/Edge/Application/msedge.exe'):
            candidates.append(Path(os.environ.get(base, '')) / name)
    return next((str(path) for path in candidates if path and Path(path).is_file()), None)


def session(sid, conversation, dispatch, *, project='demo', codex=False):
    turn = {
        'turn_id': f'turn-{sid}', 'dispatch_id': dispatch, 'conversation_id': conversation,
        'executor': 'codex' if codex else 'dsh', 'status': 'completed', 'started_ms': 1765600000000,
        'started_fmt': '2026-12-13 10:00:00', 'ended_fmt': '2026-12-13 10:00:03',
        'duration_s': 3, 'model': 'gpt-5.2-codex' if codex else 'deepseek-v4-really-long-model-id-for-wrapping',
        'effort': 'high', 'cwd': f'/{project}', 'prompt': f'task in {conversation}',
        'final_message': 'done', 'files': [], 'events': [], 'cmd_count': 0,
    }
    if codex:
        turn.update(native_session_id=f'native-{sid}', can_continue=True,
                    compact_action={'state': 'idle', 'turn_id': f'action-{sid}'},
                    codex_context={'used': 50_000, 'window': 200_000, 'updated_ms': 1765600000000})
    return {
        'session_id': sid, 'conversation_id': conversation, 'dispatch_ids': [dispatch],
        'direction': 'local_codex' if codex else 'ag_to_dsh', 'executor': 'codex' if codex else 'dsh',
        'project': project, 'project_key': f'/{project}',
        'project_root': f'/{project}', 'cwd': f'/{project}',
        'model': turn['model'], 'effort': 'high',
        'tokens_used': 120, 'status': 'completed', 'updated_ms': 1765600000000,
        'turns': [turn],
    }


class DshServer(BaseHTTPRequestHandler):
    panel = (ROOT / 'plugin/ui/app.html').read_bytes()
    state = {
        'delete': False, 'preview_reason': '', 'preview_scope': '', 'commit_reason': '',
        'requests': [], 'deletes': [], 'polls': 0, 'remove': set(),
        'hidden': [], 'project_posts': [],
        'compact': True, 'codex_session': False, 'sandbox': 'workspace-write', 'pending': False,
        'auth_mode': False, 'active_conversation': 'conv-a', 'tokens': {}, 'revoked': set(),
        'claims': [], 'generation': 1, 'token_seq': 0, 'project_tokens': [],
        'state_tokens': [],
    }

    def valid_token(self):
        if not self.state['auth_mode']:
            return True
        token = self.headers.get('X-Monitor-Token', '')
        record = self.state['tokens'].get(token)
        return bool(record and token not in self.state['revoked']
                    and record['expires'] > time.time()
                    and record['conversation'] == self.state['active_conversation'])

    def log_message(self, *args):
        pass

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in ('/', '/dsh'):
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(self.panel)))
            self.end_headers()
            self.wfile.write(self.panel)
            return
        if url.path in ('/index.html', '/project.html', '/policy.html', '/grant.html', '/relay.html'):
            body = (HOST_PAGE if url.path == '/index.html'
                    else PROJECT_HOST_PAGE if url.path == '/project.html'
                    else POLICY_HOST_PAGE if url.path == '/policy.html'
                    else GRANT_HOST_PAGE if url.path == '/grant.html'
                    else RELAY_PAGE).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if url.path == '/control/log':
            self.send_json({'requests': self.state['requests'], 'deletes': self.state['deletes'],
                            'polls': self.state['polls'], 'controls': self.state.get('controls', []),
                            'claims': self.state['claims'], 'project_tokens': self.state['project_tokens'],
                            'active_conversation': self.state['active_conversation'],
                            'generation': self.state['generation'],
                            'state_tokens': self.state['state_tokens'][-10:],
                            'claims_recent': self.state['claims'][-5:]})
            return
        if url.path == '/control':
            query = parse_qs(url.query, keep_blank_values=True)
            for key in ('delete_enabled',):
                if key in query:
                    self.state['delete'] = query[key][0] == '1'
            for key in ('compact', 'codex_session', 'pending'):
                if key in query:
                    self.state[key] = query[key][0] == '1'
                    self.state.setdefault('controls', []).append([key, self.state[key]])
            if 'sandbox' in query:
                self.state['sandbox'] = '' if query['sandbox'][0] == 'none' else query['sandbox'][0]
                self.state.setdefault('controls', []).append(['sandbox', self.state['sandbox']])
            for key in ('preview_reason', 'preview_scope', 'commit_reason'):
                if key in query:
                    self.state[key] = '' if query[key][0] == 'none' else query[key][0]
                    self.state.setdefault('controls', []).append([key, self.state[key]])
            if 'auth' in query:
                self.state['auth_mode'] = query['auth'][0] == '1'
                self.state.setdefault('controls', []).append(['auth', self.state['auth_mode']])
            if 'conversation' in query:
                self.state['active_conversation'] = query['conversation'][0]
                self.state['generation'] += 1
                self.state.setdefault('controls', []).append(['conversation', self.state['active_conversation']])
            if query.get('unhide') == ['1']:
                self.state['hidden'] = []
            if query.get('revoke') == ['1']:
                self.state['revoked'].update(self.state['tokens'])
                self.state['generation'] += 1
            if query.get('expire_grants') == ['1']:
                for record in self.state['tokens'].values():
                    record['expires'] = 0
            if query.get('grant_ttl') == ['short']:
                self.state['grant_ttl_ms'] = 32_000
            if query.get('grant_ttl') == ['long']:
                self.state['grant_ttl_ms'] = 40_000
            if query.get('reset') == ['1']:
                self.state['requests'].clear()
                self.state['deletes'].clear()
                self.state['remove'].clear()
                self.state['tokens'].clear()
                self.state['revoked'].clear()
                self.state['claims'].clear()
                self.state['project_tokens'].clear()
                self.state['state_tokens'].clear()
            self.send_json({'ok': True, 'preview_reason': self.state['preview_reason'],
                            'preview_scope': self.state['preview_scope']})
            return
        if url.path == '/api/update':
            self.send_json({'installed_version': '2.8.0', 'latest_version': '2.8.0', 'update_available': False})
            return
        if url.path == '/api/state':
            query = parse_qs(url.query, keep_blank_values=True)
            self.state['polls'] += 1
            self.state['requests'].append({key: value[0] for key, value in query.items()})
            scope = query.get('history_scope', ['all'])[0]
            if scope not in ('all', 'current'):
                self.send_json({'error': 'invalid scope', 'code': 'history_scope_invalid'}, 400)
                return
            codex = self.state['codex_session']
            current = session('s1', 'conv-a', 'd1', codex=codex)
            rows = [current] if scope == 'current' else [current, session('s2', 'conv-b', 'd2', project='other')]
            rows = [row for row in rows if row['session_id'] not in self.state['remove']]
            hidden_keys = {item['key'] for item in self.state['hidden']}
            rows = [row for row in rows if row['project_key'] not in hidden_keys]
            sandbox_policy = self.state['sandbox'] or 'full-access'
            authorized = self.valid_token() if self.state['auth_mode'] else None
            if self.state['auth_mode']:
                self.state['state_tokens'].append({
                    'token': self.headers.get('X-Monitor-Token', ''),
                    'valid': authorized,
                    'conversation': self.state['active_conversation'],
                })
            allowed = (lambda value: value) if authorized is None else (lambda value: authorized and value)
            payload = {
                'language': 'zh-CN', 'changed': True, 'fingerprint': f'fp-{self.state["polls"]}',
                'history_version': 3,
                'conversation_id': self.state['active_conversation'] if self.state['auth_mode'] else 'conv-a',
                'history_scope': scope,
                'supports_write': True,
                'supports_history_scope': True, 'history_session_ids': [row['session_id'] for row in rows],
                'route_executor': 'codex', 'sessions': rows, 'supports_history_previews': True,
                'codex_model_policy': 'inherit_only', 'dsh_model_policy': 'inherit_only',
                'executors': {key: {'available': True} for key in ('codex', 'dsh', 'claude', 'agy')},
                'capabilities': {'dispatch': allowed(True), 'models': allowed(True),
                                 'delete': allowed(self.state['delete']),
                                 'compact': allowed(self.state['compact'])},
                'sandbox': {
                    'write': sandbox_policy, 'read_only': 'read-only', 'default': 'full-access',
                    'executors': {
                        'codex': {'workspace_write': True, 'full_access': True},
                        'dsh': {'workspace_write': True, 'full_access': True},
                        'claude': {'workspace_write': False, 'full_access': True},
                        'agy': {'workspace_write': False, 'full_access': True},
                    },
                },
                'write_sandbox': sandbox_policy,
                **({'hidden_projects': self.state['hidden']} if self.state['hidden'] else {}),
            }
            if self.state['pending']:
                payload['pending_choice'] = {'dispatch_id': 'pending-1', 'prompt': 'Write the fix',
                                             'mode': 'write', 'cwd': '/demo'}
            self.send_json(payload)
            return
        if url.path == '/api/projects':
            self.send_json({
                'projects': [
                    {'key': '/demo', 'name': 'demo', 'root': '/demo', 'tasks': 1, 'native_sessions': 0},
                    {'key': '/other', 'name': 'other', 'root': '/other', 'tasks': 1, 'native_sessions': 0},
                ],
                'hidden': self.state['hidden'],
            })
            return
        self.send_error(404)

    def do_POST(self):
        size = int(self.headers.get('Content-Length', '0'))
        if self.path == '/codex-monitor/panel-session':
            body = json.loads(self.rfile.read(size) or b'{}')
            origin = self.headers.get('Origin', '')
            if (self.headers.get('X-Codex-Monitor-Action') != 'panel-session'
                    or origin != 'http://' + self.headers.get('Host', '')):
                self.send_json({'error': 'forbidden', 'code': 'forbidden'}, 403)
                return
            self.state['token_seq'] += 1
            token = f"ticket-{self.state['token_seq']:04d}-" + "x" * 32
            record = {
                'conversation': self.state['active_conversation'],
                'generation': self.state['generation'],
                'expires': time.time() * 1000 + self.state.get('grant_ttl_ms', 60_000),
            }
            self.state['tokens'][token] = record
            self.state['claims'].append({'token': token, **record, 'body': body})
            self.send_json({
                'ticket': token, 'expires_at_ms': record['expires'],
                'conversation_id': record['conversation'],
                'scope_generation': record['generation'],
            })
            return
        if self.state['auth_mode'] and self.path in ('/api/projects', '/api/conversation/delete') \
                and not self.valid_token():
            self.rfile.read(size)
            self.send_json({'error': 'A panel write grant is required',
                            'code': 'panel_auth_required'}, 403)
            return
        if self.path == '/api/projects':
            body = json.loads(self.rfile.read(size) or b'{}')
            self.state['project_posts'].append(body)
            if self.state['auth_mode']:
                self.state['project_tokens'].append(self.headers.get('X-Monitor-Token', ''))
            if body.get('action') == 'delete':
                self.send_json({'error': 'Project deletion is disabled. Hide the project instead.',
                                'code': 'project_delete_disabled',
                                'hint': 'Use Hide project or delete Monitor records individually.'}, 409)
                return
            key = body.get('key')
            hidden = [item for item in self.state['hidden'] if item.get('key') != key]
            if body.get('action') == 'hide':
                hidden.append({'key': key, 'name': body.get('name') or key, 'root': body.get('root') or key})
            self.state['hidden'] = hidden
            self.send_json({'projects': [], 'hidden': hidden})
            return
        if self.path != '/api/conversation/delete':
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(size) or b'{}')
        self.state['deletes'].append(body)
        if not body.get('confirmation'):
            reason = self.state['preview_reason']
            if reason:
                self.send_json({'error': 'preview rejected', 'code': 'reopen_required', 'reason': reason}, 400)
                return
            self.send_json({
                'confirmation': 'token-1', 'revision': 'rev-1', 'count': 1, 'title': 'task in conv-a',
                'scope': self.state['preview_scope'] or body.get('conversation_id'),
                'scope_kind': 'all_history' if body.get('all_history') else 'conversation',
                'mode': 'monitor_only', 'executor': 'dsh', 'native': True,
                'expires_ms': int(time.time() * 1000) + 120_000,
            })
            return
        reason = self.state['commit_reason']
        if reason:
            self.send_json({'error': 'commit rejected', 'code': 'reopen_required', 'reason': reason}, 400)
            return
        self.state['remove'].add(body.get('session_id'))
        self.send_json({'deleted': True, 'dispatch_ids': [body.get('dispatch_id')]})


class DshMonitorUiTests(unittest.TestCase):
    def setUp(self):
        DshServer.state = {'delete': False, 'preview_reason': '', 'preview_scope': '', 'commit_reason': '',
                           'requests': [], 'deletes': [], 'polls': 0, 'remove': set(),
                           'hidden': [], 'project_posts': [],
                           'compact': True, 'codex_session': False, 'sandbox': 'workspace-write',
                           'pending': False, 'auth_mode': False, 'active_conversation': 'conv-a',
                           'tokens': {}, 'revoked': set(), 'claims': [], 'generation': 1,
                           'token_seq': 0, 'project_tokens': [], 'state_tokens': []}
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), DshServer)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)

    @unittest.skipUnless(chromium(), 'Chromium browser is unavailable')
    def test_dsh_header_history_menu_and_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = subprocess.run([
                chromium(), '--headless', '--disable-gpu', '--disable-background-networking',
                '--no-first-run', '--no-sandbox', '--no-proxy-server', '--force-prefers-reduced-motion',
                '--user-data-dir=' + str(Path(directory) / 'profile'), '--virtual-time-budget=60000', '--dump-dom',
                f'http://127.0.0.1:{self.server.server_port}/index.html',
            ], capture_output=True, encoding='utf-8', errors='replace', timeout=90, check=True)
        parser = ResultParser()
        parser.feed(proc.stdout)
        self.assertEqual(parser.result, 'passed', parser.result or proc.stderr[-3000:])
        deletes = DshServer.state['deletes']
        # Preview cancellation paths plus one preview and one confirmed commit
        # in the second language run (the control endpoint resets between runs).
        self.assertEqual(len(deletes), 6, deletes)
        for body in deletes:
            self.assertEqual(body['conversation_id'], 'conv-a')
            self.assertEqual(body['dispatch_id'], 'd1')
            self.assertEqual(body['session_id'], 's1')
            self.assertEqual(body['mode'], 'monitor_only')
            self.assertTrue(body['all_history'])
        self.assertEqual(deletes[-2]['confirmation'], '')
        self.assertEqual(deletes[-1]['confirmation'], 'token-1')


    @unittest.skipUnless(chromium(), 'Chromium browser is unavailable')
    def test_project_menu_hides_and_restores_without_native_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = subprocess.run([
                chromium(), '--headless', '--disable-gpu', '--disable-background-networking',
                '--no-first-run', '--no-sandbox', '--no-proxy-server', '--force-prefers-reduced-motion',
                '--user-data-dir=' + str(Path(directory) / 'profile'), '--virtual-time-budget=60000', '--dump-dom',
                f'http://127.0.0.1:{self.server.server_port}/project.html',
            ], capture_output=True, encoding='utf-8', errors='replace', timeout=90, check=True)
        parser = ResultParser()
        parser.feed(proc.stdout)
        self.assertEqual(parser.result, 'passed', parser.result or proc.stderr[-3000:])
        posts = DshServer.state['project_posts']
        self.assertTrue(any(body.get('action') == 'hide' for body in posts), posts)
        self.assertTrue(any(body.get('action') == 'restore' for body in posts), posts)
        self.assertEqual([body for body in posts if body.get('action') == 'delete'],
                         [{'action': 'delete', 'key': '/demo'} for _ in range(2)])


    @unittest.skipUnless(chromium(), 'Chromium browser is unavailable')
    def test_compact_and_sandbox_follow_dsh_capabilities_at_both_widths(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = subprocess.run([
                chromium(), '--headless', '--disable-gpu', '--disable-background-networking',
                '--no-first-run', '--no-sandbox', '--no-proxy-server', '--force-prefers-reduced-motion',
                '--user-data-dir=' + str(Path(directory) / 'profile'), '--virtual-time-budget=60000', '--dump-dom',
                f'http://127.0.0.1:{self.server.server_port}/policy.html',
            ], capture_output=True, encoding='utf-8', errors='replace', timeout=90, check=True)
        parser = ResultParser()
        parser.feed(proc.stdout)
        self.assertEqual(parser.result, 'passed', parser.result or proc.stderr[-3000:])
        controls = DshServer.state['controls']
        self.assertIn(['compact', False], controls)
        self.assertIn(['sandbox', 'full-access'], controls)

    @unittest.skipUnless(chromium(), 'Chromium browser is unavailable')
    def test_iframe_write_grant_refresh_and_revocation_preserve_readonly_history(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = subprocess.run([
                chromium(), '--headless', '--disable-gpu', '--disable-background-networking',
                '--no-first-run', '--no-sandbox', '--no-proxy-server', '--force-prefers-reduced-motion',
                '--user-data-dir=' + str(Path(directory) / 'profile'), '--virtual-time-budget=90000', '--dump-dom',
                f'http://127.0.0.1:{self.server.server_port}/grant.html',
            ], capture_output=True, encoding='utf-8', errors='replace', timeout=120, check=True)
        parser = ResultParser()
        parser.feed(proc.stdout)
        self.assertEqual(parser.result, 'passed', parser.result or proc.stderr[-4000:])
        # Claims happen on the first grant, renewal, reload and chat switch.
        self.assertGreaterEqual(len(DshServer.state['claims']), 4)
        self.assertEqual(DshServer.state['active_conversation'], 'conv-b')
        self.assertTrue(all(token for token in DshServer.state['project_tokens']))


class ResultParser(HTMLParser):
    result = None

    def handle_starttag(self, tag, attrs):
        if tag == 'body':
            self.result = dict(attrs).get('data-result')


HOST_PAGE = r'''<!doctype html><meta charset="utf-8"><body data-result="starting">
<iframe id="panel" style="width:1200px;height:720px;border:0"></iframe><script>
const panel=document.querySelector('iframe');
const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
function check(value,why){if(!value) throw Error(why)}
async function until(condition,label){
  for(let i=0;i<400;i++){if(await condition())return;await pause(25)}
  throw Error('Waiting for '+label);
}
async function run(){
  for(const lang of ['zh-CN','en']){
    panel.src='/dsh?readonly=0&lang='+lang;
    await until(()=>panel.contentDocument?.querySelectorAll('#route-options button').length===4,'panel '+lang);
    const doc=()=>panel.contentDocument, q=s=>doc().querySelector(s), qa=s=>[...doc().querySelectorAll(s)];
    await until(()=>q('#route-control') && !q('#route-control').hidden && qa('#route-options button').every(b=>b.offsetWidth>0),'route '+lang);
    check(qa('#route-options button').map(b=>b.textContent.trim()).join('|')==='Codex|DSH|Claude Code|Antigravity','names '+lang);
    for(const width of [1200,1101,1100,1099,781,780,381,380,379,360]){
      panel.style.width=width+'px'; await pause(40);
      const buttons=qa('#route-options button').map(b=>b.getBoundingClientRect());
      const tops=new Set(buttons.map(r=>Math.round(r.top)));
      check(tops.size===1,'one executor row '+lang+' '+width+': '+tops.size);
      const widths=buttons.map(r=>r.width);
      check(Math.max(...widths)-Math.min(...widths)<2,'equal executor widths '+lang+' '+width+': '+widths);
      const route=q('#route-control').getBoundingClientRect();
      const meta=q('#thread-meta').getBoundingClientRect();
      check(meta.top>=route.bottom-2,'project row below executors '+lang+' '+width);
      check(q('#thread-meta .thread-name').textContent==='demo','project name '+lang+' '+width);
      const model=q('#model-settings-btn');
      check(model.offsetWidth>0 && model.getBoundingClientRect().top>=route.bottom-2,'model below executors '+lang+' '+width);
      if(width>=1100){
        const actions=q('.header-controls').getBoundingClientRect();
        check(actions.top<route.bottom,'actions first row '+lang+' '+width);
      }
    }
    panel.style.width='380px'; await pause(40);
    check(qa('#route-options svg').every(svg=>panel.contentWindow.getComputedStyle(svg).display==='none'),'narrow icons hidden '+lang);
    const narrowModel=q('#model-settings-btn').getBoundingClientRect();
    const cfg=q('.header-config'), cfgStyle=panel.contentWindow.getComputedStyle(cfg);
    const detail=q('.header-detail').getBoundingClientRect(), header=q('.chat-header').getBoundingClientRect();
    const headerStyle=panel.contentWindow.getComputedStyle(q('.chat-header'));
    check(narrowModel.width>300,'narrow model row '+lang+' '+narrowModel.width+' cfg='+cfg.getBoundingClientRect().width
      +' detail='+detail.width+' header='+header.width+' hcols='+headerStyle.gridTemplateColumns
      +' areas='+headerStyle.gridTemplateAreas+' display='+cfgStyle.display+' cols='+cfgStyle.gridTemplateColumns);
    panel.style.width='800px'; await pause(80);
    const midMeta=q('#thread-meta').getBoundingClientRect(), midModel=q('#model-settings-btn').getBoundingClientRect();
    const midActions=q('.header-controls').getBoundingClientRect();
    check(midModel.top>=midMeta.bottom-1,'model below project at 800 '+lang);
    check(midActions.top>=midMeta.bottom-1,'actions below project at 800 '+lang);
    const scope=q('.sidebar [data-history-scope]');
    check(scope && !scope.disabled && !scope.querySelector('option[value=current]').disabled,'history scope enabled '+lang);
    scope.value='current'; scope.dispatchEvent(new Event('change'));
    await until(async()=>{try{return (await (await fetch('/control/log')).json()).requests.some(r=>r.history_scope==='current')}catch{return false}},'current scope request '+lang);
    scope.value='all'; scope.dispatchEvent(new Event('change'));
    await until(async()=>{try{return (await (await fetch('/control/log')).json()).requests.some(r=>r.history_scope==='all')}catch{return false}},'all scope request '+lang);
    // Cold start without delete capability: polling may add rows, but not the menu.
    await fetch('/control?delete_enabled=0'); await pause(1200);
    check(!q('.side-list .conversation-more'),'no delete trigger without capability '+lang);
    await fetch('/control?delete_enabled=1');
    await until(()=>q('.side-list .conversation-more'),'delete trigger after capability '+lang);
    const more=q('.side-list .conversation-more');
    more.click(); await pause(30);
    const menu=q('#conversation-menu');
    check(!menu.hidden && more.getAttribute('aria-expanded')==='true','menu opens '+lang);
    check(doc().activeElement===menu.querySelector('[data-menu-delete]'),'first enabled item focused '+lang);
    menu.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
    check(menu.hidden && more.getAttribute('aria-expanded')==='false' && doc().activeElement===more,'escape restores trigger '+lang);
    // Keyboard open and roving focus.
    more.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown',bubbles:true}));
    await pause(20);
    check(!menu.hidden && doc().activeElement===menu.querySelector('[data-menu-delete]'),'arrow opens '+lang);
    menu.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
    const openDelete=async label=>{
      const trigger=q('.side-list .conversation-more');
      trigger.click();
      await until(()=>!menu.hidden,'menu open '+label);
      menu.querySelector('[data-menu-delete]').click();
      await until(()=>q('#delete-dialog').open,'delete dialog '+label);
    };
    const cancelDelete=async()=>{
      q('[data-delete-cancel]').click();
      await until(()=>!q('#delete-dialog').open,'delete dialog closed');
    };
    // Scope mismatch preview never enables confirmation.
    await fetch('/control?preview_scope=conv-b');
    await openDelete('scope '+lang);
    await until(()=>q('[data-delete-review]').dataset.reason==='scope_mismatch','scope mismatch alert '+lang);
    check(q('[data-delete-confirm]').disabled && !q('[data-delete-error]').hidden,'scope mismatch confirm disabled '+lang);
    await cancelDelete();
    // Running tasks keep confirmation disabled.
    await fetch('/control?preview_scope=none&preview_reason=active');
    await openDelete('active '+lang);
    await until(()=>q('[data-delete-review]').dataset.reason==='active','active alert '+lang);
    check(q('[data-delete-confirm]').disabled && !q('[data-delete-error]').hidden,'active confirm disabled '+lang);
    await cancelDelete();
    // Expired commit does not resend and asks for a fresh review.
    const ctl=await (await fetch('/control?preview_reason=none&commit_reason=expired')).json();
    check(ctl.preview_reason==='','preview reason cleared '+lang+' '+JSON.stringify(ctl));
    await openDelete('expired '+lang);
    try { await until(()=>!q('[data-delete-confirm]').disabled,'preview ready '+lang); }
    catch(error) {
      const log=await (await fetch('/control/log')).json();
      throw Error('preview debug '+lang+' open='+q('#delete-dialog').open+' err='+q('[data-delete-error]').textContent
        +' hidden='+q('[data-delete-error]').hidden+' deletes='+JSON.stringify(log.deletes)
        +' controls='+JSON.stringify(log.controls));
    }
    q('[data-delete-confirm]').click();
    await until(()=>q('[data-delete-review]').dataset.reason==='expired','expired alert '+lang);
    check(q('[data-delete-confirm]').disabled && !q('[data-delete-review]').hidden && !q('[data-delete-error]').hidden,
      'expired offers review '+lang);
    await cancelDelete();
    // Preview then explicit second click commits exactly once.
    await fetch('/control?commit_reason=none&delete_enabled=1');
    await until(()=>q('.side-list .conversation-more'),'row after failures '+lang);
    await openDelete('success '+lang);
    try { await until(()=>!q('[data-delete-confirm]').disabled,'second preview '+lang); }
    catch(error) {
      const log=await (await fetch('/control/log')).json();
      throw Error('second preview debug '+lang+' open='+q('#delete-dialog').open+' disabled='+q('[data-delete-confirm]').disabled
        +' err='+q('[data-delete-error]').textContent+' deletes='+JSON.stringify(log.deletes));
    }
    check(q('[data-delete-detail]').textContent.includes('Monitor'),'preview keeps record detail '+lang);
    q('[data-delete-confirm]').click();
    await until(()=>!q('#delete-dialog').open,'commit closes '+lang);
    if(lang==='zh-CN') await fetch('/control?reset=1');
  }
}
run().then(()=>document.body.dataset.result='passed',error=>document.body.dataset.result=String(error.stack));
</script>'''


PROJECT_HOST_PAGE = r'''<!doctype html><meta charset="utf-8"><body data-result="starting">
<iframe id="panel" style="width:1100px;height:720px;border:0"></iframe><script>
const panel=document.querySelector('iframe');
const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
function check(value,why){if(!value) throw Error(why)}
async function until(condition,label){
  for(let i=0;i<400;i++){if(await condition())return;await pause(25)}
  throw Error('Waiting for '+label);
}
async function run(){
  for(const lang of ['zh-CN','en']){
    panel.src='/dsh?readonly=0&lang='+lang;
    await until(()=>panel.contentDocument?.querySelector('#side-list'),'panel '+lang);
    for(const width of [1100,360]){
      panel.style.width=width+'px'; await pause(150);
      const doc=()=>panel.contentDocument, q=s=>doc().querySelector(s), qa=s=>[...doc().querySelectorAll(s)];
      const scope=width>=780?'.sidebar':'#task-picker';
      if(width<780 && !q('#task-picker').open){ q('#task-trigger').click(); await pause(80); }
      let ready=false;
      for(let attempt=0;attempt<3&&!ready;attempt++){
        if(q('#project-dialog').open){
          q('[data-project-cancel]').click();
          await until(()=>!q('#project-dialog').open,'close retry '+lang+' '+width);
        }
        await until(()=>q(scope+' [data-project-hide]'),'hide entry '+lang+' '+width);
        const hide=q(scope+' [data-project-hide]');
        check(hide.offsetWidth>0&&hide.offsetHeight>0,'visible hide '+lang+' '+width);
        check(q('[data-project-delete]')===null,'no project delete '+lang+' '+width);
        check(hide.getAttribute('aria-label')===(lang==='zh-CN'?'隐藏项目':'Hide project'),'hide label '+lang+' '+width);
        hide.click();
        await until(()=>q('#project-dialog').open,'hide dialog '+lang+' '+width);
        check(q('#project-heading').textContent.includes(lang==='zh-CN'?'隐藏项目':'Hide project'),
          'hide heading '+lang+' '+width);
        check(!q('[data-project-delete]'),'dialog has no delete '+lang+' '+width);
        try { await until(()=>!q('[data-project-confirm]').disabled,'confirm ready '+lang+' '+width); ready=true; }
        catch(error) { await pause(200); }
      }
      check(ready,'confirm ready after retry '+lang+' '+width);
      q('[data-project-confirm]').click();
      await until(()=>!q('#project-dialog').open,'hide applied '+lang+' '+width);
      await until(()=>q('#side-list [data-show-hidden]'),'show hidden '+lang+' '+width);
      q('#side-list [data-show-hidden]').click(); await pause(120);
      if(q('#side-list [data-show-hidden]').getAttribute('aria-pressed')!=='true'){
        q('#side-list [data-show-hidden]').click(); await pause(120);
      }
      if(width<780 && !q('#task-picker').open){ q('#task-trigger').click(); await pause(80); }
      await until(()=>q(scope+' [data-project-restore]'),'restore entry '+lang+' '+width);
      const restore=q(scope+' [data-project-restore]');
      check(restore.offsetWidth>0,'visible restore '+lang+' '+width);
      restore.click();
      await until(()=>q('#project-dialog').open,'restore dialog '+lang+' '+width);
      q('[data-project-confirm]').click();
      await until(()=>!q('#project-dialog').open,'restore applied '+lang+' '+width);
      await until(()=>q(scope+' [data-project-hide]'),'hide after restore '+lang+' '+width);
    }
    // A page from before this release still posts action=delete; the server
    // must reject it instead of cascading native deletion.
    const legacy=await panel.contentWindow.fetch('/api/projects',{method:'POST',
      headers:{'Content-Type':'application/json','X-Monitor-Action':'projects'},
      body:JSON.stringify({action:'delete',key:'/demo'})});
    const body=await legacy.json();
    check(legacy.status===409 && body.code==='project_delete_disabled','legacy delete rejected '+lang);
  }
}
run().then(()=>document.body.dataset.result='passed',error=>document.body.dataset.result=String(error.stack));
</script>'''

POLICY_HOST_PAGE = r'''<!doctype html><meta charset="utf-8"><body data-result="starting">
<iframe id="panel" style="width:1200px;height:720px;border:0"></iframe><script>
const panel=document.querySelector('iframe');
const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
function check(value,why){if(!value) throw Error(why)}
async function until(condition,label){
  for(let i=0;i<400;i++){if(await condition())return;await pause(25)}
  throw Error('Waiting for '+label);
}
async function control(query){
  const response=await fetch('/control?'+query);
  check(response.ok,'control '+query);
  await pause(60);
}
async function run(){
  await control('reset=1&compact=1&codex_session=1&pending=0&sandbox=workspace-write');
  panel.src='/dsh?readonly=0&lang=zh-CN';
  await until(()=>panel.contentDocument?.querySelector('#codex-context'),'panel');
  const doc=()=>panel.contentDocument, q=s=>doc().querySelector(s);
  await until(()=>{const bar=q('#codex-context');return bar&&!bar.hidden},'context bar');
  for(const width of [1200,360]){
    panel.style.width=width+'px'; await pause(100);
    const bar=q('#codex-context');
    check(!bar.hidden,'context visible '+width);
    bar.open=true; await pause(40);
    const button=q('#ctx-compact');
    check(button&&!button.hidden&&button.offsetWidth>0,'compact button '+width);
    check(button.textContent.includes('压缩'),'compact label '+width);
  }
  await control('compact=0');
  await until(()=>{const button=q('#ctx-compact');return button&&button.hidden},'compact hidden');
  await control('compact=1&codex_session=0&pending=1&sandbox=workspace-write');
  await until(()=>q('#first-choice')?.open,'choice dialog');
  const note=()=>q('#choice-sandbox');
  await until(()=>note()&&!note().hidden&&note().textContent.includes('工作区写入'),'sandbox note');
  const claude=q('[data-pick="claude"]'), agy=q('[data-pick="agy"]'), codex=q('[data-pick="codex"]');
  check(claude.disabled&&agy.disabled,'unsupported executors disabled');
  check(!codex.disabled,'supported executor enabled');
  check(claude.title.includes('不支持工作区写入'),'claude reason: '+claude.title);
  for(const width of [1200,360]){
    panel.style.width=width+'px'; await pause(100);
    const hint=note(), dialog=q('#first-choice');
    check(!hint.hidden&&hint.textContent.includes('工作区写入'),'sandbox note '+width);
    check(hint.getBoundingClientRect().right<=dialog.getBoundingClientRect().right+1,'note fits '+width);
    check(hint.getBoundingClientRect().height>0,'note readable '+width);
  }
  q('#defer-dsh-choice').click();
  await until(()=>!q('#first-choice').open&&!q('#reopen-choice').hidden,'deferred choice');
  check(q('#reopen-choice').textContent.includes('工作区写入'),'reopen policy: '+q('#reopen-choice').textContent);
  check(q('#reopen-choice').title.includes('不支持工作区写入'),'reopen reason: '+q('#reopen-choice').title);
  q('#reopen-choice').click();
  await until(()=>q('#first-choice').open,'reopened dialog');
  await control('sandbox=full-access');
  await until(()=>note().textContent.includes('完全访问'),'full access note');
  check(!claude.disabled&&!agy.disabled,'full access enables every executor');
}
run().then(()=>document.body.dataset.result='passed',error=>document.body.dataset.result=String(error.stack));
</script>'''


GRANT_HOST_PAGE = r'''<!doctype html><meta charset="utf-8"><body data-result="starting">
<iframe id="panel" style="width:1100px;height:720px;border:0"></iframe>
<iframe id="relay" src="/relay.html" style="display:none"></iframe>
<script>
const panel=document.querySelector('#panel'), relay=document.querySelector('#relay');
const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
function check(value,why){if(!value) throw Error(why)}
async function until(condition,label){
  for(let i=0;i<900;i++){if(await condition())return;await pause(25)}
  throw Error('Waiting for '+label);
}
const origin=location.origin;
let nonce='';
function post(message){panel.contentWindow.postMessage(message,origin);}
async function claim(nextNonce=nonce){
  const response=await fetch('/codex-monitor/panel-session',{method:'POST',
    headers:{'Content-Type':'application/json','X-Codex-Monitor-Action':'panel-session'},body:'{}'});
  check(response.ok,'claim '+response.status);
  const grant=await response.json();
  post({type:'codex-monitor/grant',version:1,nonce:nextNonce,ticket:grant.ticket,
        expires_at_ms:grant.expires_at_ms,conversation_id:grant.conversation_id,
        scope_generation:grant.scope_generation});
  return grant;
}
window.addEventListener('message',event=>{
  if(event.origin!==origin||event.source!==panel.contentWindow)return;
  const data=event.data;
  if(data&&data.type==='codex-monitor/ready'&&data.version===1){nonce=data.nonce;}
  else if(data&&data.type==='codex-monitor/renew'&&data.nonce===nonce){void claim(nonce);}
});
const doc=()=>panel.contentDocument, q=selector=>doc().querySelector(selector);
const readonly=()=>doc().documentElement.dataset.readonly==='true';
async function log(){return (await (await fetch('/control/log')).json());}
async function loadPanel(tag){
  nonce='';
  panel.src='/dsh?readonly=0&lang=zh-CN&host_origin='+encodeURIComponent(origin)+'&load='+tag;
  await until(()=>panel.contentWindow&&panel.contentWindow.location.href.includes('load='+tag),'loaded '+tag);
  await until(()=>q('#side-list'),'panel '+tag);
  await until(()=>nonce,'ready '+tag);
  await pause(150);
}
async function hideProject(label){
  await fetch('/control?unhide=1');
  await until(()=>q('[data-project-hide]'),'hide entry '+label);
  q('[data-project-hide]').click();
  await until(()=>q('#project-dialog')&&q('#project-dialog').open,'dialog '+label);
  await until(()=>q('[data-project-confirm]')&&!q('[data-project-confirm]').disabled,'confirm '+label);
  q('[data-project-confirm]').click();
  await pause(200);
}
async function run(){
  await fetch('/control?reset=1&auth=1&grant_ttl=long');
  await until(()=>relay.contentWindow&&relay.contentDocument&&relay.contentDocument.readyState==='complete','relay');
  await loadPanel('first');
  check(readonly(),'initial read-only');
  // Wrong nonce, an unknown message and a grant from another window are ignored.
  post({type:'codex-monitor/grant',version:1,nonce:'0'.repeat(48),ticket:'ticket-wrong-'+'w'.repeat(32),
        expires_at_ms:Date.now()+60000,conversation_id:'conv-a',scope_generation:1});
  post({type:'codex-monitor/unknown',version:1,nonce});
  relay.contentWindow.postMessage({index:0,payload:{type:'codex-monitor/grant',version:1,nonce,
    ticket:'ticket-relay-'+'r'.repeat(32),expires_at_ms:Date.now()+60000,conversation_id:'conv-a',scope_generation:1}},origin);
  await pause(250);
  check(readonly(),'invalid grants ignored');
  await claim();
  try { await until(()=>!readonly(),'writable'); }
  catch(error) {
    const info=await log();
    throw Error(error.message+' dataset='+JSON.stringify(doc().documentElement.dataset)
      +' tokens='+JSON.stringify(info.state_tokens)+' claims='+JSON.stringify(info.claims_recent));
  }
  await hideProject('first');
  let info=await log();
  check(info.claims.some(claim=>claim.token===info.project_tokens.at(-1)),'first write used a grant');
  // The iframe renews the short grant before it expires.
  const claimsBefore=info.claims.length;
  await until(async()=>(await log()).claims.length>claimsBefore,'renewal');
  await hideProject('renewed');
  info=await log();
  check(info.claims.some(claim=>claim.token===info.project_tokens.at(-1)),'renewed write used a grant');
  // Explicit revocation clears the grant and keeps read-only history.
  post({type:'codex-monitor/revoke',version:1,nonce,reason:'test'});
  await until(()=>readonly(),'revoked read-only');
  check(q('#side-list')&&q('#side-list').textContent.includes('demo'),'history preserved');
  // A write without a grant is rejected and the panel stays read-only.
  await hideProject('denied');
  await until(()=>readonly(),'read-only after denied write');
  check(q('#side-list')&&q('#side-list').textContent.includes('demo'),'history after denied write');
  if(q('#project-dialog')&&q('#project-dialog').open)q('[data-project-cancel]').click();
  // Each iframe load uses a fresh nonce; a stale grant is ignored.
  const oldNonce=nonce;
  await loadPanel('reload');
  check(nonce&&nonce!==oldNonce,'fresh nonce');
  post({type:'codex-monitor/grant',version:1,nonce:oldNonce,ticket:'ticket-stale-'+'s'.repeat(32),
        expires_at_ms:Date.now()+60000,conversation_id:'conv-a',scope_generation:1});
  await pause(250);
  check(readonly(),'stale nonce ignored');
  await claim();
  await until(()=>!readonly(),'writable after reload');
  await hideProject('reload');
  info=await log();
  check(info.claims.some(claim=>claim.token===info.project_tokens.at(-1)),'reload grant used');
  // A chat switch invalidates the previous conversation-bound grant.
  await fetch('/control?conversation=conv-b');
  const switched=await claim();
  check(switched.conversation_id==='conv-b','new chat bound');
  await until(()=>!readonly(),'writable after switch');
  await hideProject('switch');
  info=await log();
  check(info.claims.some(claim=>claim.token===info.project_tokens.at(-1)
        && claim.conversation==='conv-b'),'switched grant used');
  // Server-side revocation surfaces as a 403 and preserves read-only history.
  await fetch('/control?revoke=1');
  await hideProject('server revoke');
  await until(()=>readonly(),'read-only after 403');
  check(q('#side-list')&&q('#side-list').textContent.includes('demo'),'history after 403');
}
run().then(()=>document.body.dataset.result='passed',
           error=>document.body.dataset.result=String(error.stack||error));
</script>'''


RELAY_PAGE = r'''<!doctype html><meta charset="utf-8"><script>
addEventListener('message', event => {
  const target = parent.frames[event.data.index];
  if (target) target.postMessage(event.data.payload, '*');
});
</script>'''


if __name__ == '__main__':
    unittest.main()
