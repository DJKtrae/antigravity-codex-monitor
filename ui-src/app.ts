import {
  App,
  applyDocumentTheme,
} from '@modelcontextprotocol/ext-apps';
import { bindShell, language, tr, type Language } from './language';
import { wireConversationMenu, type DeleteReply, type StopTarget, type Target } from './conversation-menu';
import { wireUpdates, type UpdateAction, type UpdateState } from './updates';
import { wireQuota, type AgyQuota, type CodexQuota } from './quota';
import { diffRows, highlightCode, highlightCommand, renderCommandOutput } from './highlighting';

const executors = ['codex', 'dsh', 'claude', 'agy'] as const;
type Executor = typeof executors[number];
type ModelExecutor = Executor;
type CodexSpeed = 'inherit' | 'standard' | 'fast';
type Availability = Record<Executor, { available: boolean; label?: string; reason?: string; version?: string }>;
type FileSummary = { path: string; kind: string; move_path?: string };
type DiffChange = FileSummary & { diff: string };
type TurnEvent =
  | { kind: 'commentary'; ts: string; text: string }
  | { kind: 'command'; call_id?: string; tool?: string; is_shell?: boolean; phase?: 'waiting' | 'returned' | 'error' | 'interrupted'; started_ms?: number; ts: string; cmd: string; exit_code: number | null; duration_s: number | null; output: string }
  | { kind: 'file_change'; ts: string; changes: DiffChange[] };
type TokenStats = { input?: number; cached?: number; output?: number; reasoning?: number; total: number; scope?: 'request' | 'session' | 'turn' };
type TextField = 'prompt' | 'final_message';
type FollowupMode = 'event' | 'timer';

type QuestionAddress = {conversation_id: string; dispatch_id: string; question_id: string};
type QuestionNotice = QuestionAddress & {session_id: string; executor: Executor; task_title: string; source?: string; header?: string; question?: string};
type SubmittedAnswer = {question: string; values: string[]};
type QuestionReceipt = QuestionAddress & {reply_id: string; delivery_state: string; attempt_id: string;
  origin?: 'agent' | 'panel'; answer_items?: SubmittedAnswer[]; answer_items_truncated?: boolean;
  child_dispatch_id?: string; error_message?: string; updated_ms?: number};
type QuestionItem = {id?: string; header?: string; title?: string; question?: string; approval_label_lines?: number[]; multi_select?: boolean;
  multiSelect?: boolean; options?: {label: string; description?: string}[]};
type PendingQuestion = {question_id: string; attempt_id: string; revision: number; kind: string; source: string;
  reply_route: string; notification_state: string; questions: QuestionItem[]; latest_reply?: QuestionReceipt};
type Turn = {
  pending_questions?: PendingQuestion[];
  question_replies?: QuestionReceipt[];
  omitted_question_replies?: number;
  latest_question_reply?: QuestionReceipt;
  direction?: string;
  workspace_kind?: string;
  cancel_token?: string;
  worker_running?: boolean;
  omitted_events?: number;
  omitted_files?: number;
  round_number?: number | null;
  conversation_id?: string;
  turn_id: string;
  executor?: Executor;
  last_event_ms?: number | null;
  codex_speed?: CodexSpeed;
  service_tier?: string;
  dispatch_id?: string;
  followup_mode?: FollowupMode;
  parent_dispatch_id?: string | null;
  origin?: 'agent' | 'panel';
  can_continue?: boolean;
  continue_revision?: string;
  started_ms: number | null;
  started_fmt: string;
  ended_fmt: string;
  duration_s: number | null;
  status: string;
  model: string;
  model_display?: string;
  launch_codex_model?: string;
  requested_codex_model?: string;
  launch_agy_model?: string;
  requested_agy_model?: string;
  codex_model_source?: "request" | "panel" | "env" | "cli";
  dispatcher_model?: string;
  dispatcher_effort?: string;
  effort: string;
  cwd: string;
  prompt: string;
  final_message: string;
  prompt_revision?: string;
  final_message_revision?: string;
  events: TurnEvent[];
  files: FileSummary[];
  cmd_count: number;
  tokens: TokenStats | null;
  native_session_id?: string;
  compact_action?: {state: 'idle' | 'queued' | 'running' | 'completed' | 'failed'; turn_id: string; error?: string};
  codex_context?: {used?: number; window?: number; updated_ms?: number; compacting?: boolean; compactions?: number};
};
type Session = {
  history_preview?: boolean;
  session_id: string;
  executor?: Executor;
  conversation_id?: string;
  dispatch_ids?: string[];
  direction?: 'ag_to_codex' | 'ag_to_dsh' | 'ag_to_claude' | 'ag_to_agy' | 'local_codex';
  cwd: string;
  project: string;
  display_title?: string;
  project_key?: string;
  project_root?: string;
  model: string;
  dispatcher_model?: string;
  effort: string;
  updated_fmt: string;
  updated_ms: number | null;
  tokens_used: number;
  status: string;
  followup_mode?: FollowupMode;
  turns: Turn[];
};
type HiddenProject = {key: string; name?: string; root?: string; source?: string; hidden_ms?: number};
type SandboxSupport = {executor?: string; workspace_write?: boolean; full_access?: boolean; reason?: string};
type SandboxState = {default?: string; write?: string | null; read_only?: string; error?: string;
  executors?: Partial<Record<Executor, SandboxSupport>>};
type DashboardState = {
  capabilities?: {dispatch?: boolean; models?: boolean; delete?: boolean; compact?: boolean; agy_models?: boolean; agy_quota?: boolean};
  hidden_projects?: HiddenProject[];
  supports_history_previews?: boolean;
  supports_history_scope?: boolean;
  history_scope?: 'all' | 'current';
  new_chat_defaults?: boolean;
  language?: Language;
  pending_questions?: QuestionNotice[];
  history_version?: number;
  history_query?: string;
  history_session_ids?: string[];
  write_sandbox?: string;
  sandbox?: SandboxState;
  configured_fast?: boolean | null;
  conversation_id?: string;
  route_executor?: Executor | null;
  followup_mode?: FollowupMode;
  catalog_cwd?: string;
  next_codex_speed?: CodexSpeed;
  codex_model_policy?: 'inherit_only' | 'allow_override';
  dsh_model_policy?: 'inherit_only' | 'allow_override';
  default_dsh_model?: string | null;
  next_dsh_effort?: string | null;
  dsh_allow_subagents?: boolean;
  model_policy_managed?: boolean;
  next_codex_effort?: string | null;
  default_codex_model?: string | null;
  default_claude_model?: string | null;
  next_claude_effort?: string | null;
  claude_fallback?: string | null;
  default_agy_model?: string | null;
  pending_choice?: { dispatch_id: string; prompt: string; followup_mode?: FollowupMode; cwd?: string; mode?: string; effort?: string; requested_codex_model?: string | null; requested_dsh_model?: string | null; requested_dsh_allow_subagents?: boolean | null; requested_claude_model?: string | null; requested_claude_effort?: string | null; requested_claude_fallback?: string | null; requested_agy_model?: string | null; codex_speed?: CodexSpeed | null } | null;
  executors?: Availability;
  generated_at?: string;
  server_time_ms?: number;
  codex_quota?: CodexQuota | null;
  agy_quota?: AgyQuota | null;
  fingerprint?: string;
  focus_session_id?: string;
  focus_dispatch_id?: string;
  opened_at_ms?: number;
  changed?: boolean;
  sessions?: Session[];
};
export type { DashboardState, Turn, Session, Executor, CodexSpeed };

const isDshPanel = typeof location === 'undefined' ? false : location.pathname === '/dsh';
const isWebMode = window.parent === window || isDshPanel;
const pageParams: {get(key: string): string | null} = typeof URLSearchParams === 'undefined'
  ? {get: () => null}
  : new URLSearchParams(typeof location === 'undefined' ? '' : location.search);
const forceReadOnly = pageParams.get('readonly') === '1';
// DSH uses the dispatch API only for the actions advertised by /api/state, so
// write surfaces ask dispatchEnabled() instead of blanket-locking this panel.
const readOnly = forceReadOnly;
let demoMode = false;
let showHiddenProjects = false;
const projectHideIcon = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.8 10S5.6 5.6 10 5.6s7.2 4.4 7.2 4.4-2.8 4.4-7.2 4.4S2.8 10 2.8 10Z"/><circle cx="10" cy="10" r="2.1"/><path d="M3.6 3.6l12.8 12.8"/></svg>';
// The DSH host pins the iframe language in the URL; a read-only direct page
// has no server write path for it either.
let panelLanguage = isDshPanel || readOnly ? pageParams.get('lang') : null;
let lastReadOnlySync = 0;
let readOnlySyncFailed = false;

// The write grant lives only in this module's memory. It is never written to
// the URL, DOM, logs, storage or cookies.
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '[::1]', '::1']);
function loopbackOrigin(value: string | null): string {
  if (!value) return '';
  try {
    const url = new URL(value);
    if ((url.protocol === 'http:' || url.protocol === 'https:') && LOOPBACK_HOSTS.has(url.hostname)) {
      return url.origin;
    }
  } catch { /* Ignore malformed or opaque origins. */ }
  return '';
}
const registeredHostOrigin = isDshPanel && window.parent !== window
  ? loopbackOrigin(pageParams.get('host_origin')) : '';
let panelNonce = '';
let panelTicket = '';
let panelTicketExpires = 0;
let panelRenewTimer = 0;
let panelExpiryTimer = 0;
let selfGrant = false;

function randomNonce(): string {
  const bytes = new Uint8Array(24);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, value => value.toString(16).padStart(2, '0')).join('');
}

function writeHeaders(action: string): Record<string, string> {
  return {
    'Content-Type': 'application/json',
    'X-Monitor-Action': action,
    ...(panelTicket ? {'X-Monitor-Token': panelTicket} : {}),
  };
}

function clearPanelGrant(reason = ''): void {
  panelTicket = '';
  panelTicketExpires = 0;
  selfGrant = false;
  if (panelRenewTimer) clearTimeout(panelRenewTimer);
  if (panelExpiryTimer) clearTimeout(panelExpiryTimer);
  panelRenewTimer = panelExpiryTimer = 0;
  for (const id of ['first-choice', 'delete-dialog', 'project-dialog']) {
    const dialog = document.getElementById(id) as HTMLDialogElement | null;
    if (dialog?.open) dialog.close();
  }
  choiceBusy = false;
  if (reason) choiceError = tr('写权限已失效，请重新加载面板后再确认。');
  stateEpoch++;
  lastFingerprint = '';
  render();
  void pollNow();
}

// Any panel authorization 403 clears the grant, withdraws pending
// confirmations and refreshes read-only. The failed action is never replayed.
function handleWriteFailure(status: number, data: unknown): boolean {
  if (status !== 403) return false;
  const code = typeof (data as {code?: unknown})?.code === 'string' ? (data as {code: string}).code : '';
  if (!code.startsWith('panel_') && code !== 'read_only') return false;
  clearPanelGrant(code);
  return true;
}

function schedulePanelRenewal(): void {
  if (panelRenewTimer) clearTimeout(panelRenewTimer);
  if (panelExpiryTimer) clearTimeout(panelExpiryTimer);
  panelRenewTimer = panelExpiryTimer = 0;
  if (!panelTicket || (!registeredHostOrigin && !selfGrant)) return;
  const now = Date.now();
  const renewIn = Math.max(1000, panelTicketExpires - now - 30_000);
  panelRenewTimer = window.setTimeout(() => {
    if (!panelTicket) return;
    if (selfGrant) { void bootstrapSelfGrant(); return; }
    if (!registeredHostOrigin) return;
    window.parent.postMessage({type: 'codex-monitor/renew', version: 1, nonce: panelNonce}, registeredHostOrigin);
  }, renewIn);
  const expireIn = Math.max(500, panelTicketExpires - now);
  panelExpiryTimer = window.setTimeout(() => {
    if (panelTicket && Date.now() >= panelTicketExpires) clearPanelGrant('panel_auth_expired');
  }, expireIn + 250);
}

async function bootstrapSelfGrant(): Promise<void> {
  if (!isDshPanel || window.parent === window || forceReadOnly) return;
  try {
    const response = await fetch('/api/panel/self', {method: 'POST', cache: 'no-store',
      headers: {'Content-Type': 'application/json', 'X-Monitor-Action': 'panel_self', 'X-Monitor-Frame': '1'},
      body: JSON.stringify({conversation_id: ''})});
    if (!response.ok) return;
    const data = await response.json();
    if (!data || typeof data.ticket !== 'string') return;
    applyPanelGrant(data, true);
  } catch {
    // Stay read-only; the host grant path and retry still apply.
  }
}

function applyPanelGrant(data: {ticket?: unknown; expires_at_ms?: unknown}, fromSelf = false): void {
  if (forceReadOnly || (!registeredHostOrigin && !fromSelf)) return;
  if (typeof data.ticket !== 'string' || data.ticket.length < 16) return;
  if (typeof data.expires_at_ms !== 'number' || !Number.isFinite(data.expires_at_ms)) return;
  panelTicket = data.ticket;
  panelTicketExpires = data.expires_at_ms;
  selfGrant = fromSelf;
  schedulePanelRenewal();
  stateEpoch++;
  lastFingerprint = '';
  render();
  void pollNow();
}

function onHostMessage(event: MessageEvent): void {
  if (!isDshPanel || window.parent === window || !registeredHostOrigin) return;
  if (event.source !== window.parent || event.origin !== registeredHostOrigin) return;
  const data = event.data;
  if (!data || typeof data !== 'object' || (data as {version?: unknown}).version !== 1) return;
  if ((data as {nonce?: unknown}).nonce !== panelNonce) return;
  const type = (data as {type?: unknown}).type;
  if (type === 'codex-monitor/grant') {
    applyPanelGrant(data as {ticket?: unknown; expires_at_ms?: unknown});
  } else if (type === 'codex-monitor/revoke') {
    const reason = (data as {reason?: unknown}).reason;
    clearPanelGrant(typeof reason === 'string' ? reason : 'revoked');
  }
}

function dispatchEnabled(): boolean {
  // The direct HTTP preview and the DSH iframe both require a host-issued
  // grant. Only an embedded MCP App host keeps its tool-based write path.
  return isDshPanel || isWebMode
    ? !forceReadOnly && !readOnlySyncFailed && state.capabilities?.dispatch === true
    : !readOnly;
}

function modelSettingsEnabled(): boolean {
  return dispatchEnabled() && (!isDshPanel || state.capabilities?.models === true);
}

const DEFAULT_WORKSPACE_WRITE: Record<Executor, boolean> = {codex: true, dsh: true, claude: false, agy: false};

function writeSandboxPolicy(): string | null {
  if (state.sandbox) return state.sandbox.write ?? null;
  return state.write_sandbox ?? 'full-access';
}

function workspaceWriteSupported(executor: Executor): boolean {
  const support = state.sandbox?.executors?.[executor];
  return support?.workspace_write ?? DEFAULT_WORKSPACE_WRITE[executor];
}

function sandboxPolicyLabel(policy: string | null): string {
  if (policy === 'workspace-write') return tr('工作区写入（workspace-write）');
  if (policy === 'full-access') return tr('完全访问（full-access）');
  if (policy === 'read-only') return tr('只读（read-only）');
  return tr('未知（配置无效）');
}

function sandboxPolicyShort(policy: string | null): string {
  if (policy === 'workspace-write') return tr('工作区写入');
  if (policy === 'full-access') return tr('完全访问');
  if (policy === 'read-only') return tr('只读');
  return tr('未知');
}

function sandboxNoteText(pending: NonNullable<DashboardState['pending_choice']>): string {
  if (pending.mode !== 'write') return tr('本单为只读任务，不写入工作区。');
  const policy = writeSandboxPolicy();
  if (policy === 'workspace-write') {
    const blocked = executors.filter(key => !workspaceWriteSupported(key)).map(executorLabel);
    if (blocked.length) {
      return tr('写入沙盒：{0}。{1} 不支持工作区写入，请选择其他执行器或只读任务。',
        sandboxPolicyLabel(policy), blocked.join(language === 'en' ? ', ' : '、'));
    }
  }
  return tr('写入沙盒：{0}。', sandboxPolicyLabel(policy));
}

// The compact action is a write, and a DSH host must explicitly advertise it.
function compactEnabled(): boolean {
  if (!dispatchEnabled()) return false;
  const advertised = state.capabilities?.compact;
  return isDshPanel ? advertised === true : advertised !== false;
}

function dshConversationBound(): boolean {
  return !!state.conversation_id && (viewedConversation === null || state.conversation_id === viewedConversation);
}

function dshModelDefaultsBound(): boolean {
  return state.new_chat_defaults === true && !state.conversation_id && !viewedConversation;
}

async function dispatchApi<T>(path: string, fallback: string, body?: Record<string, unknown>): Promise<T> {
  const response = await fetch(path, {
    cache: 'no-store', signal: AbortSignal.timeout(30000),
    ...(body ? {
      method: 'POST',
      headers: writeHeaders(path.split('/').at(-1)!),
      body: JSON.stringify(body),
    } : {}),
  }).catch(() => { throw Error(fallback); });
  const data = await response.json().catch(() => null);
  if (handleWriteFailure(response.status, data)) throw Error(fallback);
  if (typeof data?.error === 'string' && data.error) throw Error(data.error);
  if (!response.ok) throw Error(`${fallback} (HTTP ${response.status})`);
  if (!data || typeof data !== 'object' || Array.isArray(data)) throw Error(fallback);
  return data as T;
}

const newApp = () => new App({ name: 'Codex Monitor', version: '2.8.0' }, {});
let app = isWebMode ? null : newApp();
let releasePanel: ReturnType<typeof wireUpdates> | undefined;

async function updateRequest(action: UpdateAction, args: Record<string, string>): Promise<UpdateState> {
  let result: UpdateState | undefined;
  if (isWebMode) {
    const read = action === 'check';
    const params = new URLSearchParams();
    if (args.manual) params.set('manual', '1');
    if (args.target) params.set('target', args.target);
    const query = params.toString();
    const response = await fetch(read ? '/api/update' + (query ? '?' + query : '') : '/api/update/' + action, read ? {cache: 'no-store'} : {
      method: 'POST', headers: writeHeaders('update'),
      body: JSON.stringify(args),
    });
    result = await response.json();
    if (handleWriteFailure(response.status, result)) throw Error(tr("Monitor 更新服务暂时不可用"));
    if (!response.ok && !result?.error) throw Error(tr("Monitor 更新服务暂时不可用"));
  } else if (app && connected) {
    const names = {check:'check_monitor_update', install:'install_monitor_update', dismiss:'dismiss_monitor_upgrade', cli:'manage_codex_cli_update'};
    const response = await app.callServerTool({name:names[action], arguments:action === 'check' && args.manual ? {...args, manual:true} : args}, {timeout: 180000});
    result = response.structuredContent as UpdateState | undefined;
    if (response.isError && !result?.error) throw Error(tr("Monitor 更新服务暂时不可用"));
  }
  if (result?.error) throw Error(result.error);
  if (!result?.installed_version) throw Error(tr("请重新加载 Monitor MCP 后再试"));
  return result;
}
let connected = false;
let connecting = false;
let retryAfter = 0;
let retryDelay = 500;
let allHistory = isWebMode;
let lastGoodHistoryScope = allHistory;
let historyScopePending = false;
let historyScopeFailed = '';
let historyScopeBaselineReset = false;
let refreshExecutors = false;
let forceQuotaPending = false;
let forceAgyQuotaPending = false;
let quotaCardOpen = false;
let searchTimer = 0;
type EventPage = { start: number; end: number; events: TurnEvent[] };
const earlierEvents = new Map<string, EventPage>();
type ReplyDraft = { text: string; dispatchId: string; error: string; sending: boolean };
const replyDrafts = new Map<string, ReplyDraft>();
type Answer = {selected: string[]; text: string};
type QuestionDraft = {address: QuestionAddress; question?: PendingQuestion; answers: Answer[]; replyId: string;
  sending: boolean; error: string; receipt?: QuestionReceipt};
const questionDrafts = new Map<string, QuestionDraft>();
let choiceSpeedDraft: {dispatchId: string; fast: boolean} | undefined;
const editorPositions = new Map<string, {editor: string; start: number; end: number; direction: HTMLTextAreaElement['selectionDirection']}>();

let state: DashboardState =
  (window as unknown as { __INITIAL_STATE__?: DashboardState }).__INITIAL_STATE__ || { sessions: [] };
let selectedSid: string | null = null;
let refreshConversationMenu: (() => void) | undefined;
let autoFollow = true;
let inspectedSession: string | null = null;
let searchQuery = '';
let lastFingerprint = '';
let stateEpoch = 0;
let pollInFlight: number | null = null;
let pinnedTarget: { sessionId?: string; dispatchId?: string } | null = null;
let pinResolved = false;
let runningAtPinRelease: Set<string> | null = null;
let expandedKeys = new Set<string>();
let userToggledTraces = new Map<string, boolean>();
let compactListHtml: string | null = null;
let wideListHtml: string | null = null;
let userToggledGroups = new Map<string, boolean>();
let settingRequest = 0;
let choiceBusy = false;
let switchingRoute: {conversation: string; executor: Executor} | undefined;
let modelError = '';
const stopFeedback = new Map<string, {pending: boolean; message: string}>();
let choiceError = '';
let hostConversation = '';
let upgradeConversation = '';
let upgradeMethods = new Map<string, FollowupMode>();
let hostCatalogCwd = '';
let viewedConversation: string | null = null;
let deferredDispatch = '';
const confirmingDispatches = new Map<string, Executor>();
const dispatchedChoices = new Set<string>();
const choiceChecks = new Map<string, {conversation: string; focusOnStart: boolean; error?: string}>();
const commandExpansion = new Map<string, boolean>();
let lastRunningJumpKey = '';
let followedStart = -1;
let observedRounds = new Set<string>();
let userPinnedTheme: string | null = null;

const MOON_SVG = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M16.2 12.1A6.5 6.5 0 0 1 7.9 3.8a6.5 6.5 0 1 0 8.3 8.3z"/></svg>';
const SUN_SVG = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="10" cy="10" r="3.4"/><path d="M10 2.5v1.8M10 15.7v1.8M2.5 10h1.8M15.7 10h1.8M4.7 4.7l1.3 1.3M14 14l1.3 1.3M15.3 4.7L14 6M6 14l-1.3 1.3"/></svg>';

const GEMINI_SVG = `<svg class="avatar-svg" viewBox="0 0 24 24" aria-hidden="true">
  <g clip-path="url(#gemStarClip)">
    <rect width="24" height="24" fill="#4285F4"/>
    <circle cx="4" cy="4" r="14" fill="url(#gemRed)"/>
    <circle cx="4" cy="20" r="14" fill="url(#gemYellow)"/>
    <circle cx="20" cy="20" r="13.5" fill="url(#gemGreen)"/>
    <circle cx="20" cy="4" r="14" fill="url(#gemBlue)"/>
  </g>
</svg>`;

const OPENAI_SVG = `<svg class="avatar-svg" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M22.282 9.821a5.985 5.985 0 0 0-.516-4.91 6.046 6.046 0 0 0-6.51-2.9A6.065 6.065 0 0 0 4.981 4.18a5.985 5.985 0 0 0-3.998 2.9 6.046 6.046 0 0 0 .743 7.097 5.98 5.98 0 0 0 .51 4.911 6.051 6.051 0 0 0 6.515 2.9A5.985 5.985 0 0 0 13.26 24a6.056 6.056 0 0 0 5.772-4.206 5.99 5.99 0 0 0 3.997-2.9 6.056 6.056 0 0 0-.747-7.073zM13.26 22.43a4.476 4.476 0 0 1-2.876-1.04l.141-.081 4.779-2.758a.795.795 0 0 0 .392-.681v-6.737l2.02 1.168a.071.071 0 0 1 .038.052v5.583a4.504 4.504 0 0 1-4.494 4.494zM3.6 18.304a4.47 4.47 0 0 1-.535-3.014l.142.085 4.783 2.759a.771.771 0 0 0 .78 0l5.843-3.369v2.332a.08.08 0 0 1-.033.062L9.74 19.95a4.5 4.5 0 0 1-6.14-1.646zM2.34 7.896a4.485 4.485 0 0 1 2.366-1.973V11.6a.766.766 0 0 0 .388.676l5.815 3.355-2.02 1.168a.076.076 0 0 1-.071 0l-4.83-2.786A4.504 4.504 0 0 1 2.34 7.872zm16.597 3.855l-5.833-3.387L15.119 7.2a.076.076 0 0 1 .071 0l4.83 2.791a4.494 4.494 0 0 1-.676 8.105v-5.678a.79.79 0 0 0-.407-.667zm2.01-3.023l-.141-.085-4.774-2.782a.776.776 0 0 0-.785 0L9.409 9.23V6.897a.066.066 0 0 1 .028-.061l4.83-2.787a4.5 4.5 0 0 1 6.68 4.66zm-12.64 4.135l-2.02-1.164a.08.08 0 0 1-.038-.057V6.075a4.5 4.5 0 0 1 7.375-3.453l-.142.08L8.704 5.46a.795.795 0 0 0-.393.681zm1.097-2.365l2.602-1.5 2.607 1.5v2.999l-2.597 1.5-2.607-1.5z"/></svg>`;

const MINI_GEMINI_SVG = `<svg class="mini-icon" viewBox="0 0 24 24" aria-hidden="true"><g clip-path="url(#gemStarClip)"><rect width="24" height="24" fill="#4285F4"/><circle cx="4" cy="4" r="14" fill="url(#gemRed)"/><circle cx="4" cy="20" r="14" fill="url(#gemYellow)"/><circle cx="20" cy="20" r="13.5" fill="url(#gemGreen)"/><circle cx="20" cy="4" r="14" fill="url(#gemBlue)"/></g></svg>`;
const MINI_OPENAI_SVG = `<svg class="mini-icon" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M22.282 9.821a5.985 5.985 0 0 0-.516-4.91 6.046 6.046 0 0 0-6.51-2.9A6.065 6.065 0 0 0 4.981 4.18a5.985 5.985 0 0 0-3.998 2.9 6.046 6.046 0 0 0 .743 7.097 5.98 5.98 0 0 0 .51 4.911 6.051 6.051 0 0 0 6.515 2.9A5.985 5.985 0 0 0 13.26 24a6.056 6.056 0 0 0 5.772-4.206 5.99 5.99 0 0 0 3.997-2.9 6.056 6.056 0 0 0-.747-7.073zM13.26 22.43a4.476 4.476 0 0 1-2.876-1.04l.141-.081 4.779-2.758a.795.795 0 0 0 .392-.681v-6.737l2.02 1.168a.071.071 0 0 1 .038.052v5.583a4.504 4.504 0 0 1-4.494 4.494zM3.6 18.304a4.47 4.47 0 0 1-.535-3.014l.142.085 4.783 2.759a.771.771 0 0 0 .78 0l5.843-3.369v2.332a.08.08 0 0 1-.033.062L9.74 19.95a4.5 4.5 0 0 1-6.14-1.646zM2.34 7.896a4.485 4.485 0 0 1 2.366-1.973V11.6a.766.766 0 0 0 .388.676l5.815 3.355-2.02 1.168a.076.076 0 0 1-.071 0l-4.83-2.786A4.504 4.504 0 0 1 2.34 7.872zm16.597 3.855l-5.833-3.387L15.119 7.2a.076.076 0 0 1 .071 0l4.83 2.791a4.494 4.494 0 0 1-.676 8.105v-5.678a.79.79 0 0 0-.407-.667zm2.01-3.023l-.141-.085-4.774-2.782a.776.776 0 0 0-.785 0L9.409 9.23V6.897a.066.066 0 0 1 .028-.061l4.83-2.787a4.5 4.5 0 0 1 6.68 4.66zm-12.64 4.135l-2.02-1.164a.08.08 0 0 1-.038-.057V6.075a4.5 4.5 0 0 1 7.375-3.453l-.142.08L8.704 5.46a.795.795 0 0 0-.393.681zm1.097-2.365l2.602-1.5 2.607 1.5v2.999l-2.597 1.5-2.607-1.5z"/></svg>`;
const DSH_SVG = '<svg class="avatar-svg" viewBox="0 0 24 24" aria-hidden="true"><use href="#dsh-official"/></svg>';
const MINI_DSH_SVG = DSH_SVG.replace('avatar-svg', 'mini-icon mini-dsh');
const MINI_ARROW_SVG = `<svg class="mini-arrow" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 6h7M6.8 3.2L9.5 6 6.8 8.8"/></svg>`;

const PROJECT_ICONS = `<svg class="proj-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 4l4 4-4 4"/></svg>
  <svg class="proj-folder" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round" aria-hidden="true"><path d="M1.8 4.2a1.2 1.2 0 0 1 1.2-1.2h3.1l1.3 1.4H13a1.2 1.2 0 0 1 1.2 1.2v6.2A1.2 1.2 0 0 1 13 13H3a1.2 1.2 0 0 1-1.2-1.2V4.2z"/></svg>`;

