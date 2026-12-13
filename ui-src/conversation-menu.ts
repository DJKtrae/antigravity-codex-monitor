import { tr } from './language';
export type StopTarget = { dispatch_id: string; run_token: string; conversation_id: string; all_history: boolean };
export type Target = { title: string; session_id: string; dispatch_id: string; conversation_id: string; all_history: boolean;
  mode?: 'monitor_only'; stop?: StopTarget; blockedReason?: string };
export type DeleteReply = { confirmation?: string; revision?: string; count?: number; title?: string; scope?: string; expires_ms?: number;
  mode?: 'monitor_only'; scope_kind?: string; native?: boolean; executor?: string; deleted?: boolean; dispatch_ids?: string[];
  error?: string; code?: string; reason?: string };

type Failure = Error & {code?: string; reason?: string};

export function wireConversationMenu(find: (sid: string) => Target | undefined,
    request: (target: Target, confirmation: string) => Promise<DeleteReply>,
    deleted: (target: Target, ids: string[]) => void, requestStop: (run: StopTarget) => Promise<void>,
    allowStop: boolean | (() => boolean) = true, refreshList?: () => void) {
  const menu = document.getElementById('conversation-menu');
  const dialog = document.getElementById('delete-dialog') as HTMLDialogElement | null;
  if (!menu || !dialog) return;
  const action = menu.querySelector<HTMLButtonElement>('[data-menu-delete]')!;
  const deleteLabel = action.querySelector<HTMLElement>('[data-delete-label]');
  const stop = menu.querySelector<HTMLButtonElement>('[data-menu-stop]')!;
  const stopLabel = stop.querySelector<HTMLElement>('[data-stop-label]')!;
  const stopError = menu.querySelector<HTMLElement>('[data-stop-error]')!;
  const stopping = new Set<string>();
  const heading = dialog.querySelector<HTMLElement>('#delete-heading')!;
  const cancel = dialog.querySelector<HTMLButtonElement>('[data-delete-cancel]')!;
  const confirm = dialog.querySelector<HTMLButtonElement>('[data-delete-confirm]')!;
  const review = dialog.querySelector<HTMLButtonElement>('[data-delete-review]')!;
  const title = dialog.querySelector<HTMLElement>('[data-delete-title]')!;
  const description = dialog.querySelector<HTMLElement>('[data-delete-detail]')!;
  const error = dialog.querySelector<HTMLElement>('[data-delete-error]')!;
  const status = dialog.querySelector<HTMLElement>('[data-delete-status]')!;
  let opener: HTMLButtonElement | null = null;
  let target: Target | undefined;
  let rowTarget: Target | undefined;
  let openedStop: StopTarget | undefined;
  let confirmationToken = '';
  let previewRevision = '';
  let previewDescription = '';
  let expiresAtMs = 0;
  let expiresTimer = 0;
  let previewSeq = 0;
  let deleting = false;
  let confirmingStop = false;
  const stopAllowed = () => typeof allowStop === 'function' ? allowStop() : allowStop;
  stop.hidden = !stopAllowed();
  const confirmLabel = (mode?: 'monitor_only') => mode === 'monitor_only' ? tr("删除 Monitor 记录") : tr("永久删除");
  const menuButtons = () => [...menu!.querySelectorAll<HTMLButtonElement>('button')]
    .filter(button => !button.hidden && !button.disabled);

  function resetPreview() {
    previewSeq++;
    confirmationToken = '';
    previewRevision = '';
    previewDescription = '';
    expiresAtMs = 0;
    window.clearTimeout(expiresTimer);
    expiresTimer = 0;
    review.hidden = true;
  }
  function currentButton() {
    if (opener?.isConnected) return opener;
    if (!opener) return null;
    const list = document.getElementById(opener.dataset.list || '');
    return [...list?.querySelectorAll<HTMLButtonElement>('[data-more-session]') || []]
      .find(button => button.dataset.moreSession === opener!.dataset.moreSession) || null;
  }
  function visible(button: HTMLButtonElement | null): button is HTMLButtonElement {
    if (!button?.isConnected || !button.getClientRects().length) return false;
    const rect = button.getBoundingClientRect();
    return rect.bottom > 0 && rect.top < innerHeight && rect.right > 0 && rect.left < innerWidth;
  }
  function closeMenu(restore = false) {
    confirmingStop = false;
    openedStop = undefined;
    stopLabel.textContent = tr("中止本单");
    try { menu!.hidePopover?.(); } catch { /* not open, or no Popover API */ }
    menu!.hidden = true;
    currentButton()?.setAttribute('aria-expanded', 'false');
    if (restore) currentButton()?.focus({preventScroll:true});
  }
  function closeDialog() {
    if (dialog!.open) dialog!.close();
  }
  function placeMenu() {
    const anchor = currentButton();
    if (!visible(anchor)) { closeMenu(); return; }
    const rect = anchor.getBoundingClientRect();
    const style = getComputedStyle(document.documentElement);
    const inset = Number.parseFloat(style.getPropertyValue('--monitor-menu-inset')) || 8;
    const gap = Number.parseFloat(style.getPropertyValue('--monitor-menu-gap')) || 6;
    const vw = document.documentElement.clientWidth || innerWidth;
    const vh = document.documentElement.clientHeight || innerHeight;
    menu!.style.maxInlineSize = Math.max(0, vw - inset * 2) + 'px';
    menu!.style.maxBlockSize = Math.max(0, vh - inset * 2) + 'px';
    const width = Math.min(menu!.offsetWidth || menu!.scrollWidth, vw - inset * 2);
    const height = Math.min(menu!.offsetHeight || menu!.scrollHeight, vh - inset * 2);
    const left = Math.min(Math.max(inset, rect.right - width), Math.max(inset, vw - width - inset));
    let top = rect.bottom + gap;
    if (top + height > vh - inset) {
      const above = rect.top - gap - height;
      top = above >= inset ? above : Math.max(inset, vh - inset - height);
    }
    menu!.style.inset = 'auto';
    menu!.style.left = left + 'px';
    menu!.style.top = top + 'px';
  }
  function focusMenuEdge(edge: 'first' | 'last') {
    const buttons = menuButtons();
    (edge === 'last' ? buttons.at(-1) : buttons[0])?.focus({preventScroll:true});
  }
  function openMenu(button: HTMLButtonElement, edge: 'first' | 'last' = 'first'): boolean {
    const next = find(button.dataset.moreSession || '');
    if (!next) return false;
    closeMenu();
    target = next;
    rowTarget = next;
    openedStop = next.stop;
    opener = button;
    if (deleteLabel) deleteLabel.textContent = next.mode === 'monitor_only' ? tr("删除 Monitor 记录") : tr("永久删除此对话");
    stopError.hidden = true;
    menu!.hidden = false;
    menu!.showPopover?.();
    button.setAttribute('aria-expanded', 'true');
    refresh();
    focusMenuEdge(edge);
    return true;
  }
  function refresh() {
    stop.hidden = !stopAllowed();
    const latest = target ? find(target.session_id) : undefined;
    if (dialog!.open) {
      // A revoked capability or an ambiguous/replaced row invalidates the
      // preview even though the menu itself is already closed.
      if (!latest || latest.dispatch_id !== target?.dispatch_id
          || latest.conversation_id !== target?.conversation_id) {
        resetPreview();
        closeDialog();
        return;
      }
    }
    if (menu!.hidden) return;
    const anchor = currentButton();
    if (!anchor || !latest) {
      closeMenu();
      if (dialog!.open) closeDialog();
      return;
    }
    rowTarget = latest;
    if (!dialog!.open) target = latest;
    if (!visible(anchor)) { closeMenu(); return; }
    const live = openedStop;
    const current = latest.stop;
    // Keep the run the user opened, even if a new turn starts in the same row.
    const liveRun = !!live && !!current && live.run_token === current.run_token && live.dispatch_id === current.dispatch_id
      && live.conversation_id === current.conversation_id && live.all_history === current.all_history;
    stop.disabled = !liveRun || stopping.has(live!.run_token);
    stop.title = liveRun ? '' : tr("当前没有可终止的运行任务");
    action.disabled = !!latest.blockedReason;
    action.title = latest.blockedReason || '';
    if (deleteLabel && latest.mode === 'monitor_only') deleteLabel.textContent = tr("删除 Monitor 记录");
    anchor.setAttribute('aria-expanded', 'true');
    placeMenu();
  }
  function showFailure(failure: Failure, phase: 'preview' | 'commit') {
    confirmationToken = '';
    expiresAtMs = 0;
    window.clearTimeout(expiresTimer);
    confirm.disabled = true;
    cancel.disabled = false;
    const reason = failure.reason || '';
    let message = failure.message || tr("删除未完成");
    let actionLabel = tr("重新核对");
    if (reason === 'expired' || (!reason && /过期|expired/i.test(message))) {
      message = tr("确认已过期，请重新核对 / Confirmation expired. Review again.");
      actionLabel = tr("重新核对 / Review again");
    } else if (reason === 'active' || (!reason && /运行|等待|running|queued/i.test(message))) {
      message = tr("仍有任务运行或等待派发，结束后可重新核对 / Tasks are running or queued. Review again when they finish.");
      actionLabel = tr("重新核对 / Review again");
    } else if (reason === 'scope_mismatch' || reason === 'revision_changed') {
      message = reason === 'revision_changed'
        ? tr("记录已有更新，请重新核对 / The records changed. Review again.")
        : tr("任务归属已变化，请刷新历史并重新选择 / The task's conversation changed. Refresh history and select it again.");
      actionLabel = tr("刷新历史 / Refresh history");
    }
    description.textContent = previewDescription || (target ? target.title : '');
    error.textContent = message;
    error.hidden = false;
    status.hidden = true;
    review.textContent = actionLabel;
    review.hidden = false;
    review.dataset.reason = reason;
    if (phase === 'preview') confirm.textContent = target ? confirmLabel(target.mode) : tr("永久删除");
  }
  function expirePreview() {
    confirmationToken = '';
    expiresAtMs = 0;
    confirm.disabled = true;
    review.textContent = tr("重新核对 / Review again");
    review.dataset.reason = 'expired';
    review.hidden = false;
    error.textContent = tr("确认已过期，请重新核对 / Confirmation expired. Review again.");
    error.hidden = false;
  }
  function armExpiry() {
    window.clearTimeout(expiresTimer);
    if (!expiresAtMs) return;
    const remaining = expiresAtMs - Date.now();
    if (remaining <= 0) { expirePreview(); return; }
    expiresTimer = window.setTimeout(() => { if (confirmationToken) expirePreview(); }, remaining);
  }
  function validatePreview(plan: DeleteReply, chosen: Target) {
    if (!plan.confirmation) throw Error(plan.error || tr("无法读取这段对话的派发记录"));
    if (plan.mode && chosen.mode && plan.mode !== chosen.mode) throw scopeFailure();
    if (plan.scope_kind && plan.scope_kind !== (chosen.all_history ? 'all_history' : 'conversation')) throw scopeFailure();
    if (plan.scope != null && plan.scope !== chosen.conversation_id) throw scopeFailure();
    confirmationToken = plan.confirmation;
    previewRevision = plan.revision || '';
    expiresAtMs = Number(plan.expires_ms) || 0;
    if (expiresAtMs && expiresAtMs <= Date.now()) throw expiredFailure();
  }
  function scopeFailure(): Failure {
    const failure = Error(tr("任务归属已变化，请刷新历史并重新选择")) as Failure;
    failure.code = 'reopen_required';
    failure.reason = 'scope_mismatch';
    return failure;
  }
  function expiredFailure(): Failure {
    const failure = Error(tr("确认已过期，请重新核对")) as Failure;
    failure.code = 'reopen_required';
    failure.reason = 'expired';
    return failure;
  }
  function describePreview(plan: DeleteReply, chosen: Target) {
    const count = plan.count ?? 1;
    if ((plan.mode ?? chosen.mode) === 'monitor_only') {
      description.textContent = tr("将从 Monitor 删除 {0} 条派单记录。原生 Codex/DSH 会话、rollout 和状态库会保留。", count)
        + ' ' + tr("执行器：{0} · 所属对话：{1}", plan.executor || '', chosen.conversation_id);
    } else {
      const records = count > 1 ? count + tr(" 条派发记录") : tr("对应的派发记录");
      description.textContent = tr("将删除") + (plan.native ? tr("本机聊天文件及") : '') + records + tr('。')
        + (plan.native && plan.executor === 'codex' ? tr("如有派生的子对话，也会一并删除。") : '');
    }
    previewDescription = description.textContent;
  }
  async function preview(chosen: Target) {
    const seq = ++previewSeq;
    confirmationToken = '';
    previewRevision = '';
    previewDescription = '';
    expiresAtMs = 0;
    window.clearTimeout(expiresTimer);
    error.hidden = true;
    status.hidden = true;
    review.hidden = true;
    confirm.disabled = true;
    cancel.disabled = false;
    confirm.textContent = confirmLabel(chosen.mode);
    heading.textContent = chosen.mode === 'monitor_only' ? tr("删除 Monitor 记录？") : tr("永久删除此对话？");
    title.textContent = chosen.title;
    description.textContent = tr("正在核对这段对话的派发记录…");
    if (!dialog!.open) dialog!.showModal();
    cancel.focus();
    try {
      const plan = await request(chosen, '');
      if (seq !== previewSeq || !dialog!.open || target !== chosen) return;
      validatePreview(plan, chosen);
      describePreview(plan, chosen);
      confirm.disabled = false;
      armExpiry();
    } catch (e) {
      if (seq !== previewSeq || !dialog!.open || target !== chosen) return;
      showFailure(e as Failure, 'preview');
    }
  }

  document.addEventListener('click', event => {
    const button = (event.target as Element).closest<HTMLButtonElement>('[data-more-session]');
    if (!button) return;
    const same = currentButton() === button && !menu!.hidden;
    closeMenu();
    if (same) return;
    openMenu(button);
  });
  document.addEventListener('keydown', event => {
    const trigger = (event.target as Element).closest?.<HTMLButtonElement>('[data-more-session]');
    if (!trigger) return;
    if (!menu!.hidden) {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        closeMenu(true);
      }
      return;
    }
    if (event.key === 'Enter' || event.key === ' ' || event.key === 'Spacebar' || event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      if (openMenu(trigger, event.key === 'ArrowUp' ? 'last' : 'first')) {
        event.preventDefault();
        event.stopPropagation();
      }
    }
  }, true);
  document.addEventListener('pointerdown', event => {
    if (!menu!.hidden && !menu!.contains(event.target as Node) && !(event.target as Element).closest('[data-more-session]')) closeMenu();
  });
  menu.addEventListener('keydown', event => {
    if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
      event.preventDefault();
      event.stopPropagation();
      const buttons = menuButtons();
      if (!buttons.length) return;
      const index = buttons.indexOf(document.activeElement as HTMLButtonElement);
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1
        : index < 0 ? (event.key === 'ArrowUp' ? buttons.length - 1 : 0)
        : (index + (event.key === 'ArrowUp' ? -1 : 1) + buttons.length) % buttons.length;
      buttons[next]?.focus({preventScroll:true});
      return;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeMenu(true);
      return;
    }
    if (event.key === 'Tab') {
      const anchor = currentButton();
      event.preventDefault();
      event.stopPropagation();
      closeMenu(false);
      if (anchor) {
        const focusable = [...document.querySelectorAll<HTMLElement>(
          'a[href],button:not([disabled]),select:not([disabled]),input:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])')]
          .filter(el => el.getClientRects().length && !el.closest('#conversation-menu'));
        const index = focusable.indexOf(anchor);
        focusable[index + (event.shiftKey ? -1 : 1)]?.focus({preventScroll:true});
      }
    }
  });
  window.addEventListener('resize', () => { if (!menu!.hidden) closeMenu(true); });
  document.addEventListener('scroll', () => {
    if (!menu!.hidden) {
      if (!visible(currentButton())) closeMenu();
      else placeMenu();
    }
  }, true);
  stop.onclick = async () => {
    refresh();
    const chosen = rowTarget;
    if (menu!.hidden || stop.disabled || !chosen?.stop) return;
    const run = chosen.stop;
    if (!confirmingStop) {
      confirmingStop = true;
      stopLabel.textContent = tr("确认中止本单");
      placeMenu();
      return;
    }
    stopping.add(run.run_token);
    stop.disabled = true;
    stopError.hidden = true;
    try {
      await requestStop(run);
      if (rowTarget === chosen && !menu!.hidden) closeMenu(true);
    } catch (e) {
      if (rowTarget === chosen && !menu!.hidden) {
        stopError.textContent = e instanceof Error ? e.message : String(e);
        stopError.hidden = false;
      }
    } finally {
      stopping.delete(run.run_token);
      refresh();
    }
  };
  action.onclick = () => {
    const chosen = target ? find(target.session_id) : undefined;
    if (!chosen) return;
    closeMenu();
    target = chosen;
    rowTarget = chosen;
    void preview(chosen);
  };
  cancel.onclick = () => closeDialog();
  review.onclick = () => {
    const reason = review.dataset.reason || '';
    if (reason === 'scope_mismatch') {
      closeDialog();
      refreshList?.();
      return;
    }
    const chosen = target ? find(target.session_id) : undefined;
    if (!chosen) {
      closeDialog();
      refreshList?.();
      return;
    }
    target = chosen;
    rowTarget = chosen;
    void preview(chosen);
  };
  dialog.addEventListener('cancel', event => { if (deleting) event.preventDefault(); });
  dialog.addEventListener('close', () => {
    // A queued close event from a previous preview can arrive after a new
    // dialog has already reopened; never let it clear the new session.
    if (dialog!.open) return;
    resetPreview();
    deleting = false;
    cancel.disabled = false;
    status.hidden = true;
    confirm.textContent = target ? confirmLabel(target.mode) : tr("永久删除");
    const button = currentButton();
    if (visible(button)) button.focus({preventScroll:true});
    else {
      const narrow = matchMedia('(max-width:780px)').matches;
      const fallback = narrow
        ? document.getElementById('mt-history-btn') || document.getElementById('task-trigger')
        : document.getElementById('side-search');
      fallback?.focus({preventScroll:true});
    }
    target = undefined;
    rowTarget = undefined;
    opener = null;
  });
  confirm.onclick = async () => {
    if (!target || !confirmationToken || deleting) return;
    const chosen = target;
    const live = find(chosen.session_id);
    if (!live || live.session_id !== chosen.session_id || live.dispatch_id !== chosen.dispatch_id
        || live.conversation_id !== chosen.conversation_id || (live.mode || '') !== (chosen.mode || '')) {
      showFailure(scopeFailure(), 'commit');
      return;
    }
    if (expiresAtMs && Date.now() >= expiresAtMs) { expirePreview(); return; }
    deleting = true;
    confirm.disabled = cancel.disabled = review.disabled = true;
    confirm.textContent = tr("正在删除…");
    status.textContent = tr("正在删除…");
    status.hidden = false;
    error.hidden = true;
    try {
      const reply = await request(chosen, confirmationToken);
      if (!reply.deleted) throw Error(reply.error || tr("删除未完成"));
      deleted(chosen, reply.dispatch_ids || []);
      closeDialog();
    } catch (e) {
      const failure = e as Failure;
      showFailure(failure, 'commit');
      status.hidden = true;
      if (failure.code === 'reopen_required') {
        confirmationToken = '';
        confirm.disabled = true;
      }
    } finally {
      deleting = false;
      cancel.disabled = false;
      review.disabled = false;
      if (confirmationToken) confirm.disabled = false;
      if (dialog!.open) confirm.textContent = confirmLabel(chosen.mode);
    }
  };
  return refresh;
}
