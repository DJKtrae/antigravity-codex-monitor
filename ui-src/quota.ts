import { language, tr } from './language';

type QuotaWindow = {
  remaining_percent: number;
  window_minutes?: number | null;
  resets_at_ms: number | null;
};

export type CodexQuota = {
  plan_type: string | null;
  primary: QuotaWindow | null;
  secondary: QuotaWindow | null;
  updated_ms: number;
  stale?: boolean;
  age_ms?: number;
};

export type AgyQuotaWindow = {
  remaining_percent: number | null;
  window_minutes?: number | null;
  resets_at_ms: number | null;
};

export type AgyQuota = {
  status: 'idle' | 'loading' | 'fresh' | 'partial' | 'stale' | 'unavailable';
  refreshing?: boolean;
  updated_ms: number | null;
  reason_code?: string | null;
  groups?: {
    gemini?: {five_hour?: AgyQuotaWindow | null; weekly?: AgyQuotaWindow | null};
    claude_gpt?: {five_hour?: AgyQuotaWindow | null; weekly?: AgyQuotaWindow | null};
  };
};

function countdown(ms: number): string {
  const seconds = Math.ceil(ms / 1000);
  const minutes = Math.floor(seconds / 60);
  const hours = Math.floor(minutes / 60);
  if (hours >= 24) return tr("{0}天{1}小时", Math.floor(hours / 24), hours % 24);
  if (hours) return tr("{0}小时{1}分钟", hours, minutes % 60);
  return minutes ? tr("{0}分钟", minutes) : tr("{0}秒", seconds);
}

function windowName(minutes: number | null | undefined, index: number, detailed = false): string {
  if (!minutes) {
    return index === 0 ? (detailed ? tr("主窗口") : tr("主")) : (detailed ? tr("次窗口") : tr("次"));
  }
  if (detailed) {
    if (minutes % 1440 === 0) return tr("{0}日窗口", minutes / 1440);
    if (minutes % 60 === 0) return tr("{0}小时窗口", minutes / 60);
    return tr("{0}分钟窗口", minutes);
  }
  if (minutes === 10080) return tr("周");
  if (minutes % 1440 === 0) return tr("{0}天", minutes / 1440);
  if (minutes % 60 === 0) return `${minutes / 60}h`;
  return tr("{0}分钟", minutes);
}

const AGY_WINDOW_NAMES: Record<string, string> = {five_hour: "5 小时窗口", weekly: "每周窗口"};
const AGY_GROUP_NAMES: Record<string, string> = {gemini: "Gemini 模型", claude_gpt: "Claude 与 GPT 模型"};