function esc(s: unknown): string {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function executorLabel(executor?: Executor): string {
  if (executor === 'claude') return 'Claude Code';
  if (executor === 'agy') return 'Antigravity';
  return executor === 'dsh' ? 'DSH' : 'Codex';
}

function executorIcon(executor?: Executor, mini = false): string {
  if (executor === 'claude') return mini ? '<span class="mini-icon claude-icon" aria-hidden="true">C</span>' : '<span class="claude-icon" aria-hidden="true">C</span>';
  if (executor === 'agy') return mini ? MINI_GEMINI_SVG : GEMINI_SVG;
  if (executor === 'dsh') return mini ? MINI_DSH_SVG : DSH_SVG;
  return mini ? MINI_OPENAI_SVG : OPENAI_SVG;
}

let lastSessionTurnKey = '';
let lastRenderedSid: string | null = null;
function followupLabel(mode?: FollowupMode): string {
  if (mode === 'event') return tr("事件通知");
  if (mode === 'timer') return tr("定时跟进");
  return '';
}

let lastRoundMarkup: string[] = [];
let feedUpdateDeferred = false;
const taskScrollPositions = new Map<string, number>();
const taskLogDetails = new Map<string, {open: string[]; inner: Map<string, number>}>();
let deckExpanded = false;
let deckFolded: boolean | undefined;

function cardId(s: Session): string {
  return s.dispatch_ids?.[0] || s.session_id;
}

function taskExecutor(s: Session): Executor {
  return s.turns.at(-1)?.executor || s.executor || 'codex';
}

function computeMultiTaskCohort(sessions: Session[], conversation = state.conversation_id || ''): Session[] {
  const scoped = sessions.flatMap(s => {
    const owned = conversation ? s.turns.filter(t => t.conversation_id === conversation) : [];
    if (owned.length && (owned.length < s.turns.length || s.conversation_id !== conversation)) {
      const last = owned[owned.length - 1];
      return [{...s, conversation_id: conversation, turns: owned, status: last.status,
        updated_ms: last.last_event_ms ?? last.started_ms, dispatch_ids: owned.flatMap(t => t.dispatch_id ? [t.dispatch_id] : [])}];
    }
    return (s.conversation_id || '') === conversation ? [s] : [];
  });
  if (scoped.length <= 1) return scoped;
  const firstStart = (s: Session) => s.turns.find(t => t.started_ms != null)?.started_ms ?? Infinity;
  const activity = (s: Session) => {
    const turn = s.turns.at(-1);
    const end = (turn?.started_ms ?? 0) + (turn?.duration_s ?? 0) * 1000;
    return Math.max(s.updated_ms ?? 0, turn?.last_event_ms ?? 0, end);
  };
  return scoped.sort((a, b) => {
    const running = a.status === 'running';
    if (running !== (b.status === 'running')) return running ? -1 : 1;
    const order = running ? firstStart(a) - firstStart(b) : activity(b) - activity(a);
    return order || cardId(a).localeCompare(cardId(b));
  });
}

function cleanActivityLine(text = ''): string {
  for (const line of text.split(/\r?\n/)) {
    if (/^\s*(?:\x60{3}|~~~|[-*_]{3,}\s*$)/.test(line)) continue;
    const clean = line.replace(/^\s*(?:>\s*|#{1,6}\s+|[-*+]\s+|\d+[.)]\s+)+/, '')
      .replace(/!?\[([^\]]+)\]\([^)]+\)/g, '$1').replace(/(\*\*|__|~~|\x60+)(.*?)\1/g, '$2')
      .replace(/(^|\s)([*_])(.+?)\2(?=\s|$|[.,，。])/g, '$1$3').trim();
    if (clean) return clean;
  }
  return '';
}

type CommandEvent = Extract<TurnEvent, {kind:'command'}>;
function commandFailed(ev: CommandEvent): boolean {
  return ev.phase === 'error' || (ev.exit_code != null && ev.exit_code !== 0);
}

function compactCommandText(raw: string): string {
  const command = raw.trim();
  const unwrap = (text: string) => text.replace(/^(["'])([\s\S]*)\1$/, '$2').trim();
  const executable = /^(?:"([^"]+)"|'([^']+)'|([^\s]+))\s+([\s\S]+)$/.exec(command);
  if (!executable) return unwrap(command);
  const name = (executable[1] || executable[2] || executable[3]).split(/[\\/]/).pop()!.replace(/\.exe$/i, '').toLowerCase();
  const args = executable[4];
  let prefix: RegExp | undefined;
  if (name === 'powershell' || name === 'pwsh') prefix = /^(?:-[A-Za-z][\w-]*(?:\s+(?!-)[^\s]+)?\s+)*?-(?:command|c)\s+/i;
  else if (name === 'cmd') prefix = /^(?:\/[dsq]\s+)*\/c\s+/i;
  else if (['bash', 'sh', 'zsh'].includes(name)) prefix = /^-l?c\s+/;
  const match = prefix?.exec(args);
  if (!match) return unwrap(command);
  return unwrap(args.slice(match[0].length));
}

function commandActivity(ev: CommandEvent): string {
  const cmd = '$ ' + compactCommandText(ev.cmd || '').replace(/\s+/g, ' ').trim();
  if (commandFailed(ev)) return (ev.exit_code == null ? tr("命令失败") : tr("命令退出 ") + ev.exit_code) + tr('：') + cmd;
  if (ev.phase === 'interrupted') return tr("未收到结果：") + cmd;
  return ev.phase === 'waiting' || (!ev.phase && ev.exit_code == null) ? cmd + tr("（等待结果）") : tr("已执行：") + cmd;
}

const fileKinds = new Map([
  ['add', {label:'新建', mark:'+', css:'k-add'}],
  ['delete', {label:'删除', mark:'−', css:'k-del'}],
  ['write', {label:'写入', mark:'写入', css:'k-write'}],
  ['rename', {label:'重命名', mark:'重命名', css:'k-upd'}],
]);
const updatedFile = {label:'修改', mark:'~', css:'k-upd'};

function filePathLabel(file: FileSummary, cwd: string): string {
  const source = relPath(file.path, cwd);
  return file.move_path ? source + ' → ' + relPath(file.move_path, cwd) : source;
}

function latestTaskActivity(s: Session): {text: string; waiting?: boolean} {
  const t = s.turns.at(-1);
  const events = t?.events || [];
  const commands = t?.cmd_count ?? events.filter(e => e.kind === 'command').length;
  if (s.status === 'aborted') return {text: tr("任务已中止") + (commands ? tr(" · 共执行 {0} 条命令", commands) : '')};
  if (s.status === 'completed' || s.status === 'failed') {
    const final = cleanActivityLine(t?.final_message);
    if (final) return {text: final};
    if (s.status === 'failed') {
      const failed = [...events].reverse().find((e): e is CommandEvent => e.kind === 'command' && commandFailed(e));
      return {text: failed ? commandActivity(failed) : tr("执行失败，点击查看日志")};
    }
    const counts = [commands && tr("共执行 {0} 条命令", commands), t?.files?.length && tr("涉及 {0} 个文件", t.files.length)];
    return {text: counts.filter(Boolean).join(' · ') || tr("已完成")};
  }
  for (let i = events.length - 1; i >= 0; i--) {
    const ev = events[i];
    if (ev.kind === 'command') return {text: commandActivity(ev)};
    if (ev.kind === 'file_change' && ev.changes.length) {
      const file = ev.changes[0];
      const action = tr((fileKinds.get(file.kind) || updatedFile).label);
      return {text: action + tr("文件：") + filePathLabel(file, s.cwd) + (ev.changes.length > 1 ? tr(" 等 ") + ev.changes.length + tr(" 个文件") : '')};
    }
    if (ev.kind === 'commentary') {
      const text = cleanActivityLine(ev.text);
      if (text && !/^(?:任务已派发，等待 Codex 启动并写入事件流[.…]*|Task sent\. Waiting for the first Codex event…)$/.test(text)) return {text};
    }
  }
  if (s.status !== 'running') return {text: tr("状态待核实")};
  if (taskExecutor(s) === 'claude') return {text: tr("等待 Claude Code 返回首条活动…"), waiting: true};
  if (taskExecutor(s) === 'agy') return {text: tr("等待 Antigravity 返回首条活动…"), waiting: true};
  return {text: taskExecutor(s) === 'dsh' ? tr("等待 DSH 返回首条活动…") : tr("等待 Codex 启动并写入活动…"), waiting:true};
}

function taskTitle(session: Session): string {
  if (session.display_title) return session.display_title;
  const firstLine = (session.turns[0]?.prompt || '').trim().split('\n', 1)[0].trim();
  const shortened = firstLine.replace(/^请(?=.{2})/u, '')
    .replace(/^在当前工作目录中[，,]\s*(?=(?:读取|检查|定位)(?:文件|README))/u, '');
  return shortened || firstLine || executorLabel(session.executor) + tr(" 任务");
}

function conversationGovernanceEnabled(): boolean {
  if (typeof forceReadOnly !== 'undefined' && forceReadOnly) return false;
  // HTTP panels expose only the monitor_only branch and only when the host
  // advertises the delete capability for this scope.
  return isDshPanel || isWebMode
    ? state.capabilities?.delete === true
    : typeof readOnly === 'undefined' || !readOnly;
}

// A legacy row may only borrow Session.conversation_id when a single dispatch
// maps one-to-one to it. Never fill an owner from the page's current chat.
function turnOwner(session: Session, turn: Turn): string {
  if (turn.conversation_id) return turn.conversation_id;
  const ids = (session.dispatch_ids || []).filter(Boolean);
  if (!session.conversation_id || !turn.dispatch_id || !ids.includes(turn.dispatch_id)) return '';
  // Legacy snapshots may omit turn owners entirely. Only borrow the row's own
  // Session.conversation_id when the row has no competing owner information
  // (one dispatch, or no turn anywhere carries a conversation).
  const unambiguous = ids.length === 1
    || (session.turns || []).every(t => !t.dispatch_id || !t.conversation_id);
  return unambiguous ? session.conversation_id : '';
}

function conversationHasDeleteTarget(session: Session): boolean {
  if (!session.dispatch_ids?.length) return false;
  const turns = session.turns || [];
  const last = turns.at(-1);
  if (last?.dispatch_id && !turnOwner(session, last)) return false;
  return turns.some(t => !!t.dispatch_id && !!turnOwner(session, t));
}

function conversationRow(session: Session, list: string, selectButton: string): string {
  if (!conversationGovernanceEnabled() || !conversationHasDeleteTarget(session)) return selectButton;
  return `<div class="conversation-row">${selectButton}<button type="button" class="conversation-more"
    data-more-session="${esc(session.session_id)}" data-list="${list}" aria-label="${tr("{0} · 更多操作", esc(taskTitle(session)))}"
    aria-haspopup="menu" aria-controls="conversation-menu" aria-expanded="false" title="${tr("更多操作")}">
    <svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><circle cx="8" cy="3" r="1.35"/><circle cx="8" cy="8" r="1.35"/><circle cx="8" cy="13" r="1.35"/></svg></button></div>`;
}

function historyScopeConversation(): string {
  return viewedConversation || state.conversation_id || '';
}

function historyScopeSupported(): boolean {
  if (!isDshPanel) return true;
  // Unknown until the first response. The request itself is harmless for old
  // services; a missing echo then locks the panel back to all history.
  return state.supports_history_scope !== false;
}

function syncHistoryScopeBusy(): void {
  for (const id of ['side-list', 'task-options']) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.setAttribute('aria-busy', String(historyScopePending));
    el.classList.toggle('is-scope-pending', historyScopePending);
  }
}

function syncHistoryScopeControls(): void {
  const scopes = [...document.querySelectorAll<HTMLSelectElement>('[data-history-scope]')];
  const supported = historyScopeSupported();
  const hasCurrent = !!historyScopeConversation();
  if (isDshPanel && (!supported || !hasCurrent)) allHistory = true;
  let hint = '';
  if (isDshPanel) {
    if (!supported) hint = tr("历史范围暂不可用");
    else if (!hasCurrent) hint = tr("选择一个有关联的任务后可查看当前对话");
    else if (historyScopeFailed) hint = historyScopeFailed;
  }
  for (const scope of scopes) {
    const current = scope.querySelector<HTMLOptionElement>('option[value="current"]');
    if (isDshPanel) {
      scope.disabled = !supported;
      scope.value = allHistory ? 'all' : 'current';
      if (current) current.disabled = !supported || !hasCurrent;
      scope.title = hint || tr("历史范围");
    } else {
      scope.value = allHistory ? 'all' : 'current';
      scope.disabled = isWebMode;
      if (current) current.disabled = false;
      scope.title = tr("历史范围");
    }
  }
  for (const note of document.querySelectorAll<HTMLElement>('[data-history-scope-hint]')) {
    note.textContent = hint;
    note.hidden = !hint;
  }
  syncHistoryScopeBusy();
}

function changeHistoryScope(select: HTMLSelectElement): void {
  const next = select.value === 'current' ? 'current' : 'all';
  if (choiceBusy || (isDshPanel && (!historyScopeSupported() || (next === 'current' && !historyScopeConversation())))) {
    syncHistoryScopeControls();
    return;
  }
  if ((next === 'all') === allHistory) { syncHistoryScopeControls(); return; }
  allHistory = next === 'all';
  historyScopePending = true;
  historyScopeFailed = '';
  historyScopeBaselineReset = true;
  window.clearTimeout(searchTimer);
  searchTimer = 0;
  pinnedTarget = null;
  pinResolved = false;
  document.getElementById('task-picker')?.removeAttribute('open');
  (document.getElementById('delete-dialog') as HTMLDialogElement | null)?.close();
  document.getElementById('more-menu')?.setAttribute('hidden', '');
  stateEpoch++;
  lastFingerprint = '';
  syncHistoryScopeControls();
  void pollNow();
}

function settleHistoryScope(next: DashboardState): void {
  if (!isDshPanel) return;
  const actual = next.history_scope === 'current' ? 'current' : next.history_scope === 'all' ? 'all' : null;
  if (actual) {
    if (actual !== (allHistory ? 'all' : 'current')) allHistory = actual === 'all';
    lastGoodHistoryScope = allHistory;
    historyScopePending = false;
    if (next.supports_history_scope === false) historyScopeFailed = tr("历史范围暂不可用");
    else historyScopeFailed = '';
  } else if (historyScopePending) {
    // Older services ignore the parameter and do not echo a scope.
    allHistory = lastGoodHistoryScope;
    historyScopePending = false;
    historyScopeFailed = tr("历史范围暂不可用");
  }
  syncHistoryScopeControls();
}

type ProjectDialogMode = 'hide' | 'restore';
type ProjectDialogTarget = {mode: ProjectDialogMode; key: string; name: string; root: string;
  opener?: HTMLButtonElement | null};
let projectDialogTarget: ProjectDialogTarget | null = null;
let projectDialogBusy = false;

async function handleProjectAction(button: HTMLButtonElement): Promise<void> {
  if (button.hasAttribute('data-show-hidden')) {
    showHiddenProjects = !showHiddenProjects;
    render();
    [...document.querySelectorAll<HTMLButtonElement>('[data-show-hidden]')]
      .find(el => el.getClientRects().length)?.focus({preventScroll:true});
    return;
  }
  const mode: ProjectDialogMode = button.hasAttribute('data-project-restore') ? 'restore' : 'hide';
  const key = (mode === 'restore' ? button.dataset.projectRestore : button.dataset.projectHide) || '';
  if (!key) return;
  await openProjectDialog(mode, key, button.dataset.projectName || '', button.dataset.projectRoot || '', button);
}

async function openProjectDialog(mode: ProjectDialogMode, key: string, name: string, root: string,
    opener?: HTMLButtonElement): Promise<void> {
  const dialog = document.getElementById('project-dialog') as HTMLDialogElement | null;
  if (!dialog) return;
  const title = dialog.querySelector<HTMLElement>('[data-project-title]')!;
  const detail = dialog.querySelector<HTMLElement>('[data-project-detail]')!;
  const error = dialog.querySelector<HTMLElement>('[data-project-error]')!;
  const heading = dialog.querySelector<HTMLElement>('#project-heading');
  const cancel = dialog.querySelector<HTMLButtonElement>('[data-project-cancel]')!;
  const confirm = dialog.querySelector<HTMLButtonElement>('[data-project-confirm]')!;
  projectDialogTarget = {mode, key, name, root, opener};
  if (heading) heading.textContent = mode === 'restore' ? tr("恢复项目？") : tr("隐藏项目？");
  title.textContent = name || key;
  error.hidden = true;
  error.textContent = '';
  confirm.textContent = mode === 'restore' ? tr("恢复项目") : tr("隐藏项目");
  // Hiding is always reversible; the project count is informational and must
  // not strand the user with a permanently disabled confirmation.
  confirm.disabled = false;
  detail.textContent = mode === 'restore'
    ? tr("恢复后，该项目会重新出现在项目列表中。")
    : tr("正在核对项目范围…");
  dialog.showModal();
  cancel.focus();
  if (mode === 'restore') return;
  try {
    const response = await fetch('/api/projects', {cache: 'no-store'});
    const data = await response.json();
    if (!dialog.open || projectDialogTarget?.key !== key) return;
    if (data.error) throw Error(data.error);
    const item = (data.projects || []).find((project: {key: string}) => project.key === key) as
      {tasks?: number; native_sessions?: number} | undefined;
    const tasks = Number(item?.tasks || 0);
    const native = Number(item?.native_sessions || 0);
    detail.textContent = tr("Monitor 任务 {0} 个，原生会话 {1} 个。", tasks, native);
    detail.textContent += ' ' + tr("隐藏后这些任务与原生会话会从列表中移除，可随时用「显示已隐藏项目」恢复；该项目有新任务时会自动重新显示。");
  } catch (e) {
    if (!dialog.open || projectDialogTarget?.key !== key) return;
    // The count is only informational: hiding is always allowed, so a failed
    // lookup must not strand the user with a disabled button.
    detail.textContent = tr("隐藏后该项目会从列表中移除，可随时用「显示已隐藏项目」恢复。");
    error.textContent = e instanceof Error ? e.message : String(e);
    error.hidden = false;
    confirm.disabled = false;
  }
}

function wireProjectGovernance(): void {
  const dialog = document.getElementById('project-dialog') as HTMLDialogElement | null;
  if (!dialog) return;
  const cancel = dialog.querySelector<HTMLButtonElement>('[data-project-cancel]')!;
  const confirm = dialog.querySelector<HTMLButtonElement>('[data-project-confirm]')!;
  const error = dialog.querySelector<HTMLElement>('[data-project-error]')!;
  cancel.onclick = () => dialog.close();
  dialog.addEventListener('cancel', event => { if (projectDialogBusy) event.preventDefault(); });
  dialog.addEventListener('close', () => {
    const opener = projectDialogTarget?.opener;
    projectDialogTarget = null;
    if (opener?.isConnected && opener.getClientRects().length) opener.focus({preventScroll:true});
    else document.getElementById(matchMedia('(max-width:780px)').matches ? 'task-trigger' : 'side-search')
      ?.focus({preventScroll:true});
  });
  confirm.onclick = async () => {
    const target = projectDialogTarget;
    if (!target || projectDialogBusy) return;
    projectDialogBusy = true;
    confirm.disabled = cancel.disabled = true;
    error.hidden = true;
    confirm.textContent = tr("正在处理…");
    try {
      const body: Record<string, unknown> = {action: target.mode, key: target.key,
        name: target.name, root: target.root};
      const response = await fetch('/api/projects', {method:'POST',
        headers: writeHeaders('projects'),
        body:JSON.stringify(body)});
      const data = await response.json();
      if (handleWriteFailure(response.status, data)) throw Error(tr("项目操作未完成"));
      if (!response.ok || data.error) throw Error(data.error || tr("项目操作未完成"));
      state.hidden_projects = data.hidden || [];
      stateEpoch++;
      lastFingerprint = '';
      dialog.close();
      render();
      void pollNow();
    } catch (e) {
      error.textContent = e instanceof Error ? e.message : String(e);
      error.hidden = false;
    } finally {
      projectDialogBusy = false;
      cancel.disabled = false;
      confirm.textContent = target.mode === 'restore' ? tr("恢复项目") : tr("隐藏项目");
      if (dialog.open) confirm.disabled = false;
    }
  };
}

function turnModel(turn?: Turn): string {
  if (!turn) return '';
  const actual = turn.model_display || turn.model;
  const requested = turn.launch_agy_model || turn.launch_codex_model;
  const prefix = turn.launch_agy_model ? tr("指定模型 ") : tr("请求 ");
  if (actual && requested && actual !== requested) return prefix + requested + tr(" / 运行记录 ") + actual;
  return actual || (requested ? prefix + requested : '');
}

function sessionMeta(session: Session): string {
  const started = session.turns[0]?.started_ms;
  const title = taskTitle(session);
  const project = (s: Session) => s.project_key || s.cwd || s.project;
  const matching = started == null ? [] : (state.sessions || []).filter(s => {
    const time = s.turns[0]?.started_ms;
    return time != null && Math.floor(time / 60000) === Math.floor(started / 60000)
      && project(s) === project(session) && taskTitle(s) === title;
  });
  const ties = matching.filter(s => Math.floor(s.turns[0].started_ms! / 1000) === Math.floor(started! / 1000));
  let suffix = '';
  if (ties.length > 1) {
    let width = 4;
    const id = session.session_id;
    while (width < id.length && ties.some(s => s !== session && s.session_id.slice(-width) === id.slice(-width))) width++;
    suffix = ' · ID ' + id.slice(-width);
  }
  let time = '—';
  if (started != null) {
    const date = new Date(started);
    const pad = (n: number) => String(n).padStart(2, '0');
    const prefix = date.toDateString() === new Date().toDateString() ? '' : pad(date.getMonth()+1) + '-' + pad(date.getDate()) + ' ';
    time = prefix + pad(date.getHours()) + ':' + pad(date.getMinutes())
      + (matching.length > 1 ? ':' + pad(date.getSeconds()) : '');
  }
  const last = session.turns.at(-1);
  const model = last ? turnModel(last) : session.model || '';
  const rounds = tr('{0} 轮', session.turns.length) + (session.direction === 'local_codex' ? tr(" · 独立 Codex") : '');
  const modelHtml = model ? '<span class="model"><span class="long-model"> · ' + esc(model)
    + '</span><span class="short-model"> · ' + esc(model.replace(/^DeepSeek-/, 'DS-')) + '</span></span>' : '';
  return '<span class="session-fields' + (suffix ? ' same-second' : '') + '" title="'
    + esc([time + suffix, model, rounds].filter(Boolean).join(' · ')) + '"><span class="when">'
    + esc(time + suffix) + '</span>' + modelHtml + '<span class="rounds"> · ' + rounds + '</span></span>';
}

function speedHint(speed: CodexSpeed, enabled: boolean): string {
  const value = enabled ? 'Fast' : tr("标准");
  const target = enabled ? tr("标准") : 'Fast';
  const description = speed === 'inherit' ? tr("跟随项目配置，当前为{0}", value) : tr("当前对话使用{0}速度", value);
  return tr("{0}。点击后将设为 {1}。", description, target);
}

function choiceFastEnabled(pending: NonNullable<DashboardState['pending_choice']>): boolean {
  const speed = pending.codex_speed ?? state.next_codex_speed ?? 'inherit';
  return choiceSpeedDraft?.dispatchId === pending.dispatch_id
    ? choiceSpeedDraft.fast : speed === 'fast' || (isDshPanel && speed === 'inherit' && state.configured_fast === true);
}

let lastConfirmedAt = Date.now();
let clockFrozen = false;
let paintQuota: ReturnType<typeof wireQuota>;
let quotaClockOffset: number | undefined;

function updateQuota() {
  const agy = Object.hasOwn(state, 'agy_quota') ? (state.agy_quota ?? null) : undefined;
  paintQuota?.(state.codex_quota, agy, quotaClockOffset == null ? Date.now() : quotaClockOffset + performance.now());
}

function displayTime(): number {
  return clockFrozen ? lastConfirmedAt : Date.now();
}

function freezeClocks(frozen: boolean): void {
  if (clockFrozen === frozen) return;
  clockFrozen = frozen;
  document.documentElement?.classList.toggle('clocks-frozen', frozen);
  updateLiveTimers();
  updateQuietTimes();
  paintRunningMeters();
}

function updateQuietTimes(): void {
  document.querySelectorAll<HTMLElement>('.quiet-time').forEach((el) => {
    const seconds = (displayTime() - Number(el.dataset.since)) / 1000;
    el.textContent = seconds >= 15 ? ' · ' + (el.dataset.first === 'true' ? tr("已等待 ") : tr("距上次更新 ")) + fmtDur(seconds) : '';
  });
}

function runLabel(model: string | undefined, effort: string | undefined, status: string, fast = false): string {
  const waiting = status === 'running';
  const knownModel = model && !['unknown', 'config default'].includes(model);
  if (waiting && !knownModel && !effort && !fast) return `<span class="model-tag">${tr("等待读取模型与强度…")}</span>`;
  const name = knownModel ? model : waiting ? tr("模型待确认") : tr("模型未记录");
  const level = effort ? effort.replace(/^./, c => c.toUpperCase()) : waiting ? tr("强度待确认") : tr("强度未记录");
  const bolt = fast ? '<span class="run-fast" role="img" aria-label="Codex Fast" title="Codex Fast"><svg viewBox="0 0 16 16" aria-hidden="true"><path fill="currentColor" d="m9.8 1-7 8.4h4.5l-1.1 5.7 7.1-9H8.9z"/></svg></span>' : '';
  return `<span class="model-tag" title="${esc(name)} · ${esc(level)}">${esc(name)} · ${esc(level)}${bolt}</span>`;
}

function relPath(full: string, cwd: string): string {
  if (!cwd) return full;
  const nf = full.replace(/\\/g, '/');
  const nc = cwd.replace(/\\/g, '/').replace(/\/$/, '');
  return nf.toLowerCase().startsWith(nc.toLowerCase() + '/') ? nf.slice(nc.length + 1) : full;
}

function fmtDur(s: number | null | undefined): string {
  if (s == null || Number.isNaN(s)) return '';
  const sec = Math.max(0, Math.floor(s));
  const m = Math.floor(sec / 60);
  const r = sec % 60;
  return m > 0 ? tr("{0}分{1}秒", m, String(r).padStart(2, '0')) : tr("{0}秒", r);
}

function fmtClock(ts: string | undefined): string {
  if (!ts || ts === '-') return '';
  return ts.length >= 16 ? ts.slice(5, 16) : ts;
}

function formatInline(raw: string): string {
  // Extract inline code spans first so markdown syntax inside backticks is untouched
  const codes: string[] = [];
  let text = raw.replace(/`([^`]+)`/g, (_m, code: string) => {
    const idx = codes.length;
    codes.push(`<code class="inline-code">${esc(code)}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });
  text = esc(text);
  // Markdown links [label](<path>) or [label](path)
  text = text.replace(/\[([^\]]+)\]\(&lt;([^&]+)&gt;\)/g, '<code class="inline-code">$1</code>');
  text = text.replace(/\[([^\]]+)\]\(([^)]+)\)/g, '<code class="inline-code">$1</code>');
  // Bold / italic / strikethrough
  text = text.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  text = text.replace(/~~([^~]+)~~/g, '<del>$1</del>');
  text = text.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;]|$)/g, '$1<em>$2</em>');
  text = text.replace(/\u0000CODE(\d+)\u0000/g, (_m, i: string) => codes[Number(i)] || '');
  return text;
}

function splitTableRow(line: string): string[] {
  const s = line.trim().replace(/^\|/, '').replace(/\|$/, '');
  const cells: string[] = [];
  let cur = '';
  let inCode = false;
  for (let i = 0; i < s.length; i += 1) {
    const ch = s[i];
    if (ch === '`') {
      inCode = !inCode;
      cur += ch;
    } else if (ch === '|' && !inCode) {
      cells.push(cur.trim());
      cur = '';
    } else {
      cur += ch;
    }
  }
  cells.push(cur.trim());
  return cells;
}

function isTableDivider(line: string): boolean {
  const t = line.trim();
  if (!t.includes('-')) return false;
  return /^\|?(\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?$/.test(t);
}

const richTextCache = new Map<string, string>();
let richTextChars = 0;
function formatRichText(text: string): string {
  if (!text) return '';
  const existing = richTextCache.get(text);
  if (existing !== undefined) return existing;
  const html = formatRichBody(text);
  const chars = text.length + html.length;
  if (chars <= 128_000) {
    while (richTextCache.size >= 256 || richTextChars + chars > 1_000_000) {
      const [key, value] = richTextCache.entries().next().value!;
      richTextCache.delete(key);
      richTextChars -= key.length + value.length;
    }
    richTextCache.set(text, html);
    richTextChars += chars;
  }
  return html;
}

function formatRichBody(text: string): string {
  if (!text) return '';
  const lines = text.replace(/\r\n/g, '\n').trim().split('\n');
  const out: string[] = [];
  const listPattern = /^(\s*)([-*]|\d+\.)\s+(\S.*)$/;
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    i += 1;
    const trimmed = line.trim();

    if (!trimmed) continue;

    // Fenced code block
    const fence = trimmed.match(/^```(\S*)/);
    if (fence) {
      const buf: string[] = [];
      while (i < lines.length && !lines[i].trim().startsWith('```')) {
        buf.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      const code = buf.join('\n'), language = fence[1].toLowerCase();
      out.push(['diff', 'patch'].includes(language)
        ? `<pre class="diff-view md-code"><code>${diffRows(code)}</code></pre>`
        : `<pre class="md-code"><code>${highlightCode(code, language)}</code></pre>`);
      continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      out.push('<hr class="md-hr" />');
      continue;
    }

    // Headings
    const heading = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      const lvl = Math.min(4, heading[1].length);
      out.push(`<h${lvl + 1} class="md-h md-h${lvl}">${formatInline(heading[2])}</h${lvl + 1}>`);
      continue;
    }

    // GFM Table
    if (trimmed.includes('|') && i < lines.length && isTableDivider(lines[i])) {
      const headers = splitTableRow(trimmed);
      i += 1;
      const rows: string[][] = [];
      while (i < lines.length) {
        const rowLine = lines[i].trim();
        if (!rowLine || !rowLine.includes('|')) break;
        rows.push(splitTableRow(rowLine));
        i += 1;
      }
      const thHtml = headers.map((h) => `<th>${formatInline(h)}</th>`).join('');
      const bodyHtml = rows
        .map((r) => `<tr>${headers.map((_h, ci) => `<td>${formatInline(r[ci] ?? '')}</td>`).join('')}</tr>`)
        .join('');
      out.push(
        `<div class="table-wrap"><table class="md-table"><thead><tr>${thHtml}</tr></thead><tbody>${bodyHtml}</tbody></table></div>`
      );
      continue;
    }

    // Blockquote
    if (trimmed.startsWith('>')) {
      const qLines = [trimmed.replace(/^>\s?/, '')];
      while (i < lines.length && lines[i].trim().startsWith('>')) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ''));
        i += 1;
      }
      out.push(`<blockquote class="md-quote">${formatInline(qLines.join(' '))}</blockquote>`);
      continue;
    }

    // Unordered or ordered list (with nested indent support)
    let item = line.match(listPattern);
    if (item) {
      const ordered = /^\d+\.$/.test(item[2]);
      const tag = ordered ? 'ol' : 'ul';
      const items: string[] = [];
      while (true) {
        const nested = item[1].length >= 2;
        items.push(`<li${nested ? ' class="nested-li"' : ''}>${formatInline(item[3])}</li>`);
        if (i === lines.length) break;
        item = lines[i].match(listPattern);
        if (!item || (item[1].length === 0 && /^\d+\.$/.test(item[2]) !== ordered)) break;
        i += 1;
      }
      out.push(`<${tag} class="rich-list${ordered ? ' ordered' : ''}">${items.join('')}</${tag}>`);
      continue;
    }

    // Normal paragraph (merge consecutive plain lines, respecting explicit line breaks)
    const para = [formatInline(trimmed)];
    while (i < lines.length) {
      const cur = lines[i];
      const ct = cur.trim();
      if (
        !ct ||
        ct.startsWith('```') ||
        ct.startsWith('>') ||
        /^(#{1,4})\s+/.test(ct) ||
        /^(-{3,}|\*{3,}|_{3,})$/.test(ct) ||
        listPattern.test(cur) ||
        (ct.includes('|') && i + 1 < lines.length && isTableDivider(lines[i + 1]))
      ) {
        break;
      }
      para.push(formatInline(ct));
      i += 1;
    }
    out.push(`<p>${para.join('<br />')}</p>`);
  }
  return out.join('');
}

function captureExpanded(): void {
  expandedKeys.clear();
  document.querySelectorAll<HTMLDetailsElement>('details[data-key]').forEach((el) => {
    const k = el.dataset.key;
    if (!k) return;
    if (el.open) expandedKeys.add(k);
    if (el.dataset.call) commandExpansion.set(k, el.open);
  });
}

// Preserve an expanded command's finish animation across feed replacements.
// Patch the changed turn in place. Native disclosures, editors and unrelated log rows
// retain their DOM identity while an output arrives or another event is appended.
function patchLogNode(old: Node, fresh: Node): void {
  if (old.isEqualNode(fresh)) return;
  if (!(old instanceof HTMLElement) || !(fresh instanceof HTMLElement)) {
    if (old.nodeType === Node.TEXT_NODE && fresh.nodeType === Node.TEXT_NODE) old.nodeValue = fresh.nodeValue;
    else old.parentNode!.replaceChild(fresh, old);
    return;
  }
  if (old.tagName !== fresh.tagName || old.dataset.key !== fresh.dataset.key || old.dataset.editor !== fresh.dataset.editor) {
    old.replaceWith(fresh);
    return;
  }
  // IntersectionObserver owns this flag and only reports changes in visibility.
  for (const attr of Array.from(old.attributes)) {
    if (attr.name !== 'data-offscreen' && !fresh.hasAttribute(attr.name)) old.removeAttribute(attr.name);
  }
  for (const attr of Array.from(fresh.attributes)) if (old.getAttribute(attr.name) !== attr.value) old.setAttribute(attr.name, attr.value);
  const children = Array.from(fresh.childNodes);
  children.forEach((child, index) => {
    const current = old.childNodes[index];
    if (current) patchLogNode(current, child);
    else old.appendChild(child);
  });
  while (old.childNodes.length > children.length) old.lastChild!.remove();
}

function replaceCommandFeed(feed: HTMLElement, rounds: string[], sameTask: boolean): void {
  function updateRows() {
    if (!sameTask || !feed.ownerDocument || feed.children.length !== lastRoundMarkup.length) {
      feed.innerHTML = rounds.join('');
      return;
    }
    for (let i = 0; i < rounds.length; i++) {
      const old = feed.children.item(i);
      if (!old) feed.insertAdjacentHTML('beforeend', rounds[i]);
      else if (rounds[i] !== lastRoundMarkup[i]) {
        const template = feed.ownerDocument.createElement('template');
        template.innerHTML = rounds[i].trim();
        patchLogNode(old, template.content.firstElementChild!);
      }
    }
    while (feed.children.length > rounds.length) feed.lastElementChild!.remove();
  }
  const motion = new Map<string, { from: string; start: number }>();
  const selector = '.trace-drawer[open] .step-box[open][data-call]';
  const now = Date.now();
  feed.querySelectorAll<HTMLElement>(selector).forEach(box => {
    const key = box.dataset.key;
    if (!key) return;
    const fill = box.querySelector('.is-waiting .command-track i');
    if (fill) {
      const style = getComputedStyle(fill);
      motion.set(key, { from: style.clipPath, start: now });
    } else if (box.dataset.finishStart) {
      const start = Number(box.dataset.finishStart);
      if (now - start < 640) motion.set(key, { from: box.style.getPropertyValue('--activity-from'), start });
    }
  });
  // Keep the live input (including IME composition) attached while replacing the transcript.
  const input = document.activeElement?.matches('textarea') ? document.activeElement as HTMLTextAreaElement : null;
  if (input?.dataset.editor && feed.contains(input)) {
    const start = input.selectionStart, end = input.selectionEnd, direction = input.selectionDirection;
    const move = (parent: HTMLElement & {moveBefore?: (node: Node, before: Node | null) => void}, before: Element | null) => {
      if (parent.moveBefore) parent.moveBefore(input, before);
      else parent.insertBefore(input, before);
    };
    input.before(input.cloneNode(false));
    move(feed.parentElement!, feed.nextElementSibling);
    updateRows();
    const slot = feed.querySelector<HTMLTextAreaElement>(`textarea[data-editor="${CSS.escape(input.dataset.editor)}"]`);
    if (slot) {
      move(slot.parentElement!, slot);
      slot.remove();
      if (document.activeElement !== input) {
        input.focus({preventScroll:true});
        input.setSelectionRange(start, end, direction);
      }
    } else input.remove();
  } else updateRows();
  if (!motion.size) return;
  feed.querySelectorAll<HTMLElement>(selector).forEach(box => {
    const previous = motion.get(box.dataset.key || '');
    if (!previous || !box.querySelector('[role="progressbar"][aria-valuenow="100"]')) return;
    box.dataset.finishStart = String(previous.start);
    box.style.setProperty('--activity-from', previous.from);
    box.style.setProperty('--finish-offset', (previous.start - Date.now()) + 'ms');
    box.classList.add('is-settling');
  });
}

type TurnMeter = { turn?: Turn; seconds: number; units: number; sampledAt: number; finishAt?: number };
const turnMeters = new Map<string, TurnMeter>();
const finishDuration = 1400;

// Use broad task families. A longer-than-expected run can outgrow its initial family.
function taskFamily(prompt = ''): 'read' | 'change' | 'large' | 'general' {
  if (/只读|仅.{0,3}(读取|查看)|read[- ]only/i.test(prompt)) return 'read';
  if (/重构|迁移|全量|端到端|全项目|跨模块|\b(refactor|migrat\w*|end.to.end)\b/i.test(prompt)) return 'large';
  if (/修复|实现|开发|修改|构建|部署|\b(implement|fix|build|deploy)\b/i.test(prompt)) return 'change';
  if (/读取|查看|列出|概述|总结|查找|\b(read|list|summari[sz]e|inspect)\b/i.test(prompt)) return 'read';
  return 'general';
}

let estimateSessions: Session[] | undefined;
const durationSamples = new Map<string, number[]>();

function estimatedSeconds(turn: Turn, executor: Executor, sessions: Session[]): number {
  const family = taskFamily(turn.prompt);
  const listedSteps = (turn.prompt || '').match(/(?:^|\n)\s*\d{1,2}[.、)]/g)?.length || 0;
  const prior = { read:30, general:65, change:110, large:210 }[family]
    * (1 + .15 * Math.min(4, Math.max(0, listedSteps - 1)));
  const commands = turn.cmd_count || 0;
  const cacheKey = JSON.stringify([executor, family, commands]);
  if (estimateSessions !== sessions) {
    estimateSessions = sessions;
    durationSamples.clear();
  }
  let samples = durationSamples.get(cacheKey);
  if (!samples) {
    samples = [];
    for (const session of sessions) {
      for (const past of session.turns) {
        if (past.status === 'completed' && (past.executor || session.executor || 'codex') === executor
            && past.duration_s && past.duration_s > 0 && Number.isFinite(past.duration_s)
            && taskFamily(past.prompt) === family && (past.cmd_count || 0) >= commands * .65) {
          samples.push(past.duration_s);
        }
      }
    }
    samples.sort((a,b) => a-b);
    durationSamples.set(cacheKey, samples);
  }
  const mid = Math.floor(samples.length / 2);
  const median = samples.length ? (samples[mid] + samples[Math.floor((samples.length-1)/2)]) / 2 : prior;
  const weight = Math.min(.85, samples.length / (samples.length + 2));
  const typical = samples.length < 3 ? Math.min(median, prior * 4) : median;
  const baseline = prior + (typical - prior) * weight;
  // Early calls can expose a multi-step investigation even in a short read-only prompt.
  const observedWork = 12 + Math.min(4, commands) * 5 + commands * 5 + (turn.files?.length || 0) * 4;
  return Math.max(baseline, observedWork);
}

function elapsedUnits(meter: TurnMeter, now: number): number {
  return meter.units + Math.max(0, now - meter.sampledAt) / (meter.seconds * 1000);
}

function meterPercent(meter: TurnMeter, now: number): number {
  const units = elapsedUnits(meter, now);
  // Even pacing to 74% at the estimated duration, then a continuous, slower tail.
  const tail = Math.log1p(Math.max(0, units - 1) * 70/25);
  return 4 + 70 * Math.min(1, units) + 25 * tail / (1 + tail);
}

function observeRunningTurn(key: string, turn: Turn | undefined, executor: Executor, sessions: Session[], now: number): TurnMeter {
  // A local rerender between polls must still allow rewinding to the confirmed sample.
  now = Math.min(now, lastConfirmedAt);
  const previous = turnMeters.get(key);
  const seconds = turn ? estimatedSeconds(turn, executor, sessions) : 65;
  // Changing the estimated duration changes only future speed, preserving distance already travelled.
  const units = previous && previous.finishAt == null ? elapsedUnits(previous, now)
    : Math.max(0, now - (turn?.started_ms ?? now)) / (seconds * 1000);
  const meter = { turn, seconds, units, sampledAt:now };
  turnMeters.set(key, meter);
  return meter;
}

function paintRunningMeters(): void {
  if (document.hidden || document.documentElement?.dataset?.panelSuspended === 'true') return;
  const now = displayTime();
  document.querySelectorAll<HTMLElement>('.turn-progress.is-waiting .turn-fill').forEach(fill => {
    const meter = turnMeters.get(fill.dataset.meterKey || '');
    if (!meter || fill.closest?.('[data-offscreen]')) return;
    const percent = meterPercent(meter, now);
    const width = percent + '%';
    fill.getAnimations().forEach(animation => animation.cancel());
    fill.style.width = width;
    if (!clockFrozen && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      const scale = meterPercent(meter, now + 1000) / percent;
      fill.animate([{transform:'scaleX(1)'}, {transform:`scaleX(${scale})`}], {duration:1000, fill:'forwards'});
    }
  });
}

