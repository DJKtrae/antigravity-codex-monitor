import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from plugin import dsh_groups


ROOT = Path(__file__).resolve().parents[1]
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
                assert.equal(!!frame, readonly !== undefined);
                if (frame) {
                    const url = new URL(frame.props.src);
                    assert.equal(url.pathname, '/dsh');
                    assert.equal(url.searchParams.get('lang'), 'en');
                    assert.equal(url.searchParams.get('readonly'), readonly ? '1' : null);
                }
            }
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