export function wireQuota(refreshAgy?: () => void) {
  const button = document.querySelector<HTMLButtonElement>('#codex-quota-btn');
  const card = document.querySelector<HTMLElement>('#codex-quota-card');
  if (!button || !card) return;
  const summary = button.querySelector('span')!;
  const plan = card.querySelector<HTMLElement>('.quota-plan')!;
  const empty = card.querySelector<HTMLElement>('.quota-empty')!;
  const updated = card.querySelector<HTMLTimeElement>('.quota-updated')!;
  const source = updated.parentElement!;
  const codexSection = card.querySelector<HTMLElement>('#codex-quota-section')!;
  const agySection = card.querySelector<HTMLElement>('#agy-quota-section')!;
  const agyStatus = card.querySelector<HTMLElement>('#agy-quota-status')!;
  const agyUpdated = card.querySelector<HTMLTimeElement>('.agy-quota-updated')!;
  const agyGroupNodes = Array.from(card.querySelectorAll<HTMLElement>('[data-agy-group]'));
  const windows = Array.from(codexSection.querySelectorAll<HTMLElement>('.quota-window'), row => ({
    row, value: row.querySelector<HTMLElement>('.quota-value')!,
    name: row.querySelector<HTMLElement>('strong')!,
    meter: row.querySelector<HTMLMeterElement>('meter')!,
    reset: row.querySelector<HTMLElement>('.quota-reset')!,
    time: row.querySelector<HTMLTimeElement>('time')!,
  }));
  const agyRows = agyGroupNodes.map(row => ({
    row,
    group: row.dataset.agyGroup || '',
    window: row.dataset.agyWindow || '',
    value: row.querySelector<HTMLElement>('.quota-value')!,
    name: row.querySelector<HTMLElement>('strong')!,
    meter: row.querySelector<HTMLMeterElement>('meter')!,
    reset: row.querySelector<HTMLElement>('.quota-reset')!,
    time: row.querySelector<HTMLTimeElement>('time')!,
  }));

  function position() {
    const anchor = button!.getBoundingClientRect();
    const { clientWidth, clientHeight } = document.documentElement;
    const gap = 7;
    const edge = 8;
    const below = clientHeight - anchor.bottom - gap - edge;
    const above = anchor.top - gap - edge;
    const fullHeight = card!.scrollHeight + card!.offsetHeight - card!.clientHeight;
    const openAbove = fullHeight > below && above > below;
    const fitsEitherSide = Math.max(above, below) >= 96;
    const top = fitsEitherSide
      ? openAbove ? Math.max(edge, anchor.top - gap - fullHeight) : Math.max(edge, anchor.bottom + gap)
      : edge;
    const maxHeight = fitsEitherSide && openAbove ? above : clientHeight - top - edge;
    card!.style.setProperty('--quota-right', (clientWidth - anchor.right) + 'px');
    card!.style.setProperty('--quota-top', top + 'px');
    card!.style.setProperty('--quota-max-height', Math.max(0, maxHeight) + 'px');
  }

  let formatLanguage = language;
  let percent = new Intl.NumberFormat(language, { style: 'percent', maximumFractionDigits: 1 });
  let date = new Intl.DateTimeFormat(language, { dateStyle: 'medium', timeStyle: 'short' });
  let previousPill = '';
  let lastQuota: CodexQuota | null = null;
  let lastAgy: AgyQuota | null | undefined;
  let lastNow = Date.now();
  let lastNowAt = performance.now();

  function syncFormats() {
    if (language !== formatLanguage) {
      formatLanguage = language;
      percent = new Intl.NumberFormat(language, { style: 'percent', maximumFractionDigits: 1 });
      date = new Intl.DateTimeFormat(language, { dateStyle: 'medium', timeStyle: 'short' });
    }
  }

  function describe(window: QuotaWindow | null | undefined, index: number, now: number) {
    if (!window) return null;
    const remaining = window.remaining_percent;
    const stale = window.resets_at_ms != null && window.resets_at_ms <= now;
    const tone = stale ? 'muted' : remaining < 15 ? 'low' : remaining <= 30 ? 'warn' : 'normal';
    const value = percent.format(remaining / 100);
    const label = windowName(window.window_minutes, index) + ' ' + (stale ? tr("待刷新") : value);
    return { window, stale, tone, value, label };
  }

  function paintCard(quota: CodexQuota | null, now: number,
                     details: ReturnType<typeof describe>[]) {
    empty.hidden = !!quota;
    plan.hidden = !quota;
    if (quota) {
      const type = quota.plan_type;
      plan.textContent = tr("套餐：{0}", typeof type === 'string' && type ? type[0].toUpperCase() + type.slice(1) : tr("未知"));
      updated.dateTime = new Date(quota.updated_ms).toISOString();
      const age = Math.max(quota.age_ms ?? 0, now - quota.updated_ms, 0);
      updated.textContent = quota.stale ? tr("上次记录 · {0}前", countdown(age))
        : tr("最近更新：{0}", date.format(quota.updated_ms));
      updated.title = date.format(quota.updated_ms);
    }
    source.hidden = !quota;
    codexSection.hidden = !quota;
    windows.forEach(({ row, name, value, meter, reset, time }, i) => {
      const detail = details[i];
      row.hidden = !detail;
      if (!detail) return;
      const { window, stale, tone, value: formatted } = detail;
      name.textContent = windowName(window.window_minutes, i, true);
      row.dataset.tone = quota?.stale ? 'muted' : tone;
      value.textContent = stale || quota?.stale ? tr("上次记录 {0}", formatted) : tr("剩余 {0}", formatted);
      meter.value = window.remaining_percent;
      const resetAt = window.resets_at_ms;
      reset.textContent = resetAt == null ? tr("重置时间未知") : stale ? tr("已过重置时间 · 待刷新") : tr("距重置 {0}", countdown(resetAt - now));
      time.hidden = resetAt == null;
      if (resetAt != null) {
        time.dateTime = new Date(resetAt).toISOString();
        time.textContent = tr("本地重置时间：{0}", date.format(resetAt));
      }
    });
  }

  function agyUsable(quota: AgyQuota | null | undefined): boolean {
    return quota !== undefined && !(quota && quota.status === 'unavailable'
      && quota.reason_code === 'cli_missing' && quota.updated_ms == null);
  }

  function paintAgy(quota: AgyQuota | null | undefined, now: number) {
    agySection.hidden = !agyUsable(quota);
    if (!agyUsable(quota)) {
      agyRows.forEach(({ row }) => { row.hidden = true; });
      return;
    }
    const available = !!quota && (quota.status === 'fresh' || quota.status === 'partial' || quota.status === 'stale');
    const status = quota?.status;
    const refreshButton = card.querySelector<HTMLButtonElement>('#agy-quota-refresh');
    if (refreshButton) refreshButton.disabled = !!quota?.refreshing;
    if (status === 'loading' || quota?.refreshing) {
      agyStatus.textContent = tr("正在查询 Antigravity 额度…");
    } else if (status === 'idle') {
      agyStatus.textContent = tr("暂无法读取 Antigravity 额度");
    } else if (status === 'partial') {
      agyStatus.textContent = tr("部分额度暂无数据");
    } else if (status === 'stale') {
      agyStatus.textContent = quota?.updated_ms
        ? tr("暂无法读取 Antigravity 额度") + ' · ' + tr("上次记录 {0}", date.format(quota.updated_ms))
        : tr("暂无法读取 Antigravity 额度");
    } else if (status === 'unavailable' || !quota) {
      agyStatus.textContent = tr("暂无法读取 Antigravity 额度");
    } else {
      agyStatus.textContent = quota?.refreshing ? tr("正在查询 Antigravity 额度…") : '';
    }
    const updatedAt = quota?.updated_ms;
    agyUpdated.parentElement!.hidden = updatedAt == null || !available;
    agyRows.forEach(({ row, group, window, name, value, meter, reset, time }) => {
      name.textContent = tr(AGY_WINDOW_NAMES[window] || window);
      const item = quota?.groups?.[group as 'gemini' | 'claude_gpt']?.[window as 'five_hour' | 'weekly'] || null;
      const remaining = item?.remaining_percent;
      if (!item || remaining == null) {
        row.hidden = false;
        row.dataset.tone = 'muted';
        row.dataset.empty = 'true';
        value.textContent = tr("暂无数据");
        meter.hidden = true;
        reset.textContent = tr("重置时间未知");
        time.hidden = true;
        return;
      }
      row.hidden = false;
      delete row.dataset.empty;
      meter.hidden = false;
      const resetAt = item.resets_at_ms;
      const passed = resetAt != null && resetAt <= now;
      const staleRow = quota?.status === 'stale' || passed;
      const tone = staleRow ? 'muted' : remaining < 15 ? 'low' : remaining <= 30 ? 'warn' : 'normal';
      const formatted = percent.format(remaining / 100);
      row.dataset.tone = tone;
      value.textContent = staleRow ? tr("上次记录 {0}", formatted) : tr("剩余 {0}", formatted);
      meter.value = remaining;
      reset.textContent = resetAt == null ? tr("重置时间未知")
        : passed ? tr("已过重置时间 · 待刷新") : tr("距重置 {0}", countdown(resetAt - now));
      time.hidden = resetAt == null;
      if (resetAt != null) {
        time.dateTime = new Date(resetAt).toISOString();
        time.textContent = tr("本地重置时间：{0}", date.format(resetAt));
      }
    });
    if (updatedAt != null && available) {
      agyUpdated.dateTime = new Date(updatedAt).toISOString();
      agyUpdated.textContent = tr("最近更新：{0}", date.format(updatedAt));
      agyUpdated.title = date.format(updatedAt);
    }
  }

  card.querySelector<HTMLButtonElement>('#agy-quota-refresh')?.addEventListener('click', () => {
    refreshAgy?.();
  });

  card.addEventListener('beforetoggle', (event) => {
    if ((event as ToggleEvent).newState === 'open') {
      const now = lastNow + (performance.now() - lastNowAt);
      syncFormats();
      paintCard(lastQuota, now, [describe(lastQuota?.primary, 0, now), describe(lastQuota?.secondary, 1, now)]);
      paintAgy(lastAgy, now);
    }
  });
  card.addEventListener('toggle', () => {
    const open = card.matches(':popover-open');
    if (open) position();
    button.setAttribute('aria-expanded', String(open));
  });
  window.addEventListener('resize', () => {
    if (card.matches(':popover-open')) position();
  });

  return (quota: CodexQuota | null | undefined, agy: AgyQuota | null | undefined, now: number) => {
    lastQuota = quota?.primary || quota?.secondary ? quota : null;
    lastAgy = agy;
    lastNow = now;
    lastNowAt = performance.now();
    syncFormats();
    const details = [describe(lastQuota?.primary, 0, now), describe(lastQuota?.secondary, 1, now)];
    const pills = details.filter(item => item !== null);
    const agyEnabled = agyUsable(agy);
    const label = pills.map(item => item.label).join(' · ') || (agyEnabled ? tr("额度") : tr("额度暂无"));
    const pillKey = [language, label, agyEnabled, ...pills.map(item => item.tone)].join('|');
    if (pillKey !== previousPill) {
      previousPill = pillKey;
      const segments = pills.map(({ tone, label }) => {
        const segment = document.createElement('span');
        segment.dataset.tone = tone;
        segment.textContent = label;
        return segment;
      });
      summary.replaceChildren(segments[0] ?? label, ...(segments.length > 1 ? [' · ', segments[1]] : []));
      button.setAttribute('aria-label', agyEnabled ? tr("额度") : tr("Codex 剩余额度：{0}", label));
    }

    if (!card.matches(':popover-open')) return;
    paintCard(lastQuota, now, details);
    paintAgy(lastAgy, now);
    position();
  };
}