function turnProgressRail(executor: Executor, key: string, meter?: TurnMeter): string {
  const running = !!meter && meter.finishAt == null;
  const finishAt = meter?.finishAt;
  // Running widths and clocks are painted separately so other tasks never invalidate the log.
  const style = finishAt == null ? '--turn-phase:0ms;--turn-width:4%'
    : `--turn-width:${meterPercent(meter!, finishAt)}%;--finish-duration:${finishDuration}ms;--finish-delay:0ms`;
  const sparks = running ? '<span class="turn-sheen"></span><i></i><i></i><i></i><i></i><i></i><i></i>' : '';
  return `<span class="turn-progress${running ? ' is-waiting' : finishAt != null ? ' is-finishing' : ''}" role="progressbar" aria-label="${tr("{0} 任务进度", executorLabel(executor))}"
    ${running ? `aria-valuetext="${tr("执行中")}"` : 'aria-valuenow="100"'} style="${style}">
    <span class="turn-track" aria-hidden="true"><span class="turn-fill" data-meter-key="${esc(key)}">${sparks}</span></span></span>`;
}

function commandProgressRail(waiting: boolean, started?: number | null): string {
  const phase = (started ?? 0) % 3000;
  return `<span class="command-progress${waiting ? ' is-waiting' : ''}" role="progressbar" aria-label="${tr("命令执行进度")}"
    ${waiting ? `aria-valuetext="${tr("等待结果")}" style="--progress-offset:-${phase}ms"` : 'aria-valuenow="100"'}>
    <span class="command-track"><i></i></span>${waiting ? '' : '<span class="command-percent" aria-hidden="true">100%</span>'}</span>`;
}

function setLiveBadge(live: boolean, label: string): void {
  if (!live) freezeClocks(true);
  const root = document.documentElement;
  if (root?.dataset) {
    root.dataset.syncStatus = live ? 'live' : 'offline';
    root.dataset.syncLabelKey = label;
    root.dataset.syncLabel = tr(label);
  }
  const pill = document.getElementById('live-pill');
  const txt = document.getElementById('live-text');
  if (!pill || !txt) return;
  pill.classList.toggle('offline', !live);
  txt.setAttribute?.('data-label', label);
  txt.textContent = tr(label);
}

function fmtCompactTok(n: number): string {
  if (n === 0) return '0';
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}

type CompactOperation = 'start' | 'queue' | 'cancel';
const compactPending = new Set<string>();
let confirmCompact = '';
let compactError = '';

async function requestCompact(turn: Turn, operation: CompactOperation, key: string): Promise<void> {
  if (!compactEnabled() || !turn.compact_action || compactPending.has(key)) return;
  compactPending.add(key);
  confirmCompact = compactError = '';
  const args = {dispatch_id:turn.dispatch_id, conversation_id:turn.conversation_id,
    session_id:turn.native_session_id, turn_id:turn.compact_action.turn_id, action:operation};
  renderContext(turn, 'codex');
  try {
    let result: {state?:string; error?:string} | undefined;
    if (isWebMode) {
      const response = await fetch('/api/dispatch/compact', {method:'POST',
        headers: writeHeaders('compact'), body:JSON.stringify(args)});
      result = await response.json();
      if (handleWriteFailure(response.status, result)) throw Error(tr("写权限已失效，请重新加载面板"));
    } else if (app && connected) {
      const reply = await app.callServerTool({name:'compact_codex_context', arguments:args});
      result = reply.structuredContent as typeof result;
    }
    if (!result?.state || result.error) throw Error(result?.error || tr("请重新加载 Monitor MCP 后重试"));
    if (turn.compact_action && ['queued','running','idle'].includes(result.state)) {
      turn.compact_action.state = result.state as 'queued' | 'running' | 'idle';
      turn.compact_action.error = '';
    }
  } catch (error) {
    if (document.getElementById('codex-context')?.dataset.turn === key) {
      compactError = error instanceof Error ? error.message : tr("压缩请求失败，请重试");
    }
  } finally {
    compactPending.delete(key);
    lastFingerprint = '';
    quietPolls = 0;
    render();
    void pollNow();
  }
}

function renderContext(turn?: Turn, executor?: Executor): void {
  const bar = document.getElementById('codex-context') as HTMLDetailsElement | null;
  if (!bar) return;
  const context = executor === 'codex' ? turn?.codex_context : undefined;
  const {used, window: limit, updated_ms, compactions = 0} = context || {};
  const action = executor === 'codex' && turn?.dispatch_id && turn.native_session_id && turn.conversation_id
    && (!hostConversation || turn.conversation_id === hostConversation) && !demoMode && compactEnabled()
    ? turn.compact_action : undefined;
  const running = turn?.status === 'running' || !!turn?.worker_running;
  const compacting = action?.state === 'running' || (context?.compacting && running);
  const queued = action?.state === 'queued';
  const canCompact = !!action && !compacting && action.state !== 'completed' && (queued || running || turn?.can_continue);
  const measured = !compacting && typeof used === 'number' && Number.isSafeInteger(used) && used >= 0
    && typeof limit === 'number' && Number.isSafeInteger(limit) && limit > 0;
  bar.hidden = !measured && !compacting && !compactions && !canCompact;
  const key = bar.hidden ? '' : JSON.stringify([turn?.dispatch_id || turn?.turn_id, action?.turn_id]);
  if (bar.dataset.turn !== key) {
    bar.open = false;
    bar.dataset.turn = key;
    confirmCompact = compactError = '';
    delete bar.dataset.revision;
  }
  if (bar.hidden || !turn) return;
  const operation: CompactOperation = queued ? 'cancel' : running ? 'queue' : 'start';
  const busy = compactPending.has(key);
  if (!canCompact || confirmCompact !== key + operation) confirmCompact = '';
  const confirming = !!confirmCompact;
  const revision = JSON.stringify([language, used, limit, updated_ms, compacting, compactions, action, canCompact,
    operation, busy, confirming, compactError]);
  if (bar.dataset.revision === revision) return;
  bar.dataset.revision = revision;
  const percent = measured ? Math.min(100, 100 * used / limit) : 0;
  const high = percent >= 85;
  const warn = percent >= 70;
  bar.dataset.tone = high ? 'high' : warn ? 'warn' : 'normal';
  bar.querySelector('.ctx-label')!.textContent = tr("上下文");
  bar.querySelector('summary')!.title = tr("按 Codex 最新上报的用量估算。达到 70% 和 85% 时提醒，自动压缩时机由 Codex 决定。");
  bar.querySelector('strong')!.textContent = compacting ? tr("正在压缩…") :
    measured ? Number(percent.toFixed(1)) + '%' : compactions ? tr("已压缩") : tr("待上报");
  const meter = bar.querySelector('meter')!;
  meter.hidden = !measured;
  meter.value = percent;
  bar.querySelector('.ctx-hint')!.textContent = compacting ? '' : queued ? tr("已排队") :
    action?.state === 'failed' ? tr("压缩失败") : high ? tr("建议压缩") : warn ? tr("留意余量") :
    compactions && measured ? tr("已压缩 {0} 次", compactions) : '';
  const counts = measured ? [
    tr("已用 {0}", used.toLocaleString('en-US')), tr("剩余 {0}", Math.max(0, limit - used).toLocaleString('en-US')),
    tr("上限 {0} tokens", limit.toLocaleString('en-US')),
  ] : [];
  bar.querySelector('.ctx-counts')!.innerHTML = counts.map(label => '<span>' + esc(label) + '</span>').join('');
  const meta: string[] = [];
  if (compactions) meta.push(tr("本轮压缩 {0} 次", compactions));
  if (updated_ms && !compacting) meta.push(tr("更新于 {0}", new Date(updated_ms).toLocaleTimeString(
    language === 'en' ? 'en-US' : 'zh-CN', {hour12:false})));
  bar.querySelector('.ctx-meta')!.textContent = meta.join(' · ');
  const info = bar.querySelector<HTMLElement>('.ctx-info')!;
  const error = compactError || action?.error;
  info.classList.toggle('ctx-error', !!error && !confirming);
  info.textContent = confirming ? (running ? tr("本轮正常结束后生成摘要，可能消耗额度。已自动压缩则跳过。") :
    tr("Codex 将用摘要替换较早的上下文，可能消耗额度。")) :
    error || (compacting ? tr("Codex 正在整理对话，完成后将更新用量。") :
    queued ? tr("本轮结束后压缩，不打断当前任务。") :
    !measured ? (compactions ? tr("等待 Codex 上报压缩后的用量。") : tr("等待 Codex 上报上下文用量。")) :
    !action && !turn.dispatch_id && !demoMode ? tr("独立 Codex 会话无法在这里压缩；上下文接近上限时建议新开任务。") :
    high ? tr("继续同一任务时可以压缩上下文，切换任务时建议新建会话。") : '');
  const btn = bar.querySelector<HTMLButtonElement>('#ctx-compact')!;
  const dismiss = bar.querySelector<HTMLButtonElement>('#ctx-dismiss')!;
  dismiss.hidden = !confirming;
  btn.hidden = !canCompact;
  btn.disabled = busy;
  btn.classList.toggle('confirm', confirming);
  btn.textContent = busy ? tr("提交中…") : queued ? tr("取消排队") : confirming ?
    (running ? tr("确认排队") : tr("确认压缩")) : tr("手动压缩");
  const reset = () => { confirmCompact = ''; renderContext(turn, executor); };
  dismiss.onclick = () => { reset(); btn.focus(); };
  bar.ontoggle = () => { if (!bar.open && confirmCompact) reset(); };
  btn.onclick = () => {
    if (!bar.open || bar.dataset.turn !== key || busy || !canCompact) return;
    if (queued || confirming) void requestCompact(turn, operation, key);
    else {
      confirmCompact = key + operation;
      renderContext(turn, executor);
    }
  };
}

function usageSummary(tokens: TokenStats): string {
  const percent = typeof tokens.input === 'number' && tokens.input > 0 && typeof tokens.cached === 'number'
    ? tr(" · 缓存 ") + Math.round(tokens.cached / tokens.input * 100) + '%' : '';
  return fmtCompactTok(tokens.total) + ' tokens' + percent;
}

function usageDetails(tokens: TokenStats | null, sessionTotal: number | undefined, key: string): string {
  if ((!tokens || typeof tokens.total !== 'number') && !(sessionTotal && sessionTotal > 0)) return '';
  const counts: [string, number | undefined][] = [];
  let summary: string;
  if (tokens && typeof tokens.total === 'number') {
    const scope = {request: tr("最近一次调用"), turn: tr("本轮合计"), session: tr("会话累计")}[tokens.scope!] || tr("已记录用量");
    summary = scope + ' · ' + usageSummary(tokens);
    counts.push([tr("总计"), tokens.total], [tr("输入"), tokens.input], [tr("其中缓存命中"), tokens.cached],
      [tr("输出"), tokens.output], [tr("其中推理"), tokens.reasoning]);
    if (sessionTotal && tokens.scope !== 'session') counts.push([tr("会话累计"), sessionTotal]);
  } else {
    summary = tr("会话累计 · ") + fmtCompactTok(sessionTotal!) + ' tokens';
    counts.push([tr("会话累计"), sessionTotal]);
  }
  const values = counts.filter(([, n]) => typeof n === 'number').map(([name, n]) =>
    `<div><dt>${name}</dt><dd>${n!.toLocaleString('en-US')}</dd></div>`).join('');
  return `<details class="usage-details" data-key="${esc(key)}" ${expandedKeys.has(key) ? 'open' : ''}><summary>${summary}</summary><dl>${values}</dl></details>`;
}

function applyTheme(theme: string | undefined): void {
  const mode = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', mode);
  const themeBtn = document.getElementById('theme-btn');
  if (themeBtn) {
    themeBtn.innerHTML = mode === 'dark' ? SUN_SVG : MOON_SVG;
    themeBtn.title = mode === 'dark' ? tr("切换浅色主题") : tr("切换深色主题");
  }
  if (app) {
    try {
      applyDocumentTheme(mode);
    } catch {
      // Ignore
    }
  }
}

function matchesSearch(s: Session): boolean {
  const q = searchQuery.trim().toLowerCase();
  if (!q || state.history_query?.toLowerCase() === q) return true;
  const blob = s.session_id + ' ' + (s.dispatch_ids || []).join(' ') + ' ' + s.project + ' ' + (s.display_title || '') + ' ' + s.cwd + ' ' + s.model + ' ' + s.turns.map((t) => t.prompt + ' ' + t.final_message).join(' ');
  return blob.toLowerCase().includes(q);
}

function matchesDispatch(session: Session, dispatchId: string): boolean {
  return session.session_id === dispatchId || !!session.dispatch_ids?.includes(dispatchId)
    || session.turns.some((turn) => turn.dispatch_id === dispatchId);
}

function findPinnedSession(sessions: Session[]): Session | undefined {
  if (!pinnedTarget) return;
  const { dispatchId, sessionId } = pinnedTarget;
  return (dispatchId ? sessions.find((s) => matchesDispatch(s, dispatchId)) : undefined)
    || sessions.find((s) => s.session_id === sessionId);
}

function runningKey(session: Session): string {
  const turn = session.turns[session.turns.length - 1];
  return turn?.dispatch_id ? `dispatch:${turn.dispatch_id}` : `${session.session_id}:${turn?.turn_id || ''}`;
}

function findPinnedTurn(session: Session, dispatchId?: string): Turn | undefined {
  const latest = session.turns[session.turns.length - 1];
  if (!dispatchId) return latest;
  return session.turns.find((turn) => turn.dispatch_id === dispatchId)
    || (session.session_id === dispatchId && !latest?.dispatch_id ? latest : undefined);
}

function rememberEditor(input: HTMLTextAreaElement): void {
  if (lastRenderedSid && input?.dataset.editor) editorPositions.set(lastRenderedSid, {editor:input.dataset.editor,
    start:input.selectionStart, end:input.selectionEnd, direction:input.selectionDirection});
}

function selectSession(sessionId: string | null): void {
  const check = choiceChecks.get(state.pending_choice?.dispatch_id || '');
  if (check) check.focusOnStart = false;
  let refresh = !!check;
  targetQuestion = undefined;
  if (document.activeElement?.matches('textarea[data-editor]')) rememberEditor(document.activeElement as HTMLTextAreaElement);
  const scroller = document.getElementById('chat-scroll');
  if (lastRenderedSid && scroller) taskScrollPositions.set(lastRenderedSid, scroller.scrollTop);
  pinnedTarget = null;
  runningAtPinRelease = null;
  const running = state.sessions?.find((s) => s.status === 'running' && matchesSearch(s));
  lastRunningJumpKey = running ? runningKey(running) : '';
  selectedSid = inspectedSession = sessionId;
  const selected = state.sessions?.find(s => s.session_id === sessionId);
  if (selected?.history_preview) refresh = true;
  if (selected && !matchesSearch(selected)) {
    searchQuery = '';
    document.querySelectorAll<HTMLInputElement>('#side-search, #picker-search').forEach(input => { input.value = ''; });
    refresh = true;
  }
  if ((app || isWebMode) && !hostConversation) {
    viewedConversation = state.sessions?.find((s) => s.session_id === sessionId)?.conversation_id || '';
    choiceBusy = false;
    choiceError = '';
    refresh = true;
  }
  if (isDshPanel) syncHistoryScopeControls();
  if (refresh) {
    stateEpoch++;
    lastFingerprint = '';
    void pollNow();
  }
  render();
  const position = sessionId && editorPositions.get(sessionId);
  if (position) {
    const input = document.querySelector<HTMLTextAreaElement>(`textarea[data-editor="${CSS.escape(position.editor)}"]`);
    input?.focus({preventScroll:true});
    input?.setSelectionRange(position.start, position.end, position.direction);
  }
}

function syncRouteUi(executor?: Executor, status?: string, multitask = false): void {
  const control = document.getElementById('route-control');
  if (!control) return;
  if (dispatchEnabled()) delete document.documentElement.dataset.readonly;
  else document.documentElement.dataset.readonly = 'true';
  if (isDshPanel) document.getElementById('readonly-badge')!.hidden = dispatchEnabled();
  if (!dispatchEnabled()) {
    for (const id of ['route-control', 'empty-model-actions', 'reopen-choice', 'route-notice', 'mixed-route']) {
      const node = document.getElementById(id);
      if (node) node.hidden = true;
    }
    for (const id of ['model-settings', 'first-choice']) {
      (document.getElementById(id) as HTMLDialogElement | null)?.close();
    }
    const fast = document.getElementById('route-fast');
    if (fast) fast.hidden = true;
    syncModelSettings(false);
    return;
  }
  const pending = state.pending_choice;
  const bound = demoMode || (isDshPanel ? dshConversationBound()
    : !!app && !!state.conversation_id && (!hostConversation && viewedConversation === null
      || state.conversation_id === (hostConversation || viewedConversation) || !!pending && !hostConversation));
  const available = executors.filter(key => state.executors?.[key]?.available);
  const saved = state.route_executor;
  const effective = saved && (!state.executors || available.includes(saved)) ? saved
    : available.length === 1 ? available[0] : null;
  const route = bound ? effective : null;
  const rail = document.getElementById('route-options');
  if (rail) rail.dataset.slide = switchingRoute && switchingRoute.conversation === state.conversation_id
    ? switchingRoute.executor : route || '';
  const requested = pending?.requested_codex_model;
  const note = document.getElementById('choice-model');
  if (note) {
    note.hidden = !requested;
    note.textContent = requested ? tr("本单指定 Codex 模型 · ") + requested : '';
  }
  document.documentElement.setAttribute('data-route', route || 'neutral');
  const brand = document.getElementById('brand-executor');
  const medal = document.getElementById('brand-medal');
  if (brand && medal && brand.textContent !== executorLabel(route || undefined)) {
    brand.textContent = executorLabel(route || undefined);
    medal.innerHTML = executorIcon(route || undefined);
  }
  const showRoute = bound && !pending && (!!route || available.length > 0);
  toolbarModelExecutor = route === 'dsh' ? 'dsh' : route === 'claude' ? 'claude'
    : route === 'agy' ? 'agy' : 'codex';
  const modelActions = document.getElementById('empty-model-actions');
  const emptyExecutors = emptyModelExecutors();
  if (modelActions) {
    modelActions.hidden = !emptyExecutors.length;
    modelActions.querySelector('span')!.textContent = state.new_chat_defaults ? tr("新对话的默认模型") : tr("当前对话的模型");
    for (const button of modelActions.querySelectorAll<HTMLButtonElement>('[data-empty-model]')) {
      button.hidden = !emptyExecutors.includes(button.dataset.emptyModel as Executor);
    }
  }
  const agyModels = route !== 'agy' || state.capabilities?.agy_models === true;
  const showModels = modelSettingsEnabled() && bound && !pending && (!modelActions || modelActions.hidden)
    && agyModels && available.includes(toolbarModelExecutor) && !!settingsFor(toolbarModelExecutor).policy;
  // The model pill now lives outside the route block, so the route control
  // only needs to hide itself when there is no executor row to show.
  control.hidden = !showRoute;
  control.classList.toggle('model-only', !showRoute && showModels);
  const showCodexSpeed = showRoute && route === 'codex';
  document.getElementById('route-fast')!.hidden = !showCodexSpeed;
  const effortButton = document.getElementById('choice-effort') as HTMLButtonElement | null;
  if (effortButton) {
    effortButton.hidden = !modelSettingsEnabled() || !bound || !available.includes('codex') || !state.codex_model_policy;
    effortButton.disabled = choiceBusy;
    const level = (pending && pendingEdits(pending.dispatch_id, 'codex')?.effort)
      ?? (requested ? pending?.effort : state.next_codex_effort);
    document.getElementById('choice-effort-label')!.textContent = isDshPanel && !requested
      ? tr("{0} 模型与思考强度", 'Codex') : level ? tr("Codex 思考强度 ") + level : tr("设置 Codex 思考强度");
  }
  const dshChoice = document.getElementById('choice-dsh-settings') as HTMLButtonElement | null;
  if (dshChoice) {
    dshChoice.hidden = !modelSettingsEnabled() || !bound || !available.includes('dsh') || !state.dsh_model_policy || !!requested;
    dshChoice.disabled = choiceBusy;
    if (isDshPanel) document.getElementById('choice-dsh-settings-label')!.textContent = tr("{0} 模型与思考强度", 'DSH');
  }
  const claudeChoice = document.getElementById('choice-claude-settings') as HTMLButtonElement | null;
  if (claudeChoice) {
    claudeChoice.hidden = !modelSettingsEnabled() || !bound || !available.includes('claude');
    claudeChoice.disabled = choiceBusy;
    if (isDshPanel) document.getElementById('choice-claude-settings-label')!.textContent = tr("{0} 模型与思考强度", 'Claude Code');
  }
  const agyChoice = document.getElementById('choice-agy-settings') as HTMLButtonElement | null;
  if (agyChoice) {
    agyChoice.hidden = !modelSettingsEnabled() || !bound || !available.includes('agy')
      || state.capabilities?.agy_models !== true;
    agyChoice.disabled = choiceBusy;
  }
  if (document.getElementById('model-settings-btn')) {
    syncModelSettings(showModels);
  }
  const fast = pending?.codex_speed || state.next_codex_speed || 'inherit';
  const speedGroup = document.getElementById('choice-speed');
  if (speedGroup && pending) {
    speedGroup.hidden = !available.length;
    const fastGroup = speedGroup.querySelector?.<HTMLElement>('.fast-group');
    if (fastGroup) fastGroup.hidden = !available.includes('codex');
    const value = choiceFastEnabled(pending);
    const toggle = document.getElementById('choice-fast') as HTMLButtonElement;
    toggle.disabled = !bound || choiceBusy || speedGroup.hidden;
    toggle.setAttribute('aria-checked', String(value));
    toggle.title = isDshPanel ? (value ? tr("本单使用 Fast。点击切换为标准速度。") : tr("本单使用标准速度。点击开启 Fast。"))
      : value ? tr("本单使用 Fast。切换为标准速度后，当前对话会记住选择。") : tr("本单使用标准速度。开启 Fast 后，当前对话会记住选择。");
    toggle.setAttribute('aria-description', toggle.title);
  }
  const unknown = fast === 'inherit' && state.configured_fast == null;
  const enabled = fast === 'fast' || (fast === 'inherit' && state.configured_fast === true);
  const speedDescription = fast === 'inherit' ? tr("随 Codex 配置") : tr("仅当前对话生效");
  document.querySelectorAll<HTMLButtonElement>('[data-fast]').forEach((btn) => {
    btn.disabled = !bound || choiceBusy || state.executors?.codex.available === false;
    btn.setAttribute('data-speed-unknown', String(unknown));
    btn.setAttribute('aria-checked', String(enabled));
    btn.title = `Codex Fast · ${unknown ? tr("待确认") : enabled ? tr("开") : tr("关")}${tr('（{0}）', speedDescription)}`;
  });
  document.querySelectorAll<HTMLButtonElement>('[data-reset-speed]').forEach((btn) => {
    btn.hidden = fast === 'inherit';
    btn.disabled = choiceBusy;
  });
  const toolbarFast = document.querySelector<HTMLButtonElement>('#route-fast [data-fast]');
  if (toolbarFast) {
    toolbarFast.dataset.source = fast;
    toolbarFast.title = unknown ? tr("跟随项目配置，当前速度待确认。点击开启 Fast。") : speedHint(fast, enabled);
    toolbarFast.setAttribute('aria-label', toolbarFast.title);
  }
  const menuReset = document.getElementById('menu-reset') as HTMLButtonElement | null;
  if (menuReset) {
    menuReset.hidden = !showCodexSpeed || fast === 'inherit';
    menuReset.disabled = choiceBusy || !bound || state.executors?.codex.available === false;
  }
  const hideAccess = !app || state.write_sandbox !== 'full-access';
  const fullAccess = document.getElementById('full-access-note');
  if (fullAccess) fullAccess.hidden = hideAccess;
  const menuAccess = document.getElementById('menu-access-note');
  if (menuAccess) menuAccess.hidden = hideAccess;
  const dialog = document.getElementById('first-choice') as HTMLDialogElement;
  const reopen = document.getElementById('reopen-choice') as HTMLButtonElement;
  const waiting = !!pending && bound;
  const sendingTo = pending && confirmingDispatches.get(pending.dispatch_id);
  const verifying = !!pending && choiceChecks.has(pending.dispatch_id);
  const cancelPending = document.getElementById('cancel-pending') as HTMLButtonElement;
  cancelPending.hidden = isDshPanel;
  cancelPending.disabled = !waiting || choiceBusy || !!sendingTo || verifying;
  const deferButton = document.getElementById('defer-dsh-choice');
  if (deferButton) deferButton.hidden = !isDshPanel;
  if (!pending) {
    deferredDispatch = '';
    pendingModelDraft = undefined;
  }
  const show = waiting && !sendingTo && !verifying && deferredDispatch !== pending!.dispatch_id;
  reopen.hidden = !waiting || show || !!sendingTo || verifying;
  const sandboxSummary = pending ? sandboxNoteText(pending) : '';
  reopen.textContent = pending
    ? tr("待派任务 · 选择执行器") + ' · ' + (pending.mode === 'write'
      ? sandboxPolicyShort(writeSandboxPolicy()) : tr("只读"))
    : tr("待派任务 · 选择执行器");
  reopen.title = sandboxSummary;
  reopen.setAttribute('aria-description', sandboxSummary);
  document.getElementById('choice-summary')!.textContent = pending?.prompt || '';
  const choiceFollowup = document.getElementById('choice-followup');
  if (choiceFollowup) choiceFollowup.textContent = pending?.followup_mode ? tr("本单跟进 · {0}", followupLabel(pending.followup_mode)) : '';
  const workspaceHint = document.getElementById('choice-worktree');
  if (workspaceHint) workspaceHint.hidden = pending?.mode !== 'write';
  const sandboxNote = document.getElementById('choice-sandbox');
  if (sandboxNote) {
    sandboxNote.hidden = !pending;
    sandboxNote.textContent = sandboxSummary;
  }
  const workspaceWriteBlocked = !!pending && pending.mode === 'write' && writeSandboxPolicy() === 'workspace-write';
  document.querySelectorAll<HTMLButtonElement>('[data-route-pick], [data-pick]').forEach((btn) => {
    const key = (btn.dataset.pick || btn.dataset.routePick) as Executor;
    const info = state.executors?.[key];
    const unsupported = workspaceWriteBlocked && !workspaceWriteSupported(key);
    btn.disabled = !bound || choiceBusy || !!(btn.dataset.pick && (sendingTo || verifying))
      || ((key === 'claude' || key === 'agy') && !info?.available) || info?.available === false || unsupported
      || !!(btn.dataset.pick && ((key !== 'codex' && requested) || (key !== 'dsh' && pending?.requested_dsh_model)));
    if (btn.dataset.routePick) {
      btn.setAttribute('aria-pressed', String(route === key));
      btn.dataset.unavailable = String(info?.available === false || unsupported);
    }
    const destination = btn.dataset.routePick ? tr("下一个派发任务给 ") + executorLabel(key) : executorLabel(key);
    btn.title = unsupported
      ? tr("{0} 不支持工作区写入，请选择只读任务或切换执行器。", executorLabel(key))
      : info?.available === false ? info.reason || tr("不可用") : destination;
    if (btn.dataset.routePick) btn.setAttribute('aria-label', destination);
  });
  const missing = bound && state.executors ? Object.values(state.executors).filter(e => !e.available) : [];
  const reason = !available.length ? missing.map(e => e.reason).filter(Boolean).join(' · ') : '';
  const detect = document.getElementById('menu-detect');
  if (detect) detect.hidden = !bound || demoMode || isDshPanel;
  const progress = sendingTo ? tr("正在派给 {0}…", executorLabel(sendingTo)) : verifying ? tr("正在确认待派任务…") : choiceBusy ? tr("正在保存…") : choiceError;
  const message = [progress, reason].filter(Boolean).join(' · ');
  document.getElementById('choice-notice')!.textContent = message;
  const routeNotice = document.getElementById('route-notice')!;
  routeNotice.hidden = show || !message;
  document.getElementById('route-message')!.textContent = message;
  document.querySelectorAll<HTMLButtonElement>('[data-retry]').forEach((btn) => { btn.hidden = !reason; });
  const releaseDialog = document.getElementById('release-dialog') as HTMLDialogElement | null;
  if (show && !dialog.open && !releaseDialog?.open) {
    dialog.showModal();
  } else if (!show && dialog.open) {
    dialog.close();
    const focusTarget = sendingTo || verifying ? routeNotice : waiting ? reopen : control.querySelector<HTMLButtonElement>('[aria-pressed="true"]');
    focusTarget?.focus({ preventScroll: true });
  }
  const mixed = document.getElementById('mixed-route')!;
  mixed.hidden = !route || !executor || route === executor;
  mixed.textContent = mixed.hidden ? '' : multitask ? tr("正在查看 {0} · 下次派发给 {1}", executorLabel(executor), executorLabel(route)) : tr("下一个派发任务给 {0} · {1}", executorLabel(route), status === 'running'
    ? tr("当前由 {0} 执行", executorLabel(executor)) : tr("正在查看 {0} 历史任务", executorLabel(executor)));
}

async function confirmDispatch(executor: Executor): Promise<void> {
  if (!dispatchEnabled()) return;
  const pending = state.pending_choice;
  const conversation = state.conversation_id;
  if (!(isDshPanel ? dshConversationBound() : app) || choiceBusy || !pending || !conversation) return;
  const id = pending.dispatch_id;
  if (confirmingDispatches.has(id) || dispatchedChoices.has(id) || choiceChecks.has(id)) return;
  const speed = executor === 'codex' ? {codex_speed: choiceFastEnabled(pending) ? 'fast' : 'standard'} : {};
  const preference = choiceSpeedDraft?.dispatchId === id ? {conversation_speed: choiceSpeedDraft.fast ? 'fast' : 'standard'} : {};
  confirmingDispatches.set(id, executor);
  if (!hostConversation) viewedConversation = conversation;
  pinnedTarget = {dispatchId:id};
  pinResolved = false;
  stateEpoch++;
  choiceError = '';
  render();
  try {
    if (isDshPanel) {
      const edits = executor === 'claude' || executor === 'agy' ? undefined : pendingEdits(id, executor);
      const codexModel = edits?.model ?? pending.requested_codex_model;
      const dshModel = edits?.model ?? pending.requested_dsh_model;
      const dshSubagents = state.dsh_allow_subagents === false ? false
        : edits?.allow_subagents ?? pending.requested_dsh_allow_subagents ?? state.dsh_allow_subagents;
      const codexSpeed = choiceSpeedDraft?.dispatchId === id ? speed.codex_speed : pending.codex_speed;
      const fallback = tr("未收到派单回执，请重试");
      const {receipt} = await dispatchApi<{receipt?: {dispatch_id?: string}}>('/api/dispatch/confirm', fallback, {
        conversation_id: conversation, dispatch_id: id, prompt: pending.prompt,
        cwd: pending.cwd ?? state.catalog_cwd ?? '', mode: pending.mode ?? 'write',
        effort: edits?.effort ?? pending.effort ?? 'medium', executor,
        ...(executor === 'codex' && codexSpeed && {codex_speed: codexSpeed}),
        ...(executor === 'codex' && codexModel && {model: codexModel}),
        ...(executor === 'dsh' && dshModel && {dsh_model: dshModel}),
        ...(executor === 'dsh' && dshSubagents !== undefined && {dsh_allow_subagents: dshSubagents}),
      });
      if (!receipt || typeof receipt !== 'object' || (receipt.dispatch_id && receipt.dispatch_id !== id)) throw Error(fallback);
      dispatchedChoices.add(id);
      if (state.conversation_id === conversation && state.pending_choice?.dispatch_id === id) state.pending_choice = null;
      return;
    }
    const response = await app!.callServerTool({name:'confirm_monitor_dispatch', arguments:{
      dispatch_id:id, executor, conversation_id:conversation, ...speed, ...preference,
      ...(conversation === hostConversation && hostCatalogCwd ? {cwd:hostCatalogCwd} : {}),
    }});
    const data = response.structuredContent;
    if (response.isError || !isDashboardState(data) || data.conversation_id !== conversation
        || data.focus_dispatch_id !== id || data.pending_choice?.dispatch_id === id) {
      throw Error(String((data as {error?: string} | undefined)?.error || tr("未收到派单回执，请重试")));
    }
    // A poll can already have shown this task (and the user may have moved on).
    if (dispatchedChoices.has(id)) return;
    dispatchedChoices.add(id);
    if (state.conversation_id !== conversation) return;
    stateEpoch++;
    if (data.pending_choice) deferredDispatch = data.pending_choice.dispatch_id;
    applyIncoming(pinnedTarget?.dispatchId === id ? data : {...data, focus_dispatch_id:undefined, focus_session_id:undefined});
  } catch (error) {
    if (dispatchedChoices.has(id)) return;
    if (isDshPanel) {
      if (state.conversation_id === conversation) choiceError = error instanceof Error ? error.message : tr("未收到派单回执，请重试");
      if (pinnedTarget?.dispatchId === id) pinnedTarget = null;
      return;
    }
    // Keep the choice locked across reconnects until a fresh ledger snapshot arrives.
    choiceChecks.set(id, {conversation, focusOnStart:false, error:error instanceof Error ? error.message : String(error)});
    if (state.conversation_id !== conversation) return;
    stateEpoch++;
    void pollNow();
  } finally {
    confirmingDispatches.delete(id);
    if (state.conversation_id === conversation) render();
    if (isDshPanel) {
      stateEpoch++;
      lastFingerprint = '';
      void pollNow();
    }
  }
}

async function submitSetting(name: string, args: Record<string, unknown>): Promise<boolean> {
  if (!dispatchEnabled()) return false;
  if (demoMode) {
    switch (name) {
      case 'set_monitor_executor':
        state.route_executor = args.executor as Executor;
        break;
      case 'set_codex_dispatch_speed':
        state.next_codex_speed = args.speed as CodexSpeed;
        break;
      default:
        return false;
    }
    render();
    return true;
  }
  const defaults = name === 'save_new_chat_models';
  if (choiceBusy || (isDshPanel ? !(defaults ? dshModelDefaultsBound() : dshConversationBound())
    : !app || (defaults ? !state.new_chat_defaults : !state.conversation_id))) return false;
  const conversation = state.conversation_id;
  const epoch = ++stateEpoch;
  const request = ++settingRequest;
  const modelSetting = defaults || name === 'save_codex_model_settings' || name === 'save_dsh_model_settings'
    || name === 'save_agy_model_settings';
  if (name === 'set_monitor_executor') switchingRoute = {conversation, executor: args.executor as Executor};
  if (modelSetting) modelError = '';
  choiceBusy = true;
  choiceError = '';
  render();
  try {
    if (isDshPanel) {
      const actions: Record<string, string> = {
        set_monitor_executor: 'executor', set_codex_dispatch_speed: 'codex_speed',
        save_codex_model_settings: 'codex_model', save_dsh_model_settings: 'dsh_model',
        save_agy_model_settings: 'agy_model',
      };
      const action = defaults ? (args.executor === 'dsh' ? 'dsh_model' : 'codex_model') : actions[name];
      const fallback = tr("保存失败，请重试");
      if (!action) throw Error(fallback);
      const {allow_subagents, ...setting} = args;
      if (defaults) delete setting.executor;
      if (Object.keys(setting).length) {
        await dispatchApi('/api/dispatch/settings', fallback, {...setting, conversation_id: conversation || '', action});
      }
      if (action === 'dsh_model' && allow_subagents !== undefined) {
        if (!dispatchEnabled() || request !== settingRequest || conversation !== state.conversation_id) return false;
        await dispatchApi('/api/dispatch/settings', fallback, {
          conversation_id: conversation || '', action: 'dsh_allow_subagents', allow_subagents,
        });
      }
      return request === settingRequest && conversation === state.conversation_id;
    }
    const res = await app!.callServerTool({
      name, arguments: defaults ? args : { ...args, conversation_id: conversation, ...(conversation === hostConversation && hostCatalogCwd ? {cwd: hostCatalogCwd} : {}) },
    });
    if (request !== settingRequest || conversation !== state.conversation_id) return false;
    const data = defaults && res.structuredContent?.new_chat_defaults === true
      ? {...state, ...res.structuredContent} : res.structuredContent;
    if (res.isError || !isDashboardState(data)) {
      throw new Error(String((res.structuredContent as {error?: string} | undefined)?.error || tr("保存失败，请重试")));
    }
    if (epoch === stateEpoch) applyIncoming(data);
    return true;
  } catch (error) {
    if (epoch === stateEpoch || modelSetting && request === settingRequest && conversation === state.conversation_id) {
      const message = error instanceof Error ? error.message : tr("保存失败，请重试");
      if (modelSetting) modelError = message;
      else choiceError = message;
    }
    return false;
  } finally {
    if (request === settingRequest) {
      switchingRoute = undefined;
      choiceBusy = false;
      if (epoch !== stateEpoch || isDshPanel) lastFingerprint = '';
      render();
      if (isDshPanel) void pollNow();
    }
  }
}

