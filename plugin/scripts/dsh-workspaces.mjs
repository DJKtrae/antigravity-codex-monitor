import { mkdir, readdir, readFile, rename, unlink, writeFile } from 'node:fs/promises';
import { randomUUID } from 'node:crypto';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';

async function rememberTitle(pending, workspace) {
  const names = join(dirname(pending), 'names');
  await mkdir(names, { recursive: true });
  const temp = join(names, randomUUID() + '.tmp');
  try {
    await writeFile(temp, JSON.stringify({ title: workspace.title }), 'utf8');
    await rename(temp, join(names, workspace.id + '.json'));
  } finally {
    await unlink(temp).catch(error => { if (error.code !== 'ENOENT') throw error; });
  }
}

// WorkspaceRegistry belongs to the desktop host. Its mutations also notify the live sidebar.
async function drain(ctx, pending, failures) {
  const names = await readdir(pending).catch(error => {
    if (error.code === 'ENOENT') return [];
    throw error;
  });
  let summaries;
  for (const name of names) {
    const renameRequest = /^name-([\da-f-]{36})-[\da-f]{16}\.json$/i.exec(name);
    const removed = /^removed-(session-[\w-]+)\.json$/.exec(name);
    if (!removed && !renameRequest && !/^session-[\w-]+\.json$/.test(name)) continue;
    const failed = failures.get(name);
    if (failed && Date.now() < failed.next) continue;
    const file = join(pending, name);
    try {
      const { session, cwd, title, workspace: id, previous } = JSON.parse(await readFile(file, 'utf8'));
      if (removed) {
        if (session !== removed[1]) throw new Error('Session ID mismatch');
        for (const workspace of ctx.workspaceRegistry.list()) {
          if (workspace.sessionIds.includes(session)) await workspace.detachSession(session);
        }
        if (ctx.workspaceRegistry.pinnedSessionIds.includes(session)) await ctx.workspaceRegistry.unpinSession(session);
        if (ctx.workspaceRegistry.archivedSessionIds.includes(session)) await ctx.workspaceRegistry.unarchiveSession(session);
        ctx.emit('api-session/removed', session);
        await unlink(file);
        failures.delete(name);
        continue;
      }
      if (renameRequest) {
        if (renameRequest[1] !== id) throw new Error('Workspace ID mismatch');
        const workspace = ctx.workspaceRegistry.get(id);
        if (workspace && workspace.title === previous) {
          await workspace.setTitle(title);
          await rememberTitle(pending, workspace);
        }
        await unlink(file);
        failures.delete(name);
        continue;
      }
      if (name !== session + '.json') throw new Error('Session ID mismatch');
      // The desktop tree joins workspace members with its own in-memory session list.
      // Headless dispatches run in another process and do not emit the desktop's session-added event.
      summaries ??= (await ctx.sessionController.list({}, new AbortController().signal)).items;
      const summary = summaries.find(item => item.sessionId === session);
      if (!summary || summary.blank) throw new Error('Waiting for the DSH session list');
      const existing = await ctx.workspaceRegistry.resolveByPath(cwd);
      const workspace = existing || await ctx.workspaceRegistry.create(cwd, title);
      if (!existing && workspace.title === title) await rememberTitle(pending, workspace);
      await workspace.attachSession(session);
      ctx.emit('api-session/added', summary);
      await unlink(file);
      failures.delete(name);
    } catch (error) {
      if (!failed) console.warn('Antigravity workspace grouping:', String(error));
      const delay = Math.min((failed?.delay || 1000) * 2, 60000);
      failures.set(name, { next: Date.now() + delay, delay });
    }
  }
}

export async function apply(ctx) {
  // Producers currently share one queue per DSH home, owned by the desktop profile.
  const profile = ctx.get?.('profileContext');
  if ((profile?.name || process.env.DSH_PROFILE || 'desktop') !== 'desktop') return;
  const pending = join(profile?.home || process.env.DSH_HOME || join(homedir(), '.dsh'), 'antigravity-monitor', 'pending');
  const failures = new Map();
  let timer;
  let stopped = false;
  async function poll() {
    try {
      await drain(ctx, pending, failures);
    } catch (error) {
      console.warn('Antigravity workspace grouping:', String(error));
    } finally {
      if (!stopped) timer = setTimeout(poll, 3000);
    }
  }
  ctx.effect(() => () => { stopped = true; clearTimeout(timer); });
  await poll();
}
