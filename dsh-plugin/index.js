import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs';
import { get } from 'node:http';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

export const name = 'codex-monitor';
export const inject = ['webServer'];

const server = fileURLToPath(new URL('./monitor/dashboard_server.py', import.meta.url));
const launcher = fileURLToPath(new URL('./monitor/monitor_runtime.py', import.meta.url));
const statePath = '/codex-monitor/status';
const sessionPath = '/codex-monitor/panel-session';
const followupBase = '/internal/dsh-followup/v1';
const followupCacheFile = 'dsh-followup-delivered.json';
const followupIdleMs = 2000;
const backoff = [1, 2, 4, 8, 16, 30];
const scopeTtlMs = 120_000;
const claimWindowMs = 10_000;
const maxClaimsPerWindow = 12;
const boundActions = ['language', 'dispatch', 'settings', 'compact', 'delete', 'projects', 'update'];

export function runtimeDir(localAppData = process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local')) {
  return process.env.ANTIGRAVITY_MONITOR_RUNTIME_DIR || join(localAppData, 'CodexMonitor');
}

export function runtimePort(localAppData = process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local')) {
  const file = join(runtimeDir(localAppData), 'runtime.json');
  try {
    const runtime = JSON.parse(readFileSync(file, 'utf8').replace(/^\uFEFF/, ''));
    if (!runtime || typeof runtime !== 'object' || Array.isArray(runtime)) throw new Error('expected a JSON object');
    const port = Object.hasOwn(runtime, 'port') ? runtime.port : 18424;
    if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('port must be an integer from 1 to 65535');
    return port;
  } catch (error) {
    if (error.code === 'ENOENT') return 18424;
    throw new Error(`runtime.json: ${error.message}`);
  }
}

export function panelCredential(directory = runtimeDir()) {
  const configured = process.env.ANTIGRAVITY_MONITOR_HOST_CREDENTIAL;
  if (configured) return configured;
  try {
    const data = JSON.parse(readFileSync(join(directory, 'panel-credential.json'), 'utf8').replace(/^\uFEFF/, ''));
    return typeof data?.credential === 'string' ? data.credential : '';
  } catch {
    return '';
  }
}

export function writeTrustedScope(data, directory = runtimeDir()) {
  mkdirSync(directory, { recursive: true });
  const target = join(directory, 'panel-scope.json');
  const temporary = target + '.tmp';
  writeFileSync(temporary, JSON.stringify(data), { encoding: 'utf8', mode: 0o600 });
  renameSync(temporary, target);
}