function liveTimer(start: number): string {
  return `<span class="live-timer" data-start="${esc(start)}"></span>`;
}

function updateLiveTimers(): void {
  document.querySelectorAll<HTMLElement>('.live-timer').forEach(el => {
    const value = fmtDur((displayTime() - Number(el.dataset.start)) / 1000);
    if (el.textContent !== value) el.textContent = value;
  });
}

const taskStatuses = new Map([
  ['running', ['st-running', '运行中']], ['completed', ['st-done', '已完成']],
  ['failed', ['st-err', '已失败']], ['aborted', ['st-abort', '已中止']], ['unverified', ['st-muted', '状态待核实']],
]);
const cardContents = new WeakMap<HTMLElement, string>();

function questionKey(address: QuestionAddress): string {
  return JSON.stringify([address.conversation_id, address.dispatch_id, address.question_id]);
}

function waitingBadge(session: Session): string {
  const turn = session.turns.find(t => t.pending_questions?.length);
  return turn ? `<span class="question-badge">${tr("{0} 等你回复", executorLabel(turn.executor || session.executor))}</span>` : '';
}

function renderQuestionNotices(): void {
  if (!dispatchEnabled()) return;
  const bar = document.getElementById('question-notices');
  if (!bar) return;
  const notices = state.pending_questions || [];
  const html = notices.map(n => `<button type="button" data-sid="${esc(n.session_id)}" data-target-question="${esc(questionKey(n))}">
    <strong>${tr("{0} 等你回复", executorLabel(n.executor))}</strong> · ${esc(n.task_title)}<small>${esc(n.source === "codex_approval" && n.header ? tr(n.header) : n.header || n.question)}</small></button>`).join('');
  if (html !== noticeHtml) bar.innerHTML = noticeHtml = html;
  bar.hidden = !notices.length;
}
let noticeHtml = '';
let targetQuestion: string | undefined;

function revealQuestion(): void {
  if (!targetQuestion) return;
  const form = document.querySelector<HTMLFormElement>(`form[data-question="${CSS.escape(targetQuestion)}"]`);
  if (!form) return;
  if (!form.contains(document.activeElement)) form.focus({preventScroll:true});
  form.scrollIntoView({behavior:'instant', block:'center'});
  targetQuestion = undefined;
}

function canContinue(turn?: Turn): boolean {
  return turn?.can_continue === true && ['completed', 'aborted', 'failed'].includes(turn.status) && !turn.pending_questions?.length;
}

function questionDraft(address: QuestionAddress): QuestionDraft {
  const key = questionKey(address);
  let draft = questionDrafts.get(key);
  if (!draft) {
    const {conversation_id, dispatch_id, question_id} = address;
    draft = {address:{conversation_id, dispatch_id, question_id}, answers: [], replyId: '', sending: false, error: ''};
    questionDrafts.set(key, draft);
  }
  return draft;
}

function isDelivered(receipt?: QuestionReceipt): boolean {
  return receipt?.delivery_state === 'delivered';
}

function answerValues(answer?: Answer): string[] {
  const typed = answer?.text.trim();
  return [...(answer?.selected || []), ...(typed ? [typed] : [])];
}

function approvalQuestion(question: string, labelLines: number[] = []): string {
  return question.split('\n').map((line, index) => {
    if (!index) return tr(line);
    const separator = line.indexOf('：');
    if (!labelLines.includes(index) || separator < 0 || language !== 'en') return line;
    const label = line.slice(0, separator);
    return tr(label) === label ? line : tr(label) + ': ' + line.slice(separator + 1);
  }).join('\n');
}

function questionTitle(item: QuestionItem): string {
  return item.question || item.title || item.header || tr("问题");
}

function recordReceipt(receipt: QuestionReceipt): void {
  const draft = questionDraft(receipt);
  const previous = draft.receipt;
  // Older services send status-only receipts. Only reuse values for the same submission.
  if (!receipt.answer_items && draft.replyId === receipt.reply_id && draft.question) {
    receipt = {...receipt, answer_items:draft.question.questions.map((item, i) => ({
      question:questionTitle(item), values:answerValues(draft.answers[i]),
    })).filter(item => item.values.length)};
  }
  if (previous?.reply_id === receipt.reply_id) {
    if (previous.answer_items && (!receipt.answer_items || receipt.answer_items_truncated && !previous.answer_items_truncated)) {
      receipt = {...receipt, answer_items:previous.answer_items, answer_items_truncated:previous.answer_items_truncated};
    } else if (receipt.answer_items && (!previous.answer_items || previous.answer_items_truncated && !receipt.answer_items_truncated)) {
      // A focused snapshot can fill in a compacted receipt without changing its delivery state.
      previous.answer_items = receipt.answer_items;
      previous.answer_items_truncated = receipt.answer_items_truncated;
    }
  }
  if (previous && ((previous.updated_ms || 0) > (receipt.updated_ms || 0) ||
      previous.reply_id === receipt.reply_id && (isDelivered(previous) ||
      previous.delivery_state === 'failed' && receipt.delivery_state !== 'failed'))) return;
  draft.receipt = receipt;
  if (draft.replyId === receipt.reply_id) draft.error = '';
  if (isDelivered(receipt) || receipt.delivery_state === 'continued') {
    if (draft.replyId === receipt.reply_id && receipt.child_dispatch_id &&
        (!hostConversation || hostConversation === receipt.conversation_id)) {
      pinnedTarget = {dispatchId:receipt.child_dispatch_id};
      pinResolved = false;
      runningAtPinRelease = null;
    }
    draft.answers = [];
    draft.replyId = '';
    draft.error = '';
  }
}

function submittedQuestionCard(receipt: QuestionReceipt): string {
  const rows = (receipt.answer_items || []).map(item => `<div class="question-reply-item">
    <dt>${esc(item.question)}</dt>
    ${item.values.map(value => `<dd class="question-reply-value">${esc(value)}</dd>`).join('')}
  </div>`).join('');
  const failed = receipt.delivery_state === 'failed';
  const status = isDelivered(receipt) ? tr("已送达") : failed ? tr("送达失败") : receipt.delivery_state === 'continued' ? tr("已创建续跑，等待执行器接收…") : tr("已提交，等待执行器确认送达…");
  const author = receipt.origin === 'agent' ? tr("原对话的回复") : tr("我的回复");
  return `<section class="question-card question-reply" data-question="${esc(questionKey(receipt))}" aria-label="${author}">
    <div class="question-reply-heading"><strong>${author}</strong><small role="status">${status}</small></div>
    ${rows ? `<dl>${rows}</dl>` : ''}
    ${receipt.answer_items_truncated ? `<p class="question-reply-note">${tr("仅显示部分回复内容")}</p>` : ''}
    ${failed && receipt.error_message ? `<p role="alert">${esc(receipt.error_message)}</p>` : ''}
  </section>`;
}

function questionCards(turn: Turn, owned: boolean): string {
  for (const question of turn.pending_questions || []) {
    const address = {conversation_id:turn.conversation_id!, dispatch_id:turn.dispatch_id!, question_id:question.question_id};
    questionDraft(address).question = question;
  }
  const cards: string[] = [];
  for (const [key, draft] of questionDrafts) {
    if (draft.address.conversation_id !== turn.conversation_id || draft.address.dispatch_id !== turn.dispatch_id) continue;
    const q = draft.question;
    const open = turn.pending_questions?.some(p => p.question_id === draft.address.question_id);
    if (!open && !draft.receipt && !draft.error && !draft.sending && !draft.answers.length) continue;
    if (draft.receipt && (draft.receipt.delivery_state !== 'failed' || !open)) {
      cards.push(submittedQuestionCard(draft.receipt));
      continue;
    }
    if (!dispatchEnabled()) continue;
    const questions = (q?.questions || []).map((item, i) => {
      const approval = q?.source === 'codex_approval';
      const title = approval ? approvalQuestion(questionTitle(item), item.approval_label_lines) : questionTitle(item);
      const options = (item.options || []).map((option, j) => `<button type="button" class="question-option"
        data-choice="${j}" aria-pressed="false"><strong>${esc(approval ? tr(option.label) : option.label)}</strong>${option.description ? `<small>${esc(option.description)}</small>` : ''}</button>`).join('');
      return `<fieldset data-item="${i}"><legend>${item.header && item.header !== title ? `<small>${esc(approval ? tr(item.header) : item.header)}</small>` : ''}${esc(title)}</legend>
        <div class="question-options">${options}</div>
        <textarea rows="2" data-editor="${esc(key)}:${i}" aria-label="${tr("{0} · 自由输入", esc(title))}" placeholder="${q?.kind === 'approval' ? tr("可输入上方审批选项…") : tr("自由输入…")}"></textarea></fieldset>`;
    }).join('');
    cards.push(`<form class="reply-compose question-card" tabindex="-1" data-question="${esc(key)}"
      data-open="${!!open && owned}">${questions}
      ${open && q?.reply_route === 'continue_session' ? `<small class="question-route">${tr("本轮已结束，回复将在原会话继续。")}</small>` : ''}
      <div class="reply-actions"><small class="notification">${open ? (q?.notification_state === 'notified' ? tr("已提醒原对话") : tr("面板已提醒，等待原对话同步")) : ''}</small>
        <button type="submit">${tr("回复本次提问")}</button></div>
      <p role="alert" hidden></p></form>`);
  }
  const omitted = turn.omitted_question_replies || 0;
  return (omitted ? `<p class="question-reply-note">${tr("另有 {0} 条较早的回复", esc(omitted))}</p>` : '') + cards.join('');
}

function syncQuestion(form: HTMLFormElement): void {
  const draft = questionDrafts.get(form.dataset.question!)!;
  const receipt = draft.receipt;
  const closed = form.dataset.open !== 'true';
  const locked = closed || draft.sending;
  form.querySelectorAll<HTMLFieldSetElement>('fieldset').forEach((field, i) => {
    const answer = draft.answers[i];
    field.disabled = locked;
    field.querySelectorAll<HTMLButtonElement>('[data-choice]').forEach((option, j) => {
      const label = draft.question!.questions[i].options![j].label;
      option.setAttribute('aria-pressed', String(!!answer?.selected.includes(label)));
    });
    const input = field.querySelector('textarea');
    if (input && input.value !== (answer?.text || '')) input.value = answer?.text || '';
  });
  const submit = form.querySelector<HTMLButtonElement>('[type=submit]')!;
  submit.textContent = draft.sending ? tr("发送中…") : tr("回复本次提问");
  submit.disabled = locked || !draft.answers.some(a => a.selected.length || a.text.trim());
  const error = form.querySelector<HTMLElement>('[role=alert]')!;
  error.textContent = draft.error || receipt?.error_message || (receipt?.delivery_state === 'failed' ? tr("回答送达失败") :
    closed && !draft.sending ? tr("此问题已关闭或不属于当前对话") : '');
  error.hidden = !error.textContent;
}

function renderMultiTaskDeck(cohort: Session[], retainedMeters: Set<string>, now: number): void {
  const active = cohort.length >= 2;
  document.getElementById('chat-pane')?.classList.toggle('is-multitask', active);
  const deck = document.getElementById('multi-task-deck');
  const list = document.getElementById('multi-deck-list');
  const folded = deckFolded ?? cohort.every(s => s.status === 'completed' && !s.turns.some(t => t.pending_questions?.length));
  if (cohort.length < 4 || folded) deckExpanded = false;
  if (list) list.hidden = folded;
  document.getElementById('mt-heading')?.setAttribute('aria-expanded', String(!folded));
  if (deck) {
    deck.hidden = !active;
    deck.classList.toggle('is-deck-expanded', deckExpanded);
  }
  const expand = document.getElementById('mt-expand-btn');
  if (expand) {
    expand.hidden = folded || cohort.length < 4;
    expand.setAttribute('aria-expanded', String(deckExpanded));
    expand.textContent = deckExpanded ? tr("收起") : tr("展开全部");
  }
  if (!list) return;
  if (!active) {
    if (list.childElementCount) list.replaceChildren();
    return;
  }
  const summary = document.getElementById('multi-deck-summary');
  const counts = [...taskStatuses].flatMap(([status, [,label]]) => {
    const count = cohort.filter(s => s.status === status).length;
    return count ? [count + ' ' + tr(label)] : [];
  });
  if (cohort.length >= 3) counts.unshift(tr("共 {0} 笔", cohort.length));
  if (summary) summary.textContent = counts.join(' · ');

  const existing = new Map([...list.children].map(el => [(el as HTMLElement).dataset.sid, el as HTMLButtonElement]));
  cohort.forEach((s, index) => {
    const executor = taskExecutor(s);
    const peers = cohort.filter(other => other !== s && taskExecutor(other) === executor);
    const id = cardId(s);
    let width = id.length <= 8 ? id.length : 4;
    while (width < id.length && peers.some(other => cardId(other).slice(-width) === id.slice(-width))) width++;
    const chip = peers.length ? `<span class="mt-disambig" title="${esc(id)}">#${esc(id.slice(-width))}</span>` : '';
    const t = s.turns.at(-1);
    const [statusClass, label] = taskStatuses.get(s.status) || taskStatuses.get('unverified')!;
    const selected = s.session_id === selectedSid;
    const activity = latestTaskActivity(s);
    let status = tr(label);
    let progress = '';
    if (s.status === 'running') {
      status = `<span class="mt-dot"></span>${tr("运行中")}` + (t?.started_ms != null ? ' ' + liveTimer(t.started_ms) : '');
      const key = runningKey(s);
      const meter = observeRunningTurn(key, t, executor, state.sessions || [], now);
      retainedMeters.add(key);
      progress = '<span class="mt-progress">' + turnProgressRail(executor, key, meter) + '</span>';
    } else if (s.status === 'completed') status = (tr("✓ 已完成 ") + fmtDur(t?.duration_s)).trim();
    else if (s.status === 'failed') status = tr("✕ 执行失败");
    else if (s.status === 'aborted') status = tr("■ 已中止");
    const title = esc(taskTitle(s));
    const html = `<span class="mt-card-top"><span class="mt-exec">${executorIcon(executor, true)}${executorLabel(executor)}</span>${chip}<span class="mt-title" title="${title}">${title}</span>${waitingBadge(s) || `<span class="mt-status ${statusClass}">${status}</span>`}</span>
      <span class="mt-card-bottom"><span class="mt-activity${activity.waiting ? ' is-waiting' : ''}" title="${esc(activity.text)}">${esc(activity.text)}</span><span class="mt-view-tag">${selected ? tr("正在查看") : tr("查看日志")}</span></span>${progress}`;
    const previousKey = existing.has(s.session_id) ? s.session_id : s.dispatch_ids?.find(id => existing.has(id));
    const card = existing.get(previousKey) || document.createElement('button');
    existing.delete(previousKey);
    card.type = 'button';
    card.className = 'mt-card' + (selected ? ' is-selected' : '');
    card.dataset.sid = s.session_id;
    card.dataset.executor = executor;
    card.dataset.status = s.status;
    card.setAttribute('aria-pressed', String(selected));
    if (cardContents.get(card) !== html) {
      card.innerHTML = html;
      cardContents.set(card, html);
    }
    if (list.children[index] !== card) list.insertBefore(card, list.children[index] || null);
  });
  existing.forEach(card => card.remove());
}

function innerScrollers(feed: HTMLElement): Map<string, HTMLElement> {
  const nodes = new Map<string, HTMLElement>();
  for (const el of feed.querySelectorAll<HTMLElement>('.step-out, .diff-view, .prompt-full')) {
    if (el.closest('details:not([open])')) continue;
    const key = el.closest<HTMLElement>('details[data-key]')?.dataset.key;
    if (key) nodes.set(scrollKey(el, key), el);
  }
  return nodes;
}

const expandedTurnTexts = new Map<string, {text?: string; loading?: boolean; error?: boolean}>();

function turnTextKey(sessionId: string, turn: Turn, field: TextField): string {
  return JSON.stringify([sessionId, turn.turn_id, turn.dispatch_id, field, turn[`${field}_revision`]]);
}

function turnText(sessionId: string, turn: Turn, field: TextField) {
  const revision = turn[`${field}_revision`];
  if (!revision) return {text:turn[field], button:''};
  const key = turnTextKey(sessionId, turn, field);
  const saved = expandedTurnTexts.get(key);
  if (saved?.text !== undefined) return {text:saved.text, button:''};
  const name = field === 'prompt' ? tr("派单内容") : tr("答复");
  const label = saved?.loading ? tr("正在加载完整") + name + '…' : saved?.error ? tr("加载失败，点击重试") : tr("仅显示部分内容 · 查看完整") + name;
  const button = `<button type="button" class="older-events" data-text-field="${field}" data-turn="${esc(turn.turn_id)}"${saved?.loading ? ' disabled' : ''}>${label}</button>`;
  return {text:turn[field], button};
}

let previousMenusKey = "";
const detailBodies = new Map<string, () => string>();
const hydratedBodies = new WeakMap<HTMLElement, () => string>();
function lazyDetail(key: string, body: () => string, open: boolean, placeholder: string): string {
  detailBodies.set(key, body);
  return open ? body() : placeholder;
}

function scrollKey(el: HTMLElement, key: string): string {
  const kind = ['step-out', 'diff-view', 'prompt-full'].find(cls => el.classList.contains(cls));
  return JSON.stringify([key, kind]);
}

function openDetail(detail: HTMLDetailsElement) {
  const placeholder = detail.querySelector<HTMLElement>(':scope > [data-lazy-body], :scope > .command-output > div > [data-lazy-body]');
  const key = detail.dataset.key || '';
  const body = detailBodies.get(key);
  if (placeholder && body && hydratedBodies.get(placeholder) !== body) {
    hydratedBodies.set(placeholder, body);
    const template = document.createElement('template');
    template.innerHTML = body();
    const content = template.content.firstElementChild!;
    placeholder.className = content.className;
    placeholder.replaceChildren(...content.childNodes);
    const position = selectedSid && taskLogDetails.get(selectedSid)?.inner.get(scrollKey(placeholder, key));
    if (position) requestAnimationFrame(() => {
      if (placeholder.isConnected && detail.open) placeholder.scrollTop = position;
    });
  }
}

