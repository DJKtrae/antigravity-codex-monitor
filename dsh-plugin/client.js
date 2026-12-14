window.__ModuleLoader__.load({
  id: 'dsh-codex-monitor',
  factory(require) {
    const { createElement: h, useEffect, useLayoutEffect, useRef, useState } = require('react');
    const statePath = '/codex-monitor/status';
    const sessionPath = '/codex-monitor/panel-session';
    const title = 'Codex Monitor';
    const fallbackPort = 18424;

    function Monitor(props) {
      // The pane is a session-scoped right-sidebar tab, so DSH hands it the
      // chat it is rendered in. Monitor binds its ticket to that chat; without
      // it the panel stays conversation-less and hides the executor picker.
      const sessionId = typeof props?.sessionId === 'string' ? props.sessionId : '';
      const sessionRef = useRef(sessionId);
      sessionRef.current = sessionId;
      const [state, setState] = useState({ status: 'starting' });
      const [revision, setRevision] = useState(0);
      const [retrying, setRetrying] = useState(false);
      const [frameStatus, setFrameStatus] = useState('loading');
      const frame = useRef(null);
      // The ticket stays in this ref only: never in state, the URL, storage or logs.
      const grant = useRef(null);
      const nonce = useRef('');
      const claimSequence = useRef(0);
      const english = document.documentElement.lang.toLowerCase().startsWith('en');
      const local = (zh, en) => english ? en : zh;
      // Without the status stream the pane can still show the local Monitor read-only.
      const ready = state.status === 'ready' || state.status === 'degraded';
      const port = state.port || fallbackPort;
      const origin = ready ? `http://127.0.0.1:${port}` : '';
      // The host advertises whether it can mint grants; the daemon advertises
      // only read-only capabilities until a ticket is presented.
      const writable = state.status === 'ready' && state.capabilities?.dispatch === true;
      const writableRef = useRef(writable);
      writableRef.current = writable;
      // The host advertises that a finished dispatch is reported back to this
      // chat. Without it the existing timer/status-tool receipt still applies.
      const notify = ready && state.notifications === true;
      const params = new URLSearchParams({ lang: english ? 'en' : 'zh-CN' });
      if (!writable) params.set('readonly', '1');
      if (typeof location !== 'undefined' && location.origin) params.set('host_origin', location.origin);
      if (new URLSearchParams(location.search).get('demo') === '1') params.set('demo', '1');
      const frameUrl = ready ? `${origin}/dsh?${params}` : '';

      async function claimGrant(readyNonce, sequence) {
        if (!origin) return;
        const currentFrame = frame.current;
        if (!currentFrame?.contentWindow) return;
        try {
          const response = await fetch(sessionPath, {
            method: 'POST', redirect: 'error', cache: 'no-store',
            headers: { 'Content-Type': 'application/json', 'X-Codex-Monitor-Action': 'panel-session' },
            body: JSON.stringify(sessionRef.current ? { conversation_id: sessionRef.current } : {}),
          });
          if (!response.ok) return;
          const data = await response.json();
          if (!data || typeof data.ticket !== 'string' || !data.ticket
              || typeof data.expires_at_ms !== 'number' || !Number.isFinite(data.expires_at_ms)) return;
          if (sequence !== claimSequence.current || nonce.current !== readyNonce
              || frame.current !== currentFrame) return;
          grant.current = data;
          currentFrame.contentWindow.postMessage({
            type: 'codex-monitor/grant', version: 1, nonce: readyNonce,
            ticket: data.ticket, expires_at_ms: data.expires_at_ms,
            conversation_id: typeof data.conversation_id === 'string' ? data.conversation_id : '',
            scope_generation: Number.isInteger(data.scope_generation) ? data.scope_generation : 0,
          }, origin);
        } catch {
          // Stay read-only; the retry button reloads this frame and handshakes again.
        }
      }

      useEffect(() => {
        const stream = new EventSource(statePath);
        const grace = setTimeout(() => setState(previous => previous.status === 'starting'
          ? { status: 'degraded', reason: 'channel', port: fallbackPort } : previous), 2500);
        stream.onmessage = event => {
          clearTimeout(grace);
          setState(JSON.parse(event.data));
        };
        stream.onerror = () => {
          clearTimeout(grace);
          // Keep the last port so read-only history survives a dropped stream.
          setState(previous => ({ status: 'degraded', reason: 'channel', port: previous.port || fallbackPort }));
        };
        return () => {
          clearTimeout(grace);
          stream.close();
        };
      }, [revision]);

      useLayoutEffect(() => {
        setFrameStatus('loading');
        grant.current = null;
        nonce.current = '';
        if (!ready) return;
        const timeout = setTimeout(() => setFrameStatus('error'), 10000);
        const onMessage = event => {
          if (event.origin !== origin || event.source !== frame.current?.contentWindow) return;
          const data = event.data;
          // An older iframe only sends the legacy string and stays read-only.
          if (data === 'codex-monitor/ready' || data === 'codex-monitor/readonly-ready') {
            clearTimeout(timeout);
            setFrameStatus('loaded');
            return;
          }
          if (!data || typeof data !== 'object' || data.version !== 1) return;
          if (data.type === 'codex-monitor/ready') {
            if (typeof data.nonce !== 'string' || data.nonce.length < 16) return;
            clearTimeout(timeout);
            setFrameStatus('loaded');
            nonce.current = data.nonce;
            if (writableRef.current) void claimGrant(data.nonce, ++claimSequence.current);
            return;
          }
          if (data.nonce !== nonce.current) return;
          if (data.type === 'codex-monitor/renew') {
            if (writableRef.current) void claimGrant(data.nonce, ++claimSequence.current);
          } else if (data.type === 'codex-monitor/write-revoked' || data.type === 'codex-monitor/grant-expired') {
            grant.current = null;
          }
        };
        window.addEventListener('message', onMessage);
        return () => {
          clearTimeout(timeout);
          window.removeEventListener('message', onMessage);
          if (grant.current && frame.current?.contentWindow && origin && nonce.current) {
            frame.current.contentWindow.postMessage(
              { type: 'codex-monitor/revoke', version: 1, nonce: nonce.current, reason: 'host' }, origin);
          }
          grant.current = null;
          nonce.current = '';
        };
      }, [frameUrl, origin, ready, revision]);

      useLayoutEffect(() => {
        if (writable) {
          if (nonce.current && !grant.current) void claimGrant(nonce.current, ++claimSequence.current);
          return;
        }
        // A dropped status stream or a read-only downgrade revokes the iframe
        // grant while keeping its last read-only history visible.
        grant.current = null;
        if (frame.current?.contentWindow && origin && nonce.current) {
          frame.current.contentWindow.postMessage(
            { type: 'codex-monitor/revoke', version: 1, nonce: nonce.current, reason: 'host' }, origin);
        }
      }, [writable, origin]);

      useLayoutEffect(() => {
        // A chat switch keeps this tab mounted but changes its session. Re-claim
        // so the panel and the ticket follow the chat in front of the user.
        if (!writableRef.current || !nonce.current || !grant.current) return;
        void claimGrant(nonce.current, ++claimSequence.current);
      }, [sessionId]);

      async function retry() {
        setRetrying(true);
        try {
          const response = await fetch(statePath, {
            method: 'POST', headers: { 'X-Codex-Monitor-Action': 'retry' },
          });
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          setState({ status: 'starting' });
          setRevision(value => value + 1);
        } catch (error) {
          setState({ status: 'error', reason: 'channel', detail: error.message });
        } finally {
          setRetrying(false);
        }
      }

      const frameFailed = ready && frameStatus === 'error';
      const connected = ready && frameStatus === 'loaded';
      const failed = state.status === 'error' || !!state.stateError || frameFailed;
      const degraded = state.status === 'degraded';
      const descriptions = {
        occupied: local(`端口 ${state.port} 已被不兼容的服务占用。释放端口后重试。`,
          `Port ${state.port} is occupied by an incompatible service. Free the port and retry.`),
        spawn: local('无法启动 Monitor。请检查 Python 路径和运行依赖。', 'Monitor could not start. Check the Python path and dependencies.'),
        exit: local('Monitor 进程已退出。', 'The Monitor process exited.'),
        timeout: local('Monitor 未在 10 秒内就绪。', 'Monitor was not ready within 10 seconds.'),
        config: local('无法读取 Monitor 端口配置。', 'Could not read the Monitor port configuration.'),
        lost: local('与 Monitor 的连接已断开。', 'The Monitor connection was lost.'),
        channel: local('无法连接到 DSH 的 Monitor 插件。', 'Could not reach the Monitor plugin in DSH.'),
      };
      const seconds = Math.max(1, Math.ceil((state.retryAfter - Date.now()) / 1000));
      const nextRetry = state.stopped && state.failures
        ? local('已停止自动重试，请手动重试。', 'Automatic retries stopped. Retry manually.')
        : state.retryAfter && local(`将在 ${seconds} 秒内重试。`, `Retrying within ${seconds} seconds.`);

      return h('div', { style: { display: 'flex', flexDirection: 'column', width: '100%', height: '100%', minHeight: 0 } },
        h('div', {
          role: 'group', 'aria-label': title,
          style: { display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: '6px', padding: '6px', flexShrink: 0 },
        },
        h('span', { role: 'status' }, failed ? local('失败', 'Failed')
          : connected ? local('已连接', 'Connected')
          : degraded ? local('直连本机', 'Local only') : local('连接中', 'Connecting')),
        ready && !writable && h('span', {
          style: { padding: '2px 6px', borderRadius: '6px', background: 'var(--dsw-alias-interactive-bg-hover, #8883)' },
        }, local('只读', 'Read-only')),
        notify && h('span', {
          title: local('派单完成后会把结果通知到这条对话', 'Finished dispatches are reported back to this chat'),
          style: { padding: '2px 6px', borderRadius: '6px', background: 'var(--dsw-alias-interactive-bg-hover, #8883)' },
        }, local('自动通知', 'Auto-notify')),
        h('button', {
          type: 'button', onClick: retry, disabled: retrying,
          style: {
            minHeight: '28px', padding: '4px 9px', font: 'inherit', color: 'inherit', borderRadius: '6px',
            border: '1px solid var(--dsw-alias-border-line, #8885)', background: 'transparent', cursor: 'pointer',
          },
        }, local('重试', 'Retry'))),
        failed && h('div', {
          role: 'alert', style: { padding: '8px', overflowWrap: 'anywhere', overflowY: 'auto' },
        }, frameFailed ? local('无法加载本机 Monitor 页面。请检查 Monitor 版本后重试。',
          'The local Monitor page did not load. Check the Monitor version and retry.')
          : state.stateError ? [local('无法读取 Monitor 派单能力。', 'Could not read Monitor dispatch capabilities.'), state.stateError].join(' ')
          : [descriptions[state.reason], state.detail, nextRetry].filter(Boolean).join(' ')),
        degraded && !frameFailed && h('div', {
          role: 'status', style: { padding: '4px 8px', fontSize: '12px', opacity: '.8' },
        }, local('无法读取 DSH 插件状态，已直连本机 Monitor（只读）。',
          'DSH plugin status unavailable; connected to the local Monitor directly (read-only).')),
        ready && !frameFailed && h('iframe', {
          ref: frame, key: `${frameUrl}:${revision}`, title, src: frameUrl, referrerPolicy: 'no-referrer',
          onError: () => setFrameStatus('error'),
          style: { flex: 1, width: '100%', minHeight: 0, border: 0, background: 'white', visibility: connected ? 'visible' : 'hidden' },
        }),
      );
    }

    return {
      name: 'codex-monitor-client',
      inject: ['slots', 'sidebarRightTabs'],
      apply(ctx) {
        const id = 'dsh-codex-monitor';
        ctx.effect(() => ctx.sidebarRightTabs.register({
          id, kind: id, title: () => title,
          guide: [{ id, title: () => title }],
        }));
        ctx.slots.inject('sidebar.right.pane.tab', () => ctx.slots.register({
          name: 'sidebar.right.pane.tab', key: id,
        }, Monitor));
      },
    };
  },
});
