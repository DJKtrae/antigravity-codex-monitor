import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from plugin import dsh_groups


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))

import dsh_followup
import routing
PACK_PATH = ROOT / "dsh-plugin" / "pack.py"
PACK_SPEC = importlib.util.spec_from_file_location("dsh_pack", PACK_PATH)
pack = importlib.util.module_from_spec(PACK_SPEC)
PACK_SPEC.loader.exec_module(pack)


class DshPluginTests(unittest.TestCase):
    def run_node(self, script, **env):
        result = subprocess.run(
            ["node", "--input-type=module"], input=script, cwd=ROOT,
            capture_output=True, encoding="utf-8", timeout=15, env={**os.environ, **env},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_health_reuses_compatible_listener(self):
        self.run_node("""
            import assert from 'node:assert/strict';
            import { createServer } from 'node:http';
            import { once } from 'node:events';
            import { supervise } from './dsh-plugin/index.js';

            const server = createServer((request, response) => {
                assert.equal(request.method, 'GET');
                assert.ok(['/api/health', '/api/state'].includes(request.url));
                response.writeHead(200, {'Content-Type': 'application/json'});
                response.end(JSON.stringify(request.url === '/api/health'
                    ? {ready: true, service: 'codex-monitor', protocol: 1, pid: process.pid,
                       service_id: 'service-1', instance_id: 'a'.repeat(32)}
                    : {capabilities: {dispatch: false}}));
            }).listen(0, '127.0.0.1');
            await once(server, 'listening');
            const {port} = server.address();
            let spawns = 0;
            try {
                const state = await new Promise(resolve => {
                    const monitor = supervise(next => {
                        if (next.status === 'starting') return;
                        monitor.dispose();
                        resolve(next);
                    }, {port: () => port, start() { spawns++; assert.fail('spawn'); }});
                    monitor.retry();
                });
                assert.deepEqual(state, {status: 'ready', port, capabilities: {dispatch: false},
                                         instanceId: 'a'.repeat(32)});
                assert.equal(spawns, 0);
            } finally {
                server.close();
            }
        """)

    def test_supervisor_reports_dispatch_capability_changes(self):
        self.run_node("""
            import assert from 'node:assert/strict';
            import { supervise } from './dsh-plugin/index.js';

            const samples = [
                {capabilities: {dispatch: true}, fingerprint: 'v1'},
                {changed: false, fingerprint: 'v1'},
                {changed: false, capabilities: {dispatch: false}, fingerprint: 'v1'},
            ];
            const seen = [];
            const requests = [];
            await new Promise(resolve => {
                const monitor = supervise(next => {
                    if (next.status !== 'ready') return;
                    seen.push(next.capabilities.dispatch);
                    if (!next.capabilities.dispatch) {
                        monitor.dispose();
                        resolve();
                    }
                }, {
                    check: async () => ({kind: 'healthy'}),
                    wait: async () => {},
                    state: async (_port, fingerprint) => {
                        requests.push(fingerprint);
                        return samples.shift();
                    },
                });
                monitor.retry();
            });
            assert.deepEqual(seen, [true, false]);
            assert.deepEqual(requests, ['', 'v1', 'v1']);
        """)

    def test_client_loads_readonly_or_writable_frame_from_reported_capability(self):
        self.run_node("""
            import assert from 'node:assert/strict';
            import { readFileSync } from 'node:fs';
            import { runInNewContext } from 'node:vm';

            const source = readFileSync('dsh-plugin/client.js', 'utf8');
            for (const [state, readonly] of [
                [{status: 'starting'}, undefined],
                [{status: 'ready', port: 18424}, true],
                [{status: 'ready', port: 18424, capabilities: {dispatch: false}}, true],
                [{status: 'ready', port: 18424, capabilities: {dispatch: true}}, false],
                [{status: 'ready', port: 18424, capabilities: {dispatch: true}, notifications: true}, false],
            ]) {
                let client;
                let monitor;
                let first = true;
                const react = {
                    createElement: (tag, props, ...children) => ({tag, props, children}),
                    useState(initial) {
                        const value = first ? state : initial;
                        first = false;
                        return [value, () => {}];
                    },
                    useRef: () => ({}), useEffect() {}, useLayoutEffect() {},
                };
                runInNewContext(source, {
                    window: {__ModuleLoader__: {load({factory}) { client = factory(() => react); }}},
                    document: {documentElement: {lang: 'en'}},
                    location: {search: ''}, URLSearchParams,
                });
                client.apply({
                    effect() {},
                    slots: {inject(_slot, mount) { mount(); }, register(_slot, component) { monitor = component; }},
                });
                const tree = monitor();
                const frame = tree.children.find(node => node?.tag === 'iframe');
                const badge = tree.children[0].children.some(node => node?.children?.includes('Read-only'));
                assert.equal(badge, readonly === true);
                const notify = tree.children[0].children.some(node => node?.children?.includes('Auto-notify'));
                assert.equal(notify, state.notifications === true);
                assert.equal(!!frame, readonly !== undefined);
                if (frame) {
                    const url = new URL(frame.props.src);
                    assert.equal(url.pathname, '/dsh');
                    assert.equal(url.searchParams.get('lang'), 'en');
                    assert.equal(url.searchParams.get('readonly'), readonly ? '1' : null);
                }
            }
        """)

    def test_followup_consumer_wakes_the_original_agent_once_and_degrades(self):
        self.run_node("""
            import assert from 'node:assert/strict';
            import { mkdtempSync, readFileSync } from 'node:fs';
            import { tmpdir } from 'node:os';
            import { join } from 'node:path';
            import { consumeDshFollowups, followupMessage, followupSupported,
                     monitorLanguage } from './dsh-plugin/index.js';

            const directory = mkdtempSync(join(tmpdir(), 'monitor-followup-'));
            const messages = [];
            const textOf = message => message.content[0].text;
            const calls = [];
            const item = {
                notification_id: 'n1', message_id: 'n1', dispatch_id: 'd1',
                conversation_id: 'session-a', host_session_id: 'session-a',
                status: 'completed', attempt_id: 'a1', lease_token: 'lease-1',
                payload: {dispatch_id: 'd1', status: 'completed', executor: 'claude'},
            };
            const deliverable = {
                agents: {get(session) {
                    assert.equal(session, 'session-a');
                    return {followup(message) { messages.push(message); return Promise.resolve(); }};
                }},
            };
            const options = {port: 18424, credential: 'secret', hostInstance: 'host-1',
                             profile: 'desktop', ledgerId: 'ledger-1',
                             activeSessionId: 'session-a', directory, language: 'en'};
            let acks = 0;
            let claims = 0;
            const fetchImpl = async (url, request) => {
                calls.push([url, request]);
                const body = JSON.parse(request.body);
                if (url.endsWith('/claim')) {
                    claims++;
                    assert.equal(request.headers.Authorization, 'Bearer secret');
                    assert.equal(request.headers['X-Monitor-Action'], 'dsh_followup_claim');
                    assert.equal(body.active_session_id, 'session-a');
                    return {ok: true, status: 200, json: async () => ({items: [item]})};
                }
                if (url.endsWith('/ack')) {
                    acks++;
                    assert.equal(body.items[0].notification_id, 'n1');
                    assert.equal(body.items[0].lease_token, 'lease-1');
                    return {ok: true, status: 200, json: async () => ({results: []})};
                }
                throw new Error('unexpected ' + url);
            };

            assert.equal(followupSupported({}), false);
            assert.equal(followupSupported(deliverable), true);
            assert.equal(monitorLanguage({}, {language: 'en-US'}), 'en');
            assert.match(followupMessage(item, 'zh'), /派单 d1 已完成（Claude Code）。在 Monitor 查看结果。/);
            assert.match(followupMessage(item, 'en'), /Dispatch d1 completed \\(Claude Code\\)/);

            const first = await consumeDshFollowups(deliverable, {...options, fetchImpl});
            assert.deepEqual(first.delivered, ['n1']);
            assert.equal(first.failed.length, 0);
            assert.equal(messages.length, 1);
            assert.equal(messages[0].role, 'user');
            assert.match(messages[0].id, /^[0-9a-f-]{36}$/);
            assert.match(textOf(messages[0]), /Dispatch d1 completed/);
            assert.equal(acks, 1);
            assert.ok(readFileSync(join(directory, 'dsh-followup-delivered.json'), 'utf8').includes('n1'));

            // The ACK response was lost: the same row is claimed again after the
            // lease expires, but the host acknowledges without a second wake-up.
            const second = await consumeDshFollowups(deliverable, {...options, fetchImpl});
            assert.deepEqual(second.delivered, ['n1']);
            assert.equal(messages.length, 1);
            assert.equal(acks, 2);
            assert.equal(claims, 2);

            // A deleted or missing agent is marked undeliverable, not retried.
            let fail;
            const missing = {agents: {get() { return undefined; }}};
            const missingFetch = async (url, request) => {
                const body = JSON.parse(request.body);
                if (url.endsWith('/claim')) return {ok: true, status: 200, json: async () => ({items: [
                    {...item, notification_id: 'n2', lease_token: 'lease-2', host_session_id: 'gone'}]})};
                fail = {url, body};
                return {ok: true, status: 200, json: async () => ({results: []})};
            };
            const third = await consumeDshFollowups(missing, {...options, fetchImpl: missingFetch});
            assert.equal(third.failed[0].reason, 'agent_missing');
            assert.ok(fail.url.endsWith('/fail'));
            assert.equal(fail.body.undeliverable, true);
            assert.equal(fail.body.reason, 'agent_missing');
            assert.equal(messages.length, 1);

            // No host agent API: no claim is attempted, so timer receipts stay.
            let unsupportedCalls = 0;
            const unsupported = await consumeDshFollowups({}, {
                ...options, fetchImpl: async () => { unsupportedCalls++; throw new Error('no'); },
            });
            assert.deepEqual(unsupported, {skipped: 'unsupported'});
            assert.equal(unsupportedCalls, 0);

            // A missing credential or host instance is a silent degradation.
            assert.deepEqual(await consumeDshFollowups(deliverable, {...options, credential: '', fetchImpl}),
                             {skipped: 'unavailable'});
        """)

    def test_followup_consumer_merges_questions_batches_and_rate_limits(self):
        self.run_node("""
            import assert from 'node:assert/strict';
            import { mkdtempSync } from 'node:fs';
            import { tmpdir } from 'node:os';
            import { join } from 'node:path';
            import { consumeDshFollowups, followupMessage } from './dsh-plugin/index.js';

            const directory = mkdtempSync(join(tmpdir(), 'monitor-merge-'));
            const messages = [];
            const textOf = message => message.content[0].text;
            const ctx = {agents: {get(session) {
                assert.equal(session, 'session-a');
                return {followup(message) { messages.push(message); return Promise.resolve(); }};
            }}};
            const base = {port: 18424, credential: 'secret', hostInstance: 'host-1',
                          profile: 'desktop', ledgerId: 'ledger-1',
                          activeSessionId: 'session-a', directory, language: 'zh'};

            function item(id, kind, dispatch, attempt, extra = {}) {
                const revision = extra.revision || 1;
                return {
                    notification_id: id, message_id: id, dispatch_id: dispatch,
                    conversation_id: 'session-a', host_session_id: 'session-a',
                    kind, question_id: kind === 'question' ? 'q-' + id : '', revision,
                    status: kind === 'question' ? 'question' : (extra.status || 'completed'),
                    attempt_id: attempt, lease_token: 'lease-' + id,
                    created_ms: extra.created_ms || 1,
                    payload: kind === 'question'
                        ? {kind: 'question', dispatch_id: dispatch, attempt_id: attempt,
                           executor: 'claude', revision, title: extra.title || 'Scope'}
                        : {kind: 'terminal', dispatch_id: dispatch, attempt_id: attempt,
                           executor: 'claude', status: extra.status || 'completed'},
                };
            }

            // A completion and a new question from one attempt share a line;
            // questions sort ahead of terminal facts and all are acked once.
            const merged = [
                item('n1', 'terminal', 'd1', 'a1'),
                item('n2', 'question', 'd2', 'b1', {created_ms: 2}),
                item('n3', 'question', 'd1', 'a1', {created_ms: 3}),
                item('n4', 'question', 'd3', 'c1', {created_ms: 4}),
            ];
            const acked = [];
            let claimCount = 0;
            const fetchImpl = async (url, request) => {
                const body = JSON.parse(request.body);
                if (url.endsWith('/claim')) {
                    claimCount++;
                    return {ok: true, status: 200, json: async () => ({items: merged})};
                }
                if (url.endsWith('/ack')) {
                    acked.push(...body.items);
                    return {ok: true, status: 200, json: async () => ({results: []})};
                }
                throw new Error('unexpected ' + url);
            };
            const first = await consumeDshFollowups(ctx, {...base, fetchImpl, now: () => 1000});
            assert.equal(messages.length, 1);
            assert.equal(claimCount, 1);
            assert.equal(acked.length, 4);
            assert.match(textOf(messages[0]), /派单 d2 等待回答（Claude Code）：Scope/);
            assert.match(textOf(messages[0]), /派单 d1 本轮完成，等待回答（Claude Code）：Scope/);
            assert.match(textOf(messages[0]), /派单 d3 等待回答/);
            assert.match(textOf(messages[0]), /在 Monitor 打开问题，或在此对话回复并明确派单编号。/);
            assert.ok(!textOf(messages[0]).includes('\\n派单 d1 已完成'));
            assert.deepEqual(first.delivered.sort(), ['n1', 'n2', 'n3', 'n4']);

            // Five items per message; the overflow stays queued.
            const six = Array.from({length: 6}, (_, index) =>
                item('q' + index, 'question', 's' + index, 'a1', {created_ms: index}));
            let thirdClaim = 0;
            const queue = [
                {items: six},
                {items: [item('later', 'question', 'later', 'a1')]},
                {items: [item('later2', 'question', 'later2', 'a1')]},
            ];
            const failures = [];
            const fetchQueue = async (url, request) => {
                const body = JSON.parse(request.body);
                if (url.endsWith('/claim')) {
                    thirdClaim++;
                    return {ok: true, status: 200, json: async () => queue.shift() || {items: []}};
                }
                if (url.endsWith('/fail')) failures.push(body);
                if (url.endsWith('/ack')) return {ok: true, status: 200, json: async () => ({results: []})};
                return {ok: true, status: 200, json: async () => ({results: []})};
            };
            let clock = 2000;
            const sessionBatchAt = new Map();
            const limited = await consumeDshFollowups(ctx, {
                ...base, fetchImpl: fetchQueue, now: () => clock, sessionBatchAt,
            });
            assert.equal(messages.length, 2);
            assert.equal(textOf(messages[1]).split('\\n').filter(line => line.includes('等待回答')).length, 5);
            assert.ok(!textOf(messages[1]).includes('派单 s5 '));
            assert.equal(limited.deferred[0].reason, 'batch_limit');
            assert.ok(failures.some(body => body.reason === 'batch_limit'));

            // The same session cannot receive another batch within five seconds.
            clock = 2500;
            const throttled = await consumeDshFollowups(ctx, {
                ...base, fetchImpl: fetchQueue, now: () => clock, sessionBatchAt,
            });
            assert.equal(messages.length, 2);
            assert.equal(throttled.deferred[0].reason, 'rate_limited');
            assert.ok(failures.some(body => body.reason === 'rate_limited'));

            clock = 7000;
            await consumeDshFollowups(ctx, {...base, fetchImpl: fetchQueue, now: () => clock, sessionBatchAt});
            assert.equal(messages.length, 3);
            assert.match(textOf(messages[2]), /派单 later2 等待回答/);
            assert.equal(new Set(messages.map(message => message.id)).size, messages.length);

            // A question reopened at a higher revision is sent again; the old
            // revision is only acknowledged.
            const revisionDirectory = mkdtempSync(join(tmpdir(), 'monitor-revision-'));
            const revisions = [
                item('same', 'question', 'r1', 'a1', {revision: 1}),
                item('same', 'question', 'r1', 'a1', {revision: 1}),
                item('same', 'question', 'r1', 'a1', {revision: 2}),
            ];
            const revisionMessages = [];
            const revisionCtx = {agents: {get() {
                return {followup(message) { revisionMessages.push(message); return Promise.resolve(); }};
            }}};
            const revisionFetch = async (url, request) => {
                if (url.endsWith('/claim')) {
                    return {ok: true, status: 200, json: async () => ({items: [revisions.shift()]})};
                }
                return {ok: true, status: 200, json: async () => ({results: []})};
            };
            const revisionBatchAt = new Map();
            for (const clock of [1000, 7000, 13000]) {
                await consumeDshFollowups(revisionCtx, {...base, directory: revisionDirectory,
                    fetchImpl: revisionFetch, now: () => clock, sessionBatchAt: revisionBatchAt});
            }
            assert.equal(revisionMessages.length, 2);
            assert.match(revisionMessages[0].content[0].text, /等待回答/);
            assert.match(revisionMessages[1].content[0].text, /等待回答/);

            // Fixed templates: failed plus question, and control characters are
            // stripped from the optional short title.
            const failed = item('f1', 'terminal', 'd9', 'a9', {status: 'failed'});
            const question = item('f2', 'question', 'd9', 'a9', {title: 'Scope\\n\\u0007 detail'});
            assert.match(followupMessage([failed, question], 'zh'), /执行失败，仍有待答问题/);
            const sanitized = followupMessage(question, 'zh');
            assert.ok(!sanitized.includes('\\n') && !sanitized.includes('\\u0007'));
            assert.match(sanitized, /Scope detail/);
        """)

    def test_mcp_registration_resolves_python_profile_and_packaged_server(self):
        patch = (ROOT / "dsh-plugin" / "cordis.patch.yml").read_text("utf-8")
        registration = patch.split("    - id: mcp-codex-monitor\n", 1)[1]
        self.assertIn('name: "@deepseek-ai/dsh-mcp-client"', registration)
        self.assertIn("serverName: codex-monitor", registration)
        self.assertIn("transport: stdio", registration)
        self.assertIn("ANTIGRAVITY_MONITOR_HOST: dsh", registration)
        expressions = {
            key: re.search(rf"^\s+{key}: !!js (.+)$", registration, re.M)[1]
            for key in ("command", "DSH_PROFILE", "DSH_HOME")
        }
        args = re.search(r"^\s+args:\n\s+- !!js >-\n(.*?)^\s+env:", registration, re.M | re.S)[1]
        expressions["argument"] = textwrap.dedent(args).strip()
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "custom profile"
            package = profile / "node_modules" / "dsh-codex-monitor"
            (package / "monitor").mkdir(parents=True)
            (package / "package.json").write_bytes((ROOT / "dsh-plugin" / "package.json").read_bytes())
            self.run_node("""
                import assert from 'node:assert/strict';
                import {join, sep} from 'node:path';
                import {pathToFileURL} from 'node:url';
                import {runInNewContext} from 'node:vm';

                const dir = process.env.TEST_DSH_PROFILE_DIR;
                const home = join(dir, 'harness home');
                const run = (name, env, profile) => runInNewContext(JSON.parse(process.env.TEST_DSH_EXPRESSIONS)[name], {
                    process: {env, getBuiltinModule: process.getBuiltinModule},
                    URL, ctx: {baseUrl: pathToFileURL(dir + sep).href, get: () => profile},
                });
                const profile = {name: 'team-web', home};
                assert.equal(run('command', {}), 'python');
                assert.equal(run('command', {ANTIGRAVITY_MONITOR_PYTHON: 'C:/Python Env/python.exe'}), 'C:/Python Env/python.exe');
                assert.equal(run('DSH_PROFILE', {DSH_PROFILE: 'desktop'}, profile), 'team-web');
                assert.equal(run('DSH_PROFILE', {DSH_PROFILE: 'web'}), 'web');
                assert.equal(run('DSH_HOME', {DSH_HOME: 'ignored'}, profile), home);
                assert.equal(run('argument', {}, profile), join(dir, 'node_modules', 'dsh-codex-monitor', 'monitor', 'server.py'));
            """, TEST_DSH_PROFILE_DIR=str(profile), TEST_DSH_EXPRESSIONS=json.dumps(expressions))

    def test_panel_ticket_is_owner_only_and_never_in_status_or_url(self):
        self.run_node("""
            import assert from 'node:assert/strict';
            import { createServer } from 'node:http';
            import { once } from 'node:events';
            import { mkdtempSync, readFileSync, existsSync } from 'node:fs';
            import { tmpdir } from 'node:os';
            import { join } from 'node:path';
            import { Readable } from 'node:stream';
            import { apply } from './dsh-plugin/index.js';

            process.env.ANTIGRAVITY_MONITOR_HOST_CREDENTIAL = 'test-credential';
            const runtime = mkdtempSync(join(tmpdir(), 'monitor-panel-'));
            const tickets = [];
            const claims = [];
            const daemon = createServer((request, response) => {
                const send = data => {
                    response.writeHead(200, {'Content-Type': 'application/json'});
                    response.end(JSON.stringify(data));
                };
                if (request.url === '/api/health') {
                    send({ready: true, service: 'codex-monitor', protocol: 1, pid: process.pid,
                          service_id: 'service-1', instance_id: 'b'.repeat(32), ledger_id: 'ledger-1',
                          profile: 'desktop', supports_write: true});
                    return;
                }
                if (request.url.startsWith('/api/state')) {
                    send({supports_write: true, fingerprint: 'fp'});
                    return;
                }
                if (request.url === '/api/panel/session' && request.method === 'POST') {
                    let body = '';
                    request.on('data', chunk => { body += chunk; });
                    request.on('end', () => {
                        assert.equal(request.headers.authorization, 'Bearer test-credential');
                        assert.equal(request.headers['x-monitor-action'], 'panel_session');
                        const payload = JSON.parse(body);
                        claims.push(payload);
                        const ticket = 'ticket-' + tickets.length;
                        tickets.push(ticket);
                        send({ticket, expires_at_ms: Date.now() + 120000,
                              conversation_id: payload.conversation_id,
                              scope_generation: payload.scope_generation,
                              ledger_id: 'ledger-1', profile_id: 'desktop',
                              capabilities: {dispatch: true}});
                    });
                    return;
                }
                if (request.url === '/api/panel/revoke') {
                    response.writeHead(200, {'Content-Type': 'application/json'});
                    response.end('{"revoked":true}');
                    return;
                }
                response.writeHead(404).end();
            }).listen(0, '127.0.0.1');
            await once(daemon, 'listening');
            const {port} = daemon.address();

            const routes = new Map();
            let cleanup;
            const ctx = {
                effect(setup) { cleanup = setup(); },
                inject() {},
                get(name) {
                    if (name === 'profileContext') return {name: 'desktop', home: runtime};
                    if (name === 'sessionController') return {activeSessionId: 'conv-a'};
                    return undefined;
                },
                webServer: {register({path, handler}) { routes.set(path, handler); return () => routes.delete(path); }},
            };
            apply(ctx, {port: () => port, runtimeDir: runtime, hostInstance: 'host-1'});

            function response() {
                let finish;
                const done = new Promise(resolve => { finish = resolve; });
                return {
                    status: 0, headers: {}, chunks: [], done,
                    writeHead(status, headers) { this.status = status; this.headers = headers || {}; return this; },
                    write(chunk) { this.chunks.push(String(chunk)); return true; },
                    end(chunk) { if (chunk) this.chunks.push(String(chunk)); finish(); },
                    once() {}, on() {},
                };
            }
            function request(method, headers, body = '') {
                const stream = Readable.from(body ? [Buffer.from(body)] : []);
                stream.method = method;
                stream.headers = headers;
                return stream;
            }
            async function call(path, method, headers, body, owner = true) {
                const reply = response();
                await routes.get(path)(request(method, headers, body), reply, {principal: {kind: owner ? 'owner' : 'guest'}});
                return reply;
            }

            const origin = 'http://127.0.0.1:' + port;
            // Capture the status stream.
            const stream = response();
            routes.get('/codex-monitor/status')(request('GET', {host: '127.0.0.1:' + port}), stream,
                                                {principal: {kind: 'owner'}});
            for (let index = 0; index < 200 && !stream.chunks.join('').includes('"status":"ready"'); index++) {
                await new Promise(resolve => setTimeout(resolve, 25));
            }
            assert.match(stream.chunks.join(''), /"status":"ready"/);
            assert.match(stream.chunks.join(''), /"dispatch":true/);

            const base = {origin, host: '127.0.0.1:' + port, 'content-type': 'application/json',
                          'x-codex-monitor-action': 'panel-session'};
            assert.equal((await call('/codex-monitor/panel-session', 'POST', base, '{}', false)).status, 403);
            assert.equal((await call('/codex-monitor/panel-session', 'POST',
                                     {...base, origin: 'http://127.0.0.1:1'}, '{}')).status, 403);
            assert.equal((await call('/codex-monitor/panel-session', 'POST',
                                     {...base, 'x-codex-monitor-action': 'retry'}, '{}')).status, 403);
            assert.equal((await call('/codex-monitor/panel-session', 'GET', base)).status, 405);

            const granted = await call('/codex-monitor/panel-session', 'POST', base, '{}');
            assert.equal(granted.status, 200, JSON.stringify(granted.chunks));
            const grant = JSON.parse(granted.chunks.join(''));
            assert.match(grant.ticket, /^ticket-/);
            assert.equal(grant.conversation_id, 'conv-a');
            assert.ok(grant.expires_at_ms > Date.now());
            assert.equal(claims.at(-1).host_instance, 'host-1');
            assert.equal(claims.at(-1).profile_id, 'desktop');
            assert.equal(claims.at(-1).ledger_id, 'ledger-1');
            assert.equal(claims.at(-1).conversation_id, 'conv-a');

            // The ticket never appears in the status stream or an iframe URL.
            assert.ok(!stream.chunks.join('').includes(grant.ticket));
            const client = readFileSync('dsh-plugin/client.js', 'utf8');
            assert.ok(!/params\\.set\\(['"]ticket/.test(client));
            assert.ok(!client.includes('/api/panel/session?'));

            const scopePath = join(runtime, 'panel-scope.json');
            assert.ok(existsSync(scopePath));
            const scope = JSON.parse(readFileSync(scopePath, 'utf8'));
            assert.equal(scope.conversation_id, 'conv-a');
            assert.equal(scope.profile_id, 'desktop');
            assert.ok(scope.allowed_actions.includes('dispatch'));
            assert.ok(!JSON.stringify(scope).includes(grant.ticket));

            // The owner-only route is rate limited.
            let limited = false;
            for (let index = 0; index < 20; index++) {
                const reply = await call('/codex-monitor/panel-session', 'POST', base, '{}');
                if (reply.status === 429) { limited = true; break; }
            }
            assert.ok(limited);

            cleanup();
            await new Promise(resolve => setTimeout(resolve, 50));
            assert.ok(!existsSync(scopePath));
            daemon.close();
        """)

    def test_occupied_port_reports_conflict_and_leaves_listener_running(self):
        self.run_node("""
            import assert from 'node:assert/strict';
            import { createServer } from 'node:http';
            import { once } from 'node:events';
            import { supervise } from './dsh-plugin/index.js';

            const server = createServer((_request, response) => {
                response.end(JSON.stringify({service: 'codex-monitor', protocol: 2}));
            }).listen(0, '127.0.0.1');
            await once(server, 'listening');
            const {port} = server.address();
            const kill = process.kill;
            process.kill = () => assert.fail('kill');
            let spawns = 0;
            try {
                const state = await new Promise(resolve => {
                    const monitor = supervise(next => {
                        if (next.status !== 'starting') resolve(next);
                    }, {port: () => port, start() { spawns++; assert.fail('spawn'); }});
                    monitor.retry();
                });
                assert.equal(state.status, 'error');
                assert.equal(state.reason, 'occupied');
                assert.equal(state.port, port);
                assert.equal(state.stopped, true);
                assert.equal(spawns, 0);
                assert.equal((await fetch('http://127.0.0.1:' + port + '/api/health')).status, 200);
            } finally {
                process.kill = kill;
                server.close();
            }
        """)

    def test_six_failures_stop_backoff_and_manual_retry_resets_count(self):
        self.run_node("""
            import assert from 'node:assert/strict';
            import { supervise } from './dsh-plugin/index.js';

            const waits = [];
            const delays = [];
            let time = 0;
            let spawns = 0;
            const terminal = await new Promise(resolve => {
                const monitor = supervise(state => {
                    if (state.status !== 'error') return;
                    delays.push((state.retryAfter - time) / 1000);
                    if (state.failures === 6) {
                        assert.equal(state.stopped, true);
                        assert.equal(spawns, 6);
                        setImmediate(() => monitor.retry());
                    } else if (spawns === 7) {
                        monitor.dispose();
                        resolve(state);
                    } else {
                        assert.equal(state.stopped, false);
                        assert.equal(state.failures, spawns);
                    }
                }, {
                    port: () => 18424,
                    check: async () => ({kind: 'free'}),
                    start() { spawns++; throw new Error('Python missing'); },
                    wait: async ms => { waits.push(ms); time += ms; },
                    now: () => time,
                });
                monitor.retry();
            });
            assert.equal(terminal.failures, 1);
            assert.equal(terminal.detail, 'Python missing');
            assert.deepEqual(delays, [1, 2, 4, 8, 16, 30, 1]);
            assert.deepEqual(waits, [1000, 2000, 4000, 8000, 16000]);
        """)

    def test_profile_section_is_relative_idempotent_and_removable(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            profile = home / "profiles" / "desktop"
            profile.mkdir(parents=True)
            patch = profile / "cordis.patch.yml"
            original = (
                b"# keep this comment\r\n- insert:\r\n    - id: user-plugin\r\n"
                b"      name: user-plugin\r\n"
            )
            legacy = (
                f"{dsh_groups.GROUP_START}\r\n- insert:\r\n"
                "    - id: antigravity-monitor-workspaces\r\n"
                '      name: "C:/profile/.gemini/scripts/dsh-workspaces.mjs"\r\n'
                f"{dsh_groups.GROUP_END}\r\n"
            ).encode()
            patch.write_bytes(original + legacy)
            self.assertTrue(dsh_groups.configure_desktop(data_home=home))
            configured = patch.read_bytes()
            self.assertIn(dsh_groups.WORKSPACE_PLUGIN.encode(), configured)
            self.assertNotIn(b".gemini", configured)
            self.assertTrue(dsh_groups.configure_desktop(data_home=home))
            self.assertEqual(patch.read_bytes(), configured)
            self.assertTrue(dsh_groups.configure_desktop(enable=False, data_home=home))
            self.assertEqual(patch.read_bytes(), original)

    def test_workspace_entry_drains_desktop_home(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            pending = home / "antigravity-monitor" / "pending"
            pending.mkdir(parents=True)
            request = pending / "session-p0b.json"
            title = "Local Codex workspace"
            request.write_text(json.dumps({"session": "session-p0b", "cwd": str(home), "title": title}), "utf-8")
            self.run_node("""
                import assert from 'node:assert/strict';
                import { apply } from './plugin/scripts/dsh-workspaces.mjs';

                const home = process.env.DSH_HOME;
                const sessionId = 'session-p0b';
                const workspace = {
                    id: '12aa810c-ac59-42b9-b433-c6270578688a',
                    title: 'Local Codex workspace',
                    sessionIds: [],
                    attachSession(id) { this.sessionIds.push(id); },
                };
                const emitted = [];
                let dispose;
                await apply({
                    get: () => ({home, name: 'desktop'}),
                    effect: setup => { dispose = setup(); },
                    emit: (...args) => emitted.push(args),
                    workspaceRegistry: {
                        resolveByPath(cwd) { assert.equal(cwd, home); return null; },
                        create(cwd, title) {
                            assert.equal(cwd, home);
                            assert.equal(title, workspace.title);
                            return workspace;
                        },
                    },
                    sessionController: { list: () => ({items: [{sessionId, blank: false}]}) },
                });
                dispose();
                assert.deepEqual(workspace.sessionIds, [sessionId]);
                assert.equal(emitted[0][0], 'api-session/added');
            """, DSH_HOME=str(home))
            self.assertFalse(request.exists())
            title_records = list((pending.parent / "names").glob("*.json"))
            self.assertEqual([json.loads(path.read_text("utf-8"))["title"] for path in title_records], [title])

    def test_profile_queues_keep_producers_apart_and_retain_legacy_items(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            workspace = "123e4567-e89b-12d3-a456-426614174000"
            with patch.dict(os.environ, DSH_HOME=str(home), DSH_PROFILE="alpha"):
                dsh_groups.enqueue("session-alpha", home, "Alpha")
                dsh_groups.request_title(workspace, "old", "Renamed")
            alpha = home / "antigravity-monitor/profiles/alpha/pending"
            self.assertTrue((alpha / "session-alpha.json").is_file())
            self.assertEqual(len(list(alpha.glob("name-*.json"))), 1)
            with patch.dict(os.environ, DSH_HOME=str(home), DSH_PROFILE="beta"):
                dsh_groups.enqueue("session-beta", home, "Beta")
            self.assertFalse((alpha / "session-beta.json").exists())
            self.assertTrue((home / "antigravity-monitor/profiles/beta/pending/session-beta.json").is_file())
            with patch.dict(os.environ, DSH_HOME=str(home), DSH_PROFILE="desktop"):
                dsh_groups.enqueue("session-desktop", home, "Desktop")
            self.assertTrue((home / "antigravity-monitor/profiles/desktop/pending/session-desktop.json").is_file())
            # The original desktop consumer still reads the legacy mirror.
            self.assertTrue((home / "antigravity-monitor/pending/session-desktop.json").is_file())
            with patch.dict(os.environ, DSH_HOME=str(home), DSH_PROFILE="../escape"):
                dsh_groups.enqueue("session-unsafe", home, "Unsafe")
            self.assertTrue((home / "antigravity-monitor/pending/session-unsafe.json").is_file())
            self.assertFalse((home.parent / "escape").exists())

            profile_names = alpha.parent / "names"
            profile_names.mkdir(parents=True)
            (profile_names / (workspace + ".json")).write_text(json.dumps({"title": "Renamed"}), "utf-8")
            legacy_names = home / "antigravity-monitor/names"
            legacy_names.mkdir(parents=True)
            (legacy_names / (workspace + ".json")).write_text(json.dumps({"title": "Legacy"}), "utf-8")
            with patch.dict(os.environ, DSH_HOME=str(home), DSH_PROFILE="alpha"):
                self.assertEqual(dsh_groups.title_record(workspace)["title"], "Renamed")
            with patch.dict(os.environ, DSH_HOME=str(home), DSH_PROFILE="beta"):
                self.assertEqual(dsh_groups.title_record(workspace)["title"], "Legacy")

    def test_two_profiles_drain_only_their_queues_and_resume_desktop_legacy(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            root = home / "antigravity-monitor"
            (root / "profiles/alpha/pending").mkdir(parents=True)
            (root / "profiles/desktop/pending").mkdir(parents=True)
            (root / "pending").mkdir(parents=True)

            def record(session, title):
                return json.dumps({"session": session, "cwd": str(home), "title": title})

            (root / "profiles/alpha/pending/session-alpha.json").write_text(
                record("session-alpha", "Alpha"), "utf-8")
            (root / "pending/session-legacy.json").write_text(
                record("session-legacy", "Legacy"), "utf-8")
            # The desktop producer mirrors each item into the legacy queue. The
            # consumer must remove the mirror instead of attaching it twice.
            for folder in (root / "profiles/desktop/pending", root / "pending"):
                (folder / "session-desktop.json").write_text(
                    record("session-desktop", "Desktop"), "utf-8")
                (folder / "session-mirror.json").write_text(
                    record("session-mirror", "Mirror"), "utf-8")
            self.run_node("""
                import assert from 'node:assert/strict';
                import { existsSync } from 'node:fs';
                import { join } from 'node:path';
                import { apply } from './plugin/scripts/dsh-workspaces.mjs';

                const home = process.env.DSH_HOME;
                const sessions = ['session-alpha', 'session-legacy', 'session-desktop', 'session-mirror'];
                const attached = [];
                const context = name => {
                    let dispose;
                    let ids = 0;
                    return {
                        dispose: () => dispose(),
                        ctx: {
                            get: key => key === 'profileContext' ? {home, name} : undefined,
                            effect: setup => { dispose = setup(); },
                            emit() {},
                            workspaceRegistry: {
                                resolveByPath: () => null,
                                create(cwd, title) {
                                    return {id: 'workspace-' + name + '-' + (++ids), title, sessionIds: [],
                                            attachSession(session) { attached.push([title, session]); }};
                                },
                            },
                            sessionController: {
                                list: () => ({items: sessions.map(sessionId => ({sessionId, blank: false}))}),
                            },
                        },
                    };
                };
                const run = async name => {
                    const {ctx, dispose} = context(name);
                    await apply(ctx);
                    dispose();
                };
                await run('beta');
                assert.ok(existsSync(join(home, 'antigravity-monitor/profiles/alpha/pending/session-alpha.json')));
                assert.ok(existsSync(join(home, 'antigravity-monitor/pending/session-legacy.json')));
                await run('alpha');
                assert.ok(!existsSync(join(home, 'antigravity-monitor/profiles/alpha/pending/session-alpha.json')));
                assert.ok(existsSync(join(home, 'antigravity-monitor/pending/session-legacy.json')));
                assert.deepEqual(attached, [['Alpha', 'session-alpha']]);
                await run('desktop');
                for (const session of ['session-desktop', 'session-mirror']) {
                    assert.ok(!existsSync(join(home, 'antigravity-monitor/profiles/desktop/pending', session + '.json')));
                    assert.ok(!existsSync(join(home, 'antigravity-monitor/pending', session + '.json')));
                }
                assert.ok(!existsSync(join(home, 'antigravity-monitor/pending/session-legacy.json')));
                assert.deepEqual(attached.map(row => row.join(':')).sort(), [
                    'Alpha:session-alpha', 'Desktop:session-desktop',
                    'Legacy:session-legacy', 'Mirror:session-mirror'].sort());
            """, DSH_HOME=str(home))

    def test_package_manifest_hashes_packaged_runtime(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            manifest = pack.stage_package(package)
            version = json.loads((package / "package.json").read_text("utf-8"))["version"]
            monitor = package / "monitor"
            manifest = json.loads((monitor / "build-manifest.json").read_text("utf-8"))
            self.assertEqual(manifest["version"], version)
            self.assertEqual(manifest["core_build_id"], pack.core_build_id(manifest["sha256"]))
            self.assertIn("dsh-headless.yml", manifest["sha256"])
            self.assertFalse((monitor / "mcp_config.json").exists())
            self.assertTrue((package / "cordis.patch.yml").is_file())
            for key in ("dashboard_server.py", "server.py", "ui/app.html", "scripts/dsh-workspaces.mjs"):
                self.assertEqual(manifest["sha256"][key], hashlib.sha256((monitor / key).read_bytes()).hexdigest())

    def test_doctor_distinguishes_tampered_package_and_runtime_build_drift(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "package"
            pack.stage_package(package)
            report = pack.doctor_package(package, available=lambda name: True)
            self.assertTrue(report["ok"], report["issues"])
            self.assertEqual(report["version"], json.loads((package / "package.json").read_text("utf-8"))["version"])
            manifest = json.loads((package / "monitor/build-manifest.json").read_text("utf-8"))
            self.assertEqual(report["core_build_id"], manifest["core_build_id"])
            self.assertEqual(report["file_count"], len(manifest["sha256"]))

            (package / "monitor/server.py").write_text("# tampered\n", "utf-8")
            tampered = pack.doctor_package(package, available=lambda name: True)
            self.assertFalse(tampered["ok"])
            self.assertIn("tampered", [issue["code"] for issue in tampered["issues"]])

            (package / "monitor/dsh-headless.yml").unlink()
            missing = pack.doctor_package(package, available=lambda name: True)
            codes = [issue["code"] for issue in missing["issues"]]
            self.assertIn("missing_files", codes)
            self.assertIn("missing_file", codes)

            clean = root / "clean"
            pack.stage_package(clean)
            reference = root / "source-runtime"
            shutil.copytree(clean / "monitor", reference)
            (reference / "server.py").write_text("# newer source\n", "utf-8")
            (reference / "new_module.py").write_text("", "utf-8")
            drift = pack.doctor_package(clean, reference=reference, available=lambda name: True)
            codes = [issue["code"] for issue in drift["issues"]]
            self.assertIn("runtime_drift", codes)
            self.assertIn("source_added", codes)
            self.assertEqual(drift["drift"]["changed"], ["server.py"])
            self.assertEqual(drift["drift"]["added"], ["new_module.py"])

            (clean / "monitor/build-manifest.json").unlink()
            no_manifest = pack.doctor_package(clean, available=lambda name: True)
            self.assertIn("missing_manifest", [issue["code"] for issue in no_manifest["issues"]])

    def test_doctor_reads_a_built_archive_without_path_escapes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "package"
            pack.stage_package(package)
            archive = root / "bundle.tgz"
            with tarfile.open(archive, "w:gz") as bundle:
                bundle.add(package, arcname="package")
            extracted = pack.extract_archive(archive, root / "extract")
            report = pack.doctor_package(extracted, available=lambda name: True)
            self.assertTrue(report["ok"], report["issues"])
            unsafe = root / "unsafe.tgz"
            with tarfile.open(unsafe, "w:gz") as bundle:
                info = tarfile.TarInfo("../escape.txt")
                info.size = 0
                bundle.addfile(info)
            with self.assertRaises(ValueError):
                pack.extract_archive(unsafe, root / "unsafe")

    def test_doctor_reports_python_and_dependency_requirement_gaps(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            pack.stage_package(package)
            for version, supported in (((3, 13), True), ((3, 12), False), ((3, 14), False)):
                with self.subTest(version=version):
                    report = pack.doctor_package(package, version_info=version, available=lambda name: True)
                    self.assertEqual(report["python"]["supported"], supported)
                    codes = [issue["code"] for issue in report["issues"]]
                    self.assertEqual("python_unsupported" in codes, not supported)
            missing_zstd = pack.doctor_package(
                package, version_info=(3, 13),
                available=lambda name: name != "backports.zstd")
            issues = missing_zstd["issues"]
            self.assertIn("missing_dependency", [issue["code"] for issue in issues])
            self.assertIn("backports.zstd", [issue["detail"] for issue in issues])
            missing_mcp = pack.doctor_package(
                package, version_info=(3, 13),
                available=lambda name: name != "mcp")
            self.assertIn("missing_dependency", [issue["code"] for issue in missing_mcp["issues"]])
            newer = pack.doctor_package(
                package, version_info=(3, 14),
                available=lambda name: name in ("mcp", "compression.zstd"))
            self.assertNotIn("missing_dependency", [issue["code"] for issue in newer["issues"]])

    def test_pack_preflight_requires_release_python_and_zstd(self):
        self.assertEqual(pack.preflight_release(version_info=(3, 13), available=lambda name: True), (3, 13))
        for version in ((3, 10), (3, 12), (3, 14)):
            with self.subTest(version=version), self.assertRaises(SystemExit):
                pack.preflight_release(version_info=version, available=lambda name: True)
        with self.assertRaises(SystemExit):
            pack.preflight_release(version_info=(3, 13), available=lambda name: name != "backports.zstd")

    def test_install_uses_dsh_plugin_add_with_optional_profile(self):
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "dsh-codex-monitor-0.1.0.tgz"
            archive.write_bytes(b"bundle")
            calls = []
            command = pack.install_package(
                archive, profile="team web", dsh="C:/tools/dsh.exe",
                run=lambda argv, check: calls.append((argv, check)))
            self.assertEqual(command, ["C:/tools/dsh.exe", "plugin", "--profile", "team web",
                                       "add", str(archive)])
            self.assertEqual(calls, [(command, True)])
            calls.clear()
            command = pack.install_package(archive, dsh="dsh",
                                           run=lambda argv, check: calls.append((argv, check)))
            self.assertEqual(command, ["dsh", "plugin", "add", str(archive)])
            self.assertEqual(calls, [(command, True)])
            with self.assertRaises(ValueError):
                pack.install_package(archive, profile="--help", dsh="dsh", run=lambda *args, **kwargs: None)
            with patch.object(pack.shutil, "which", return_value=None), self.assertRaises(SystemExit):
                pack.install_package(archive)

    def test_release_workflow_builds_and_doctors_on_windows_python_313(self):
        workflow = (ROOT / ".github" / "workflows" / "verify.yml").read_text("utf-8")
        self.assertIn("release-runtime:", workflow)
        self.assertIn("python-version: '3.13'", workflow)
        self.assertIn("python dsh-plugin/pack.py --output", workflow)
        self.assertIn("python dsh-plugin/pack.py --doctor --package", workflow)
        self.assertIn("python -m unittest discover -s tests -q", workflow)
        for existing in ("python: '3.10'", "python: '3.12'", "runs-on: windows-latest"):
            self.assertIn(existing, workflow)
        lowered = workflow.lower()
        for forbidden in ("dsh plugin add", "model download", "huggingface"):
            self.assertNotIn(forbidden, lowered)


class DshFollowupQueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, {
            "HOME": str(self.root), "USERPROFILE": str(self.root),
            "CODEX_HOME": str(self.root), "DSH_HOME": str(self.root / "dsh"),
            "ANTIGRAVITY_MONITOR_RUNTIME_DIR": str(self.root / "runtime"),
            "DSH_PROFILE": "desktop", "ANTIGRAVITY_MONITOR_HOST": "dsh",
            "ANTIGRAVITY_MONITOR_DATA_MODE": "shared",
            "ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY": "0",
        })
        env.start()
        self.addCleanup(env.stop)
        routing.migrate_existing_database()

    def add_job(self, dispatch_id, *, conversation="session-a", attempt="attempt-1",
                status="running", cancel_requested=0):
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs
                (id,conversation,prompt,cwd,mode,effort,resume,executor,status,created,started,updated,
                 attempt_id,cancel_requested)
                VALUES (?,?,'test',?,'read-only','low','','dsh',?,1,1,1,?,?)""",
                (dispatch_id, conversation, str(self.root), status, attempt, cancel_requested))

    def bind(self, dispatch_id, conversation="session-a"):
        with routing.connection(True) as db:
            return dsh_followup.bind_in_transaction(db, conversation, dispatch_id)

    def enqueue(self, dispatch_id, status, now=None):
        with routing.connection(True) as db:
            return dsh_followup.enqueue_terminal_in_transaction(db, dispatch_id, status, now_ms=now)

    form = {"questions": [{
        "id": "scope", "header": "检查范围", "question": "选择哪项？", "multi_select": True,
        "allow_free_text": True, "options": [{"label": "甲", "description": "只读检查"}]}]}

    def question(self, dispatch_id, question_id="q1", *, conversation="session-a",
                 attempt="attempt-1", payload=None, **changes):
        args = dict(attempt_id=attempt, kind="user_input", source="codex_rpc",
                    source_event_key="event-" + question_id, reply_route="live_rpc",
                    payload=self.form if payload is None else payload)
        args.update(changes)
        return routing.record_question(conversation, dispatch_id, question_id, **args)

    def claim(self, **changes):
        args = dict(host_instance="host-1", profile_scope="desktop",
                    ledger_id=dsh_followup._scope_identity()[1], active_session_id="session-a")
        args.update(changes)
        return dsh_followup.claim(**args)

    def rows(self, query="SELECT * FROM dsh_followup_notifications ORDER BY created_ms,notification_id"):
        with routing.connection() as db:
            return db.execute(query).fetchall()

    def test_binding_and_terminal_enqueue_are_dsh_only_and_idempotent(self):
        self.add_job("one")
        self.assertTrue(self.bind("one"))
        self.assertTrue(self.enqueue("one", "completed", now=1000))
        # A second terminal write for the same attempt/status is a no-op.
        self.assertFalse(self.enqueue("one", "completed", now=2000))
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["dispatch_id"], "one")
        self.assertEqual(row["conversation_id"], "session-a")
        self.assertEqual(row["host_session_id"], "session-a")
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["attempt_id"], "attempt-1")
        self.assertEqual(json.loads(row["payload"])["executor"], "dsh")
        # Non-terminal facts never enqueue.
        self.assertFalse(self.enqueue("one", "running"))

        # A dispatch created outside a DSH host has no binding and no queue row.
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_HOST="antigravity",
                        DSH_PROFILE="", ANTIGRAVITY_MONITOR_DATA_MODE="shared"):
            self.add_job("two", conversation="chat-2")
            self.assertFalse(self.bind("two", "chat-2"))
            self.assertFalse(self.enqueue("two", "completed"))
        self.assertEqual({row["dispatch_id"] for row in self.rows()}, {"one"})

    def test_explicit_cancel_aborted_is_not_notified_but_crash_abort_is(self):
        self.add_job("cancelled", cancel_requested=1)
        self.assertTrue(self.bind("cancelled"))
        self.assertFalse(self.enqueue("cancelled", "aborted"))
        self.add_job("lost", cancel_requested=0)
        self.assertTrue(self.bind("lost"))
        self.assertTrue(self.enqueue("lost", "aborted"))
        self.assertEqual([row["dispatch_id"] for row in self.rows()], ["lost"])

    def test_question_notification_is_kind_scoped_deduplicated_and_title_only(self):
        self.add_job("q")
        self.assertTrue(self.bind("q"))
        first = self.question("q")
        duplicate = self.question("q")
        self.assertEqual(first["question_id"], duplicate["question_id"])
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["kind"], row["question_id"], row["status"], row["revision"]),
                         ("question", "q1", "question", 1))
        payload = json.loads(row["payload"])
        self.assertEqual((payload["kind"], payload["question_id"], payload["revision"]),
                         ("question", "q1", 1))
        self.assertEqual(payload["title"], "检查范围")
        # The raw question body never enters the notification payload.
        self.assertNotIn("选择哪项", json.dumps(payload, ensure_ascii=False))

        # The host opts in per kind; terminal-only hosts leave questions queued.
        stamp = routing.now_ms() + 1000
        self.assertEqual(self.claim(kinds=["terminal"], now_ms=stamp)["items"], [])
        # A host that predates kinds asks without the field: terminal only.
        self.assertEqual(self.claim(now_ms=stamp)["items"], [])
        item = self.claim(kinds=["question"], now_ms=stamp)["items"][0]
        self.assertEqual((item["kind"], item["question_id"], item["status"], item["revision"]),
                         ("question", "q1", "question", 1))
        self.assertEqual(dsh_followup.acknowledge(
            [{"notification_id": item["notification_id"], "lease_token": item["lease_token"]}],
            now_ms=stamp + 1)["results"][0]["state"], "delivered")
        self.assertEqual(self.claim(kinds=["question"], now_ms=stamp + 2)["items"], [])

        # A dispatch without a DSH binding never produces a question notice.
        self.add_job("unbound", conversation="other-chat")
        self.question("unbound", conversation="other-chat")
        self.assertEqual({row["dispatch_id"] for row in self.rows()}, {"q"})

    def test_answered_question_is_suppressed_before_delivery(self):
        self.add_job("q")
        self.assertTrue(self.bind("q"))
        self.question("q")
        routing.submit_question_reply("session-a", "q", "q1", "reply-1",
                                      {"scope": {"answers": ["甲"]}}, attempt_id="attempt-1")
        row = self.rows()[0]
        self.assertEqual(row["state"], "suppressed")
        self.assertEqual(self.claim(kinds=["question"], now_ms=routing.now_ms() + 1000)["items"], [])

    def test_reopened_question_at_higher_revision_is_delivered_again(self):
        self.add_job("q")
        self.assertTrue(self.bind("q"))
        self.question("q")
        stamp = routing.now_ms() + 1000
        item = self.claim(kinds=["question"], now_ms=stamp)["items"][0]
        dsh_followup.acknowledge([{"notification_id": item["notification_id"],
                                   "lease_token": item["lease_token"]}], now_ms=stamp + 1)
        with routing.connection(True) as db:
            db.execute("UPDATE questions SET state='open', revision=revision+1 WHERE dispatch_id='q'")
            self.assertTrue(dsh_followup.enqueue_question_in_transaction(db, "q", "q1", now_ms=stamp + 2))
            # The same revision remains idempotent.
            self.assertFalse(dsh_followup.enqueue_question_in_transaction(db, "q", "q1", now_ms=stamp + 3))
        row = self.rows()[0]
        self.assertEqual((row["state"], row["revision"]), ("pending", 2))
        item = self.claim(kinds=["question"], now_ms=stamp + 4)["items"][0]
        self.assertEqual(item["revision"], 2)
        self.assertEqual(item["payload"]["revision"], 2)

    def test_claim_rechecks_open_state_attempt_and_revision(self):
        # A closed or taken-over question is suppressed instead of delivered.
        self.add_job("closed")
        self.assertTrue(self.bind("closed"))
        self.question("closed", "q-closed", payload=self.form)
        with routing.connection(True) as db:
            db.execute("UPDATE questions SET state='closed', revision=revision+1 WHERE question_id='q-closed'")
        stamp = routing.now_ms() + 1000
        self.assertEqual(self.claim(kinds=["question"], now_ms=stamp)["items"], [])
        closed = self.rows("SELECT * FROM dsh_followup_notifications WHERE dispatch_id='closed'")[0]
        self.assertEqual(closed["state"], "suppressed")

        # A still-open question whose revision advanced is re-armed for delivery.
        self.add_job("changed")
        self.assertTrue(self.bind("changed"))
        self.question("changed", "q-changed")
        with routing.connection(True) as db:
            db.execute("UPDATE questions SET revision=revision+1 WHERE question_id='q-changed'")
        item = self.claim(kinds=["question"], now_ms=stamp + 1)["items"][0]
        self.assertEqual((item["dispatch_id"], item["revision"]), ("changed", 2))

        # A stale attempt never notifies.
        self.add_job("stale")
        self.assertTrue(self.bind("stale"))
        self.question("stale", "q-stale")
        with routing.connection(True) as db:
            db.execute("UPDATE jobs SET attempt_id='attempt-2' WHERE id='stale'")
        self.assertEqual(self.claim(kinds=["question"], now_ms=stamp + 2)["items"], [])
        stale = self.rows("SELECT * FROM dsh_followup_notifications WHERE dispatch_id='stale'")[0]
        self.assertEqual(stale["state"], "suppressed")

    def test_attempt_close_suppresses_pending_notice_but_keeps_open_text_question(self):
        self.add_job("close")
        self.assertTrue(self.bind("close"))
        self.question("close")
        routing.close_open_questions_for_attempt("close", "attempt-1", keep_text_for_continue=False)
        self.assertEqual(self.rows("SELECT state FROM dsh_followup_notifications WHERE dispatch_id='close'")[0][0],
                         "suppressed")
        self.assertEqual(self.claim(kinds=["question"], now_ms=routing.now_ms() + 1000)["items"], [])

        # A text question kept open at attempt end is still deliverable.
        self.add_job("text")
        self.assertTrue(self.bind("text"))
        self.question("text", "q-text", kind="text_question", source="text",
                      reply_route="continue_session",
                      payload=[{"question": "继续只读检查还是停止？"}])
        with routing.connection(True) as db:
            dsh_followup.suppress_stale_for_attempt_in_transaction(db, "text", "attempt-1")
        self.assertEqual(self.rows("SELECT state FROM dsh_followup_notifications WHERE dispatch_id='text'")[0][0],
                         "pending")
        item = self.claim(kinds=["question"], now_ms=routing.now_ms() + 1000)["items"][0]
        self.assertEqual((item["dispatch_id"], item["payload"]["title"]),
                         ("text", "继续只读检查还是停止？"))

    def test_claim_orders_questions_first_and_respects_the_limit(self):
        self.add_job("terminal")
        self.assertTrue(self.bind("terminal"))
        self.assertTrue(self.enqueue("terminal", "completed", now=1000))
        self.add_job("question")
        self.assertTrue(self.bind("question"))
        self.question("question")
        claimed = self.claim(kinds=["terminal", "question"], limit=5, now_ms=routing.now_ms() + 1000)
        self.assertEqual([item["kind"] for item in claimed["items"]], ["question", "terminal"])
        self.assertEqual(claimed["items"][0]["dispatch_id"], "question")

    def test_v22_notification_rows_migrate_to_terminal_kind(self):
        self.add_job("legacy")
        with routing.connection(True) as db:
            for index in ("dsh_followup_ready", "dsh_followup_dispatch", "dsh_followup_question"):
                db.execute(f"DROP INDEX IF EXISTS {index}")
            db.execute("DROP TABLE dsh_followup_notifications")
            db.execute("""CREATE TABLE dsh_followup_notifications (
                notification_id TEXT PRIMARY KEY,
                dispatch_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                conversation_id TEXT NOT NULL, host_session_id TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('completed','failed','aborted')),
                attempt_id TEXT NOT NULL DEFAULT '', created_ms INTEGER NOT NULL,
                leased_ms INTEGER, lease_until_ms INTEGER, lease_token TEXT, delivered_ms INTEGER,
                delivery_attempts INTEGER NOT NULL DEFAULT 0, available_ms INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'pending'
                    CHECK(state IN ('pending','leased','delivered','undeliverable')),
                last_error TEXT, payload TEXT NOT NULL,
                UNIQUE(dispatch_id, attempt_id, status))""")
            db.execute("""INSERT INTO dsh_followup_notifications
                (notification_id,dispatch_id,conversation_id,host_session_id,status,attempt_id,
                 created_ms,available_ms,payload)
                VALUES ('old','legacy','session-a','session-a','completed','attempt-1',1000,1000,'{}')""")
            db.execute("PRAGMA user_version=22")
            # The next write connection performs the additive P5b migration.
        with routing.connection(True) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], routing.SCHEMA_VERSION)
            row = db.execute("""SELECT kind,question_id,revision,status,state
                FROM dsh_followup_notifications WHERE notification_id='old'""").fetchone()
        self.assertEqual(tuple(row), ("terminal", "", 0, "completed", "pending"))
        item = self.claim(kinds=["terminal"], now_ms=2000)["items"][0]
        self.assertEqual((item["dispatch_id"], item["kind"]), ("legacy", "terminal"))

    def test_claim_lease_ack_and_backoff(self):
        self.add_job("one")
        self.assertTrue(self.bind("one"))
        self.assertTrue(self.enqueue("one", "completed", now=1000))
        claimed = dsh_followup.claim(host_instance="host-1", profile_scope="desktop",
                                     ledger_id="", active_session_id="session-a", now_ms=1000)
        self.assertEqual(len(claimed["items"]), 1)
        item = claimed["items"][0]
        self.assertEqual(item["dispatch_id"], "one")
        self.assertEqual(item["status"], "completed")
        self.assertEqual(item["lease_until_ms"], 31000)
        with routing.connection() as db:
            self.assertEqual(tuple(db.execute(
                "SELECT state,delivery_attempts FROM dsh_followup_notifications").fetchone()),
                ("leased", 1))
        # The same lease is not handed out twice.
        self.assertEqual(dsh_followup.claim(host_instance="host-1", profile_scope="desktop",
                                            now_ms=1000)["items"], [])
        # A stale token cannot settle the row.
        stale = dsh_followup.acknowledge([{"notification_id": item["notification_id"],
                                           "lease_token": "wrong"}], now_ms=1001)
        self.assertEqual(stale["results"][0]["state"], "retry")
        acked = dsh_followup.acknowledge([{"notification_id": item["notification_id"],
                                           "lease_token": item["lease_token"]}], now_ms=1002)
        self.assertEqual(acked["results"][0]["state"], "delivered")
        # A committed ACK retried after a lost response returns the same result.
        again = dsh_followup.acknowledge([{"notification_id": item["notification_id"],
                                           "lease_token": item["lease_token"]}], now_ms=1003)
        self.assertEqual(again["results"][0]["state"], "delivered")
        self.assertEqual(dsh_followup.claim(host_instance="host-1", profile_scope="desktop",
                                            now_ms=1004)["items"], [])

        self.add_job("two")
        self.assertTrue(self.bind("two"))
        self.assertTrue(self.enqueue("two", "failed", now=2000))
        retry = dsh_followup.claim(host_instance="host-1", profile_scope="desktop", now_ms=2000)
        burden = retry["items"][0]
        deferred = dsh_followup.defer([{"notification_id": burden["notification_id"],
                                        "lease_token": burden["lease_token"]}],
                                      reason="transport", now_ms=2000)
        self.assertEqual(deferred["results"][0]["state"], "pending")
        self.assertEqual(deferred["results"][0]["available_ms"], 4000)
        self.assertEqual(dsh_followup.claim(host_instance="host-1", profile_scope="desktop",
                                            now_ms=3999)["items"], [])
        retried = dsh_followup.claim(host_instance="host-1", profile_scope="desktop", now_ms=4000)
        self.assertEqual(len(retried["items"]), 1)
        self.assertEqual(retried["items"][0]["dispatch_id"], "two")
        suppressed = dsh_followup.defer([{"notification_id": retried["items"][0]["notification_id"],
                                          "lease_token": retried["items"][0]["lease_token"]}],
                                        reason="agent_missing", undeliverable=True, now_ms=4001)
        self.assertEqual(suppressed["results"][0]["state"], "undeliverable")
        self.assertEqual(dsh_followup.claim(host_instance="host-1", profile_scope="desktop",
                                            now_ms=500000)["items"], [])

    def test_host_restart_does_not_replay_delivered_rows_and_leases_expire(self):
        self.add_job("one")
        self.assertTrue(self.bind("one"))
        self.assertTrue(self.enqueue("one", "completed", now=1000))
        claimed = dsh_followup.claim(host_instance="host-old", profile_scope="desktop",
                                     lease_ms=5000, now_ms=1000)["items"][0]
        # Host restarts with a new instance id; the delivered row is gone...
        dsh_followup.acknowledge([{"notification_id": claimed["notification_id"],
                                   "lease_token": claimed["lease_token"]}], now_ms=1001)
        self.assertEqual(dsh_followup.claim(host_instance="host-new", profile_scope="desktop",
                                            now_ms=1002)["items"], [])
        # ...while an unacknowledged lease is retried after expiry, never duplicated.
        self.add_job("two")
        self.assertTrue(self.bind("two"))
        self.assertTrue(self.enqueue("two", "completed", now=2000))
        first = dsh_followup.claim(host_instance="host-old", profile_scope="desktop",
                                   lease_ms=5000, now_ms=2000)["items"][0]
        self.assertEqual(dsh_followup.claim(host_instance="host-new", profile_scope="desktop",
                                            now_ms=6999)["items"], [])
        second = dsh_followup.claim(host_instance="host-new", profile_scope="desktop",
                                    lease_ms=5000, now_ms=7000)["items"][0]
        self.assertEqual(first["notification_id"], second["notification_id"])
        with routing.connection() as db:
            self.assertEqual(tuple(db.execute("""SELECT state,delivery_attempts
                FROM dsh_followup_notifications WHERE dispatch_id='two'""").fetchone()),
                ("leased", 2))

    def test_prepare_binds_the_originating_dsh_session_before_the_attempt(self):
        with patch.object(routing, "executable", return_value=None):
            receipt = routing.prepare("session-a", "prepared", "Inspect",
                                      str(self.root), followup_mode="timer", defer_start=True)
        self.assertEqual(receipt["dispatch_id"], "prepared")
        with routing.connection() as db:
            binding = db.execute("""SELECT conversation_id,host_session_id
                FROM dsh_followup_bindings WHERE dispatch_id='prepared'""").fetchone()
        self.assertEqual(tuple(binding), ("session-a", "session-a"))

    def test_shared_daemon_binds_only_a_trusted_dsh_panel_scope(self):
        import panel_auth
        import time
        runtime = self.root / "runtime"
        trusted = runtime / panel_auth.SCOPE_FILE
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_HOST="antigravity",
                        DSH_PROFILE="desktop", ANTIGRAVITY_MONITOR_DATA_MODE="shared"):
            with patch.object(routing, "executable", return_value=None):
                routing.prepare("session-a", "no-scope", "Inspect", str(self.root),
                                followup_mode="timer", defer_start=True)
            with routing.connection() as db:
                self.assertIsNone(db.execute(
                    "SELECT 1 FROM dsh_followup_bindings WHERE dispatch_id='no-scope'").fetchone())
            panel_auth.write_trusted_scope({
                "version": 1, "host_instance": "dsh-panel", "profile_id": "desktop",
                "ledger_id": panel_auth.ledger_id(), "conversation_id": "session-a",
                "scope_generation": 1, "allowed_actions": sorted(panel_auth.BOUND_ACTIONS),
                "expires_at_ms": int(time.time() * 1000) + 60_000,
            })
            self.addCleanup(lambda: trusted.unlink(missing_ok=True))
            with patch.object(routing, "executable", return_value=None):
                routing.prepare("session-a", "dsh-panel", "Inspect", str(self.root),
                                followup_mode="timer", defer_start=True)
                routing.prepare("other-chat", "other-panel", "Inspect", str(self.root),
                                followup_mode="timer", defer_start=True)
            with routing.connection() as db:
                bound = {row[0] for row in db.execute(
                    "SELECT dispatch_id FROM dsh_followup_bindings")}
        self.assertEqual(bound, {"dsh-panel"})

    def test_live_host_presence_switches_projection_to_event(self):
        self.add_job("one")
        self.assertTrue(self.bind("one"))
        self.assertFalse(dsh_followup.host_available(now_ms=1000))
        dsh_followup.claim(host_instance="host-1", profile_scope="desktop",
                           ledger_id=dsh_followup._scope_identity()[1],
                           active_session_id="session-a", now_ms=1000)
        self.assertTrue(dsh_followup.host_available(now_ms=2000))
        self.assertFalse(dsh_followup.host_available(now_ms=1000 + dsh_followup.HOST_TTL_MS + 1))
        with patch.object(routing, "now_ms", return_value=2000):
            with routing.connection() as db:
                mode = db.execute(f"""SELECT {routing.followup_mode_column(db)}
                    FROM jobs WHERE id='one'""").fetchone()[0]
        self.assertEqual(mode, "event")