function render(focusedTurn?: Turn, cohort = computeMultiTaskCohort(state.sessions || []), migrated = false): void {
  if (document.hidden || document.documentElement?.dataset?.panelSuspended === 'true') return;
  detailBodies.clear();
  updateQuota();
  const scroller = document.getElementById('chat-scroll');
  const prevScrollTop = scroller?.scrollTop ?? 0;
  const wasNearBottom = !scroller || (scroller.scrollHeight ?? 0) - (scroller.clientHeight ?? 0) - prevScrollTop <= 48;
  captureExpanded();
  const sessions = state.sessions || [];
  renderQuestionNotices();
  const list = sessions.filter(matchesSearch);
  const pinned = findPinnedSession(sessions);
  const running = list.find((s) => s.status === 'running' && (!state.conversation_id || !s.conversation_id || s.conversation_id === state.conversation_id) && !runningAtPinRelease?.has(runningKey(s)));
  const nextRunningKey = running ? runningKey(running) : '';

  if (pinned && matchesSearch(pinned)) {
    selectedSid = pinned.session_id;
  } else if (autoFollow && !pinnedTarget && !focusedTurn) {
    const current = list.find(s => s.session_id === selectedSid);
    const inspectingLive = current && !current.conversation_id &&
      (current.status === 'running' || (cohort.length >= 2 && cohort.includes(current)));
    if (!state.conversation_id && running && nextRunningKey !== lastRunningJumpKey && (!inspectingLive || runningAtPinRelease)
        && !document.activeElement?.closest('.reply-compose, .question-card')) {
      runningAtPinRelease = null;
      lastRunningJumpKey = nextRunningKey;
      selectedSid = running.session_id;
    } else if (!selectedSid || !list.some((s) => s.session_id === selectedSid)) {
      selectedSid = (running || list[0])?.session_id ?? null;
    }
  } else if (!selectedSid || !list.some((s) => s.session_id === selectedSid)) {
    selectedSid = list[0]?.session_id ?? null;
  }

  // Group sessions by project directory (most recently active project first)
  type ProjectGroup = { key: string; name: string; root: string; hasRunning: boolean; sessions: Session[]; hidden?: boolean };
  const groups: ProjectGroup[] = [];
  const groupMap = new Map<string, ProjectGroup>();
  const historyIds = state.history_session_ids ? new Set(state.history_session_ids) : null;
  for (const s of list) {
    if (historyIds && !historyIds.has(s.session_id)) continue;
    const gKey = s.project_key || s.cwd || s.project || 'unknown';
    let g = groupMap.get(gKey);
    if (!g) {
      g = { key: gKey, name: s.project || tr("未命名项目"), root: s.project_root || s.cwd, hasRunning: false, sessions: [] };
      groupMap.set(gKey, g);
      groups.push(g);
    }
    if (s.status === 'running') g.hasRunning = true;
    g.sessions.push(s);
  }
  const hiddenProjects = typeof isWebMode !== 'undefined' && isWebMode ? (state.hidden_projects || []) : [];
  const hiddenGroups: ProjectGroup[] = showHiddenProjects
    ? hiddenProjects.filter(h => !groupMap.has(h.key)).map(h => ({
        key: h.key, name: h.name || tr("未命名项目"), root: h.root || '', hasRunning: false, sessions: [], hidden: true,
      }))
    : [];
  const displayGroups = [...groups, ...hiddenGroups];
  const projectActionButton = (g: ProjectGroup) => typeof isWebMode === 'undefined' || !isWebMode ? '' : g.hidden
    ? `<button type="button" class="proj-action" data-project-restore="${esc(g.key)}" data-project-name="${esc(g.name)}" data-project-root="${esc(g.root)}" aria-label="${tr("恢复项目")}" title="${tr("恢复项目")}">${tr("恢复")}</button>`
    : `<button type="button" class="proj-action" data-project-hide="${esc(g.key)}" data-project-name="${esc(g.name)}" data-project-root="${esc(g.root)}" aria-label="${tr("隐藏项目")}" title="${tr("隐藏项目")}">${projectHideIcon}</button>`;
  const governanceRow = hiddenProjects.length || showHiddenProjects
    ? `<div class="project-governance"><button type="button" data-show-hidden aria-pressed="${showHiddenProjects}">${showHiddenProjects ? tr("隐藏已隐藏项目") : tr("显示已隐藏项目")}${hiddenProjects.length ? tr("（{0}）", hiddenProjects.length) : ''}</button></div>`
    : '';

  // Sidebar rows depend on task metadata. A new log event alone does not
  // invalidate either layout or the duplicate-title/time disambiguation.
  const picker = document.getElementById('task-picker') as HTMLDetailsElement | null;
  const sideEl = document.getElementById('side-list');
  const menusKey = (picker || sideEl) && JSON.stringify([language, new Date().toDateString(), selectedSid, state.history_session_ids,
    conversationGovernanceEnabled(), showHiddenProjects, hiddenProjects.map(h => [h.key, h.name, h.root]), [...userToggledGroups],
    list.map(s => [s.session_id, s.project_key, s.project, s.project_root, s.cwd,
      s.executor, s.direction, s.status, taskTitle(s), s.turns.length, s.turns[0]?.started_ms,
      s.turns.length ? turnModel(s.turns[s.turns.length - 1]) : s.model, !!s.dispatch_ids?.length, waitingBadge(s)]),
    list.length === sessions.length ? [] : sessions.map(s => [s.session_id, s.project_key || s.cwd || s.project, taskTitle(s), s.turns[0]?.started_ms])]);
  const menusChanged = !!menusKey && menusKey !== previousMenusKey;
  if (menusKey) previousMenusKey = menusKey;
  const groupOpen = (g: ProjectGroup, index: number) => g.hidden || (userToggledGroups.get('proj:' + g.key)
    ?? (g.hasRunning || index === 0 || g.sessions.some(s => s.session_id === selectedSid)));
  if (menusChanged && picker) {
    const active = list.find(s => s.session_id === selectedSid);
    const avatar = (s: Session) => executorIcon(s.executor, true);
    const trigger = document.getElementById('task-trigger')!;
    trigger.innerHTML = active ? `${avatar(active)}<span class="task-trigger-title">${esc(taskTitle(active))}</span>${waitingBadge(active) || `<span class="task-count">${tr("{0}轮", active.turns.length)}</span>`}`
      : `<span class="task-trigger-title">${tr("暂无历史任务")}</span>`;
    const menu = document.getElementById('task-options')!;
    const html = displayGroups.map((g, i) => `<details class="task-section${g.hidden ? ' is-hidden-project' : ''}" data-key="proj:${esc(g.key)}" ${groupOpen(g, i) ? 'open' : ''}>
      <summary class="task-group" aria-label="${esc(g.name)}" title="${esc(g.root)}">${PROJECT_ICONS}<span class="proj-name">${esc(g.name)}</span><span class="proj-count">${g.sessions.length}</span>${projectActionButton(g)}</summary>
      ${g.sessions.map(s => conversationRow(s, 'task-options', `<button type="button" class="task-option" data-sid="${esc(s.session_id)}" aria-current="${s.session_id === selectedSid}" title="${esc(taskTitle(s))}">
        <span class="task-avatar">${avatar(s)}</span><span class="task-copy"><span class="task-title">${esc(taskTitle(s))}</span>
        <small>${waitingBadge(s) || sessionMeta(s)}</small></span>
        <span class="task-tick" aria-hidden="true">${s.session_id === selectedSid ? '✓' : ''}</span></button>`)).join('')}</details>`).join('') + governanceRow;
    if (html !== compactListHtml) {
      const previous = document.activeElement as HTMLElement | null;
      const focused = previous?.closest<HTMLButtonElement>('.task-option')?.dataset.sid;
      const folder = previous?.closest('.task-group')?.parentElement?.dataset.key;
      menu.innerHTML = html || `<div class="empty-side">${tr("暂无历史任务")}</div>`;
      compactListHtml = html;
      if (picker.open && (focused || folder)) {
        const target = [...menu.querySelectorAll<HTMLElement>('.task-option,.task-group')].find(el =>
          focused ? el.dataset.sid === focused : el.parentElement?.dataset.key === folder);
        target?.focus({preventScroll:true});
      }
    }
  }

  // Wide sidebar: collapsible project groups
  if (menusChanged && sideEl) {
    const sideHtml = displayGroups.length
      ? displayGroups
          .map((g, gi) => {
            const dKey = `proj:${g.key}`;
            const isOpen = groupOpen(g, gi);
            const itemsHtml = g.sessions
              .map((s) => {
                const firstPrompt = taskTitle(s);
                const dirIcons = s.direction === 'local_codex' ? `<span class="dir-icons" title="${tr("独立 Codex")}">` + MINI_OPENAI_SVG + '</span>' : `<span class="dir-icons" title="Antigravity → ${executorLabel(s.executor)}">${MINI_GEMINI_SVG}${MINI_ARROW_SVG}${executorIcon(s.executor, true)}</span>`;
                return conversationRow(s, 'side-list', `
                  <button class="side-item ${s.session_id === selectedSid ? 'active' : ''}" data-executor="${s.executor || 'codex'}" data-sid="${esc(s.session_id)}">
                    <div class="side-item-head">
                      <span class="side-title">${esc(firstPrompt)}</span>
                      <span class="status-dot ${s.status === 'completed' ? 'done' : esc(s.status)}"></span>
                    </div>
                    <div class="side-meta">${dirIcons}<span class="side-meta-txt">${waitingBadge(s) || sessionMeta(s)}</span></div>
                  </button>`);
              })
              .join('');

            return `
              <details class="proj-group${g.hidden ? ' is-hidden-project' : ''}" data-key="${esc(dKey)}" ${isOpen ? 'open' : ''}>
                <summary class="proj-head" title="${esc(g.root)}">
                  ${PROJECT_ICONS}
                  <span class="proj-name">${esc(g.name)}</span>
                  ${g.hasRunning ? '<span class="status-dot running"></span>' : ''}
                  <span class="proj-count">${g.sessions.length}</span>
                  ${projectActionButton(g)}
                </summary>
                <div class="proj-items">${itemsHtml}</div>
              </details>`;
          })
          .join('') + governanceRow
      : governanceRow || `<div class="empty-side">${tr(!dispatchEnabled() ? "暂无本机会话" : "暂无历史派单")}</div>`;

    if (sideHtml !== wideListHtml) {
      const previous = document.activeElement as HTMLElement | null;
      const folder = previous?.closest('.proj-head')?.parentElement?.dataset.key;
      const task = previous?.closest<HTMLElement>('.side-item')?.dataset.sid;
      sideEl.innerHTML = sideHtml;
      wideListHtml = sideHtml;
      sideEl.querySelectorAll<HTMLButtonElement>('.side-item').forEach((btn) => {
        btn.onclick = () => selectSession(btn.dataset.sid || null);
      });
      if (folder || task) {
        [...sideEl.querySelectorAll<HTMLElement>('.proj-head,.side-item')].find(el =>
          task ? el.dataset.sid === task : el.parentElement?.dataset.key === folder)?.focus({preventScroll:true});
      }
    }
  }

  refreshConversationMenu?.();
  const sess = list.find((s) => s.session_id === selectedSid);
  const feedEl = document.getElementById('chat-feed');
  const metaEl = document.getElementById('thread-meta');
  if (!feedEl) return;
  const previousSid = lastRenderedSid;
  const captureInner = () => {
    const saved = new Map(previousSid ? taskLogDetails.get(previousSid)?.inner : []);
    for (const [key, el] of innerScrollers(feedEl)) saved.set(key, el.scrollTop);
    return saved;
  };
  if (sess?.history_preview) {
    renderContext();
    // Selection triggers an immediate full read. Never render a partial log as complete.
    if (lastRenderedSid !== sess.session_id) {
      if (scroller && lastRenderedSid) taskScrollPositions.set(lastRenderedSid, prevScrollTop);
      if (lastRenderedSid && feedEl.ownerDocument) {
        const open = [...feedEl.querySelectorAll<HTMLElement>('details[open][data-key]')].map(el => el.dataset.key!);
        taskLogDetails.set(lastRenderedSid, {open, inner:captureInner()});
      }
      lastRoundMarkup = [];
      lastRenderedSid = null;
      feedEl.textContent = tr("正在加载执行记录…");
      if (metaEl) {
        metaEl.setAttribute('aria-busy', 'true');
        metaEl.innerHTML = `
          <div class="thread-title-group" title="${esc(sess.cwd)}">
            <div class="thread-title-row"><span class="thread-name">${esc(sess.project)}</span></div>
            <div class="thread-sub" role="status"><span class="who">${executorIcon(sess.executor, true)}${esc(executorLabel(sess.executor))}</span>
              <span class="info"><span>${tr("正在加载执行记录…")}</span></span></div>
          </div>`;
      }
    }
    return;
  }
  const sameTask = !!sess && sess.session_id === previousSid;
  if (!sameTask) expandedTurnTexts.clear();
  if (!sameTask && previousSid) {
    if (scroller) taskScrollPositions.set(previousSid, prevScrollTop);
    const open = [...feedEl.querySelectorAll<HTMLElement>('details[open][data-key]')].map(el => el.dataset.key!);
    taskLogDetails.set(previousSid, {open, inner:captureInner()});
  }
  const returning = !sameTask && sess ? taskLogDetails.get(sess.session_id) : undefined;
  returning?.open.forEach(key => expandedKeys.add(key));
  const deck = document.getElementById('multi-task-deck');
  const deckToggling = deck && deck.hidden === (cohort.length >= 2);
  const innerBeforeDeck = sameTask && deckToggling ? captureInner() : null;
  const retainedMeters = new Set<string>();
  const now = displayTime();
  renderMultiTaskDeck(cohort, retainedMeters, now);

  const currentFollowup = !dispatchEnabled() ? null : document.getElementById('followup-current');
  if (!sess) {
    renderContext();
    if (currentFollowup) currentFollowup.textContent = followupLabel(state.pending_choice?.followup_mode ?? (demoMode ? state.followup_mode : undefined));
    for (const key of turnMeters.keys()) if (!retainedMeters.has(key)) turnMeters.delete(key);
    lastRenderedSid = null;
    lastRoundMarkup = [];
    lastSessionTurnKey = '';
    if (typeof syncRailVisibility === 'function') syncRailVisibility();
    paintRunningMeters();
    updateLiveTimers();
    syncRouteUi();
    if (metaEl) metaEl.innerHTML = '';
    feedEl.innerHTML = `
      <div class="empty-chat">
        <div class="empty-emblem">✦</div>
        <div class="empty-title">${tr(!dispatchEnabled() ? "暂无本机会话" : "暂无执行记录")}</div>
        <div class="empty-sub">${tr(!dispatchEnabled() ? "本机 Codex 保存会话后，会显示在这里。" : "任务启动后，这里会显示执行过程和回复。")}</div>
      </div>`;
    return;
  }

  const latest = sess.turns[sess.turns.length - 1];
  const dispatchId = pinnedTarget?.dispatchId;
  const activeTurn = focusedTurn || (pinned === sess ? findPinnedTurn(sess, dispatchId) : undefined) || latest;
  if (currentFollowup) currentFollowup.textContent = followupLabel(activeTurn?.followup_mode ?? sess.followup_mode);
  const activeExecutor = activeTurn?.executor || sess.executor || 'codex';
  syncRouteUi(activeExecutor, activeTurn?.status || sess.status, cohort.length >= 2);
  renderContext(activeTurn, activeExecutor);
  const tok = activeTurn?.tokens;

  if (metaEl) {
    metaEl.removeAttribute('aria-busy');
    metaEl.setAttribute?.('data-executor', activeExecutor);
    const dirLabel = sess.direction === 'local_codex' ? tr("独立 Codex") : executorLabel(activeExecutor);
    const subBits = [
      activeTurn ? turnModel(activeTurn) : sess.model,
      activeTurn?.effort,
      tr("{0} 轮", sess.turns.length),
    ];
    if (tok && typeof tok.total === 'number') subBits.push(usageSummary(tok));
    else if (sess.tokens_used > 0) subBits.push(tr("会话累计 ") + fmtCompactTok(sess.tokens_used) + ' tokens');
    metaEl.innerHTML = `
      <div class="thread-title-group" title="${esc(sess.cwd)}">
        <div class="thread-title-row">
          <span class="thread-name">${esc(sess.project)}</span>
          ${waitingBadge(sess) || (sess.status === 'running' ? `<span class="header-run-dot" title="${tr("执行中")}"></span>` : '')}
        </div>
        <div class="thread-sub"><span class="who">${executorIcon(activeExecutor, true)}${esc(dirLabel)}</span><span class="info">${subBits.filter(Boolean).map(bit => `<span>${esc(bit!)}</span>`).join('')}</span></div>
      </div>`;
  }

  let holdingActive = false;
  let revealIndex = -1;
  const blocks = sess.turns
    .map((received, idx) => {
      const tKey = received.dispatch_id ? `dispatch:${received.dispatch_id}` : `${sess.session_id}:${received.turn_id}`;
      const executor = received.executor || sess.executor || 'codex';
      let meter = turnMeters.get(tKey);
      if (received.status === 'running') {
        if (!retainedMeters.has(tKey)) meter = observeRunningTurn(tKey, received, executor, sessions, now);
      } else if (meter && received.status === 'completed') {
        const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        if (meter.finishAt == null && !reduced) {
          meter.finishAt = Date.now();
          const finishingMeter = meter;
          window.setTimeout(() => {
            if (turnMeters.get(tKey) === finishingMeter) render();
          }, finishDuration);
        }
        if (reduced || (meter.finishAt != null && Date.now() - meter.finishAt >= finishDuration)) {
          meter = undefined;
          if (received === activeTurn) revealIndex = idx;
        }
      } else {
        meter = undefined;
      }
      if (meter) retainedMeters.add(tKey);
      const finishAt = meter?.finishAt;
      const finishing = finishAt != null;
      if (finishing && received === activeTurn) holdingActive = true;
      // Keep the live drawer and its scroll geometry on screen until the full-width glow has played.
      const t = meter?.turn ?? received;
      const isRun = t.status === 'running';

      // Fixed speaker positions: Codex is ALWAYS on the LEFT, Antigravity is ALWAYS on the RIGHT
      const standalone = (t.direction || sess.direction) === 'local_codex';
      const panelReply = received.origin === 'panel';
      const dispatcherName = standalone ? tr("本机用户") : 'Antigravity';
      const dispatcherAvatar = standalone ? '⌘' : GEMINI_SVG;
      const dispatcherAvatarCls = 'avatar-ag';
      const dispatcherOnLeft = false;

      const executorName = executorLabel(executor);
      let inheritedModel = t.dispatcher_model;
      let inheritedEffort = t.dispatcher_effort;
      if (panelReply && (!inheritedModel || !inheritedEffort)) {
        for (let j = idx - 1; j >= 0; j--) {
          const prev = sess.turns[j];
          if (!inheritedModel && prev?.dispatcher_model) inheritedModel = prev.dispatcher_model;
          if (!inheritedEffort && prev?.dispatcher_effort) inheritedEffort = prev.dispatcher_effort;
          if (inheritedModel && inheritedEffort) break;
        }
      }
      const dispatcherLabel = standalone
        ? ''
        : panelReply
          ? (inheritedModel || inheritedEffort ? runLabel(inheritedModel, inheritedEffort, t.status) : '')
          : runLabel(t.dispatcher_model, t.dispatcher_effort, t.status);
      const execLabel = runLabel(turnModel(t), t.effort, t.status, executor === 'codex' && ['priority', 'fast'].includes(t.service_tier || ''));
      const executorAvatar = executorIcon(executor);
      const executorAvatarCls = 'avatar-cx';
      const executorOnRight = false;

      // --- 1. Dispatcher bubble (left if Codex, right if Antigravity) ---
      const prompt = turnText(sess.session_id, t, 'prompt');
      const reply = turnText(sess.session_id, t, 'final_message');
      const promptLines = (prompt.text || '').trim().split('\n');
      const isLongPrompt = promptLines.length > 7 || (prompt.text || '').length > 420;
      const previewLines = promptLines.slice(0, 6).join('\n');
      const previewText = previewLines.length > 420 ? previewLines.slice(0, 420).replace(/[\uD800-\uDBFF]$/, '') + '…' : previewLines;
      const pKey = `${tKey}:fullprompt`;
      const promptOpen = expandedKeys.has(pKey);

      const method = followupLabel(t.followup_mode);
      const followupTag = method ? `<span class="followup-method">${esc(method)}</span>` : '';
      const dispatchSpeaker = dispatcherOnLeft
        ? `<div class="speaker-line">
             <span class="avatar ${dispatcherAvatarCls}" title="${dispatcherName}">${dispatcherAvatar}</span>
             <span class="speaker-name">${dispatcherName}</span>
             ${dispatcherLabel}
             <span class="round-tag">${tr("第 {0} 轮{1}", idx + 1, standalone ? tr("本机任务") : tr("派单"))}</span>
             ${followupTag}<span class="speaker-time">${esc(fmtClock(t.started_fmt))}</span>
           </div>`
        : `<div class="speaker-line right">
             ${dispatcherLabel}
             <span class="speaker-time">${esc(fmtClock(t.started_fmt))}</span>
             ${followupTag}<span class="round-tag">${tr("第 {0} 轮{1}", idx + 1, standalone ? tr("本机任务") : tr("派单"))}</span>
             <span class="speaker-name">${dispatcherName}</span>
             <span class="avatar ${dispatcherAvatarCls}" title="${dispatcherName}">${dispatcherAvatar}</span>
           </div>`;

      const agBubble = `
        <div class="msg-row ${dispatcherOnLeft ? 'from-left' : 'from-right'}">
          <div class="msg-col ${dispatcherOnLeft ? 'left-dispatch-col' : 'ag-col'}">
            ${dispatchSpeaker}
            <div class="bubble-dispatch ${dispatcherOnLeft ? 'bubble-left' : 'bubble-right'}">
              ${
                isLongPrompt
                  ? `<div class="rich-body">${formatRichText(previewText)}</div>
                     <details class="more-prompt" data-key="${esc(pKey)}" ${promptOpen ? 'open' : ''}>
                       <summary>${promptOpen ? tr("收起派单内容") : tr("展开{0}派单内容（共 {1} 行）", prompt.button ? tr("已载入的") : tr("完整"), promptLines.length)}</summary>
                       <pre class="prompt-full">${esc(prompt.text)}</pre>
                     </details>`
                  : `<div class="rich-body">${formatRichText(prompt.text || (prompt.button ? '' : tr("(等待指令)")))}</div>`
              }${prompt.button}
            </div>
          </div>
        </div>`;

      // --- 2. Codex (left-side Claude-style editorial response + collapsible execution drawer) ---
      const traceKey = `${tKey}:trace`;
      // Default open while running, cleanly collapsed when completed (unless user explicitly toggled)
      const traceOpen = userToggledTraces.has(traceKey) ? Boolean(userToggledTraces.get(traceKey)) : isRun || t.status === 'failed';

      const durHtml =
        finishing ? fmtDur(received.duration_s) : isRun && t.started_ms != null
          ? liveTimer(t.started_ms)
          : fmtDur(t.duration_s);

      // Deduplicate touched files client-side as well (preserve 'add' over subsequent 'update')
      const dedupFiles: FileSummary[] = [];
      for (const f of t.files || []) {
        const prev = dedupFiles.find((x) => x.path === f.path && x.move_path === f.move_path);
        if (!prev) dedupFiles.push({ ...f });
        else if (f.kind === 'delete') prev.kind = 'delete';
        else if (prev.kind !== 'add') prev.kind = f.kind;
      }

      const terminalBadge = t.status === 'failed'
        ? `<span class="step-pill st-err">${tr("执行失败")}</span>`
        : t.status === 'aborted'
          ? `<span class="step-pill st-run">${tr("已中止")}</span>`
          : t.status === 'unverified' ? `<span class="step-pill">${tr("旧任务 · 状态待核实")}</span>` : '';
      const waitingCall = t.events.some((ev) => ev.kind === 'command' && ev.phase === 'waiting');
      const waitingFirst = executor === 'dsh' && !t.events.length && !t.last_event_ms;
      const progress = finishing ? tr("执行完成") : waitingFirst ? tr("已派出，等待执行记录") : waitingCall ? tr("等待命令结果") : tr("正在执行");
      const summaryBits = [terminalBadge || (isRun ? progress : tr("已完成执行"))];
      const lastUpdate = t.last_event_ms || t.started_ms;
      const quiet = isRun && !finishing && executor === 'dsh' && lastUpdate
        ? `<span class="quiet-time" data-since="${lastUpdate}" data-first="${!!waitingFirst}"></span>` : '';
      if (t.cmd_count > 0) summaryBits.push(tr("{0} 条命令", t.cmd_count));
      if (dedupFiles.length > 0) summaryBits.push(tr("{0} 个文件", dedupFiles.length));
      if (!isRun && durHtml) summaryBits.push(durHtml);
      const turnRail = isRun || t.status === 'completed' ? turnProgressRail(executor, tKey, meter) : '';
      const eventKey = JSON.stringify([sess.session_id, t.turn_id]);
      const page = earlierEvents.get(eventKey);
      const offset = t.omitted_events || 0;
      const contiguous = !!page && page.start < offset && page.end >= offset;
      const before = contiguous ? page.start : offset;
      const displayed = contiguous ? [...page.events.slice(0, offset - page.start), ...t.events] : t.events;
      const hasSteps = isRun || displayed.length > 0 || before > 0;
      const summaryTag = hasSteps ? 'summary' : 'div';
      const traceSummary = `<${summaryTag} class="trace-summary"${t.status === 'completed' ? ' data-complete' : ''}${turnRail ? ` data-progress-key="${esc(tKey)}:task-progress"` : ''}>
          <span class="trace-icon">${finishing ? '✓' : isRun ? '<span class="spinner"></span>' : '✦'}</span>
          <span class="trace-label">${summaryBits.join(' · ')}${quiet}</span>
          ${isRun && durHtml ? `<span class="turn-time">${durHtml}</span>` : ''}
          ${turnRail}${t.status === 'completed' ? `<svg class="success-tick" viewBox="0 0 16 16" aria-label="${tr("已完成")}"><path d="m3 8.5 3 3 7-8" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>` : ''}${hasSteps ? '<span class="trace-chevron">▾</span>' : ''}
        </${summaryTag}>`;

      const stepsHtml = displayed
        .map((ev, eIdx) => {
          const eKey = ev.kind === 'command' && ev.call_id ? `${tKey}:call:${ev.call_id}` : `${tKey}:ev:${before + eIdx}`;
          if (ev.kind === 'commentary') {
            const steerMatch = ev.text.match(/^(?:插队指令已送达：|Steer delivered:\s*)/);
            if (steerMatch) {
              return `
                <div class="step step-note step-steer">
                  <span class="steer-badge">${tr("插队已送达")}</span>
                  <div class="step-text">${formatRichText(ev.text.slice(steerMatch[0].length))}</div>
                </div>`;
            }
            return `
              <div class="step step-note">
                <span class="step-icon">💭</span>
                <div class="step-text">${formatRichText(ev.text)}</div>
              </div>`;
          }
          if (ev.kind === 'command') {
            const missingResult = ev.phase === 'waiting' || (!ev.phase && ev.exit_code == null);
            const pending = received.status === 'running' && missingResult;
            const failed = commandFailed(ev);
            const stCls = pending ? 'st-run' : failed ? 'st-err' : ev.exit_code === 0 ? 'st-ok' : '';
            const stText = pending ? (ev.call_id ? tr("等待结果") : tr("运行中")) : ev.phase === 'interrupted' || missingResult ? tr("未收到结果")
              : failed ? (ev.exit_code != null ? tr("退出 {0}", ev.exit_code) : tr("调用失败")) : ev.exit_code === 0 ? tr("通过") : tr("已返回");
            const open = ev.call_id ? (commandExpansion.get(eKey) ?? pending) : expandedKeys.has(eKey);
            const time = pending && ev.started_ms != null ? ' ' + liveTimer(ev.started_ms)
              : ev.duration_s != null ? ' · ' + fmtDur(ev.duration_s) : '';
            let commandProgress = '';
            if (ev.is_shell !== false && !failed && ev.phase !== 'interrupted') {
              if (pending && isRun) {
                commandProgress = commandProgressRail(true, ev.started_ms);
              } else if (ev.phase === 'returned' || ev.exit_code === 0) {
                commandProgress = commandProgressRail(false);
              }
            }
            return `
              <div class="step">
                <details class="step-box" data-key="${esc(eKey)}" ${ev.call_id ? 'data-call="1"' : ''} ${open ? 'open' : ''}>
                  <summary>
                    <span class="step-icon mono">$</span>
                    <span class="cmd-preview">${ev.call_id ? tr("已调用 ") : ''}${highlightCommand(ev)}</span>
                    <span class="step-pill ${stCls}">${stText}${time}</span>
                  </summary>
                  ${commandProgress}
                  ${pending && !ev.output ? '' : `<div class="command-output"><div>${lazyDetail(eKey, () => renderCommandOutput(ev, ev.output || tr("(无终端输出)")), open && traceOpen, '<pre class="step-out" data-lazy-body></pre>')}</div></div>`}
                </details>
              </div>`;
          }
          if (ev.kind === 'file_change') {
            return (ev.changes || [])
              .map((ch, cIdx) => {
                const cKey = `${eKey}:f:${cIdx}`;
                const type = fileKinds.get(ch.kind) || updatedFile;
                const missingDiff = ch.kind === 'write' ? tr("DSH 未提供原文件状态，无法区分新建或覆盖。") : tr("本次工具记录未附逐行差异。");
                return `
                  <div class="step">
                    <details class="step-box" data-key="${esc(cKey)}" ${expandedKeys.has(cKey) ? 'open' : ''}>
                      <summary>
                        <span class="file-kind ${type.css}">${tr(type.label)}</span>
                        <span class="file-name" ${ch.move_path ? 'data-move' : ''}>${esc(filePathLabel(ch, sess.cwd))}</span>
                        <span class="diff-hint">${ch.diff ? tr("查看变更 ▾") : (ch.kind === 'write' || ch.move_path) ? tr("查看记录 ▾") : tr("文件已更新")}</span>
                      </summary>
                      ${ch.diff ? lazyDetail(cKey, () => `<pre class="diff-view"><code>${diffRows(ch.diff, ch.move_path || ch.path)}</code></pre>`, traceOpen && expandedKeys.has(cKey), '<pre class="diff-view" data-lazy-body></pre>') : `<div class="diff-view">${missingDiff}</div>`}
                    </details>
                  </div>`;
              })
              .join('');
          }
          return '';
        })
        .join('');

      const fileChipsHtml =
        dedupFiles.length > 0
          ? `<div class="touched-row">
              ${dedupFiles
                .map((f) => {
                  const type = fileKinds.get(f.kind) || updatedFile;
                  return `<span class="touched-chip" ${f.move_path ? 'data-move' : ''}><span class="chip-mark ${type.css}">${tr(type.mark)}</span><span>${esc(filePathLabel(f, sess.cwd))}</span></span>`;
                })
                .join('')}
            </div>`
          : '';

      const latestCommentary = [...(t.events || [])].reverse().find((e) => e.kind === 'commentary') as
        | { kind: 'commentary'; text: string }
        | undefined;

      const execSpeaker = executorOnRight
        ? `<div class="speaker-line right">
             ${isRun ? `<span class="live-chip">${finishing ? tr("✓ 已完成") : `<span class="pulse-dot"></span>${tr("执行中")}`}</span>` : ''}
             ${execLabel}
             <span class="speaker-name">${executorName}</span>
             <span class="avatar ${executorAvatarCls}" title="${executorName}">${executorAvatar}</span>
           </div>`
        : `<div class="speaker-line">
             <span class="avatar ${executorAvatarCls}" title="${executorName}">${executorAvatar}</span>
             <span class="speaker-name">${executorName}</span>
             ${execLabel}
             ${isRun ? `<span class="live-chip">${finishing ? tr("✓ 已完成") : `<span class="pulse-dot"></span>${tr("执行中")}`}</span>` : ''}
           </div>`;

      const cancelKey = tKey + ':cancel:' + received.cancel_token;
      const stopState = received.cancel_token ? stopFeedback.get(received.cancel_token) : undefined;
      const codexBubble = `
        <div class="msg-row ${executorOnRight ? 'from-right' : 'from-left'}">
          <div class="msg-col ${executorOnRight ? 'exec-right-col' : 'codex-col'}">
            ${execSpeaker}

            <div class="exec-content ${executorOnRight ? 'exec-align-right' : 'exec-align-left'}">
              ${dispatchEnabled() && (received.status === 'running' || received.worker_running) && received.cancel_token && received.dispatch_id ? `<details class="workspace-path" data-key="${esc(cancelKey)}" ${expandedKeys.has(cancelKey) ? 'open' : ''}>
                <summary>${tr("中止本单")}</summary><button type="button" class="older-events" data-stop-job="${esc(received.dispatch_id)}" data-run="${esc(received.cancel_token)}"${stopState?.pending ? ' disabled' : ''}>${esc(stopState?.message || tr("确认中止这笔 {0} 任务", executorName))}</button></details>` : ''}
              ${t.workspace_kind === 'worktree' ? `<details class="workspace-path" data-key="${esc(tKey)}:worktree" ${expandedKeys.has(tKey + ':worktree') ? 'open' : ''}><summary>${tr("本对话的 Git 工作副本")}</summary><code>${esc(t.cwd)}</code></details>` : ''}
              ${usageDetails(t.tokens, t === latest ? sess.tokens_used : undefined, tKey + ':usage')}
              ${
                hasSteps
                  ? `<details class="trace-drawer ${isRun ? 'is-running' : ''}" data-key="${esc(traceKey)}" ${traceOpen ? 'open' : ''}>
                      ${traceSummary}
                      <div class="trace-body">
                        ${before ? `<button type="button" class="older-events" data-turn="${esc(t.turn_id)}" data-before="${before}">${tr("查看更早记录（还有 {0} 条）", before)}</button>` : ''}
                        ${t.omitted_files ? `<small>${tr("另有 {0} 条文件记录", t.omitted_files)}</small>` : ''}
                        ${stepsHtml || `<div class="step-wait">${waitingFirst ? tr("已派给 DSH，等待第一条执行记录…") : executor === 'dsh' ? tr("等待 DSH 下一步") : tr("正在等待返回第一步动作...")}</div>`}
                      </div>
                    </details>`
                  : (turnRail || t.status === 'completed') ? `<div class="trace-drawer">${traceSummary}</div>` : terminalBadge
              }

              ${
                isRun && latestCommentary
                  ? `<div class="live-whisper">${esc(latestCommentary.text)}</div>`
                  : ''
              }

              ${
                !isRun && (reply.text || reply.button)
                  ? `<div class="reply-card ${executorOnRight ? 'reply-right' : 'reply-left'}">
                      <div class="rich-body">${formatRichText(reply.text)}</div>${reply.button}
                      ${fileChipsHtml}
                    </div>`
                  : isRun && (executor !== 'dsh' || (!waitingCall && t.events.length > 0))
                    ? `<div class="thinking-line"><span class="typing-dots"><span></span><span></span><span></span></span><span>${executor === 'dsh' ? tr("等待 DSH 下一步") : executor === 'claude' ? tr("Claude Code 正在整理执行结果…") : executor === 'agy' ? tr("Antigravity 正在整理执行结果…") : tr("Codex 正在整理执行结果...")}</span></div>`
                    : fileChipsHtml
              }
            </div>
          </div>
        </div>`;

      const parent = received.dispatch_id;
      const owned = received.conversation_id && (!hostConversation || received.conversation_id === hostConversation);
      const composing = dispatchEnabled() && parent && owned && !received.pending_questions?.length && (canContinue(received) ||
        (received === latest && (received.worker_running || received.status === 'running')) || replyDrafts.has(parent));
      return `<div class="round-pair${finishing ? ' finishing-turn' : ''}" data-executor="${executor}"${received.origin ? ` data-origin="${esc(received.origin)}"` : ''}>${agBubble}${codexBubble}
        ${parent && received.conversation_id ? questionCards(received, !!owned) : ''}
        ${composing ? `<details class="reply-drawer" data-key="${esc(tKey)}:reply" ${expandedKeys.has(tKey + ':reply') ? 'open' : ''}>
          <summary><span>${canSteer(received) ? (executor === "claude" || executor === "agy" ? tr("安排下一轮") : tr("插队补充")) : tr("回复并继续")}</span><small></small></summary>
          <form class="reply-compose" data-parent="${esc(parent)}">
          <textarea rows="2" required data-editor="reply:${esc(parent)}" maxlength="1000000" aria-label="${tr("回复本轮")}" placeholder="${tr("写下给执行器的回复…")}"></textarea>
          <div class="reply-actions"><small></small><button type="submit">${tr("回复并继续")}</button></div>
          <p role="alert" hidden></p></form></details>` : ''}</div>`;
    });

  for (const key of turnMeters.keys()) if (!retainedMeters.has(key)) turnMeters.delete(key);
  const replaceFeed = !sameTask || blocks.length !== lastRoundMarkup.length || blocks.some((block, i) => block !== lastRoundMarkup[i]);
  const selection = window.getSelection?.();
  if (replaceFeed && sameTask && selection && !selection.isCollapsed && feedEl.contains(selection.anchorNode)) {
    feedUpdateDeferred = true;
    return;
  }
  feedUpdateDeferred = false;
  const innerPositions = returning?.inner ?? innerBeforeDeck ?? (sameTask && replaceFeed ? captureInner() : null);
  // Opening a native disclosure changes the DOM immediately. A later poll can simply
  // record its new open attribute if the rest of the inspector markup is identical.
  const withoutDisclosureState = (html: string) => html.replace(/(<details\b[^>]*?) open>/g, '$1 >');
  if (replaceFeed && (!sameTask || blocks.length !== lastRoundMarkup.length || blocks.some((block, i) =>
      block !== lastRoundMarkup[i] && withoutDisclosureState(block) !== withoutDisclosureState(lastRoundMarkup[i] || '')))) {
    replaceCommandFeed(feedEl, blocks, sameTask);
  }
  if (innerPositions?.size) innerScrollers(feedEl).forEach((el, key) => {
    const position = innerPositions.get(key);
    if (position != null && position !== el.scrollTop) el.scrollTop = position;
  });
  lastRoundMarkup = blocks;
  feedEl.querySelectorAll<HTMLFormElement>('form[data-parent]').forEach(form => syncReply(form));
  feedEl.querySelectorAll<HTMLFormElement>('form[data-question]').forEach(syncQuestion);
  lastRenderedSid = sess.session_id;
  if (typeof syncRailVisibility === 'function') syncRailVisibility();
  paintRunningMeters();
  updateQuietTimes();
  updateLiveTimers();

  // Scroll gently to bottom when a new turn arrives or while running in autoFollow
  const turnKey = `${sess.session_id}:${activeTurn?.turn_id || ''}:${activeTurn?.events?.length || 0}:${activeTurn?.status || ''}:${activeTurn?.last_event_ms ?? ''}:${activeTurn?.omitted_events || 0}`;
  const turnChanged = turnKey !== lastSessionTurnKey;
  if (!holdingActive) lastSessionTurnKey = turnKey;
  const savedTop = !sameTask ? taskScrollPositions.get(sess.session_id) : undefined;
  if (scroller && savedTop != null) {
    scroller.scrollTop = savedTop;
  } else if (scroller && sameTask && (migrated || !wasNearBottom || !turnChanged || !autoFollow || holdingActive)) {
    scroller.scrollTop = prevScrollTop;
  } else if (autoFollow && (!sameTask || wasNearBottom) && !holdingActive && (turnChanged || revealIndex >= 0)) {
    if (scroller) {
      // Initial placement must finish before the reader can scroll the new task.
      const behavior = sameTask && !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'smooth' : 'instant';
      if (revealIndex >= 0) {
        const column = feedEl.children.item(revealIndex)?.querySelector('.codex-col');
        column?.scrollIntoView({ behavior:'instant', block:'start' });
        if (column && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
          column.animate([{opacity:.75}, {opacity:1}], {duration:220, easing:'ease-out'});
        }
      } else if (activeTurn && activeTurn !== latest) {
        feedEl.children.item(sess.turns.indexOf(activeTurn))?.scrollIntoView({ behavior, block: 'start' });
      } else {
        scroller.scrollTo({ top: scroller.scrollHeight, behavior });
      }
    }
  }
  revealQuestion();
}

function isDashboardState(value: unknown): value is DashboardState {
  if (!value || typeof value !== 'object') return false;
  const data = value as DashboardState;
  if (data.changed === false) return typeof data.fingerprint === 'string' && !!data.fingerprint;
  if ([data.fingerprint, data.focus_session_id, data.focus_dispatch_id, data.catalog_cwd].some((value) => value !== undefined && typeof value !== 'string')) return false;
  const validExecutor = (value: unknown) => executors.some(executor => executor === value);
  if (data.conversation_id !== undefined && typeof data.conversation_id !== 'string') return false;
  if (data.history_session_ids !== undefined && (!Array.isArray(data.history_session_ids)
      || !data.history_session_ids.every(id => typeof id === 'string'))) return false;
  if (data.route_executor != null && !validExecutor(data.route_executor)) return false;
  if (data.history_scope !== undefined && data.history_scope !== 'all' && data.history_scope !== 'current') return false;
  if (data.supports_history_scope !== undefined && typeof data.supports_history_scope !== 'boolean') return false;
  if (data.pending_choice != null && (typeof data.pending_choice.dispatch_id !== 'string' || typeof data.pending_choice.prompt !== 'string')) return false;
  if (data.executors && executors.some(key => (key !== 'claude' && key !== 'agy' || data.executors?.[key])
      && typeof data.executors?.[key]?.available !== 'boolean')) return false;
  return Array.isArray(data.sessions) && data.sessions.every((session) =>
    session && (session.executor === undefined || validExecutor(session.executor)) && typeof session.session_id === 'string' && Array.isArray(session.turns)
    && (session.dispatch_ids === undefined || (Array.isArray(session.dispatch_ids) && session.dispatch_ids.every((id) => typeof id === 'string')))
    && session.turns.every((turn) => turn && (turn.executor === undefined || validExecutor(turn.executor)) && typeof turn.turn_id === 'string' && typeof turn.status === 'string'
      && typeof turn.prompt === 'string' && typeof turn.final_message === 'string'
      && Array.isArray(turn.files) && turn.files.every((file) =>
        file && typeof file.path === 'string' && (file.move_path === undefined || typeof file.move_path === 'string'))
      && Array.isArray(turn.events) && turn.events.every((event) => event && typeof event.kind === 'string'
        && (event.kind !== 'commentary' || typeof event.text === 'string')
        && (event.kind !== 'file_change' || (Array.isArray(event.changes) && event.changes.every((change) =>
          change && typeof change.path === 'string' && typeof change.diff === 'string'
          && (change.move_path === undefined || typeof change.move_path === 'string')))))));
}

function applyIncoming(next: DashboardState, preserveSelection = false): void {
  if (upgradeConversation && next.conversation_id === upgradeConversation) {
    const pending = next.pending_choice;
    if (pending && !pending.followup_mode) pending.followup_mode = upgradeMethods.get(pending.dispatch_id);
    for (const session of next.sessions ?? []) {
      for (const turn of session.turns) {
        if (!turn.followup_mode && turn.dispatch_id) {
          turn.followup_mode = upgradeMethods.get(turn.dispatch_id)
            ?? (turn.parent_dispatch_id ? upgradeMethods.get(turn.parent_dispatch_id) : undefined);
          if (turn.followup_mode) upgradeMethods.set(turn.dispatch_id, turn.followup_mode);
        }
      }
    }
  }
  const pendingId = next.pending_choice?.dispatch_id;
  if (pendingId && next.sessions?.some(s => matchesDispatch(s, pendingId))) {
    dispatchedChoices.add(pendingId);
    next = {...next, pending_choice:null};
  } else if (pendingId && dispatchedChoices.has(pendingId)) {
    // An embedded host can replay the original tool result after a choice.
    if (state.conversation_id === next.conversation_id && state.pending_choice?.dispatch_id !== pendingId) return;
    next = {...next, pending_choice:null};
  }
  lastConfirmedAt = Date.now();
  if (typeof next.server_time_ms === 'number' && Number.isFinite(next.server_time_ms)) {
    quotaClockOffset = next.server_time_ms - performance.now();
  }
  const resumeClock = clockFrozen;
  freezeClocks(false);
  if (resumeClock) scheduleClock();
  if (next.fingerprint) lastFingerprint = next.fingerprint;
  if (next.changed === false) {
    settleHistoryScope(next);
    historyScopeBaselineReset = false;
    updateQuota();
    return;
  }
  const updateNotice = document.getElementById('service-update');
  if (updateNotice) updateNotice.hidden = isDshPanel || (next.history_version || 0) >= 3 || !next.sessions?.length;
  if (state.conversation_id !== next.conversation_id) choiceError = '';
  if (next.conversation_id && next.conversation_id !== state.conversation_id) {
    try { autoFollow = localStorage.getItem('ag_monitor_follow:' + next.conversation_id) !== 'off'; } catch { /* embedded storage may be disabled */ }
    syncFollowUi();
  }
  const sessions = next.sessions || [];
  const previous = state.conversation_id === next.conversation_id && state.pending_choice?.dispatch_id;
  if (previous && previous !== pendingId && sessions.some(s => matchesDispatch(s, previous))) {
    dispatchedChoices.add(previous);
    if (confirmingDispatches.has(previous) && pendingId) deferredDispatch = pendingId;
  }
  for (const session of sessions) for (const turn of session.turns) {
    const receipts = [...(turn.question_replies || []), ...(turn.pending_questions || []).map(q => q.latest_reply), turn.latest_question_reply];
    for (const receipt of receipts) {
      if (receipt && receipt.dispatch_id === turn.dispatch_id && receipt.conversation_id === turn.conversation_id) recordReceipt(receipt);
    }
  }
  const conversation = next.conversation_id || '';
  const reset = conversation !== (state.conversation_id || '');
  if (reset) { deckExpanded = false; deckFolded = undefined; }
  const cohort = computeMultiTaskCohort(sessions, conversation);
  let migrated = false;
  if (!reset) {
    // A pending dispatch may already have a saved reading position while another card is selected.
    for (const s of sessions) {
      for (const alias of s.dispatch_ids || []) {
        if (alias === s.session_id) continue;
        const editor = editorPositions.get(alias);
        if (editor) {
          editorPositions.set(s.session_id, editor);
          editorPositions.delete(alias);
        }
        const top = taskScrollPositions.get(alias);
        if (top != null) {
          taskScrollPositions.set(s.session_id, top);
          taskScrollPositions.delete(alias);
        }
        const details = taskLogDetails.get(alias);
        if (details) {
          taskLogDetails.set(s.session_id, details);
          taskLogDetails.delete(alias);
        }
        if (selectedSid === alias) selectedSid = s.session_id;
        if (inspectedSession === alias) inspectedSession = s.session_id;
        if (lastRenderedSid === alias) {
          lastRenderedSid = s.session_id;
          migrated = true;
        }
      }
    }
  }
  if (conversation) {
    if (reset) {
      inspectedSession = null;
      followedStart = -1;
      observedRounds.clear();
    }
    const scoped = (next.sessions || []).filter((s) => s.conversation_id === next.conversation_id && matchesSearch(s));
    const ordered = scoped.map((s) => ({ s, key: runningKey(s), started: s.turns.at(-1)?.started_ms || 0 }))
      .sort((a, b) => b.started - a.started);
    const newest = ordered.find((r) => !observedRounds.has(r.key) && r.started >= followedStart);
    const currentSelected = scoped.find(s => s.session_id === selectedSid);
    const keepSelection = !reset && currentSelected &&
      (currentSelected.status === 'running' || currentSelected.session_id === inspectedSession);
    const baselineOnly = historyScopeBaselineReset;
    if (!preserveSelection && !baselineOnly && !keepSelection && autoFollow && newest && !pinnedTarget
        && !document.activeElement?.closest('.reply-compose, .question-card')
        && (!reset || newest.s.status === 'running' && !viewedConversation)) selectedSid = newest.s.session_id;
    if (ordered.length) followedStart = Math.max(followedStart, ordered[0].started);
    observedRounds = new Set(ordered.map((r) => r.key));
    historyScopeBaselineReset = false;
  }
  const cliVersion = next.executors?.codex.version;
  if (cliVersion !== state.executors?.codex.version && dialogModelExecutor === 'codex') {
    const dialog = document.getElementById('model-settings') as HTMLDialogElement | null;
    if (dialog?.open) {
      catalogRequest++;
      delete dialog.dataset.queried;
    }
  }
  state = next;
  historyScopeBaselineReset = false;
  settleHistoryScope(next);
  releasePanel?.localVersion(cliVersion);
  const explicitFocus = !!(next.focus_session_id || next.focus_dispatch_id);
  if (explicitFocus) {
    inspectedSession = null;
    pinnedTarget = { sessionId: next.focus_session_id, dispatchId: next.focus_dispatch_id };
    pinResolved = false;
    runningAtPinRelease = null;
  }
  const pinned = findPinnedSession(sessions);
  let focusedTurn: Turn | undefined;
  if (pinned && pinnedTarget) {
    const dispatchId = pinnedTarget.dispatchId;
    const exact = !dispatchId || matchesDispatch(pinned, dispatchId);
    if ((explicitFocus || (exact && !pinResolved)) && !matchesSearch(pinned)) {
      searchQuery = '';
      const search = document.getElementById('side-search') as HTMLInputElement | null;
      if (search) search.value = '';
      const narrow = document.getElementById('picker-search') as HTMLInputElement | null;
      if (narrow) narrow.value = '';
    }
    if (exact) pinResolved = true;
    const targetTurn = findPinnedTurn(pinned, dispatchId);
    if (targetTurn && ['completed', 'failed', 'aborted'].includes(targetTurn.status)) {
      selectedSid = pinned.session_id;
      if (matchesSearch(pinned)) focusedTurn = targetTurn;
      pinnedTarget = null;
      runningAtPinRelease = new Set(sessions.filter((s) => s.status === 'running').map(runningKey));
    }
  }
  render(focusedTurn, cohort, migrated && !explicitFocus);
  scheduleClock();
  schedulePoll();
}

async function loadEarlier(button: HTMLButtonElement): Promise<void> {
  const session = state.sessions?.find(s => s.session_id === selectedSid);
  const turn = session?.turns.find(t => t.turn_id === button.dataset.turn);
  if (!session || !turn) return;
  const epoch = stateEpoch, before = Number(button.dataset.before);
  const key = JSON.stringify([session.session_id, turn.turn_id]);
  button.disabled = true;
  try {
    const params = {session_id: session.session_id, turn_id: turn.turn_id, dispatch_id: turn.dispatch_id || ''};
    let page: EventPage | undefined;
    if (isWebMode) {
      const scope = isDshPanel ? {
        history_scope: allHistory ? 'all' : 'current',
        conversation_id: viewedConversation || state.conversation_id || '',
      } : {};
      const response = await fetch('/api/history?' + new URLSearchParams({...params, before:String(before), ...scope}));
      if (response.ok) page = await response.json();
    } else if (app) {
      const response = await app.callServerTool({name: 'get_monitor_events', arguments: {
        ...params, before, all_history: allHistory, conversation_id: hostConversation || viewedConversation || state.conversation_id || '',
      }});
      if (!response.isError) page = response.structuredContent as EventPage | undefined;
    }
    if (epoch !== stateEpoch) return;
    if (!page || !Array.isArray(page.events) || page.end !== before || page.start >= before) throw Error();
    const tail = earlierEvents.get(key);
    earlierEvents.set(key, tail?.start === page.end ? {start: page.start, end: tail.end, events: [...page.events, ...tail.events]} : page);
    render();
  } catch {
    button.disabled = false;
    button.textContent = tr("加载失败，点击重试");
  }
}

