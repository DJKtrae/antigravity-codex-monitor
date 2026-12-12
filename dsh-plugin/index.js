import { spawn } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { get } from 'node:http';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

export const name = 'codex-monitor';
export const inject = ['webServer'];

const server = fileURLToPath(new URL('./monitor/dashboard_server.py', import.meta.url));
const statePath = '/codex-monitor/status';
const backoff = [1, 2, 4, 8, 16, 30];

export function runtimePort(localAppData = process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local')) {
  const file = join(localAppData, 'CodexMonitor', 'runtime.json');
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
          if (health?.service === 'codex-monitor' && health.protocol === 1) {
            resolve({ kind: 'healthy' });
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
  const python = process.env.ANTIGRAVITY_MONITOR_PYTHON || 'python';
  const child = spawn(python, [server, '--port', String(port)], {
    detached: true,
    env: {
      ...process.env,
      ANTIGRAVITY_MONITOR_HOST: 'dsh',
      DSH_PROFILE: profile?.name || process.env.DSH_PROFILE || 'desktop',
      DSH_HOME: profile?.home || process.env.DSH_HOME || join(homedir(), '.dsh'),
      ANTIGRAVITY_MONITOR_STARTUP_STDERR: '1',
      PYTHONIOENCODING: 'utf-8',
    },
    stdio: ['ignore', 'ignore', 'pipe'],
    windowsHide: true,
  });
  let failure;
  let stderr = '';
  child.stderr.setEncoding('utf8');
  child.stderr.on('data', chunk => { stderr = (stderr + chunk).slice(-4096); });
  child.stderr.on('error', () => {});
  child.once('error', error => { failure = { reason: 'spawn', detail: error.message }; });
  child.once('exit', (code, signal) => { failure = { reason: 'exit', detail: signal || String(code) }; });
  child.unref();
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
            const dispatch = panel.changed === false && !Object.hasOwn(panel, 'capabilities')
              ? lastState?.capabilities.dispatch === true : panel.capabilities?.dispatch === true;
            next = { status: 'ready', port, capabilities: { dispatch } };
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
    const monitor = supervise(next => {
      state = next;
      const event = `data: ${JSON.stringify(state)}\n\n`;
      for (const response of listeners) response.write(event);
    }, { start: port => startMonitor(port, ctx.get('profileContext')) });
    const unregister = ctx.webServer.register({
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
          if (state.status === 'error' || state.stateError) monitor.retry();
          response.writeHead(204).end();
        } else {
          response.writeHead(405).end();
        }
      },
    });
    monitor.retry();
    return () => {
      unregister();
      monitor.dispose();
      for (const response of listeners) response.end();
      listeners.clear();
    };
  });
}
