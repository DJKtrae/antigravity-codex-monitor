import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import unittest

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

    def test_package_manifest_hashes_packaged_runtime(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            pack.stage_package(package)
            version = json.loads((package / "package.json").read_text("utf-8"))["version"]
            monitor = package / "monitor"
            manifest = json.loads((monitor / "build-manifest.json").read_text("utf-8"))
            self.assertEqual(manifest["version"], version)
            self.assertFalse((monitor / "mcp_config.json").exists())
            self.assertTrue((package / "cordis.patch.yml").is_file())
            for key in ("dashboard_server.py", "server.py", "ui/app.html", "scripts/dsh-workspaces.mjs"):
                self.assertEqual(manifest["sha256"][key], hashlib.sha256((monitor / key).read_bytes()).hexdigest())