async function loadTurnText(button: HTMLButtonElement): Promise<void> {
  const field = button.dataset.textField;
  const session = state.sessions?.find(s => s.session_id === selectedSid);
  const turn = session?.turns.find(t => t.turn_id === button.dataset.turn);
  if (!session || !turn || (field !== 'prompt' && field !== 'final_message')) return;
  const revision = turn[`${field}_revision`];
  if (!revision) return;
  const key = turnTextKey(session.session_id, turn, field);
  if (expandedTurnTexts.get(key)?.loading) return;
  const loading = {loading:true};
  expandedTurnTexts.set(key, loading);
  const epoch = stateEpoch;
  const scope = {conversation_id:hostConversation || viewedConversation || state.conversation_id || '', all_history:allHistory};
  const params = {session_id:session.session_id, turn_id:turn.turn_id, dispatch_id:turn.dispatch_id || '', field, revision};
  const chunks: string[] = [];
  render();
  try {
    let start = 0;
    while (true) {
      let page: {text?: unknown; next?: unknown} | undefined;
      if (isWebMode) {
        const scope = isDshPanel ? {
          history_scope: allHistory ? 'all' : 'current',
          conversation_id: viewedConversation || state.conversation_id || '',
        } : {};
        const response = await fetch('/api/text?' + new URLSearchParams({...params, start:String(start), ...scope}));
        if (response.ok) page = await response.json();
      } else if (app) {
        const response = await app.callServerTool({name:'get_monitor_text', arguments:{...params, ...scope, start}});
        if (!response.isError) page = response.structuredContent;
      }
      if (epoch !== stateEpoch || expandedTurnTexts.get(key) !== loading) return;
      if (!page || typeof page.text !== 'string' || !page.text.length) throw Error();
      chunks.push(page.text);
      if (page.next === null) break;
      if (typeof page.next !== 'number' || !Number.isSafeInteger(page.next) || page.next <= start) throw Error();
      start = page.next;
    }
    expandedTurnTexts.set(key, {text:chunks.join('')});
  } catch {
    if (expandedTurnTexts.get(key) === loading) expandedTurnTexts.set(key, {error:true});
  } finally {
    if (expandedTurnTexts.get(key) === loading) expandedTurnTexts.delete(key);
    if (selectedSid === session.session_id) render();
  }
}

async function connectHost(): Promise<void> {
  if (!app || connecting || Date.now() < retryAfter) return;
  connecting = true;
  const current = app;
  try {
    await current.connect(undefined, {timeout: 5000});
    connected = true;
    releasePanel?.opened();
    retryDelay = 500;
    applyTheme(userPinnedTheme || current.getHostContext()?.theme);
  } catch {
    setLiveBadge(false, "重连中");
    await current.close().catch(() => {});
    app = newApp();
    bindHost(app);
    retryAfter = Date.now() + retryDelay;
    retryDelay = Math.min(8000, retryDelay * 2);
  } finally {
    connecting = false;
  }
}

let pollTimer = 0;
let clockTimer = 0;
let panelStarted = false;
let panelSuspended = false;
let paneIntersecting = true;
let paneUnloaded = false;
let paneDisposed = false;
let quietPolls = 0;
let paneObserver: IntersectionObserver | undefined;
let railObserver: IntersectionObserver | undefined;
const observedRails = new Set<HTMLElement>();

function syncRailVisibility() {
  if (!railObserver) return;
  const rails = new Set(document.querySelectorAll<HTMLElement>('.turn-progress.is-waiting, .command-progress.is-waiting, .typing-dots, .fast-switch'));
  for (const el of observedRails) if (!rails.has(el)) {
    railObserver.unobserve(el);
    el.removeAttribute('data-offscreen');
    observedRails.delete(el);
  }
  for (const el of rails) if (!observedRails.has(el)) {
    observedRails.add(el);
    railObserver.observe(el);
  }
}

function schedulePoll() {
  if (!panelStarted || panelSuspended || paneDisposed) return;
  window.clearTimeout(pollTimer);
  const active = state.pending_choice || choiceChecks.size || state.sessions?.some(s =>
    s.status === 'running' || s.turns.some(t => t.worker_running || t.status === 'running' || t.compact_action?.state === 'running'));
  const delay = active || quietPolls < 2 ? 800 : Math.min(4800, quietPolls * 800);
  pollTimer = window.setTimeout(() => { void pollNow(); }, delay);
}

function syncPanelVisibility() {
  const suspended = paneDisposed || paneUnloaded || document.hidden || !paneIntersecting;
  if (!!suspended === panelSuspended) return;
  panelSuspended = !!suspended;
  if (document.documentElement.dataset) document.documentElement.dataset.panelSuspended = String(panelSuspended);
  window.clearTimeout(pollTimer);
  window.clearTimeout(clockTimer);
  if (panelSuspended) {
    for (const fill of document.querySelectorAll<HTMLElement>('.turn-fill')) fill.getAnimations().forEach(a => a.cancel());
  } else {
    quietPolls = 0;
    render();
    void pollNow();
    scheduleClock();
  }
}

function scheduleClock() {
  if (!panelStarted || panelSuspended || paneDisposed) return;
  window.clearTimeout(clockTimer);
  const live = !clockFrozen && turnMeters.size > 0;
  const quotaOpen = document.getElementById('codex-quota-card')?.matches?.(':popover-open');
  if (!live && !quotaOpen) return;
  clockTimer = window.setTimeout(() => {
    if (live) { updateQuietTimes(); paintRunningMeters(); updateLiveTimers(); }
    if (quotaOpen) updateQuota();
    scheduleClock();
  }, 1000);
}

function startPanelTimers() {
  if (paneDisposed) return;
  panelStarted = true;
  document.addEventListener?.('visibilitychange', syncPanelVisibility);
  window.addEventListener('pagehide', () => { paneUnloaded = true; syncPanelVisibility(); });
  window.addEventListener('pageshow', () => { paneUnloaded = false; syncPanelVisibility(); });
  document.getElementById('codex-quota-card')?.addEventListener?.('toggle', () => {
    quotaCardOpen = !!document.getElementById('codex-quota-card')?.matches?.(':popover-open');
    if (quotaCardOpen) void pollNow();
    scheduleClock();
  });
  if (typeof IntersectionObserver !== 'undefined') {
    if (!isWebMode) {
      paneObserver = new IntersectionObserver(entries => {
        paneIntersecting = entries[entries.length - 1].isIntersecting;
        syncPanelVisibility();
      });
      paneObserver.observe(document.documentElement);
    }
    railObserver = new IntersectionObserver(entries => {
      for (const entry of entries) {
        const el = entry.target as HTMLElement;
        if (!observedRails.has(el)) continue;
        if (entry.isIntersecting) el.removeAttribute('data-offscreen');
        else el.setAttribute('data-offscreen', '');
      }
    });
    syncRailVisibility();
  }
  syncPanelVisibility();
  schedulePoll();
  scheduleClock();
}

async function pollNow(): Promise<void> {
  if (demoMode) return;
  const epoch = stateEpoch;
  const localeAtRequest = languageRevision;
  if (document.hidden || panelSuspended || paneDisposed || pollInFlight === epoch) return;
  if (choiceBusy) { schedulePoll(); return; }
  pollInFlight = epoch;
  const pendingId = state.pending_choice?.dispatch_id || '';
  const pendingCheck = choiceChecks.get(pendingId);
  const conversation = hostConversation || viewedConversation || pendingCheck?.conversation;
  const check = pendingCheck?.conversation === conversation ? pendingCheck : undefined;
  const requestedSession = pinnedTarget?.sessionId || selectedSid || '';
  let sentRefresh = false;
  let sentForce = false;
  let sentAgyForce = false;
  let retryForce = false;
  const wantAgy = quotaCardOpen || state.route_executor === 'agy';
  sentAgyForce = forceAgyQuotaPending;
  forceAgyQuotaPending = false;
  try {
    let data: unknown;
    if (isWebMode) {
      const params = new URLSearchParams({last_fingerprint: lastFingerprint, query: searchQuery,
        session_id: requestedSession, dispatch_id: pinnedTarget?.dispatchId || ''});
      if (selectedSid) params.set('preview', '1');
      const boundConversation = viewedConversation || state.conversation_id || '';
      const deckConversation = viewedConversation
        ?? ((searchQuery || (isDshPanel && !allHistory)) ? boundConversation || undefined : undefined);
      if (deckConversation != null) params.set('conversation_id', deckConversation);
      if (isDshPanel) params.set('history_scope', allHistory ? 'all' : 'current');
      sentForce = forceQuotaPending;
      forceQuotaPending = false;
      if (sentForce) params.set('quota', 'force');
      if (sentAgyForce) params.set('agy_quota', 'force');
      else if (wantAgy) params.set('agy_quota', 'want');
      const resp = await fetch('/api/state?' + params, {
        cache: 'no-store', signal: AbortSignal.timeout(15000),
        ...(panelTicket ? {headers: {'X-Monitor-Token': panelTicket}} : {}),
      });
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      data = await resp.json();
    } else if (app) {
      if (!connected) await connectHost();
      if (!connected || epoch !== stateEpoch) return;
      sentRefresh = refreshExecutors;
      refreshExecutors = false;
      sentForce = forceQuotaPending;
      forceQuotaPending = false;
      const res = await app.callServerTool({
        name: 'get_codex_state',
        arguments: {
          ...(conversation ? { conversation_id: conversation } : {}),
          ...(hostConversation && hostCatalogCwd ? {cwd: hostCatalogCwd} : {}),
          ...(state.supports_history_previews && selectedSid ? {preview_history:true} : {}),
          ...(sentForce ? {quota: 'force'} : {}),
          ...(sentAgyForce ? {agy_quota: 'force'} : wantAgy ? {agy_quota: 'want'} : {}),
          last_fingerprint: check ? '' : lastFingerprint, all_history: allHistory, query: searchQuery, refresh_executors: sentRefresh,
          limit: allHistory ? 15 : 50, include_conversation_tasks: true,
          session_id: requestedSession,
          dispatch_id: check ? pendingId : pinnedTarget?.dispatchId || '',
        },
      });
      if (res.isError) throw new Error('Tool error');
      data = res.structuredContent;
    }
    if (epoch !== stateEpoch) return;
    if (!isDashboardState(data)) throw new Error('Invalid dashboard state');
    if (isDshPanel) {
      const supported = Object.hasOwn(data as object, 'history_scope');
      (data as DashboardState).supports_history_scope = supported;
      if (!supported) (data as DashboardState).history_scope = 'all';
      state.supports_history_scope = supported;
    }
    let redrawCapability = false;
    if (isDshPanel && (data.changed !== false || Object.hasOwn(data, 'capabilities'))) {
      const before = state.capabilities;
      state.capabilities = data.capabilities;
      redrawCapability = before?.dispatch !== data.capabilities?.dispatch || before?.models !== data.capabilities?.models
        || before?.delete !== data.capabilities?.delete;
    }
    if (!panelLanguage && !savingLanguage && localeAtRequest === languageRevision &&
        (data.language === 'en' || data.language === 'zh-CN')) {
      displayLanguage(data.language);
    }
    let next = data;
    if (check) {
      if (data.changed === false || data.conversation_id !== check.conversation) throw new Error(tr("缺少本对话的派单状态"));
      choiceChecks.delete(pendingId);
      const started = data.sessions?.some(s => matchesDispatch(s, pendingId));
      if (started) {
        dispatchedChoices.add(pendingId);
        if (check.error && data.pending_choice) deferredDispatch = data.pending_choice.dispatch_id;
        if (check.focusOnStart && !pinnedTarget) next = {...data, focus_dispatch_id:pendingId};
      } else if (check.error !== undefined) {
        if (data.pending_choice?.dispatch_id === pendingId) choiceError = check.error;
        if (pinnedTarget?.dispatchId === pendingId) pinnedTarget = null;
      }
    }
    quietPolls = data.changed === false ? Math.min(6, quietPolls + 1) : 0;
    if (!dispatchEnabled()) {
      lastReadOnlySync = Date.now();
      if (readOnlySyncFailed) {
        showReadOnlySyncError(false);
        redrawCapability ||= isDshPanel;
      }
    }
    applyIncoming(next, check?.focusOnStart === false);
    if (redrawCapability) render();
    if (selectedSid !== requestedSession && state.sessions?.some(s => s.session_id === selectedSid && s.history_preview)) {
      window.setTimeout(() => { if (epoch === stateEpoch) void pollNow(); }, 0);
    }
    setLiveBadge(true, "实时同步");
  } catch {
    if (sentRefresh) refreshExecutors = true;
    if (sentForce) { forceQuotaPending = true; retryForce = true; }
    if (sentAgyForce) { forceAgyQuotaPending = true; retryForce = true; }
    if (epoch === stateEpoch) {
      setLiveBadge(false, "重连中");
      if (isDshPanel && historyScopePending) {
        allHistory = lastGoodHistoryScope;
        historyScopePending = false;
        historyScopeFailed = tr("切换历史范围失败，请重试");
        syncHistoryScopeControls();
      }
      if (!dispatchEnabled() && !readOnlySyncFailed) {
        showReadOnlySyncError(true);
        if (isDshPanel) render();
      }
    }
  } finally {
    if (pollInFlight === epoch) {
      pollInFlight = null;
      schedulePoll();
      if ((forceQuotaPending || forceAgyQuotaPending) && !retryForce) window.setTimeout(() => { void pollNow(); }, 0);
    }
  }
}

function syncFollowUi(): void {
  const btn = document.getElementById('follow-btn');
  if (!btn) return;
  btn.setAttribute('aria-pressed', String(autoFollow));
}

let languageRevision = 0;
let savingLanguage = false;
let translateShell: ReturnType<typeof bindShell>;

function showReadOnlySyncError(failed: boolean): void {
  readOnlySyncFailed = failed;
  const banner = document.getElementById('readonly-sync')!;
  banner.hidden = !failed;
  const detail = lastReadOnlySync ? tr("上次刷新于 {0}。", new Date(lastReadOnlySync).toLocaleTimeString(language)) : '';
  banner.querySelector('[role="status"]')!.textContent = failed ? [tr("无法读取本机会话。"), detail].filter(Boolean).join(' ') : '';
}

function displayLanguage(next: Language): void {
  if (next === language) return;
  translateShell(next);
  render();
  applyTheme(document.documentElement.dataset.theme);
  const labelKey = document.documentElement.dataset.syncLabelKey;
  if (labelKey) document.documentElement.dataset.syncLabel = tr(labelKey);
  const badge = document.getElementById('live-text');
  if (badge?.dataset.label) badge.textContent = tr(badge.dataset.label);
  if (readOnlySyncFailed) showReadOnlySyncError(true);
  releasePanel?.redraw();
}

async function chooseLanguage(next: Language): Promise<void> {
  const dialog = document.getElementById('language-dialog') as HTMLDialogElement;
  if (savingLanguage) return;
  if (next === language) { dialog.close(); return; }
  if (demoMode || !dispatchEnabled()) {
    if (!dispatchEnabled()) panelLanguage = next;
    state.language = next;
    displayLanguage(next);
    dialog.close();
    return;
  }
  languageRevision++;
  savingLanguage = true;
  const error = document.getElementById('language-error')!;
  error.textContent = '';
  try {
    let saved;
    if (isWebMode) {
      const response = await fetch('/api/language', {method:'POST',
        headers: writeHeaders('language'),
        body:JSON.stringify({language:next})});
      const result = await response.json().catch(() => null);
      if (handleWriteFailure(response.status, result)) throw Error();
      if (response.ok) saved = result;
    } else if (app && connected) {
      const response = await app.callServerTool({name:'set_monitor_language', arguments:{language:next}});
      if (!response.isError) saved = response.structuredContent;
    }
    if (saved?.language !== next) throw Error();
    displayLanguage(next);
    if (isDshPanel) panelLanguage = next;
    dialog.close();
  } catch {
    error.textContent = tr('保存语言失败，请重试。');
  } finally {
    savingLanguage = false;
    languageRevision++;
  }
}

function wireLanguage(): void {
  translateShell = bindShell();
  const dialog = document.getElementById('language-dialog') as HTMLDialogElement;
  if (!dialog) return;
  const options = dialog.querySelectorAll<HTMLButtonElement>('[data-language]');
  for (const opener of document.querySelectorAll<HTMLButtonElement>('[data-open-language]')) {
    opener.onclick = () => {
      document.getElementById('language-error')!.textContent = '';
      for (const button of options) button.setAttribute('aria-pressed', String(button.dataset.language === language));
      if (!dialog.open) dialog.showModal();
      dialog.querySelector<HTMLButtonElement>('[aria-pressed="true"]')?.focus();
    };
  }
  for (const button of options) button.onclick = () => void chooseLanguage(button.dataset.language as Language);
}

function wireOverflowMenu(): void {
  const toggle = document.getElementById('more-btn') as HTMLButtonElement | null;
  const menu = document.getElementById('more-menu');
  if (!toggle || !menu) return;
  const items = () => Array.from(menu.querySelectorAll<HTMLButtonElement>('button:not([hidden]):not(:disabled)'));
  function close(returnFocus = false) {
    menu!.hidden = true;
    toggle!.setAttribute('aria-expanded', 'false');
    if (returnFocus) toggle!.focus();
  }
  function open() {
    menu!.hidden = false;
    toggle!.setAttribute('aria-expanded', 'true');
    items()[0]?.focus();
  }
  toggle.onclick = () => menu.hidden ? open() : close(true);
  toggle.onkeydown = event => {
    if (event.key === 'ArrowDown') { event.preventDefault(); open(); }
  };
  menu.addEventListener('keydown', event => {
    if (event.key === 'Escape') { event.preventDefault(); close(true); return; }
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const buttons = items();
    if (!buttons.length) return;
    const index = buttons.indexOf(document.activeElement as HTMLButtonElement);
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length-1
      : (index + (event.key === 'ArrowUp' ? -1 : 1) + buttons.length) % buttons.length;
    buttons[next].focus();
  });
  menu.addEventListener('click', event => {
    const button = (event.target as Element).closest<HTMLButtonElement>('button');
    if (!button || button.hidden) return;
    close(true);
    // A check can disable its own button before this click bubbles up.
    if (button.disabled) return;
    if (button.id === 'menu-detect') {
      refreshExecutors = true; lastFingerprint = ''; void pollNow();
    } else if (button.id === 'menu-reset') {
      document.getElementById('route-fast')?.querySelector<HTMLButtonElement>('[data-reset-speed]')?.click();
    } else {
      document.getElementById(button.dataset.target || '')?.click();
    }
  });
  const clickedOutside = (event: Event) => {
    if (!menu.hidden && !menu.contains(event.target as Node) && !toggle.contains(event.target as Node)) close();
  };
  document.addEventListener('pointerdown', clickedOutside);
  document.addEventListener('focusin', clickedOutside);
  matchMedia('(max-width: 780px)').addEventListener('change', () => close());
}

// DSH keeps the route control in the header at every width. The former
// breakpoint move into a duplicate dialog split the same state across two
// entry points and is intentionally gone.


function modelOptions(): HTMLButtonElement[] {
  return Array.from(document.getElementById('model-options')!.querySelectorAll<HTMLButtonElement>('[role="option"]'));
}

function positionModelMenu(trigger: HTMLElement, menu: HTMLElement): void {
  const anchor = trigger.getBoundingClientRect();
  const { clientWidth, clientHeight } = document.documentElement;
  const width = Math.min(clientWidth - 16, menu.id === 'model-options' ? anchor.width : 228);
  menu.style.width = width + 'px';
  menu.style.left = Math.max(8, Math.min(anchor.left, clientWidth - width - 8)) + 'px';
  const below = clientHeight - anchor.bottom - 14;
  const above = anchor.top - 14;
  const up = below < Math.min(270, menu.scrollHeight + 2) && above > below;
  menu.style.maxHeight = Math.max(0, Math.min(270, up ? above : below)) + 'px';
  menu.style.top = up ? 'auto' : anchor.bottom + 6 + 'px';
  menu.style.bottom = up ? clientHeight - anchor.top + 6 + 'px' : 'auto';
}

function toggleModelMenu(trigger: HTMLElement, menu: HTMLElement, open: boolean): void {
  trigger.setAttribute('aria-expanded', String(open));
  if (open) {
    menu.hidden = false;
    menu.showPopover?.();
    positionModelMenu(trigger, menu);
  } else if (!menu.hidden) {
    menu.hidePopover?.();
    menu.hidden = true;
  }
}

function setModelListOpen(open: boolean, focusIndex?: number): void {
  const trigger = document.getElementById('model-picker-btn')!;
  toggleModelMenu(trigger, document.getElementById('model-options')!, open);
  if (focusIndex !== undefined) modelOptions().at(focusIndex)?.focus();
}

function syncModelSelection(saved: string, inherit?: boolean): void {
  for (const option of modelOptions()) {
    const selected = inherit !== undefined
      ? (inherit ? option.dataset.inherit === '1' : option.dataset.inherit !== '1' && option.dataset.model === saved)
      : option.dataset.model === saved;
    option.setAttribute('aria-selected', String(selected));
  }
}

type ModelEdits = {policy?: NonNullable<DashboardState['codex_model_policy']>; model?: string; effort?: string; fallback?: string; allow_subagents?: boolean; inherit?: boolean};
let modelDraft: ModelEdits = {};
let pendingModelDraft: {dispatchId: string; values: Partial<Record<ModelExecutor, ModelEdits>>} | undefined;
function pendingEdits(dispatchId: string, executor: ModelExecutor): ModelEdits | undefined {
  return pendingModelDraft?.dispatchId === dispatchId ? pendingModelDraft.values[executor] : undefined;
}

let toolbarModelExecutor: ModelExecutor = 'codex';
let dialogModelExecutor: ModelExecutor = 'codex';

function emptyModelExecutors(): Executor[] {
  if (!modelSettingsEnabled() || !(isDshPanel ? dshConversationBound() || dshModelDefaultsBound() : app) || state.pending_choice) return [];
  if (!state.new_chat_defaults && (!state.conversation_id || state.sessions?.length || state.route_executor
      || state.conversation_id !== (hostConversation || viewedConversation || state.conversation_id))) return [];
  return (['codex', 'dsh'] as const).filter(key => state.executors?.[key].available && settingsFor(key).policy);
}

function settingsFor(executor: ModelExecutor) {
  if (executor === 'agy') {
    const pending = state.pending_choice;
    const requested = pending?.requested_agy_model;
    return {policy: 'allow_override' as const,
      model: requested != null ? requested : (state.default_agy_model || ''),
      defaultModel: state.default_agy_model || '',
      effort: '', fallback: '', allow_subagents: true, managed: false, requested,
      inherit: !!pending && requested == null};
  }
  if (executor === 'claude') {
    const pending = state.pending_choice;
    const requested = pending?.requested_claude_model;
    return {policy: 'allow_override' as const,
      model: requested || state.default_claude_model,
      effort: requested != null ? pending?.requested_claude_effort : state.next_claude_effort,
      fallback: pending?.requested_claude_fallback ?? state.claude_fallback,
      allow_subagents: true, managed: false, requested};
  }
  if (executor === 'dsh') {
    const pending = isDshPanel ? state.pending_choice : undefined;
    const requested = pending?.requested_dsh_model;
    return {policy: state.dsh_model_policy, model: requested || state.default_dsh_model,
      effort: requested ? pending?.effort : state.next_dsh_effort,
      fallback: '',
      allow_subagents: state.dsh_allow_subagents === false ? false : pending?.requested_dsh_allow_subagents ?? true,
      managed: false, requested};
  }
  const requested = state.pending_choice?.requested_codex_model;
  return {policy: state.codex_model_policy, model: requested || state.default_codex_model,
    effort: requested ? state.pending_choice?.effort : state.next_codex_effort,
    fallback: '',
    allow_subagents: true, managed: !!state.model_policy_managed, requested};
}

function editedModelSettings() {
  const saved = settingsFor(dialogModelExecutor);
  if (dialogModelExecutor === 'agy') {
    const input = document.getElementById('model-id') as HTMLInputElement;
    const typing = !document.getElementById('model-manual')!.hidden && input.value !== input.defaultValue;
    const inherit = !typing && (modelDraft.inherit !== undefined ? !!modelDraft.inherit
      : modelDraft.model === undefined ? !!saved.inherit : false);
    const model = typing ? input.value.trim() : inherit ? saved.defaultModel || ''
      : modelDraft.model ?? saved.model ?? '';
    const configured = catalogModels.find(item => item.configured);
    const row = model ? catalogModels.find(item => item.model === model) : configured;
    return {policy: 'allow_override' as const, model, effort: '', fallback: '',
      allow_subagents: true, row, configured, inherit};
  }
  const policy = saved.managed ? saved.policy : modelDraft.policy ?? saved.policy;
  const input = document.getElementById('model-id') as HTMLInputElement;
  const typing = !document.getElementById('model-manual')!.hidden && input.value !== input.defaultValue;
  const model = typing ? input.value.trim() : modelDraft.model ?? saved.model ?? '';
  const configured = catalogModels.find(item => item.configured);
  const requested = saved.requested;
  const fallback = dialogModelExecutor === 'claude'
    ? modelDraft.fallback ?? saved.fallback ?? '' : '';
  if (dialogModelExecutor === 'claude') {
    const effective = requested || model;
    const claudeRow = effective ? catalogModels.find(item => item.model === effective) : configured;
    let effort = modelDraft.effort ?? saved.effort ?? '';
    if (claudeRow?.efforts?.length && effort && !claudeRow.efforts.includes(effort)) effort = '';
    return {policy: 'allow_override' as const, model, effort, fallback, allow_subagents: true,
      row: claudeRow, configured};
  }
  const effective = requested || (policy === 'allow_override' && model);
  const row = effective ? catalogModels.find(item => item.model === effective) : configured;
  let effort = modelDraft.effort ?? saved.effort ?? '';
  const changed = policy !== saved.policy || policy === 'allow_override' && model !== (saved.model || '');
  const advanced = dialogModelExecutor === 'codex' && ['max', 'ultra', 'persistent'].includes(effort);
  if ((changed || requested || advanced) && row && (isDshPanel || row.efforts?.length) && !row.efforts?.includes(effort)) effort = '';
  if (changed && !row && advanced) effort = '';
  const allow_subagents = dialogModelExecutor === 'dsh' ? (modelDraft.allow_subagents ?? saved.allow_subagents) : true;
  return {policy, model, effort, fallback, allow_subagents, row, configured};
}

function editModelSettings(changes: ModelEdits): void {
  const saved = settingsFor(dialogModelExecutor);
  if (Object.hasOwn(changes, 'model')) delete modelDraft.inherit;
  if (changes.inherit) delete modelDraft.model;
  Object.assign(modelDraft, changes);
  if (modelDraft.policy === saved.policy) delete modelDraft.policy;
  if (dialogModelExecutor !== 'agy' && modelDraft.model === (saved.model || '')) delete modelDraft.model;
  if (modelDraft.effort === (saved.effort || '')) delete modelDraft.effort;
  if (modelDraft.fallback === (saved.fallback || '')) delete modelDraft.fallback;
  if (modelDraft.allow_subagents === saved.allow_subagents) delete modelDraft.allow_subagents;
  modelError = '';
  syncModelSettings(true);
}

function syncModelSettings(available: boolean): void {
  const trigger = document.getElementById('model-settings-btn') as HTMLButtonElement;
  const dialog = document.getElementById('model-settings') as HTMLDialogElement;
  const toolbar = settingsFor(toolbarModelExecutor);
  const claude = toolbarModelExecutor === 'claude';
  const agy = toolbarModelExecutor === 'agy';
  const enabled = claude || agy || toolbar.policy === 'allow_override';
  const preset = enabled ? toolbar.model || '' : '';
  const label = agy ? (toolbar.inherit ? tr("沿用对话模型") : preset || tr("使用 CLI 默认模型"))
    : preset || (claude ? tr("跟随配置") : enabled ? tr("自定义") : tr("跟随配置"));
  const effortLabel = toolbar.effort || tr("智能分档");
  trigger.hidden = !available;
  trigger.classList.toggle('has-preset', !!preset);
  trigger.classList.toggle('follows-config', claude ? !preset : agy ? !preset && !toolbar.inherit : toolbar.policy === 'inherit_only');
  trigger.classList.toggle('has-effort', !!toolbar.effort);
  trigger.title = agy ? tr("当前对话的 {0} 模型：{1}", executorLabel(toolbarModelExecutor), label)
    : tr("当前对话的 {0} 模型：{1}，思考强度：{2}", executorLabel(toolbarModelExecutor), label, effortLabel);
  trigger.setAttribute('aria-label', trigger.title);
  document.getElementById('model-entry-brand')!.textContent = executorLabel(toolbarModelExecutor) + ' ';
  document.getElementById('model-entry-value')!.textContent = label;
  const toolbarEffort = document.getElementById('model-entry-effort')!;
  toolbarEffort.textContent = effortLabel;
  toolbarEffort.hidden = agy;
  if (!dialog.open) return;
  const fromChoice = dialog.dataset.pending;
  const agyAllowed = dialogModelExecutor !== 'agy' || state.capabilities?.agy_models === true;
  const valid = modelSettingsEnabled() && agyAllowed && (fromChoice ? fromChoice === state.pending_choice?.dispatch_id && state.executors?.[dialogModelExecutor].available
    : dialog.dataset.empty === 'true' ? emptyModelExecutors().includes(dialogModelExecutor)
    : available && dialogModelExecutor === toolbarModelExecutor);
  if (!valid || dialog.dataset.conversation !== (state.conversation_id || '')) { dialog.close(); return; }
  const saved = settingsFor(dialogModelExecutor);
  const edit = editedModelSettings();
  const singleDispatch = isDshPanel && !!fromChoice;
  const claudeDialog = dialogModelExecutor === 'claude';
  const agyDialog = dialogModelExecutor === 'agy';
  document.getElementById('model-title')!.textContent = agyDialog ? tr("Antigravity 模型") : state.new_chat_defaults
    ? tr("新对话的 {0} 默认模型", executorLabel(dialogModelExecutor)) : tr("{0} 模型", executorLabel(dialogModelExecutor));
  const requested = saved.requested;
  document.getElementById('model-preset-label')!.textContent = (agyDialog ? requested != null : !!requested)
    ? tr("本单指定模型") : tr("默认模型");
  for (const id of ['model-preset-label', 'effort-title', 'next-effort', 'dsh-subagent-title']) {
    const field = document.getElementById(id);
    if (field) field.title = saved.requested || singleDispatch ? tr("仅本单生效")
      : state.new_chat_defaults ? tr("新对话的默认模型") : tr("仅当前对话生效");
  }
  const subSection = document.getElementById('dsh-subagent-section');
  const subToggle = document.getElementById('dsh-allow-subagents') as HTMLButtonElement | null;
  if (subSection && subToggle) {
    subSection.hidden = dialogModelExecutor !== 'dsh';
    subToggle.disabled = choiceBusy || (singleDispatch && state.dsh_allow_subagents === false);
    subToggle.setAttribute('aria-checked', String(edit.allow_subagents));
    const subState = document.getElementById('dsh-subagent-state');
    if (subState) subState.textContent = edit.allow_subagents ? tr("开") : tr("关");
  }
  const custom = agyDialog || claudeDialog || edit.policy === 'allow_override';
  const policyGroup = document.getElementById('model-policy');
  if (policyGroup) policyGroup.hidden = claudeDialog || agyDialog;
  for (const button of dialog.querySelectorAll<HTMLButtonElement>('[data-model-policy]')) {
    button.setAttribute('aria-pressed', String(button.dataset.modelPolicy === edit.policy));
    button.disabled = !!saved.managed || !!saved.requested || singleDispatch || choiceBusy;
    button.setAttribute('aria-disabled', String(button.disabled || choiceBusy));
  }
  document.getElementById('model-managed')!.hidden = !saved.managed;
  const manualToggle = document.getElementById('model-manual-toggle') as HTMLButtonElement;
  manualToggle.hidden = agyDialog ? false : !custom || (!!saved.requested && !claudeDialog);
  manualToggle.disabled = choiceBusy;
  (document.getElementById('model-id') as HTMLInputElement).disabled = choiceBusy;
  const effortSection = document.getElementById('effort-picker');
  if (effortSection) effortSection.hidden = agyDialog;
  const fallbackSection = document.getElementById('claude-fallback-section');
  if (fallbackSection) fallbackSection.hidden = !claudeDialog;
  const fallbackInput = document.getElementById('claude-fallback') as HTMLInputElement | null;
  if (fallbackInput) {
    fallbackInput.disabled = choiceBusy;
    if (document.activeElement !== fallbackInput) {
      fallbackInput.value = edit.fallback || '';
    }
    fallbackInput.defaultValue = edit.fallback || '';
  }
  if (!custom) {
    setModelListOpen(false);
    toggleManualModel(false);
  }
  syncModelSelection(edit.model, agyDialog ? edit.inherit : undefined);
  const status = document.getElementById('model-status')!;
  (document.getElementById('model-confirm') as HTMLButtonElement).disabled = choiceBusy;
  status.textContent = choiceBusy ? tr("正在保存…") : modelError;
  status.hidden = !status.textContent;
  syncEffortOptions();
  if (!dialog.dataset.queried) {
    dialog.dataset.queried = '1';
    void loadModelOptions(dialog);
  }
}

type CatalogModel = {id?: string; model: string; label?: string; efforts?: string[]; configured?: boolean;
  family?: string; familyLabel?: string; variant?: string | null; inherit?: boolean};
