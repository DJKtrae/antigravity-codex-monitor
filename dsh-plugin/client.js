window.__ModuleLoader__.load({
  id: 'dsh-codex-monitor',
  factory(require) {
    const { createElement: h, useEffect, useLayoutEffect, useRef, useState } = require('react');
    const statePath = '/codex-monitor/status';
    const title = 'Codex Monitor';
    const fallbackPort = 18424;

    function Monitor() {
      const [state, setState] = useState({ status: 'starting' });
      const [revision, setRevision] = useState(0);
      const [retrying, setRetrying] = useState(false);
      const [frameStatus, setFrameStatus] = useState('loading');
      const frame = useRef(null);
      const english = document.documentElement.lang.toLowerCase().startsWith('en');
      const local = (zh, en) => english ? en : zh;
      // Without the status stream the pane can still show the local Monitor read-only.
      const ready = state.status === 'ready' || state.status === 'degraded';
      const port = state.port || fallbackPort;
      const origin = ready ? `http://127.0.0.1:${port}` : '';
      const writable = state.status === 'ready' && state.capabilities?.dispatch === true;
      const params = new URLSearchParams({ lang: english ? 'en' : 'zh-CN' });
      if (!writable) params.set('readonly', '1');
      if (new URLSearchParams(location.search).get('demo') === '1') params.set('demo', '1');
      const frameUrl = ready ? `${origin}/dsh?${params}` : '';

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
          setState(previous => ({ status: 'degraded', reason: 'channel', port: previous.port || fallbackPort }));
        };
        return () => {
          clearTimeout(grace);
          stream.close();
        };
      }, [revision]);

      useLayoutEffect(() => {
        setFrameStatus('loading');
        if (!ready) return;
        const timeout = setTimeout(() => setFrameStatus('error'), 10000);
        const onMessage = event => {
          if (event.origin !== origin || event.source !== frame.current?.contentWindow) return;
          if (event.data !== 'codex-monitor/ready' &&
              (writable || event.data !== 'codex-monitor/readonly-ready')) return;
          clearTimeout(timeout);
          setFrameStatus('loaded');
        };
        window.addEventListener('message', onMessage);
        return () => {
          clearTimeout(timeout);
          window.removeEventListener('message', onMessage);
        };
      }, [frameUrl, origin, ready, revision, writable]);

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