export function clearTrustedScope(directory = runtimeDir()) {
  try {
    unlinkSync(join(directory, 'panel-scope.json'));
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
}

export function probe(port) {
  return new Promise(resolve => {
    const request = get({ hostname: '127.0.0.1', port, path: '/api/health', agent: false }, response => {
      if (response.statusCode !== 200) {
        resolve({ kind: 'occupied', detail: `HTTP ${response.statusCode}` });
        response.destroy();
        return;
      }
      let body = '';
      response.setEncoding('utf8');
      response.on('data', chunk => {
        body += chunk;
        if (body.length > 16384) request.destroy(new Error('Invalid health response'));
      });
      response.on('error', error => resolve({ kind: 'occupied', detail: error.message }));
      response.on('end', () => {
        try {
          const health = JSON.parse(body);
          // The launch coordinator performs the full authenticated identity
          // handshake. The host still refuses to treat an anonymous or
          // instance-less listener as its daemon.
          if (health?.service === 'codex-monitor' && health.protocol === 1 && health.ready === true
              && Number.isInteger(health.pid) && typeof health.service_id === 'string' && health.service_id
              && /^[0-9a-f]{32}$/.test(health.instance_id || '')) {
            resolve({ kind: 'healthy', health });
            return;
          }
        } catch { /* A listener with an invalid health response occupies the port. */ }
        resolve({ kind: 'occupied', detail: 'Incompatible /api/health response' });
      });
    });
    const deadline = setTimeout(() => request.destroy(new Error('Health request timed out')), 1000);
    request.on('close', () => clearTimeout(deadline));
    request.on('error', error => resolve(error.code === 'ECONNREFUSED'
      ? { kind: 'free' }
      : { kind: 'occupied', detail: error.message }));
  });
}

export async function readPanelState(port, fingerprint = '') {
  const params = new URLSearchParams();
  if (fingerprint) params.set('last_fingerprint', fingerprint);
  const query = params.size ? `?${params}` : '';
  const response = await fetch(`http://127.0.0.1:${port}/api/state${query}`, {
    redirect: 'error', signal: AbortSignal.timeout(15000),
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

function startMonitor(port, profile) {
  // Delegate start-up to the shared Python coordinator. It holds runtime.lock,
  // verifies the running identity and starts the one detached daemon.
  const python = process.env.ANTIGRAVITY_MONITOR_PYTHON || 'python';
  const child = spawn(python, [launcher, '--dashboard', server, '--port', String(port)], {
    env: {
      ...process.env,
      ANTIGRAVITY_MONITOR_HOST: 'dsh',
      DSH_PROFILE: profile?.name || process.env.DSH_PROFILE || 'desktop',
      DSH_HOME: profile?.home || process.env.DSH_HOME || join(homedir(), '.dsh'),
      PYTHONIOENCODING: 'utf-8',
    },
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: true,
  });
  let failure;
  let stderr = '';
  let stdout = '';
  child.stdout.setEncoding('utf8');
  child.stderr.setEncoding('utf8');
  child.stdout.on('data', chunk => { stdout = (stdout + chunk).slice(-8192); });
  child.stderr.on('data', chunk => { stderr = (stderr + chunk).slice(-4096); });
  child.stdout.on('error', () => {});
  child.stderr.on('error', () => {});
  child.once('error', error => { failure = { reason: 'spawn', detail: error.message }; });
  child.once('exit', (code, signal) => {
    if (code === 0) return;
    let reported = '';
    try {
      const line = stdout.trim().split(/\r?\n/).at(-1);
      reported = JSON.parse(line)?.error || '';
    } catch { /* Fall through to the exit status. */ }
    failure = { reason: 'exit', detail: [signal || String(code), reported].filter(Boolean).join(' · ') };
  });
  child.stdout.unref?.();
  child.stderr.unref?.();
  return {
    failure() {
      if (!failure) return null;
      const diagnostics = stderr.trim().split(/\r?\n/).filter(line => !line.startsWith('127.0.0.1 - - [')).at(-1);
      return { ...failure, detail: [failure.detail, diagnostics].filter(Boolean).join(' · ') };
    },
    stopStarting() {
      if (!failure) child.kill();
    },
  };
}

export function supervise(publish, {
  port: readPort = runtimePort, check = probe, start = startMonitor,
  state: readState = readPanelState, wait = sleep, now = Date.now,
} = {}) {
  let controller;
  let running;

  async function monitor(signal) {
    let port;
    let failures = 0;
    let child;
    let failure;
    try {
      port = readPort();
    } catch (error) {
      publish({ status: 'error', reason: 'config', detail: error.message, stopped: true });
      return;
    }

    while (!signal.aborted) {
      publish({ status: 'starting', port });
      let result = await check(port);
      if (signal.aborted) return;
      if (result.kind === 'free') {
        try {
          child = start(port);
          const deadline = now() + 10000;
          // Give the spawned service a chance to answer before deciding who owns the port.
          do {
            await wait(150, undefined, { signal });
            result = await check(port);
          } while (!signal.aborted && result.kind !== 'healthy' && !child.failure() && now() < deadline);
          if (signal.aborted) return;
          if (result.kind !== 'healthy') {
            failure = child.failure() || { reason: 'timeout' };
            if (result.kind === 'free') child.stopStarting();
          }
        } catch (error) {
          if (signal.aborted) return;
          failure = { reason: 'spawn', detail: error.message };
        }
      }
      if (result.kind === 'occupied') {
        publish({ status: 'error', reason: 'occupied', detail: result.detail, port, stopped: true });
        return;
      }
      if (result.kind === 'healthy') {
        const connectedAt = now();
        let fingerprint = '';
        let lastState;
        do {
          let next;
          try {
            const panel = await readState(port, fingerprint);
            if (!panel || typeof panel !== 'object' || Array.isArray(panel)) throw new Error('Invalid /api/state response');
            fingerprint = typeof panel.fingerprint === 'string' ? panel.fingerprint : '';
            // The status stream advertises whether the host can mint a grant;
            // the daemon's ticket-less capabilities stay read-only.
            const dispatch = panel.supports_write === true ? true
              : panel.changed === false && !Object.hasOwn(panel, 'capabilities')
                ? lastState?.capabilities.dispatch === true : panel.capabilities?.dispatch === true;
            next = { status: 'ready', port, capabilities: { dispatch } };
            if (typeof result.health?.instance_id === 'string') next.instanceId = result.health.instance_id;
            if (typeof result.health?.ledger_id === 'string') next.ledgerId = result.health.ledger_id;
            if (typeof result.health?.profile === 'string') next.profile = result.health.profile;
          } catch (error) {
            fingerprint = '';
            next = { status: 'ready', port, capabilities: { dispatch: false }, stateError: error.message };
          }
          if (signal.aborted) return;
          if (next.capabilities.dispatch !== lastState?.capabilities.dispatch || next.stateError !== lastState?.stateError) {
            publish(next);
            lastState = next;
          }
          await wait(2000, undefined, { signal });
          result = await check(port);
        } while (!signal.aborted && result.kind === 'healthy');
        if (signal.aborted) return;
        if (now() - connectedAt >= 60000) failures = 0;
        failure = child?.failure() || { reason: 'lost', detail: result.detail };
      }

      failures++;
      const retryAfter = now() + backoff[failures - 1] * 1000;
      const stopped = failures === backoff.length;
      publish({ status: 'error', ...failure, port, failures, retryAfter, stopped });
      if (stopped || signal.aborted) return;
      await wait(Math.max(0, retryAfter - now()), undefined, { signal });
      child = undefined;
      failure = undefined;
    }
  }

  return {
    retry() {
      controller?.abort();
      const next = new AbortController();
      controller = next;
      // Finish any in-flight probe before re-evaluating the port.
      running = Promise.resolve(running).then(() => {
        if (!next.signal.aborted) return monitor(next.signal);
      }).catch(error => {
        if (!next.signal.aborted) publish({ status: 'error', reason: 'lost', detail: error.message, stopped: true });
      });
    },
    dispose() { controller?.abort(); },
  };
}

const validIdentity = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;

export function hostConversation(ctx) {
  try {
    const controller = ctx.get?.('sessionController');
    const candidates = [
      controller?.activeSessionId, controller?.active?.sessionId, controller?.currentSessionId,
      ctx.get?.('chatContext')?.sessionId, ctx.get?.('activeSession')?.sessionId, ctx.get?.('session')?.sessionId,
    ];
    return candidates.find(value => typeof value === 'string' && validIdentity.test(value)) || '';
  } catch {
    return '';
  }
}

function agentService(ctx) {
  // Cordis exposes an injected service on the context; a host that does not
  // inject ``agents`` can still resolve it through ``get`` when available.
  try {
    if (ctx?.agents) return ctx.agents;
    return typeof ctx?.get === 'function' ? ctx.get('agents') : null;
  } catch {
    return null;
  }
}

export function followupSupported(ctx) {
  return typeof agentService(ctx)?.get === 'function';
}

export function monitorLanguage(ctx, config = {}) {
  const candidates = [];
  try {
    candidates.push(typeof config.language === 'function' ? config.language() : config.language);
  } catch { /* A host language probe must never break delivery. */ }
  for (const name of ['language', 'locale', 'i18n']) {
    try {
      let value = ctx?.get?.(name);
      if (typeof value === 'function') value = value();
      candidates.push(value?.current ?? value?.language ?? value);
    } catch { /* Optional host services. */ }
  }
  candidates.push(process.env.DSH_LANG, process.env.LC_ALL, process.env.LANG);
  const value = candidates.find(item => typeof item === 'string' && item.trim());
  return String(value || '').toLowerCase().startsWith('en') ? 'en' : 'zh';
}

export function followupMessage(item, language = 'zh') {
  const payload = item?.payload && typeof item.payload === 'object' ? item.payload : {};
  const status = payload.status || item?.status || '';
  const executor = {codex: 'Codex', dsh: 'DSH', claude: 'Claude Code', agy: 'Antigravity'}[payload.executor];
  const dispatch = item?.dispatch_id || '';
  const english = language === 'en';
  const statusText = english
    ? ({completed: 'completed', failed: 'failed', aborted: 'was aborted'}[status] || status)
    : ({completed: '已完成', failed: '执行失败', aborted: '已中止'}[status] || status);
  const hint = english
    ? ({completed: 'View the result in Monitor.', failed: 'View the error details in Monitor.',
        aborted: 'View the task details in Monitor.'}[status] || 'View the dispatch in Monitor.')
    : ({completed: '在 Monitor 查看结果。', failed: '在 Monitor 查看错误详情。',
        aborted: '在 Monitor 查看任务详情。'}[status] || '在 Monitor 查看这笔派单。');
  const actor = executor ? (english ? ` (${executor})` : `（${executor}）`) : '';
  return english
    ? `Codex Monitor · Dispatch ${dispatch} ${statusText}${actor}. ${hint}`
    : `Codex Monitor · 派单 ${dispatch} ${statusText}${actor}。${hint}`;
}

function followupCachePath(directory) {
  return join(directory, followupCacheFile);
}

export function readFollowupCache(directory = runtimeDir()) {
  try {
    const data = JSON.parse(readFileSync(followupCachePath(directory), 'utf8').replace(/^\uFEFF/, ''));
    return data && typeof data === 'object' && !Array.isArray(data) ? data : {};
  } catch {
    return {};
  }
}

function writeFollowupCache(directory, records) {
  try {
    mkdirSync(directory, {recursive: true});
    const target = followupCachePath(directory);
    const temporary = target + '.tmp';
    writeFileSync(temporary, JSON.stringify(records), {encoding: 'utf8', mode: 0o600});
    renameSync(temporary, target);
  } catch {
    // Delivery still succeeds; a restart may resend at most once.
  }
}

function rememberFollowup(directory, notification, state) {
  const records = readFollowupCache(directory);
  records[notification] = {state, at: Date.now()};
  const keys = Object.keys(records);
  if (keys.length > 500) {
    keys.sort((one, two) => (records[one]?.at || 0) - (records[two]?.at || 0));
    for (const key of keys.slice(0, keys.length - 500)) delete records[key];
  }
  writeFollowupCache(directory, records);
}

function forgetFollowup(directory, notification) {
  const records = readFollowupCache(directory);
  delete records[notification];
  writeFollowupCache(directory, records);
}

async function followupRequest(fetchImpl, port, credential, action, payload) {
  const response = await fetchImpl(`http://127.0.0.1:${port}${followupBase}/${action}`, {
    method: 'POST', redirect: 'error', signal: AbortSignal.timeout(5000),
    headers: {
      'Content-Type': 'application/json',
      'X-Monitor-Action': `dsh_followup_${action}`,
      'Authorization': `Bearer ${credential}`,
    },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

export async function consumeDshFollowups(ctx, {
  port, credential = '', hostInstance = '', profile = '', ledgerId = '',
  activeSessionId = '', directory = runtimeDir(), language = 'zh',
  fetchImpl = fetch, limit = 5, leaseMs = 30000,
} = {}) {
  if (!port || !credential || !hostInstance) return {skipped: 'unavailable'};
  // Without a host agent handle the timer receipt remains the only channel.
  if (!followupSupported(ctx)) return {skipped: 'unsupported'};
  const base = {host_instance: hostInstance, profile_id: profile, ledger_id: ledgerId};
  let claimed;
  try {
    claimed = await followupRequest(fetchImpl, port, credential, 'claim', {
      ...base, active_session_id: activeSessionId, limit, lease_ms: leaseMs,
    });
  } catch (error) {
    return {error: error.message, claimed: 0, delivered: [], failed: []};
  }
  const items = Array.isArray(claimed?.items) ? claimed.items : [];
  const delivered = [];
  const failed = [];
  for (const item of items) {
    if (!item || typeof item.notification_id !== 'string' || typeof item.host_session_id !== 'string') {
      continue;
    }
    const settle = async (kind, payload) => {
      try {
        await followupRequest(fetchImpl, port, credential, kind, {...base, ...payload});
        return true;
      } catch {
        return false;
      }
    };
    const cached = readFollowupCache(directory)[item.notification_id];
    if (!cached) {
      let agent;
      try {
        agent = agentService(ctx).get(item.host_session_id);
      } catch {
        agent = null;
      }
      const send = typeof agent?.followup === 'function' ? agent.followup.bind(agent)
        : typeof agent?.agent?.followup === 'function' ? agent.agent.followup.bind(agent.agent) : null;
      if (!send) {
        // A deleted or archived chat cannot be woken. Suppress future claims
        // instead of repeatedly retrying the same wake-up.
        const settled = await settle('fail', {
          items: [{notification_id: item.notification_id, lease_token: item.lease_token}],
          reason: 'agent_missing', undeliverable: true,
        });
        failed.push({notification_id: item.notification_id, reason: 'agent_missing', settled});
        continue;
      }
      // Record intent first: if the host dies after followup but before ACK,
      // the restart acknowledges without waking the chat a second time.
      rememberFollowup(directory, item.notification_id, 'sending');
      try {
        await send(followupMessage(item, language));
      } catch (error) {
        forgetFollowup(directory, item.notification_id);
        const settled = await settle('fail', {
          items: [{notification_id: item.notification_id, lease_token: item.lease_token}],
          reason: 'followup_failed', undeliverable: false,
        });
        failed.push({notification_id: item.notification_id, reason: 'followup_failed', settled});
        continue;
      }
      rememberFollowup(directory, item.notification_id, 'delivered');
    }
    const acked = await settle('ack', {
      items: [{notification_id: item.notification_id, lease_token: item.lease_token}],
    });
    if (acked) delivered.push(item.notification_id);
    else failed.push({notification_id: item.notification_id, reason: 'ack_pending', settled: false});
  }
  return {claimed: items.length, delivered, failed};
}

export function startDshFollowup(ctx, config, stateOf, sessionOf) {
  if (!followupSupported(ctx)) return {supported: false, dispose() {}};
  let stopped = false;
  let timer;
  let failures = 0;
  const credential = typeof config.credential === 'function'
    ? config.credential : () => config.credential || '';
  const profile = typeof config.profile === 'function'
    ? config.profile : () => config.profile?.name || process.env.DSH_PROFILE || 'desktop';
  const directory = config.runtimeDir || runtimeDir();
  const hostInstance = config.hostInstance || randomUUID();
  const language = () => monitorLanguage(ctx, config);
  const schedule = delay => {
    if (stopped) return;
    timer = setTimeout(run, Math.max(0, delay));
    timer.unref?.();
  };
  const run = async () => {
    if (stopped) return;
    let result;
    try {
      const state = stateOf() || {};
      const port = typeof state.port === 'number' ? state.port : 0;
      const secret = credential();
      if (state.status !== 'ready' || !port || !secret) {
        failures = 0;
        schedule(followupIdleMs);
        return;
      }
      result = await consumeDshFollowups(ctx, {
        port, credential: secret, hostInstance, profile: profile(),
        ledgerId: typeof state.ledgerId === 'string' ? state.ledgerId : '',
        activeSessionId: sessionOf(), directory, language: language(),
      });
    } catch (error) {
      result = {error: error?.message || 'followup_failed'};
    }
    if (result?.error) {
      failures++;
      schedule(Math.min(30000, 1000 * 2 ** Math.min(failures - 1, 5)));
    } else {
      failures = 0;
      schedule(followupIdleMs);
    }
  };
  schedule(0);
  return {supported: true, dispose() { stopped = true; if (timer) clearTimeout(timer); }};
}

function sameHostOrigin(request) {
  const origin = request.headers.origin;
  const host = request.headers.host;
  if (typeof origin !== 'string' || typeof host !== 'string' || !origin || !host) return false;
  try {
    const url = new URL(origin);
    return (url.protocol === 'http:' || url.protocol === 'https:') && url.host === host;
  } catch {
    return false;
  }
}

function readJsonBody(request, limit) {
  return new Promise((resolve, reject) => {
    let size = 0;
    let body = '';
    request.on('data', chunk => {
      size += Buffer.byteLength(chunk);
      if (size > limit) {
        reject(new Error('request_too_large'));
        request.destroy?.();
        return;
      }
      body += chunk;
    });
    request.on('end', () => {
      if (!body) {
        resolve({});
        return;
      }
      try {
        resolve(JSON.parse(body));
      } catch (error) {
        reject(error);
      }
    });
    request.on('error', reject);
  });
}

function sendJson(response, status, data) {
  const body = JSON.stringify(data);
  response.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': String(Buffer.byteLength(body)),
    'Cache-Control': 'no-store',
  });
  response.end(body);
}

async function claimPanelTicket(port, credential, payload) {
  const response = await fetch(`http://127.0.0.1:${port}/api/panel/session`, {
    method: 'POST', redirect: 'error', signal: AbortSignal.timeout(5000),
    headers: {
      'Content-Type': 'application/json',
      'X-Monitor-Action': 'panel_session',
      'Authorization': `Bearer ${credential}`,
    },
    body: JSON.stringify(payload),
  });
  if (!response.ok) return { error: `HTTP ${response.status}` };
  const data = await response.json();
  if (!data || typeof data.ticket !== 'string' || !data.ticket
      || typeof data.expires_at_ms !== 'number') {
    return { error: 'invalid_response' };
  }
  return { data };
}

async function revokePanelTickets(port, credential, hostInstance) {
  if (!port || !credential) return;
  try {
    await fetch(`http://127.0.0.1:${port}/api/panel/revoke`, {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(3000),
      headers: {
        'Content-Type': 'application/json',
        'X-Monitor-Action': 'panel_revoke',
        'Authorization': `Bearer ${credential}`,
      },
      body: JSON.stringify({ host_instance: hostInstance, scope_generation: 0 }),
    });
  } catch {
    // The daemon may already be gone; expiry still bounds any stale ticket.
  }
}

export function apply(ctx, config = {}) {
  if (config.workspaceModule === './monitor/scripts/dsh-workspaces.mjs') {
    // A second Loader entry for the same package also tries to register its web client.
    ctx.inject(['workspaceRegistry', 'sessionController'], async scope => {
      const workspaces = await import('./monitor/scripts/dsh-workspaces.mjs');
      scope.plugin(workspaces);
    });
  }
  ctx.effect(() => {
    let state = { status: 'starting' };
    const listeners = new Set();
    const directory = config.runtimeDir || runtimeDir();
    const credential = config.credential || (() => panelCredential(directory));
    const profileName = typeof config.profile === 'function'
      ? config.profile
      : () => config.profile?.name || ctx.get?.('profileContext')?.name
        || process.env.DSH_PROFILE || 'desktop';
    const conversationOf = config.conversation || (() => hostConversation(ctx));
    const hostInstance = config.hostInstance || randomUUID();
    const readPort = typeof config.port === 'function' ? config.port
      : typeof config.port === 'number' ? () => config.port : runtimePort;
    let scopeGeneration = 0;
    let activeConversation = null;
    let scopeTimer;
    const claims = [];

    function currentConversation() {
      const conversation = conversationOf() || '';
      if (conversation !== activeConversation) {
        activeConversation = conversation;
        scopeGeneration++;
      }
      return conversation;
    }

    function writeScope(conversation) {
      try {
        writeTrustedScope({
          version: 1,
          host_instance: hostInstance,
          profile_id: profileName() || '',
          ledger_id: typeof state.ledgerId === 'string' ? state.ledgerId : '',
          conversation_id: conversation,
          scope_generation: scopeGeneration,
          allowed_actions: conversation ? [...boundActions] : ['language', 'defaults'],
          expires_at_ms: Date.now() + scopeTtlMs,
        }, directory);
      } catch {
        // An unwritable runtime directory leaves the stdio surface read-only.
      }
    }

    function refreshScope() {
      const previous = activeConversation;
      const conversation = currentConversation();
      if (conversation !== previous) {
        // A chat switch invalidates grants bound to the previous conversation.
        revokeNow();
      }
      writeScope(conversation);
    }

    function observeConversation() {
      // The follow-up poll runs while the host is alive. Pick up a chat switch
      // quickly so MCP calls from the new chat stay in the trusted scope.
      const previous = activeConversation;
      const conversation = currentConversation();
      if (conversation !== previous) {
        revokeNow();
        writeScope(conversation);
      }
      return conversation;
    }

    function revokeNow() {
      let port;
      try {
        port = typeof state.port === 'number' ? state.port : readPort();
      } catch {
        return;
      }
      void revokePanelTickets(port, credential(), hostInstance);
    }

    const monitor = supervise(next => {
      const wasReady = state.status === 'ready';
      if (next.status === 'ready' && next.capabilities?.dispatch === true && !credential()) {
        // Without the host-held runtime credential no grant can be minted.
        next = { ...next, capabilities: { ...next.capabilities, dispatch: false } };
      }
      if (next.status === 'ready' && followupSupported(ctx) && credential()) {
        // The pane can show the active delivery channel without exposing any
        // dispatch or authorization detail.
        next = { ...next, notifications: true };
      }
      state = next;
      const event = `data: ${JSON.stringify(state)}\n\n`;
      for (const response of listeners) response.write(event);
      if (state.status === 'ready') {
        if (!scopeTimer) scopeTimer = setInterval(refreshScope, 30_000);
        refreshScope();
      } else if (wasReady) {
        // A lost daemon invalidates both the stdio call scope and panel tickets.
        scopeGeneration++;
        clearTrustedScope(directory);
        revokeNow();
      }
    }, {
      port: readPort,
      start: config.startMonitor || (port => startMonitor(port, ctx.get('profileContext'))),
    });

    const unregisterStatus = ctx.webServer.register({
      kind: 'exact',
      path: statePath,
      handler(request, response, peer) {
        if (peer?.principal.kind !== 'owner') {
          response.writeHead(403).end();
        } else if (request.method === 'GET') {
          response.writeHead(200, {
            'Content-Type': 'text/event-stream',
            'Cache-Control': 'no-store, no-transform',
          });
          listeners.add(response);
          response.once('close', () => listeners.delete(response));
          response.write(`data: ${JSON.stringify(state)}\n\n`);
        } else if (request.method === 'POST' && request.headers['x-codex-monitor-action'] === 'retry') {
          if (state.status === 'error' || state.stateError) {
            scopeGeneration++;
            clearTrustedScope(directory);
            revokeNow();
            monitor.retry();
          }
          response.writeHead(204).end();
        } else {
          response.writeHead(405).end();
        }
      },
    });

    const unregisterSession = ctx.webServer.register({
      kind: 'exact',
      path: sessionPath,
      async handler(request, response, peer) {
        if (peer?.principal.kind !== 'owner') {
          response.writeHead(403).end();
          return;
        }
        if (request.method !== 'POST') {
          response.writeHead(405).end();
          return;
        }
        // Owner, same-origin POST with the dedicated action header and JSON.
        if (request.headers['x-codex-monitor-action'] !== 'panel-session' || !sameHostOrigin(request)
            || !String(request.headers['content-type'] || '').toLowerCase().startsWith('application/json')) {
          response.writeHead(403).end();
          return;
        }
        const now = Date.now();
        while (claims.length && claims[0] <= now - claimWindowMs) claims.shift();
        if (claims.length >= maxClaimsPerWindow) {
          sendJson(response, 429, { error: 'rate_limited', code: 'rate_limited' });
          return;
        }
        claims.push(now);
        try {
          await readJsonBody(request, 8192);
        } catch {
          sendJson(response, 400, { error: 'invalid_request', code: 'invalid_request' });
          return;
        }
        if (state.status !== 'ready' || state.capabilities?.dispatch !== true
            || typeof state.port !== 'number') {
          sendJson(response, 503, { error: 'panel_unavailable', code: 'panel_unavailable' });
          return;
        }
        const secret = credential();
        if (!secret) {
          sendJson(response, 503, { error: 'panel_unavailable', code: 'panel_unavailable' });
          return;
        }
        const conversation = currentConversation();
        refreshScope();
        let result;
        try {
          result = await claimPanelTicket(state.port, secret, {
            host_instance: hostInstance,
            profile_id: profileName() || '',
            ledger_id: typeof state.ledgerId === 'string' ? state.ledgerId : '',
            conversation_id: conversation,
            scope_generation: scopeGeneration,
          });
        } catch {
          result = { error: 'unavailable' };
        }
        if (result.error) {
          sendJson(response, 503, { error: 'panel_unavailable', code: 'panel_unavailable' });
          return;
        }
        // Only the owner same-origin response carries the ticket. It is never
        // placed in the status stream, the iframe URL or persistent storage.
        sendJson(response, 200, {
          ticket: result.data.ticket,
          expires_at_ms: result.data.expires_at_ms,
          conversation_id: typeof result.data.conversation_id === 'string'
            ? result.data.conversation_id : conversation,
          scope_generation: Number.isInteger(result.data.scope_generation)
            ? result.data.scope_generation : scopeGeneration,
        });
      },
    });

    const followup = startDshFollowup(ctx, {
      credential, profile: profileName, runtimeDir: directory, hostInstance,
      language: config.language,
    }, () => state, observeConversation);
    monitor.retry();
    return () => {
      unregisterStatus();
      unregisterSession();
      followup.dispose();
      monitor.dispose();
      if (scopeTimer) clearInterval(scopeTimer);
      clearTrustedScope(directory);
      revokeNow();
      for (const response of listeners) response.end();
      listeners.clear();
    };
  });
}