const CLAUDE_EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max'];
const demoCatalog: Record<ModelExecutor, CatalogModel[]> = {
  codex: [{model: 'gpt-6.2-astra', efforts: ['low', 'medium', 'high', 'xhigh'], configured: true}],
  dsh: [
    {model: 'deepseek/deepseek-chat', efforts: ['medium', 'high'], configured: true},
    {model: 'deepseek/deepseek-reasoner', efforts: ['medium', 'high']},
  ],
  claude: [{model: 'deepseek-flash[1m]', efforts: CLAUDE_EFFORTS, configured: true}],
  agy: [
    {id: 'gemini-4-neon-high', model: 'gemini-4-neon-high', label: 'Gemini 4 Neon (High)',
     family: 'gemini-4-neon', familyLabel: 'Gemini 4 Neon', variant: 'high', efforts: [], configured: true},
    {id: 'gemini-4-neon-xhigh', model: 'gemini-4-neon-xhigh', label: 'Gemini 4 Neon (XHigh)',
     family: 'gemini-4-neon', familyLabel: 'Gemini 4 Neon', variant: 'xhigh', efforts: []},
    {id: 'claude-opus-5-5-low', model: 'claude-opus-5-5-low', label: 'Claude Opus 5.5 (Low)',
     family: 'claude-opus-5-5', familyLabel: 'Claude Opus 5.5', variant: 'low', efforts: []},
  ],
};
const AGY_VARIANT_LABELS: Record<string, string> = {
  none: "None（无）", low: "Low（低）", medium: "Medium（中）", high: "High（高）",
  xhigh: "XHigh（极高）", max: "Max（最高）",
};
let catalogModels: CatalogModel[] = [];
let unlistedConfiguredModel = '';
function syncEffortOptions(): void {
  const {policy, model, effort, row, configured, inherit} = editedModelSettings();
  const picker = document.getElementById('model-picker-btn') as HTMLButtonElement;
  if (dialogModelExecutor === 'agy') {
    picker.disabled = choiceBusy;
    picker.setAttribute('aria-disabled', String(picker.disabled));
    document.getElementById('model-picker-value')!.textContent = inherit ? tr("沿用对话模型")
      : model ? (catalogModels.find(item => item.model === model)?.label || model) : tr("使用 CLI 默认模型");
    const effortTrigger = document.getElementById('next-effort') as HTMLButtonElement | null;
    if (effortTrigger) effortTrigger.disabled = true;
    document.getElementById('effort-value')!.textContent = tr("智能分档");
    document.getElementById('effort-model')!.textContent = '';
    return;
  }
  const enabled = policy === 'allow_override';
  const preset = enabled && model;
  const requested = settingsFor(dialogModelExecutor).requested;
  picker.disabled = !!requested || !enabled || choiceBusy || !catalogModels.length;
  picker.setAttribute('aria-disabled', String(picker.disabled));
  document.getElementById('model-picker-value')!.textContent = preset
    || (dialogModelExecutor === 'claude' ? configured?.model || tr("选择模型")
      : enabled ? tr("选择模型") : configured?.model || unlistedConfiguredModel || tr("{0} 默认模型", executorLabel(dialogModelExecutor)));
  const trigger = document.getElementById('next-effort') as HTMLButtonElement | null;
  if (!trigger) return;
  const options = document.getElementById('effort-options')!;
  const levels = dialogModelExecutor === 'claude' ? (row?.efforts?.length ? row.efforts : CLAUDE_EFFORTS) : row?.efforts;
  let hasLevels = false;
  for (const button of options.querySelectorAll<HTMLButtonElement>('[data-effort]')) {
    const level = button.dataset.effort!;
    button.hidden = !!level && !levels?.includes(level);
    hasLevels ||= !!level && !button.hidden;
    button.setAttribute('aria-pressed', String(level === effort));
    button.disabled = choiceBusy;
  }
  trigger.disabled = !hasLevels && !effort;
  trigger.setAttribute('aria-disabled', String(trigger.disabled || choiceBusy));
  document.getElementById('effort-value')!.textContent = effort || tr("智能分档");
  const hint = document.getElementById('effort-model')!;
  if (hasLevels) hint.textContent = requested ? tr("仅本单生效") : '';
  else if (dialogModelExecutor === 'claude') hint.textContent = '';
  else if (unlistedConfiguredModel && (requested || preset || unlistedConfiguredModel) === unlistedConfiguredModel)
    hint.textContent = tr("当前 Codex CLI 未列出此模型，请检查 CLI 版本和路径。");
  else hint.textContent = tr("当前模型的可选档位暂不可用");
}

function appendModelOptions(models: CatalogModel[]): void {
  const options = document.getElementById('model-options')!;
  const synthetic = (label: string, inherit: boolean) => {
    const option = document.createElement('button');
    option.type = 'button';
    option.tabIndex = -1;
    option.setAttribute('role', 'option');
    option.dataset.model = '';
    if (inherit) option.dataset.inherit = '1';
    option.textContent = label;
    option.title = label;
    options.append(option);
  };
  if (dialogModelExecutor === 'agy') {
    const settingsDialog = document.getElementById('model-settings') as HTMLDialogElement | null;
    if (settingsDialog?.dataset.pending) synthetic(tr("沿用对话模型"), true);
    synthetic(tr("使用 CLI 默认模型"), false);
    const families: string[] = [];
    const grouped = new Map<string, CatalogModel[]>();
    for (const row of models) {
      const family = row.family || row.model;
      if (!grouped.has(family)) {
        grouped.set(family, []);
        families.push(family);
      }
      grouped.get(family)!.push(row);
    }
    for (const family of families) {
      const rows = grouped.get(family)!;
      const label = rows[0].familyLabel || family;
      const group = document.createElement('div');
      group.setAttribute('role', 'group');
      group.setAttribute('aria-label', label);
      group.className = 'model-option-group';
      const heading = document.createElement('span');
      heading.className = 'model-group-label';
      heading.setAttribute('aria-hidden', 'true');
      heading.textContent = label;
      group.append(heading);
      for (const row of rows) {
        const option = document.createElement('button');
        option.type = 'button';
        option.tabIndex = -1;
        option.setAttribute('role', 'option');
        option.dataset.model = row.model;
        const variant = row.variant ? tr(AGY_VARIANT_LABELS[row.variant] || row.variant) : '';
        option.textContent = variant || row.label || row.model;
        option.title = row.model;
        option.setAttribute('aria-label', variant ? `${label} ${variant}` : (row.label || row.model));
        group.append(option);
      }
      options.append(group);
    }
  } else {
    for (const row of models) {
      const option = document.createElement('button');
      option.type = 'button';
      option.tabIndex = -1;
      option.setAttribute('role', 'option');
      option.dataset.model = row.model;
      option.textContent = row.label || row.model;
      option.title = row.model;
      options.append(option);
    }
  }
  const edit = editedModelSettings();
  syncModelSelection(edit.model, dialogModelExecutor === 'agy' ? edit.inherit : undefined);
}

function toggleManualModel(open: boolean): void {
  const form = document.getElementById('model-manual')!;
  if (open && form.hidden) {
    const input = document.getElementById('model-id') as HTMLInputElement;
    const current = editedModelSettings();
    input.defaultValue = input.value = dialogModelExecutor === 'agy' && current.inherit ? '' : current.model;
    input.placeholder = dialogModelExecutor === 'agy' ? tr("输入模型 ID")
      : input.value ? tr("留空可清除默认模型") : tr("输入模型 ID");
    input.setAttribute('aria-invalid', 'false');
  }
  form.hidden = !open;
  const toggle = document.getElementById('model-manual-toggle')!;
  toggle.setAttribute('aria-expanded', String(open));
  toggle.textContent = open ? tr("从列表选择") : tr("输入模型 ID");
}

let catalogRequest = 0;
async function loadModelOptions(dialog: HTMLDialogElement): Promise<void> {
  if (!modelSettingsEnabled() || (!isDshPanel && !app && !demoMode)) return;
  const request = ++catalogRequest;
  const conversation = state.conversation_id;
  const status = document.getElementById('catalog-status')!;
  catalogModels = [];
  unlistedConfiguredModel = '';
  setModelListOpen(false);
  syncEffortOptions();
  document.getElementById('model-options')!.replaceChildren();
  status.textContent = tr("正在加载模型…");
  const current = () => dialog.open && request === catalogRequest && state.conversation_id === conversation;
  try {
    const cwd = state.pending_choice?.cwd || (isDshPanel ? state.catalog_cwd : conversation === hostConversation ? hostCatalogCwd : '');
    const apiCatalog = dialogModelExecutor === 'claude' || (isDshPanel && !demoMode);
    const toolName = dialogModelExecutor === 'dsh' ? 'list_dsh_models'
      : dialogModelExecutor === 'agy' ? 'list_agy_models' : 'list_codex_models';
    const reply = !demoMode && app && !apiCatalog ? await app.callServerTool({name: toolName,
      arguments: {conversation_id: conversation || '', ...(cwd ? {cwd} : {})}}) : undefined;
    if (!current()) return;
    type ModelCatalog = {models?: unknown; configured?: string | {model?: string | null; requested_model?: string | null; unlistedConfiguredModel?: string};
      unlistedConfiguredModel?: string; fallback?: string | null; reason?: string;
      catalog_status?: string; reason_code?: string | null};
    const params = new URLSearchParams({executor: dialogModelExecutor});
    if (conversation) params.set('conversation_id', conversation);
    if (cwd) params.set('cwd', cwd);
    const catalog = apiCatalog && !demoMode
      ? await dispatchApi<ModelCatalog>('/api/models?' + params, tr("模型目录暂不可用"))
      : reply?.structuredContent as ModelCatalog | undefined;
    if (!current()) return;
    const models = demoMode ? demoCatalog[dialogModelExecutor] : catalog?.models;
    const rows = Array.isArray(models) ? models.map(row => row && typeof row.id === 'string' && !row.model
      ? {...row, model: row.id} : row).filter((row): row is CatalogModel => typeof row?.model === 'string' && !!row.model) : [];
    const configuredModel = typeof catalog?.configured === 'string' ? catalog.configured
      : catalog?.configured && typeof catalog.configured === 'object' ? catalog.configured.model : undefined;
    if (typeof configuredModel === 'string') {
      const configured = rows.find(row => row.model === configuredModel);
      if (configured) configured.configured = true;
      else if (dialogModelExecutor === 'codex') unlistedConfiguredModel = configuredModel;
    }
    if (dialogModelExecutor === 'claude' && typeof catalog?.fallback === 'string' && !state.claude_fallback) {
      state.claude_fallback = catalog.fallback;
      const fallbackInput = document.getElementById('claude-fallback') as HTMLInputElement | null;
      if (fallbackInput && document.activeElement !== fallbackInput) {
        fallbackInput.value = catalog.fallback;
        fallbackInput.defaultValue = catalog.fallback;
      }
    }
    const unlisted = catalog?.unlistedConfiguredModel
      ?? (typeof catalog?.configured === 'object' ? catalog.configured?.unlistedConfiguredModel : undefined);
    if (!reply?.isError && dialogModelExecutor === 'codex' && typeof unlisted === 'string') {
      unlistedConfiguredModel = unlisted;
      syncEffortOptions();
    }
    if (reply?.isError && dialogModelExecutor !== 'agy') throw new Error(tr("模型目录暂不可用"));
    if (!rows.length && dialogModelExecutor === 'claude') {
      status.textContent = typeof catalog?.reason === 'string' && catalog.reason ? catalog.reason : tr("模型目录暂不可用");
      catalogModels = [];
      syncEffortOptions();
      toggleManualModel(true);
      return;
    }
    if (!rows.length && dialogModelExecutor === 'agy') {
      catalogModels = [];
      status.textContent = catalog?.catalog_status === 'unavailable'
        ? tr("目录暂不可用，可手动输入模型 ID") : tr("模型目录不完整");
      syncEffortOptions();
      appendModelOptions([]);
      toggleManualModel(true);
      return;
    }
    if (!rows.length) throw new Error(tr("模型目录暂不可用"));
    if (dialogModelExecutor === 'dsh' || dialogModelExecutor === 'claude') {
      const levels = document.getElementById('effort-options')!;
      for (const level of new Set(rows.flatMap(row => row.efforts || []))) {
        if (Array.from(levels.querySelectorAll<HTMLElement>('[data-effort]')).some(b => b.dataset.effort === level)) continue;
        const button = document.createElement('button');
        button.type = 'button';
        button.dataset.effort = level;
        button.dataset.nativeEffort = '';
        button.textContent = level;
        if (level === 'off') levels.querySelector('[data-effort=""]')!.after(button);
        else levels.append(button);
      }
    }
    catalogModels = rows;
    syncEffortOptions();
    appendModelOptions(rows);
    if (dialogModelExecutor === 'agy') {
      const selected = editedModelSettings();
      const missing = !selected.inherit && !!selected.model && !rows.some(row => row.model === selected.model);
      status.textContent = catalog?.catalog_status === 'partial' ? tr("模型目录不完整")
        : catalog?.catalog_status === 'stale' || catalog?.catalog_status === 'unavailable'
          ? tr("目录暂不可用，可手动输入模型 ID")
          : missing ? tr("当前目录未列出此模型") : '';
    } else {
      status.textContent = '';
    }
  } catch (error) {
    if (!current()) return;
    if (dialogModelExecutor === 'agy') {
      catalogModels = [];
      status.textContent = tr("目录暂不可用，可手动输入模型 ID");
      syncEffortOptions();
      appendModelOptions([]);
      toggleManualModel(true);
      return;
    }
    status.textContent = isDshPanel && error instanceof Error ? error.message : tr("模型目录暂不可用");
    if (!settingsFor(dialogModelExecutor).requested && editedModelSettings().policy === 'allow_override') toggleManualModel(true);
  }
}

function wireModelSettings(): void {
  const trigger = document.getElementById('model-settings-btn');
  const dialog = document.getElementById('model-settings') as HTMLDialogElement | null;
  if (!trigger || !dialog) return;
  const picker = document.getElementById('model-picker')!;
  const pickerButton = document.getElementById('model-picker-btn')!;
  const list = document.getElementById('model-options')!;
  const input = document.getElementById('model-id') as HTMLInputElement;
  const effortButton = document.getElementById('choice-effort');

  const effort = document.getElementById('next-effort') as HTMLButtonElement | null;
  const effortOptions = document.getElementById('effort-options');
  const setEffortOpen = (open: boolean) => {
    if (!effort || !effortOptions) return;
    toggleModelMenu(effort, effortOptions, open);
  };
  if (effort && effortOptions) {
    effort.onclick = () => {
      if (choiceBusy) return;
      setEffortOpen(effortOptions.hidden);
      if (!effortOptions.hidden) effortOptions.querySelector<HTMLElement>('[aria-pressed="true"]:not([hidden])')?.focus();
    };
    effortOptions.onclick = event => {
      const option = (event.target as Element).closest<HTMLButtonElement>('button[data-effort]');
      if (!option || option.disabled || option.hidden || choiceBusy) return;
      setEffortOpen(false);
      effort.focus();
      editModelSettings({effort: option.dataset.effort!});
    };
    const picker = document.getElementById('effort-picker')!;
    picker.onkeydown = event => {
      if (event.key === 'Escape' && !effortOptions.hidden) {
        event.preventDefault();
        event.stopPropagation();
        setEffortOpen(false);
        effort.focus();
      }
    };
    const closeEffortOutside = (event: Event) => {
      if (!effortOptions.hidden && !effort.contains(event.target as Node) && !effortOptions.contains(event.target as Node)) setEffortOpen(false);
    };
    document.addEventListener('pointerdown', closeEffortOutside);
    dialog.addEventListener('focusin', closeEffortOutside);
  }
  const settingsBody = document.getElementById('model-settings-body')!;
  const alignMenus = () => {
    if (!dialog.open) return;
    const bounds = settingsBody.getBoundingClientRect();
    const align = (button: HTMLElement, menu: HTMLElement) => {
      if (menu.hidden) return;
      const anchor = button.getBoundingClientRect();
      if (anchor.bottom <= bounds.top || anchor.top >= bounds.bottom) toggleModelMenu(button, menu, false);
      else positionModelMenu(button, menu);
    };
    align(pickerButton, list);
    if (effort && effortOptions) align(effort, effortOptions);
  };
  window.addEventListener('resize', alignMenus);
  settingsBody.addEventListener('scroll', alignMenus);
  const openSettings = (executor: ModelExecutor, pending = '', empty = false) => {
    if (!modelSettingsEnabled() || choiceBusy
        || (executor === 'agy' && state.capabilities?.agy_models !== true)
        || (empty ? !emptyModelExecutors().includes(executor) : !state.conversation_id)) return;
    dialog.dataset.empty = String(empty);
    dialogModelExecutor = executor;
    dialog.dataset.executor = executor;
    dialog.dataset.pending = pending || (executor === 'codex' && state.pending_choice?.requested_codex_model
      ? state.pending_choice.dispatch_id : '');
    catalogModels = [];
    unlistedConfiguredModel = '';
    const levels = document.getElementById('effort-options');
    levels?.querySelectorAll('[data-native-effort]').forEach(button => button.remove());
    modelDraft = isDshPanel && (executor === 'dsh' || executor === 'claude') ? {...pendingEdits(pending, executor)} : {};
    delete dialog.dataset.queried;
    dialog.dataset.conversation = state.conversation_id || '';
    setEffortOpen(false);
    toggleManualModel(false);
    setModelListOpen(false);
    modelError = '';
    dialog.showModal();
    syncModelSettings(true);
  };
  document.getElementById('empty-model-actions')?.addEventListener('click', event => {
    const executor = (event.target as Element).closest<HTMLElement>('[data-empty-model]')?.dataset.emptyModel;
    if (executor === 'codex' || executor === 'dsh') openSettings(executor, '', true);
  });
  trigger.onclick = () => { if (!trigger.hidden) openSettings(toolbarModelExecutor); };
  if (effortButton) effortButton.onclick = () => openSettings('codex', state.pending_choice?.dispatch_id);
  const dshChoice = document.getElementById('choice-dsh-settings');
  if (dshChoice) dshChoice.onclick = () => openSettings('dsh', state.pending_choice?.dispatch_id);
  const claudeChoice = document.getElementById('choice-claude-settings');
  if (claudeChoice) claudeChoice.onclick = () => openSettings('claude', state.pending_choice?.dispatch_id);
  const agyChoice = document.getElementById('choice-agy-settings');
  if (agyChoice) agyChoice.onclick = () => openSettings('agy', state.pending_choice?.dispatch_id);
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    catalogRequest++;
    modelDraft = {};
    modelError = '';
    setModelListOpen(false);
    setEffortOpen(false);
  });
  document.getElementById('model-policy')!.addEventListener('click', event => {
    const button = (event.target as Element).closest<HTMLButtonElement>('[data-model-policy]');
    const policy = button?.dataset.modelPolicy;
    if ((policy === 'inherit_only' || policy === 'allow_override') && !button?.disabled && !choiceBusy) editModelSettings({policy});
  });
  const openList = (fromEnd = false) => {
    if (choiceBusy) return;
    const edit = editedModelSettings();
    const selected = modelOptions().findIndex(option => dialogModelExecutor === 'agy' && edit.inherit
      ? option.dataset.inherit === '1' : option.dataset.model === edit.model);
    setModelListOpen(true, selected >= 0 ? selected : fromEnd ? -1 : 0);
  };
  pickerButton.onclick = () => { if (list.hidden) openList(); else setModelListOpen(false); };
  pickerButton.onkeydown = event => {
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
    event.preventDefault();
    event.stopPropagation();
    openList(event.key === 'ArrowUp');
  };
  picker.addEventListener('keydown', event => {
    if (list.hidden || !['Escape', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.key === 'Escape') {
      setModelListOpen(false);
      pickerButton.focus();
      return;
    }
    const options = modelOptions();
    const index = options.indexOf(document.activeElement as HTMLButtonElement);
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? options.length - 1
      : Math.max(0, Math.min(options.length - 1, index + (event.key === 'ArrowDown' ? 1 : -1)));
    options[next]?.focus();
  });
  const selectModel = (model: string) => {
    if (choiceBusy) return;
    setModelListOpen(false);
    pickerButton.focus();
    editModelSettings({model});
  };
  list.addEventListener('click', event => {
    const option = (event.target as Element).closest<HTMLButtonElement>('[role="option"]');
    if (!option) return;
    if (option.dataset.inherit === '1') {
      if (choiceBusy) return;
      setModelListOpen(false);
      pickerButton.focus();
      editModelSettings({inherit: true});
      return;
    }
    if (option.dataset.model !== undefined) selectModel(option.dataset.model);
  });
  const closeListOutside = (event: Event) => {
    if (!list.hidden && !picker.contains(event.target as Node)) setModelListOpen(false);
  };
  document.addEventListener('pointerdown', closeListOutside);
  dialog.addEventListener('focusin', closeListOutside);
  document.getElementById('model-manual-toggle')!.onclick = () => {
    if (choiceBusy) return;
    const open = document.getElementById('model-manual')!.hidden;
    toggleManualModel(open);
    modelError = '';
    syncModelSettings(true);
    if (open) input.focus();
  };
  input.oninput = () => {
    input.setAttribute('aria-invalid', 'false');
    modelError = '';
    syncModelSettings(true);
  };
  const fallbackInput = document.getElementById('claude-fallback') as HTMLInputElement | null;
  if (fallbackInput) {
    fallbackInput.oninput = () => {
      fallbackInput.setAttribute('aria-invalid', 'false');
      modelError = '';
      modelDraft.fallback = fallbackInput.value.trim();
      syncModelSettings(true);
    };
  }
  const manualForm = document.getElementById('model-manual') as HTMLFormElement;
  const confirm = document.getElementById('model-confirm') as HTMLButtonElement;
  manualForm.onsubmit = event => {
    event.preventDefault();
    confirm.focus();
  };
  const subToggle = document.getElementById('dsh-allow-subagents') as HTMLButtonElement | null;
  if (subToggle) {
    subToggle.onclick = () => {
      if (choiceBusy || dialogModelExecutor !== 'dsh') return;
      editModelSettings({allow_subagents: !editedModelSettings().allow_subagents});
    };
  }
  confirm.onclick = async () => {
    if (!modelSettingsEnabled() || choiceBusy) return;
    if (!manualForm.hidden && input.value !== input.defaultValue) {
      const model = input.value.replace(/^ +| +$/g, '');
      const valid = dialogModelExecutor === 'claude'
        ? /^[A-Za-z0-9][A-Za-z0-9._:/\[\]+-]{0,127}$/.test(model)
        : /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/.test(model);
      if (model && !valid) {
        modelError = dialogModelExecutor === 'claude'
          ? tr("Claude 模型 ID 须为 1–128 个字符，以英文字母或数字开头，仅支持字母、数字和 ._:/-[]+")
          : tr("模型 ID 须为 1–128 个字符，以英文字母或数字开头，仅支持字母、数字和 ._:/-");
        input.setAttribute('aria-invalid', 'true');
        input.focus();
        syncModelSettings(true);
        return;
      }
      modelDraft.model = model;
    }
    input.setAttribute('aria-invalid', 'false');
    const {policy, model, effort, fallback, allow_subagents} = editedModelSettings();
    if (dialogModelExecutor === 'agy' && !demoMode) {
      const saved = settingsFor('agy');
      const edit = editedModelSettings();
      const dispatchId = dialog.dataset.pending || '';
      const value = edit.inherit ? null : edit.model;
      const changed = dispatchId ? value !== (saved.requested ?? null)
        : (value || '') !== (saved.defaultModel || '');
      if (changed) {
        const args: Record<string, unknown> = {model: value};
        if (dispatchId) args.dispatch_id = dispatchId;
        const ok = await submitSetting('save_agy_model_settings', args);
        if (!ok) return;
      }
      if (dispatchId && state.pending_choice?.dispatch_id === dispatchId) {
        state.pending_choice.requested_agy_model = value;
      } else if (!dispatchId) {
        state.default_agy_model = (value as string) || null;
      }
      if (dialog.open) dialog.close();
      lastFingerprint = '';
      render();
      if (isDshPanel) void pollNow();
      return;
    }
    if (dialogModelExecutor === 'claude' && !demoMode) {
      const saved = settingsFor('claude');
      const draft = modelDraft;
      const dispatchId = dialog.dataset.pending || '';
      const calls: Array<[string, Record<string, unknown>]> = [];
      if (model !== (saved.model || '')) calls.push(['claude_model', {model}]);
      if (effort !== (saved.effort || '')) calls.push(['claude_effort', {effort}]);
      if (fallback !== (saved.fallback || '')) calls.push(['claude_fallback', {fallback}]);
      if (calls.length) {
        choiceBusy = true;
        modelError = '';
        syncModelSettings(true);
        try {
          for (const [action, body] of calls) {
            await dispatchApi('/api/dispatch/settings', tr("保存失败，请重试"), {
              conversation_id: state.conversation_id || '', action, ...body,
              ...(dispatchId ? {dispatch_id: dispatchId} : {}),
            });
          }
          state.default_claude_model = model || null;
          state.next_claude_effort = effort || null;
          state.claude_fallback = fallback || null;
          if (dispatchId && state.pending_choice?.dispatch_id === dispatchId) {
            state.pending_choice.requested_claude_model = model || null;
            state.pending_choice.requested_claude_effort = effort || null;
            state.pending_choice.requested_claude_fallback = fallback || null;
          }
        } catch (error) {
          modelError = error instanceof Error ? error.message : tr("保存失败，请重试");
          choiceBusy = false;
          syncModelSettings(true);
          return;
        }
        choiceBusy = false;
      }
      if (dialog.open && draft === modelDraft) dialog.close();
      lastFingerprint = '';
      render();
      if (isDshPanel) void pollNow();
      return;
    }
    if (isDshPanel && dialog.dataset.pending) {
      const dispatchId = dialog.dataset.pending;
      if (state.pending_choice?.dispatch_id !== dispatchId || !dshConversationBound()) return;
      const values = pendingModelDraft?.dispatchId === dispatchId ? pendingModelDraft.values : {};
      values[dialogModelExecutor] = {
        ...(policy === 'allow_override' && !settingsFor(dialogModelExecutor).requested && {model}),
        effort,
        ...(dialogModelExecutor === 'dsh' && {allow_subagents}),
      };
      pendingModelDraft = {dispatchId, values};
      dialog.close();
      render();
      return;
    }
    if (demoMode) {
      if (dialogModelExecutor === 'claude') {
        state.default_claude_model = model || null;
        state.next_claude_effort = effort || null;
        state.claude_fallback = fallback || null;
      } else if (dialogModelExecutor === 'dsh') {
        state.dsh_model_policy = policy;
        if (policy === 'allow_override') state.default_dsh_model = model;
        state.next_dsh_effort = effort;
        state.dsh_allow_subagents = allow_subagents;
      } else if (dialogModelExecutor === 'agy') {
        const edit = editedModelSettings();
        const dispatchId = dialog.dataset.pending || '';
        if (dispatchId && state.pending_choice?.dispatch_id === dispatchId) {
          state.pending_choice.requested_agy_model = edit.inherit ? null : edit.model;
        } else {
          state.default_agy_model = edit.model || null;
        }
      } else {
        state.codex_model_policy = policy;
        if (policy === 'allow_override') state.default_codex_model = model;
        state.next_codex_effort = effort;
      }
      dialog.close();
      render();
      return;
    }
    const saved = settingsFor(dialogModelExecutor);
    const changes: Record<string, unknown> = {};
    if (policy && policy !== saved.policy) changes.policy = policy;
    if (policy === 'allow_override' && model !== (saved.model || '')) changes.model = model;
    if (effort !== (saved.effort || '')) changes.effort = effort;
    if (dialogModelExecutor === 'dsh' && allow_subagents !== saved.allow_subagents) changes.allow_subagents = allow_subagents;
    const draft = modelDraft;
    const tool = state.new_chat_defaults ? 'save_new_chat_models'
      : dialogModelExecutor === 'dsh' ? 'save_dsh_model_settings' : 'save_codex_model_settings';
    const args = saved.requested ? {dispatch_id: dialog.dataset.pending, effort}
      : state.new_chat_defaults ? {...changes, executor: dialogModelExecutor} : changes;
    if (!Object.keys(changes).length || await submitSetting(tool, args)) {
      if (dialog.open && draft === modelDraft) dialog.close();
    }
  };
}

async function requestStop(run: StopTarget): Promise<void> {
  const epoch = stateEpoch;
  let result: {requested?: boolean; error?: unknown} | undefined;
  if (isWebMode) {
    const response = await fetch('/api/dispatch/stop', {method:'POST',
      headers: writeHeaders('stop'), body:JSON.stringify(run)});
    result = await response.json();
    if (handleWriteFailure(response.status, result)) throw Error(tr("写权限已失效，请重新加载面板"));
  } else if (app && connected) {
    const reply = await app.callServerTool({name:'cancel_monitor_dispatch', arguments:run});
    result = reply.structuredContent;
  }
  if (!result?.requested) throw Error(String(result?.error || tr("终止失败，请刷新面板后重试")));
  if (epoch === stateEpoch) { lastFingerprint = ''; void pollNow(); }
}

function replyTurn(parent: string) {
  return state.sessions?.find(s => s.session_id === selectedSid)?.turns.find(t => t.dispatch_id === parent);
}

function editQuestion(form: HTMLFormElement, control: HTMLButtonElement | HTMLTextAreaElement): void {
  const draft = questionDrafts.get(form.dataset.question!)!;
  if (!draft.question || control.matches(':disabled')) return;
  const i = Number(control.closest<HTMLElement>('[data-item]')!.dataset.item);
  const item = draft.question.questions[i];
  const answer = draft.answers[i] ||= {selected:[], text:''};
  const multi = item.multiSelect || item.multi_select;
  // These native requests accept exactly one label or one typed answer.
  const exclusive = draft.question.kind === 'approval' || (!multi && draft.question.source === 'dsh_question');
  if (control instanceof HTMLTextAreaElement) {
    if (answer.text === control.value) return;
    answer.text = control.value;
    if (exclusive && answer.text.trim()) answer.selected = [];
  } else {
    const label = item.options![Number(control.dataset.choice)].label;
    if (answer.selected.includes(label)) answer.selected = answer.selected.filter(v => v !== label);
    else {
      answer.selected = multi ? [...answer.selected, label] : [label];
      if (exclusive) answer.text = '';
    }
  }
  draft.replyId = '';
  draft.error = '';
  syncQuestion(form);
}

async function sendQuestion(form: HTMLFormElement): Promise<void> {
  const draft = questionDrafts.get(form.dataset.question!)!;
  const {address} = draft;
  const turn = replyTurn(address.dispatch_id);
  const question = turn?.pending_questions?.find(p => p.question_id === address.question_id);
  if (!question || turn?.conversation_id !== address.conversation_id || draft.sending ||
      form.querySelector<HTMLButtonElement>('[type=submit]')!.disabled) return;
  const answers = Object.fromEntries(question.questions.map((item, i) =>
    [item.id ?? String(i + 1), {answers:answerValues(draft.answers[i])}]));
  draft.replyId ||= crypto.randomUUID();
  const args = {...address, answers, reply_id:draft.replyId, attempt_id:question.attempt_id,
    expected_question_revision:question.revision, origin:'panel'};
  draft.sending = true;
  draft.error = '';
  syncQuestion(form);
  try {
    let result: {reply_receipt?: QuestionReceipt; error?: string} | undefined;
    if (isWebMode) {
      const response = await fetch('/api/dispatch/question/reply', {method:'POST',
        headers: writeHeaders('question_reply'), body:JSON.stringify(args)});
      result = await response.json();
      if (handleWriteFailure(response.status, result)) throw Error(tr("写权限已失效，请重新加载面板"));
      if (!response.ok) throw Error(result?.error || tr("提交失败，请重试"));
    } else {
      if (!app || !connected) throw Error(tr("面板尚未连接，请稍后重试"));
      const response = await app.callServerTool({name:'reply_to_monitor_question', arguments:args});
      result = response.structuredContent;
      if (response.isError) throw Error(result?.error || tr("提交失败，请重试"));
    }
    const receipt = result?.reply_receipt;
    if (!receipt || receipt.reply_id !== args.reply_id || questionKey(receipt) !== questionKey(address) ||
        receipt.attempt_id !== question.attempt_id) throw Error(tr("未收到匹配的答题回执，请重试"));
    recordReceipt(receipt);
  } catch (error) {
    if (!draft.receipt || draft.receipt.reply_id !== args.reply_id) draft.error = error instanceof Error ? error.message : String(error);
  } finally {
    draft.sending = false;
    render();
    stateEpoch++;
    lastFingerprint = '';
    void pollNow();
  }
}

const steerNotices = new Map<string, string>();

function canSteer(turn?: Turn): boolean {
  return !!turn?.dispatch_id && !!turn.conversation_id
    && (turn.worker_running === true || turn.status === 'running')
    && !turn.pending_questions?.length;
}

function syncReply(form: HTMLFormElement): void {
  const parent = form.dataset.parent!;
  const turn = replyTurn(parent);
  const draft = replyDrafts.get(parent);
  const input = form.querySelector('textarea')!;
  const text = draft?.text || '';
  const drawer = form.closest<HTMLDetailsElement>('.reply-drawer');
  if (drawer) {
    drawer.querySelector('summary small')!.textContent = text ? tr("草稿") : '';
    if (draft?.error) drawer.open = true;
  }
  if (input.value !== text) input.value = text;
  input.readOnly = !!draft?.sending;
  input.setCustomValidity(text.trim() ? '' : tr("请先填写回复。"));
  const steering = !canContinue(turn) && canSteer(turn);
  const queued = steering && (turn?.executor === "claude" || turn?.executor === "agy");
  const sentSteer = steering && steerNotices.has(parent);
  form.dataset.mode = steering ? 'steer' : canContinue(turn) ? 'continue' : 'idle';
  form.dataset.steerSent = sentSteer ? '1' : '0';
  input.placeholder = queued ? tr("写下下一轮的指令…") : steering ? tr("输入插队补充指令，将在下一步介入…") : tr("写下给执行器的回复…");
  const button = form.querySelector('button')!;
  button.disabled = (!canContinue(turn) && !steering) || input.readOnly;
  button.textContent = input.readOnly ? tr("发送中…") : queued ? tr("安排下一轮") : steering ? tr("插队发送") : tr("回复并继续");
  form.querySelector('small')!.textContent = canContinue(turn)
    ? tr("发送后，将在原会话开始下一轮。")
    : steering
      ? (steerNotices.get(parent) || (queued ? tr("本轮结束后，将在原会话开始下一轮。") : tr("本轮正在执行，发送后将在下一步插队介入。")))
      : turn?.worker_running || turn?.status === 'running'
        ? tr("本轮正在执行，可先写草稿。需要你确认时会提醒你，本轮结束后也可以继续。")
        : tr("请从最新可续跑轮次发送");
  const error = form.querySelector('p')!;
  error.textContent = draft?.error || '';
  error.hidden = !error.textContent;
}

async function sendReply(form: HTMLFormElement): Promise<void> {
  const parent = form.dataset.parent!;
  const draft = replyDrafts.get(parent);
  const turn = replyTurn(parent);
  const continuing = canContinue(turn);
  const steering = !continuing && canSteer(turn);
  if ((!continuing && !steering) || !turn?.conversation_id || !draft?.text.trim() || draft.sending) return;
  draft.dispatchId ||= crypto.randomUUID();
  draft.sending = true;
  draft.error = '';
  steerNotices.delete(parent);
  syncReply(form);
  try {
    if (steering) {
      const steerArgs = {
        dispatch_id: parent, steer_id: draft.dispatchId, conversation_id: turn.conversation_id,
        message: draft.text, delivery_mode: turn.executor === 'claude' || turn.executor === 'agy' ? 'followup' : 'steer', fallback: 'continue', origin: 'panel',
      };
      type SteerResult = { steer_receipt?: { steer_id: string; delivery_state?: string; child_dispatch_id?: string }; error?: string };
      let result: SteerResult | undefined;
      if (isWebMode) {
        const response = await fetch('/api/dispatch/steer', {method:'POST',
          headers: writeHeaders('steer'), body:JSON.stringify(steerArgs)});
        result = await response.json();
        if (handleWriteFailure(response.status, result)) throw Error(tr("写权限已失效，请重新加载面板"));
        if (!response.ok) throw Error(result?.error || tr("发送失败，请重试"));
      } else {
        if (!app || !connected) throw Error(tr("面板尚未连接，请稍后重试"));
        const response = await app.callServerTool({name:'steer_monitor_dispatch', arguments:steerArgs});
        result = response.structuredContent as SteerResult;
        if (response.isError) throw Error(result?.error || tr("发送失败，请重试"));
      }
      const receipt = result?.steer_receipt;
      if (!receipt || receipt.steer_id !== steerArgs.steer_id) throw Error(result?.error || tr("未收到匹配的插队回执，请重试"));
      replyDrafts.delete(parent);
      if (receipt.child_dispatch_id) {
        pinnedTarget = {dispatchId: receipt.child_dispatch_id};
        pinResolved = false;
        runningAtPinRelease = null;
      } else {
        steerNotices.set(parent, turn.executor === "claude" || turn.executor === "agy" ? tr("已安排下一轮。") : tr("插队指令已提交，将在下一步介入。"));
      }
      stateEpoch++;
      lastFingerprint = '';
      render();
      void pollNow();
      return;
    }
    const args = {parent_dispatch_id:parent, dispatch_id:draft.dispatchId, conversation_id:turn.conversation_id,
      expected_parent_revision:turn.continue_revision || '', reply:draft.text, origin:'panel'};
    type ReplyResult = DashboardState & {dispatch_receipt?: {dispatch_id:string}; error?:string};
    let result: ReplyResult | undefined;
    if (isWebMode) {
      const response = await fetch('/api/dispatch/continue', {method:'POST',
        headers: writeHeaders('continue'), body:JSON.stringify(args)});
      result = await response.json();
      if (handleWriteFailure(response.status, result)) throw Error(tr("写权限已失效，请重新加载面板"));
      if (!response.ok) throw Error(result?.error || tr("发送失败，请重试"));
    } else {
      if (!app || !connected) throw Error(tr("面板尚未连接，请稍后重试"));
      const response = await app.callServerTool({name:'continue_monitor_dispatch', arguments:args});
      result = response.structuredContent as ReplyResult;
      if (response.isError) throw Error(result?.error || tr("发送失败，请重试"));
    }
    if (result?.dispatch_receipt?.dispatch_id !== args.dispatch_id) throw Error(result?.error || tr("未收到匹配的派单回执，请重试"));
    replyDrafts.delete(parent);
    if (hostConversation && hostConversation !== args.conversation_id) return;
    turn.can_continue = false;
    pinnedTarget = {dispatchId:args.dispatch_id};
    pinResolved = false;
    runningAtPinRelease = null;
    stateEpoch++;
    lastFingerprint = '';
    if (isDashboardState(result)) applyIncoming({...result, focus_dispatch_id:args.dispatch_id});
    else render();
    void pollNow();
  } catch (error) {
    draft.error = error instanceof Error ? error.message : String(error);
    lastFingerprint = '';
    void pollNow();
  } finally {
    draft.sending = false;
    const current = document.querySelector<HTMLFormElement>(`form[data-parent="${CSS.escape(parent)}"]`);
    if (current) syncReply(current);
  }
}

function wireFollowupHint(): void {
  const bar = document.getElementById('dispatch-followup');
  const button = document.getElementById('followup-help');
  const tip = document.getElementById('followup-tip');
  if (!bar || !button || !tip) return;
  let pinned = false;
  const position = () => {
    if (tip.hidden) return;
    const anchor = button.parentElement!.getBoundingClientRect();
    const left = Math.min(anchor.left, window.innerWidth - tip.offsetWidth - 8);
    const below = anchor.bottom - 3;
    const top = below + tip.offsetHeight <= window.innerHeight - 8 ? below : anchor.top - tip.offsetHeight;
    tip.style.left = Math.max(8, left) + 'px';
    tip.style.top = Math.max(8, top) + 'px';
  };
  window.addEventListener('resize', position);
  const show = (visible: boolean) => {
    if (visible) {
      tip.hidden = false;
      tip.showPopover();
      position();
    } else {
      tip.hidePopover();
      tip.hidden = true;
    }
    button.setAttribute('aria-expanded', String(visible));
    if (!visible) pinned = false;
  };
  button.addEventListener('pointerenter', event => { if (event.pointerType !== 'touch') show(true); });
  button.addEventListener('focus', () => show(true));
  button.addEventListener('blur', () => show(false));
  button.addEventListener('click', () => { pinned = !pinned; show(pinned); });
  bar.addEventListener('pointerleave', () => {
    if (!pinned && !button.matches(':focus-visible')) show(false);
  });
  document.addEventListener('pointerdown', event => { if (!tip.hidden && !bar.contains(event.target as Node)) show(false); });
  document.addEventListener('keydown', event => { if (event.key === 'Escape' && !tip.hidden) show(false); });
}

function resolveConversationTarget(sid: string): Target | undefined {
  if (!conversationGovernanceEnabled()) return;
  const session = state.sessions?.find(s => s.session_id === sid);
  if (!session || !session.dispatch_ids?.length) return;
  const turns = session.turns || [];
  const last = turns.at(-1);
  // The latest displayed turn decides whether the row is unambiguous. A row
  // whose last dispatch lost its owner is never repaired from the current page.
  if (last?.dispatch_id && !turnOwner(session, last)) return;
  const turn = [...turns].reverse().find(t => !!t.dispatch_id && !!turnOwner(session, t));
  if (!turn?.dispatch_id) return;
  const owner = turnOwner(session, turn);
  if (!owner) return;
  const running = turn.status === 'running' || turn.worker_running;
  const stop = dispatchEnabled() && running && !!turn.cancel_token
    ? {dispatch_id: turn.dispatch_id, run_token: turn.cancel_token, conversation_id: owner, all_history: allHistory}
    : undefined;
  return {
    title: taskTitle(session), session_id: sid, dispatch_id: turn.dispatch_id,
    conversation_id: owner, all_history: allHistory, stop,
    mode: isWebMode ? 'monitor_only' : undefined,
    // DSH does not offer a stop action here, so explain why deleting is unavailable.
    blockedReason: isDshPanel && running ? tr("任务运行中，结束后可删除") : undefined,
  };
}

async function requestConversationDeletion(target: Target, confirmation: string): Promise<DeleteReply> {
  if (!conversationGovernanceEnabled()) throw Error(tr("当前面板不允许删除任务记录"));
  const body = {
    conversation_id: target.conversation_id, dispatch_id: target.dispatch_id,
    session_id: target.session_id, mode: target.mode, all_history: target.all_history,
    confirmation,
  };
  let result: DeleteReply | null | undefined;
  let status = 0;
  if (isWebMode) {
    const response = await fetch('/api/conversation/delete', {
      method: 'POST', headers: writeHeaders('delete'),
      body: JSON.stringify(body),
    }).catch(() => { throw Error(tr("删除服务暂时不可用，请稍后重试")); });
    status = response.status;
    result = await response.json().catch(() => null);
    if (handleWriteFailure(status, result)) throw Error(tr("写权限已失效，请重新加载面板"));
  } else if (app && connected) {
    const reply = await app.callServerTool({name: 'delete_monitor_chat', arguments: body});
    result = reply.structuredContent as DeleteReply | undefined;
  } else {
    throw Error(tr("面板尚未连接，请稍后重试"));
  }
  if (!result || typeof result !== 'object' || Array.isArray(result)) {
    const failure = Error(status === 403 ? tr("请求来源无效，请刷新面板后重试") : tr("删除服务返回了无效响应")) as
      Error & {code?: string; reason?: string};
    failure.code = status === 403 ? 'forbidden' : 'invalid_response';
    throw failure;
  }
  if (result.error || (!isWebMode && !app) || (isWebMode && status >= 400)) {
    const failure = Error(result.error || `${tr("删除未完成")} (HTTP ${status || 0})`) as
      Error & {code?: string; reason?: string};
    failure.code = result.code;
    failure.reason = result.reason;
    throw failure;
  }
  return result;
}

function applyConversationDeletion(target: Target, ids: string[]): void {
  stateEpoch++;
  state.sessions = state.sessions?.filter(s => {
    if (!ids.some(id => matchesDispatch(s, id))) return true;
    // A native row can keep turns from another owner or residual records.
    // Only drop it locally when every dispatch it represents was confirmed.
    return (s.dispatch_ids || []).some(id => !ids.includes(id));
  });
  if (pinnedTarget?.sessionId === target.session_id || ids.includes(pinnedTarget?.dispatchId || '')) pinnedTarget = null;
  lastFingerprint = '';
  render();
  void pollNow();
}

function wireControls(): void {
  wireFollowupHint();
  const feed = document.getElementById('chat-feed');
  document.addEventListener?.('selectionchange', () => {
    const selection = window.getSelection?.();
    if (feedUpdateDeferred && (!selection || selection.isCollapsed || !feed?.contains(selection.anchorNode))) render();
  });
  function fillDisclosure(detail: HTMLDetailsElement) {
    if (detail.matches('.step-box')) openDetail(detail);
    if (detail.matches('.trace-drawer')) detail.querySelectorAll<HTMLDetailsElement>('.step-box[open]').forEach(openDetail);
  }
  feed?.addEventListener('click', event => {
    const detail = (event.target as Element).closest('summary')?.parentElement as HTMLDetailsElement | null;
    if (detail && !detail.open) {
      fillDisclosure(detail);
      if (detail.classList.contains('reply-drawer')) requestAnimationFrame(() => {
        if (detail.open && detail.isConnected) {
          detail.querySelector('textarea')?.focus({preventScroll:true});
          detail.scrollIntoView({block:'nearest'});
        }
      });
    }
  });
  feed?.addEventListener('toggle', event => {
    const detail = event.target as HTMLDetailsElement;
    if (detail.open && !detail.parentElement?.closest('details:not([open])')) fillDisclosure(detail);
  }, true);
  feed?.addEventListener('scroll', event => {
    const el = event.target as HTMLElement;
    if (!lastRenderedSid || !el.matches?.('.step-out, .diff-view, .prompt-full') || el.closest('details:not([open])')) return;
    const key = el.closest<HTMLElement>('details[data-key]')?.dataset.key;
    if (!key) return;
    const saved = taskLogDetails.get(lastRenderedSid) || {open:[], inner:new Map<string, number>()};
    saved.inner.set(scrollKey(el, key), el.scrollTop);
    taskLogDetails.set(lastRenderedSid, saved);
  }, true);
  feed?.addEventListener('focusout', event => {
    rememberEditor(event.target as HTMLTextAreaElement);
  });
  document.getElementById('question-notices')?.addEventListener('click', event => {
    const button = (event.target as Element).closest<HTMLButtonElement>('[data-target-question]');
    const notice = state.pending_questions?.find(n => questionKey(n) === button?.dataset.targetQuestion);
    if (!notice) return;
    selectSession(notice.session_id);
    targetQuestion = questionKey(notice);
    revealQuestion();
    if (targetQuestion) {
      // The bounded history snapshot can contain the notice but omit its turn.
      pinnedTarget = {sessionId:notice.session_id, dispatchId:notice.dispatch_id};
      pinResolved = false;
      if (!hostConversation) viewedConversation = notice.conversation_id;
      stateEpoch++;
      lastFingerprint = '';
      void pollNow();
    }
  });
  feed?.addEventListener('click', event => {
    const option = (event.target as Element).closest<HTMLButtonElement>('[data-choice]');
    if (option?.form) editQuestion(option.form, option);
  });
  feed?.addEventListener('input', event => {
    const input = event.target as HTMLTextAreaElement;
    if (input.form?.dataset.question) {
      editQuestion(input.form, input);
      return;
    }
    const form = input.closest<HTMLFormElement>('form[data-parent]');
    if (!form || !input.matches('textarea')) return;
    const parent = form.dataset.parent!;
    steerNotices.delete(parent);
    if (input.value !== replyDrafts.get(parent)?.text) {
      if (input.value) replyDrafts.set(parent, {text:input.value, dispatchId:'', error:'', sending:false});
      else replyDrafts.delete(parent);
    }
    syncReply(form);
  });
  feed?.addEventListener('keydown', event => {
    const input = event.target as HTMLTextAreaElement;
    if (input.matches('textarea') && event.key === 'Enter' && (event.ctrlKey || event.metaKey) && !event.isComposing) {
      event.preventDefault();
      const submit = input.form?.querySelector<HTMLButtonElement>('[type=submit]');
      if (submit && !submit.disabled) input.form?.requestSubmit(submit);
    }
  });
  feed?.addEventListener('submit', event => {
    event.preventDefault();
    if (!dispatchEnabled()) return;
    const form = event.target as HTMLFormElement;
    if (form.dataset.question) void sendQuestion(form);
    else void sendReply(form);
  });
  document.getElementById('mt-heading')?.addEventListener('click', () => {
    deckFolded = !document.getElementById('multi-deck-list')?.hidden;
    render();
  });
  document.getElementById('mt-expand-btn')?.addEventListener('click', () => {
    deckExpanded = !deckExpanded;
    render();
  });
  const deckList = document.getElementById('multi-deck-list');
  if (deckList) deckList.onclick = event => {
    const card = (event.target as Element).closest<HTMLButtonElement>('.mt-card');
    if (card?.dataset.sid) selectSession(card.dataset.sid);
  };
  if (!forceReadOnly) wireModelSettings();
  wireOverflowMenu();
  if (isWebMode) wireProjectGovernance();
  // Wire once at boot. Governance capability can arrive later through polling,
  // so it must not decide whether the document-level delegate exists.
  refreshConversationMenu = wireConversationMenu(
    sid => demoMode ? undefined : resolveConversationTarget(sid),
    requestConversationDeletion, applyConversationDeletion, requestStop, () => dispatchEnabled(),
    () => { lastFingerprint = ''; void pollNow(); });
  const codexIcon = document.getElementById('route-codex-icon');
  if (codexIcon) codexIcon.innerHTML = MINI_OPENAI_SVG;
  const agyRouteIcon = document.getElementById('route-agy-icon');
  if (agyRouteIcon) agyRouteIcon.innerHTML = MINI_GEMINI_SVG;
  const claudeIcon = document.getElementById("choice-claude");
  if (claudeIcon) claudeIcon.innerHTML = executorIcon("claude");
  const agyIcon = document.getElementById("choice-agy");
  if (agyIcon) agyIcon.innerHTML = executorIcon("agy");
  document.addEventListener?.('click', event => {
    const projectButton = (event.target as Element).closest<HTMLButtonElement>('[data-project-hide],[data-project-restore],[data-show-hidden]');
    if (projectButton) {
      event.preventDefault();
      event.stopPropagation();
      void handleProjectAction(projectButton);
      return;
    }
    const stop = (event.target as Element).closest<HTMLButtonElement>('[data-stop-job]');
    if (stop && dispatchEnabled()) {
      const token = stop.dataset.run!;
      if (stopFeedback.get(token)?.pending) return;
      stopFeedback.set(token, {pending:true, message:tr("正在中止…")});
      stop.textContent = tr("正在中止…");
      stop.disabled = true;
      void requestStop({dispatch_id:stop.dataset.stopJob!, run_token:stop.dataset.run!,
        conversation_id:hostConversation || viewedConversation || state.conversation_id || '', all_history:allHistory,
      }).catch(error => {
        stopFeedback.set(token, {pending:false, message:String(error.message || tr("中止失败，请重试"))});
        render();
      });
      return;
    }
    const text = (event.target as Element).closest<HTMLButtonElement>('button[data-text-field]');
    if (text) { void loadTurnText(text); return; }
    const older = (event.target as Element).closest<HTMLButtonElement>('.older-events[data-before]');
    if (older) { void loadEarlier(older); return; }
    const trace = (event.target as Element).closest('summary.trace-summary')?.parentElement as HTMLDetailsElement | null;
    if (trace?.dataset.key) userToggledTraces.set(trace.dataset.key, !trace.open);
    const header = (event.target as Element).closest<HTMLElement>('.task-group,.proj-head');
    const group = header?.parentElement as HTMLDetailsElement | null;
    if (!group?.dataset.key) return;
    event.preventDefault();
    const open = !group.open;
    userToggledGroups.set(group.dataset.key, open);
    document.querySelectorAll<HTMLDetailsElement>('.task-section,.proj-group').forEach(el => {
      if (el.dataset.key === group.dataset.key) el.open = open;
    });
  });
  document.querySelectorAll<HTMLButtonElement>('[data-route-pick], [data-pick]').forEach((btn) => {
    btn.onclick = () => {
      const executor = (btn.dataset.pick || btn.dataset.routePick) as Executor;
      if (btn.dataset.pick && state.pending_choice) {
        void confirmDispatch(executor);
      } else if (btn.dataset.routePick) {
        void submitSetting('set_monitor_executor', { executor });
      }
    };
  });
  function saveSpeed(speed: CodexSpeed): void {
    void submitSetting('set_codex_dispatch_speed', { speed,
      ...(state.pending_choice ? { dispatch_id: state.pending_choice.dispatch_id } : {}) });
  }
  const choiceFast = document.getElementById('choice-fast') as HTMLButtonElement | null;
  if (choiceFast) choiceFast.onclick = () => {
    const pending = state.pending_choice;
    if (!pending) return;
    choiceSpeedDraft = {dispatchId: pending.dispatch_id, fast: !choiceFastEnabled(pending)};
    render();
  };
  document.querySelectorAll<HTMLButtonElement>('[data-fast]').forEach((btn) => {
    btn.onclick = () => saveSpeed(btn.getAttribute('aria-checked') === 'true' ? 'standard' : 'fast');
  });
  document.querySelectorAll<HTMLButtonElement>('[data-reset-speed]').forEach((btn) => {
    btn.onclick = () => saveSpeed('inherit');
  });
  document.querySelectorAll<HTMLButtonElement>('[data-retry]').forEach((btn) => {
    btn.onclick = () => { refreshExecutors = true; lastFingerprint = ''; choiceError = ''; void pollNow(); };
  });
  const dialog = document.getElementById('first-choice') as HTMLDialogElement | null;
  if (dialog) {
    const later = () => {
      if (choiceBusy || !state.pending_choice) return;
      deferredDispatch = state.pending_choice.dispatch_id;
      render();
    };
    dialog.oncancel = (event) => { event.preventDefault(); later(); };
    const defer = document.getElementById('defer-dsh-choice');
    if (defer) defer.onclick = later;
    document.getElementById('cancel-pending')!.onclick = () => {
      if (state.pending_choice) void submitSetting('cancel_pending_dispatch', {dispatch_id: state.pending_choice.dispatch_id});
    };
    document.getElementById('reopen-choice')!.onclick = () => { deferredDispatch = ''; render(); };
  }
  for (const [id, icon] of [['choice-source', GEMINI_SVG], ['choice-codex', OPENAI_SVG], ['choice-dsh', DSH_SVG], ['choice-agy', GEMINI_SVG]]) {
    const node = document.getElementById(id);
    if (node) node.innerHTML = icon;
  }
  const followBtn = document.getElementById('follow-btn');
  if (followBtn) {
    syncFollowUi();
    followBtn.onclick = () => {
      pinnedTarget = null;
      runningAtPinRelease = null;
      autoFollow = !autoFollow;
      inspectedSession = null;
      if (state.conversation_id) {
        try { localStorage.setItem('ag_monitor_follow:' + state.conversation_id, autoFollow ? 'on' : 'off'); } catch { /* optional */ }
      }
      syncFollowUi();
      render();
    };
  }
  const picker = document.getElementById('task-picker') as HTMLDetailsElement | null;
  if (picker) {
    const trigger = document.getElementById('task-trigger')!;
    const menu = document.getElementById('task-options')!;
    const history = document.getElementById('mt-history-btn');
    if (history) {
      history.onclick = () => {
        picker.open = !picker.open;
        if (picker.open) document.getElementById('picker-search')?.focus({preventScroll:true});
      };
      picker.addEventListener('toggle', () => history.setAttribute('aria-expanded', String(picker.open)));
    }
    const close = () => {
      picker.open = false;
      const opener = history && !document.getElementById('multi-task-deck')?.hidden ? history : trigger;
      opener.focus({preventScroll:true});
    };
    menu.onclick = event => {
      const item = (event.target as Element).closest<HTMLButtonElement>('button[data-sid]');
      if (item?.dataset.sid) { close(); selectSession(item.dataset.sid); }
    };
    picker.onkeydown = event => {
      if (event.key === 'Escape' && picker.open) { event.preventDefault(); close(); return; }
      if ((event.target as HTMLElement).matches('input,select') || !['ArrowDown','ArrowUp','Home','End'].includes(event.key)) return;
      const items = [...menu.querySelectorAll<HTMLElement>('.task-group, .task-section[open] .task-option')];
      if (!items.length) return;
      event.preventDefault();
      const wasOpen = picker.open;
      picker.open = true;
      const idx = items.indexOf(document.activeElement as HTMLButtonElement);
      const active = items.findIndex(b => b.getAttribute('aria-current') === 'true');
      if (event.key === 'Home') items[0].focus();
      else if (event.key === 'End') items[items.length - 1].focus();
      else if (!wasOpen || idx < 0) items[Math.max(0, active)].focus();
      else items[(idx + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length].focus();
    };
    picker.addEventListener('focusout', event => {
      if (event.relatedTarget && !(event.relatedTarget as Element).closest('#mt-history-btn,#conversation-menu,#delete-dialog') && !picker.contains(event.relatedTarget as Node)) picker.open = false;
    });
    document.addEventListener('pointerdown', event => {
      if (picker.open && !(event.target as Element).closest('#mt-history-btn,#conversation-menu,#delete-dialog') && !picker.contains(event.target as Node)) picker.open = false;
    });
  }
  const searches = [...document.querySelectorAll<HTMLInputElement>('#side-search, #picker-search')];
  for (const box of searches) {
    box.oninput = () => {
      if (choiceBusy) { box.value = searchQuery; return; }
      searchQuery = box.value.slice(0, 240);
      for (const other of searches) other.value = searchQuery;
      stateEpoch++; lastFingerprint = ''; pinnedTarget = null;
      if (!demoMode) {
        window.clearTimeout(searchTimer);
        searchTimer = window.setTimeout(() => void pollNow(), 250);
      }
      render();
    };
  }
  const scopes = [...document.querySelectorAll<HTMLSelectElement>('[data-history-scope]')];
  for (const scope of scopes) {
    scope.onchange = () => changeHistoryScope(scope);
  }
  syncHistoryScopeControls();
  const refreshBtn = document.getElementById('refresh-btn');
  if (refreshBtn) {
    refreshBtn.onclick = () => {
      retryAfter = 0;
      refreshBtn.classList.add('spinning');
      setTimeout(() => refreshBtn.classList.remove('spinning'), 520);
      lastFingerprint = '';
      if (demoMode) render();
      else {
        forceQuotaPending = true;
        void pollNow();
      }
    };
  }
  const themeBtn = document.getElementById('theme-btn');
  if (themeBtn) {
    themeBtn.onclick = () => {
      const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      userPinnedTheme = next;
      applyTheme(next);
      if (!demoMode) {
        try { localStorage.setItem('ag_cx_theme', next); } catch { /* optional */ }
      }
    };
  }
}

function bindHost(host: App): void {
  host.onclose = () => {
    if (app !== host || !connected) return;
    connected = false;
    settingRequest++;
    choiceBusy = false;
    stateEpoch++;
    setLiveBadge(false, "重连中");
    app = newApp();
    bindHost(app);
  };
  host.onteardown = () => {
    if (host === app) {
      paneDisposed = true;
      syncPanelVisibility();
      paneObserver?.disconnect();
      railObserver?.disconnect();
      observedRails.clear();
      releasePanel?.dispose();
    }
    return {};
  };
  host.ontoolinput = input => {
    const args = input.arguments;
    const methods = args?.monitor_upgrade_followup;
    if (typeof args?.conversation_id === 'string' && methods && typeof methods === 'object') {
      upgradeConversation = args.conversation_id;
      upgradeMethods = new Map(Object.entries(methods).filter((entry): entry is [string, FollowupMode] =>
        entry[1] === 'event' || entry[1] === 'timer'));
    }
    setLiveBadge(true, "同步中");
  };
  host.ontoolresult = (result) => {
    if (connected) releasePanel?.opened();
    if (result.isError || !isDashboardState(result.structuredContent)) {
      setLiveBadge(false, "重连中");
      return;
    }
    const oldPending = result.structuredContent.pending_choice?.dispatch_id;
    if (oldPending && state.conversation_id === result.structuredContent.conversation_id &&
        (dispatchedChoices.has(oldPending) || confirmingDispatches.has(oldPending)
          || state.pending_choice?.dispatch_id === oldPending && choiceChecks.has(oldPending))) return;
    stateEpoch++;
    if (result.structuredContent.changed === false) {
      applyIncoming(result.structuredContent);
      setLiveBadge(true, "实时同步");
      return;
    }
    // An initial tool result may be restored from host history. Resolve a new
    // pending ID against the live ledger before offering either executor.
    hostConversation = result.structuredContent.conversation_id || '';
    if (oldPending && hostConversation && state.pending_choice?.dispatch_id !== oldPending && !choiceChecks.has(oldPending)) {
      choiceChecks.set(oldPending, {conversation:hostConversation, focusOnStart:true});
    }
    const cwd = hostConversation ? result.structuredContent.catalog_cwd || '' : '';
    if (hostCatalogCwd !== cwd) {
      hostCatalogCwd = cwd;
      catalogRequest++;
      const dialog = document.getElementById('model-settings');
      if (dialog) delete dialog.dataset.queried;
    }
    if (hostConversation !== state.conversation_id) earlierEvents.clear();
    allHistory = !hostConversation;
    lastGoodHistoryScope = allHistory;
    syncHistoryScopeControls();
    viewedConversation = null;
    if (!hostConversation) {
      const {sessions, focus_session_id, focus_dispatch_id} = result.structuredContent;
      const target = sessions?.find(s => focus_dispatch_id && matchesDispatch(s, focus_dispatch_id))
        || sessions?.find(s => s.session_id === focus_session_id);
      viewedConversation = target?.conversation_id || null;
    }
    const sameConversation = !!state.conversation_id && state.conversation_id === result.structuredContent.conversation_id;
    choiceBusy = false;
    choiceError = '';
    if (!sameConversation || result.structuredContent.focus_dispatch_id || result.structuredContent.focus_session_id) {
      if (!sameConversation) autoFollow = true;
      pinnedTarget = null;
      runningAtPinRelease = null;
      lastSessionTurnKey = '';
      lastRunningJumpKey = '';
      syncFollowUi();
    }
    applyIncoming(result.structuredContent);
    setLiveBadge(true, "实时同步");
    if (oldPending && choiceChecks.has(oldPending)) void pollNow();
  };
  host.onhostcontextchanged = (ctx) => {
    if (ctx.theme && !userPinnedTheme) applyTheme(ctx.theme);
  };
}

async function boot(): Promise<void> {
  const params = pageParams;
  demoMode = params.get('demo') === '1';
  wireLanguage();
  paintQuota = wireQuota(() => {
    forceAgyQuotaPending = true;
    if (demoMode) render(); else void pollNow();
  });
  wireControls();
  if (isDshPanel) {
    document.documentElement.dataset.dshPanel = 'true';
    document.querySelector('[data-route-pick="claude"]')!.textContent = 'Claude Code';
    document.getElementById('choice-host')!.textContent = 'DSH';
    document.getElementById('choice-source')!.innerHTML = DSH_SVG;
  }
  if (!dispatchEnabled()) {
    document.documentElement.dataset.readonly = 'true';
    document.getElementById('readonly-badge')!.hidden = false;
    document.getElementById('readonly-retry')!.onclick = () => { void pollNow(); };
  }
  if (panelLanguage === 'en' || panelLanguage === 'zh-CN') translateShell(panelLanguage);
  else panelLanguage = null;
  if (isDshPanel && window.parent !== window) {
    // The legacy string keeps an older host frame loaded read-only.
    window.parent.postMessage('codex-monitor/ready', '*');
    if (forceReadOnly) {
      window.parent.postMessage('codex-monitor/readonly-ready', '*');
    } else if (registeredHostOrigin) {
      // Versioned handshake: the nonce is generated per iframe load and the
      // ticket arrives only through postMessage after the parent validates it.
      panelNonce = randomNonce();
      window.addEventListener('message', onHostMessage);
      window.parent.postMessage({type: 'codex-monitor/ready', version: 1, nonce: panelNonce,
        mode: 'write'}, registeredHostOrigin);
    }
    if (!forceReadOnly) {
      // The DSH host cannot resolve the active chat yet, so fall back to the
      // page's own same-origin grant when the host does not answer in time.
      window.setTimeout(() => { if (!panelTicket) void bootstrapSelfGrant(); }, 1200);
    }
  }
  if (demoMode) {
    const now = Date.now();
    const context = {
      conversation_id: 'demo',
      cwd: '/workspace/auth-service',
      dispatcher_model: 'gemini-4-high',
      dispatcher_effort: 'high',
      followup_mode: 'event' as const,
    };
    const codex = { ...context, executor: 'codex' as const, model: demoCatalog.codex[0].model, effort: 'high' };
    const dsh = { ...context, executor: 'dsh' as const, model: demoCatalog.dsh[0].model, effort: 'medium' };
    const demo1: Session = {
      ...codex,
      session_id: 'demo-1',
      direction: 'ag_to_codex',
      project: 'auth-service',
      display_title: 'Deduplicate concurrent token refreshes',
      updated_fmt: '2026-11-26 10:15:00',
      updated_ms: now,
      tokens_used: 18320,
      status: 'completed',
      turns: [{
        ...codex,
        turn_id: 'demo-1',
        started_ms: now - 38000,
        started_fmt: '2026-11-26 10:14:22',
        ended_fmt: '2026-11-26 10:15:00',
        duration_s: 38,
        status: 'completed',
        codex_speed: 'fast',
        prompt: 'Refactor token refresh single-flight lock in `src/auth/token_refresh.ts` so concurrent 401 responses share one refresh call, then run `npm test`.',
        final_message: 'Updated `src/auth/token_refresh.ts` with a shared in-flight promise guard and verified all 12 unit tests pass.',
        events: [
          { kind: 'commentary', ts: '10:14', text: 'Inspecting existing token cache and concurrent 401 refresh path.' },
          {
            kind: 'file_change',
            ts: '10:14',
            changes: [{
              path: 'src/auth/token_refresh.ts',
              kind: 'update',
              diff: '@@ -14,4 +14,9 @@\n export async function getValidToken(): Promise<string> {\n   if (cached && cached.expiresAt > Date.now()) return cached.value;\n-  return await fetchFreshToken();\n+  if (!inFlightRefresh) {\n+    inFlightRefresh = fetchFreshToken().finally(() => {\n+      inFlightRefresh = null;\n+    });\n+  }\n+  return await inFlightRefresh;\n }',
            }],
          },
          {
            kind: 'command',
            ts: '10:15',
            cmd: 'npm test -- tests/token_refresh.test.ts',
            exit_code: 0,
            duration_s: 1.8,
            output: 'PASS tests/token_refresh.test.ts\n  ✓ deduplicates concurrent 401 refresh calls (14 ms)\n  ✓ clears in-flight lock after network failure (6 ms)\nTests: 12 passed, 12 total',
          },
        ],
        files: [{ path: 'src/auth/token_refresh.ts', kind: 'update' }],
        cmd_count: 1,
        codex_context: {used: 18320, window: 128000, updated_ms: now},
        tokens: { input: 15200, cached: 12400, output: 3120, reasoning: 640, total: 18320, scope: 'turn' },
      }],
    };
    const demo2: Session = {
      ...dsh,
      session_id: 'demo-2',
      direction: 'ag_to_dsh',
      project: 'auth-service',
      display_title: 'Cover session cookie edge cases',
      updated_fmt: '2026-11-26 10:10:10',
      updated_ms: now - 290000,
      tokens_used: 9640,
      status: 'completed',
      turns: [{
        ...dsh,
        turn_id: 'demo-2',
        started_ms: now - 314000,
        started_fmt: '2026-11-26 10:09:46',
        ended_fmt: '2026-11-26 10:10:10',
        duration_s: 24,
        status: 'completed',
        prompt: 'Cover empty and duplicate session cookies in `tests/session_cookie.test.ts`, then run the cookie test suite.',
        final_message: 'Added regression tests for empty and duplicate session cookies. All 8 session cookie tests passed.',
        events: [
          { kind: 'commentary', ts: '10:09', text: 'The parser rejects ambiguous sessions. I’ll cover empty values and duplicate keys in the existing suite.' },
          {
            kind: 'file_change',
            ts: '10:10',
            changes: [{
              path: 'tests/session_cookie.test.ts',
              kind: 'update',
              diff: '@@ -22,2 +22,10 @@\n     expect(readSessionCookie("other=1")).toBeNull();\n   });\n+\n+  it("rejects an empty session cookie", () => {\n+    expect(readSessionCookie("session=")).toBeNull();\n+  });\n+\n+  it("rejects duplicate session cookies", () => {\n+    expect(readSessionCookie("session=first; session=second")).toBeNull();\n+  });',
            }],
          },
          {
            kind: 'command',
            ts: '10:10',
            cmd: 'npm test -- tests/session_cookie.test.ts',
            exit_code: 0,
            duration_s: 1.2,
            output: 'PASS tests/session_cookie.test.ts\n  ✓ rejects an empty session cookie\n  ✓ rejects duplicate session cookies\nTests: 8 passed, 8 total',
          },
        ],
        files: [{ path: 'tests/session_cookie.test.ts', kind: 'update' }],
        cmd_count: 1,
        tokens: { input: 8100, cached: 6480, output: 1540, total: 9640, scope: 'turn' },
      }],
    };
    const locale = params.get('lang');
    const demoLanguage = locale === 'en' ? 'en' : 'zh-CN';
    const sessions = [demo1, demo2];
    state = {
      conversation_id: context.conversation_id,
      followup_mode: context.followup_mode,
      route_executor: 'codex',
      executors: { codex: { available: true, label: 'Codex' }, dsh: { available: true, label: 'DSH' }, claude: { available: true, label: 'Claude Code' }, agy: { available: true, label: 'Antigravity' } },
      configured_fast: false,
      next_codex_speed: 'fast',
      codex_model_policy: 'allow_override',
      dsh_model_policy: 'allow_override',
      default_codex_model: codex.model,
      default_dsh_model: dsh.model,
      next_codex_effort: codex.effort,
      next_dsh_effort: dsh.effort,
      dsh_allow_subagents: true,
      language: demoLanguage,
      sessions,
    };
    for (const session of sessions) {
      const key = `${session.session_id}:${session.turns[0].turn_id}`;
      userToggledTraces.set(`${key}:trace`, true);
      taskLogDetails.set(session.session_id, {open: [`${key}:ev:1:f:0`, `${key}:ev:2`], inner: new Map()});
    }
    translateShell(demoLanguage);
    applyTheme(params.get('theme') === 'dark' ? 'dark' : 'light');
    setLiveBadge(true, '演示模式');
    render();
    return;
  }
  render();
  if (!isDshPanel && !readOnly) releasePanel = wireUpdates(updateRequest);
  const releaseDialog = document.getElementById('release-dialog')!;
  releaseDialog.onclose = () => { if (state.pending_choice) render(); };
  const releaseLink = document.getElementById('release-link') as HTMLAnchorElement;
  releaseLink.onclick = event => {
    if (!app?.getHostCapabilities()?.openLinks) return;
    event.preventDefault();
    void app.openLink({url: releaseLink.href}).then(result => {
      if (result.isError) window.open(releaseLink.href, '_blank', 'noopener,noreferrer');
    }, () => window.open(releaseLink.href, '_blank', 'noopener,noreferrer'));
  };

  try {
    const saved = localStorage.getItem('ag_cx_theme');
    if (saved === 'dark' || saved === 'light') userPinnedTheme = saved;
  } catch { /* The host may disable embedded storage. */ }
  if (userPinnedTheme) applyTheme(userPinnedTheme);
  if (isWebMode) {
    releasePanel?.opened();
    if (!userPinnedTheme) applyTheme('light');
    if (!state.sessions || !state.sessions.length) {
      await pollNow();
    }
  } else if (app) {
    bindHost(app);
    setLiveBadge(false, "连接中");
    await pollNow();
  }

  startPanelTimers();

}

void boot();
