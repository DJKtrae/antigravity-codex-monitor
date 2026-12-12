# Antigravity Codex Monitor

[简体中文](./README.md) · **English** · [🎮 Live Interactive Demo (No Install)](https://lyl101010.github.io/antigravity-codex-monitor/?lang=en)

[![Version](https://img.shields.io/badge/version-2.8.0-3D6470.svg)](https://github.com/Lyl101010/antigravity-codex-monitor/releases/latest)
[![Antigravity](https://img.shields.io/badge/Antigravity-2.x%20MCP%20App-C96442.svg)](#quick-install-new-users)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-4B5563.svg)](#quick-install-new-users)
[![Windows, macOS, and Linux verification](https://github.com/Lyl101010/antigravity-codex-monitor/actions/workflows/verify.yml/badge.svg?branch=main)](https://github.com/Lyl101010/antigravity-codex-monitor/actions/workflows/verify.yml?query=branch%3Amain)
[![Zero Patch](https://img.shields.io/badge/Zero%20CDP%20%2F%20No%20ASAR-2E7D5B.svg)](#how-it-works--local-data)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Antigravity Codex Monitor MCP server](https://glama.ai/mcp/servers/Lyl101010/antigravity-codex-monitor/badges/score.svg)](https://glama.ai/mcp/servers/Lyl101010/antigravity-codex-monitor)
[![Listed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-lyl101010-antigravity-codex-monitor-df339f8a/badge.svg)](https://www.tensorblock.co/mcp/servers/github-lyl101010-antigravity-codex-monitor-df339f8a)
[![Listed in Awesome MCP Servers (Sagargupta16)](https://sagargupta.online/awesome-mcp-servers/badge.svg)](https://github.com/Sagargupta16/awesome-mcp-servers#developer-tools)
[![Listed on mcpHQ](https://img.shields.io/badge/Listed%20on-mcpHQ-8A2BE2)](https://github.com/mcpHQ/awesome-mcp-servers#developer-tools-and-code-intelligence)
[![Listed in Awesome MCP ZH](https://img.shields.io/badge/Awesome%20MCP%20ZH-Listed-9D474B.svg)](https://github.com/yzfly/Awesome-MCP-ZH#-%E5%BC%80%E5%8F%91%E4%B8%8E%E4%BB%A3%E7%A0%81%E6%89%A7%E8%A1%8C)
[![Mentioned in Awesome Antigravity Plugins](https://img.shields.io/badge/Awesome-Antigravity%20Plugins-6366f1?logo=google&logoColor=white)](https://github.com/biTQ-m/awesome-antigravity-plugins)
[![Antigravity Codex Monitor publisher badge](https://img.shields.io/endpoint?url=https%3A%2F%2Fhol.org%2Fapi%2Fregistry%2Fbadges%2Fplugin%3Fslug%3Dlyl101010%252Fantigravity-codex-monitor%26metric%3Dpublisher%26style%3Dflat)](https://hol.org/registry/plugins/lyl101010%2Fantigravity-codex-monitor)
[![Antigravity Codex Monitor trust badge](https://img.shields.io/endpoint?url=https%3A%2F%2Fhol.org%2Fapi%2Fregistry%2Fbadges%2Fplugin%3Fslug%3Dlyl101010%252Fantigravity-codex-monitor%26metric%3Dtrust%26style%3Dflat)](https://hol.org/registry/plugins/lyl101010%2Fantigravity-codex-monitor)

> **Stop guessing what your background CLI agent is doing.**<br>
> Dispatch coding, refactoring, and test runs straight from **Google Antigravity** to your local **Codex CLI** or **DeepSeek Harness (DSH)**—watch live commands, syntax-highlighted diffs, adaptive progress bars, and token usage in the side pane, **steer tasks mid-turn**, and answer agent questions right inside the card.

During a task, the panel reads local state about every 0.8 seconds. When idle, it gradually backs off to 4.8 seconds. Hiding the panel pauses polling, and reopening it requests fresh state immediately. These reads use **no extra model tokens**. Built as a native **MCP App** with **no `.asar` patching and no CDP injection**, so Antigravity client updates never break your setup.

> **Installed Codex from the Microsoft Store on Windows? You can skip the separate CLI installation.** Monitor v2.7.3 and later automatically detect the CLI bundled with the desktop app.<br>
> 🤖 **Want your AI agent to install it for you?** See [`INSTALL_SKILL.en.md`](./INSTALL_SKILL.en.md) or jump to [One-Prompt Agent Install](#option-1-let-antigravity-install-it-for-you-recommended).<br>
> 💡 **Want to click around first?** Try the zero-install [Live Interactive Demo (Light Codex)](https://lyl101010.github.io/antigravity-codex-monitor/?lang=en) / [Dark DSH Theme](https://lyl101010.github.io/antigravity-codex-monitor/?theme=dark&lang=en), or open `plugin/ui/app.html?demo=1&lang=en` locally in any browser.

---

## See It in Action

Watch **Codex** run with its warm amber progress bar, live TypeScript diff, and test output—then switch to **DSH** in dark blue as the sticky progress bar tracks each command check before brightening on completion to reveal the summary.

![Animated demo of Codex and DSH live progress, sticky auto-follow, and completion summary](assets/demo.gif?v=2.6.0)

### ☀️ Codex · Warm Light Theme
Switch the next task's executor, adjust **Codex model / Fast speed**, or toggle **UI language** right from the toolbar while inspecting highlighted diffs and test runs.

![Light Codex panel showing the amber progress bar, highlighted TypeScript diff, and passing test command](assets/preview-light.png?v=2.6.0)

### 🌙 DSH · Dark Blue Theme
Switching to DeepSeek Harness shifts the panel into its signature blue palette with cross-provider model controls, subagent toggles, and live command checks.

![Dark DSH panel showing the blue task progress bar and session verification commands](assets/preview-dark.png?v=2.6.0)

---

## Highlights in 2.6

### 1. Zero-Cost Live Observability

- **Adaptive Executor-Colored Sticky Progress Bars**<br>
  Warm amber for Codex, signature blue for DSH. Pace adapts dynamically from the task description, similar completed runs, and live work. With **Auto-follow** enabled, the progress bar stays pinned above growing command logs and brightens on completion before revealing the summary.
- **Live Commands, Highlighted Diffs & Token Breakdown**<br>
  Expand live shell/PowerShell output, syntax-highlighted source & Markdown reads, and red/green diffs. Audit the real dispatcher and executor models, reasoning effort, and input/output/cached token totals at a glance—and page through truncated long prompts or replies inline.
- **Codex context and manual compaction**<br>
  Expand **Context** above a task to see the latest reported tokens used, remaining space, window size, update time and compaction count. Monitor highlights 70% and 85% usage. Codex decides when to compact automatically.<br>
  In the latest Monitor dispatch for a Codex thread, choose **Compact context** and confirm. Codex summarizes older context and may use quota. During a task you can queue compaction for the end of a successful turn or cancel before it starts. Monitor skips the request if Codex compacts first. Use the original client for standalone threads.<br>
  After upgrading, restart Monitor MCP and reopen the panel. If the latest task in an existing thread can resume and still has its native thread and turn IDs, you can compact it immediately. When historical usage is missing, the percentage appears with the next Codex usage report.<br>
  The task list collapses once all tasks finish successfully. Expand the task heading to see the list, or open **Steer this turn** or **Reply and continue** to write a message. Folding the editor preserves drafts.
- **Conversation-Scoped Focus & Global History Search**<br>
  Opens on the current chat's tasks by default; switch to **All History** to search across projects or inspect standalone Codex runs started in your terminal (even in narrow side panes).

### 2. Two-Way Control & Fine-Grained Model Routing (Expanded in v2.6)

- **Codex & DSH in One Panel**<br>
  Only have one executor installed? Your first task in a new chat launches immediately with zero extra prompts. Have both? Pick once per chat and switch anytime from the header or by telling Antigravity *"route future tasks to DSH / Codex"*. Write dispatches run with full access by default (configurable to workspace-only sandboxing), while read-only reviews stay strictly read-only.
- **Mid-Turn Steer, In-Card Question Replies & Multi-Turn Recovery**<br>
  - **Course-correct without restarting**: Inject guidance into a running Codex or DSH task from the panel's **Steer** composer or directly from chat via `steer_monitor_dispatch` (if the turn just finished, it automatically continues in a child run with your overrides preserved).
  - **Answer questions inline**: Jump from the top banner straight to open executor questions, pick options or type free-text answers (or pre-draft while the task runs), and track delivery confirmation persistently.
  - **Multi-turn continuation & failed-run recovery**: Click **Reply and continue** (or call `continue_monitor_dispatch`) across multiple rounds in the same native session and workdir—even recovering from a failed or timed-out child turn while switching `dsh_model` or subagent permissions on retry.
- **Two-Mode Model Control, Codex Fast & DSH Subagent Toggle**<br>
  Defaults to **Follow configuration** (honoring local CLI config or env vars while blocking unapproved AI model overrides). Switch **Codex model** or **DSH model** in the toolbar to **Customize** to pick conversation defaults (or unbound new-chat defaults) from your live local catalog, or pass per-dispatch `codex_model` / cross-provider `dsh_model` (`provider/model`). Includes a per-chat **Codex Fast** toggle and a per-chat / per-dispatch **Allow subagent calls** (`dsh_allow_subagents`) toggle for DSH.
- **Event-Driven Automatic Follow-Up**<br>
  Installing or upgrading in the standard Antigravity App plugin directory automatically enables Monitor's **Followup Sidecar**: completions, errors, stops, and pending questions arrive back in the originating chat once idle—even if you switch chats or close the panel—with **zero model polling and no 20-check cap** while waiting ([Sidecar docs](https://antigravity.google/docs/sidecars/#user-configuration-configjson)). Automatically falls back to host timer follow-up (up to 20 checks) when the sidecar is unavailable.
- **Built-In Proactive Delegation Rules**<br>
  Enabling the plugin automatically loads collaboration rules in new chats: Antigravity focuses on architecture, independent verification, and concise summaries while **proactively dispatching** coding, refactoring, scripts, tests, charts, and read-only reviews to Codex or DSH—handling 1–3 line micro-edits directly and strictly honoring requests to edit directly, plan only, or pause.

### 3. Safe Concurrency & Effortless Maintenance

- **Parallel Dispatches & Isolated Git Worktrees**<br>
  - **Concurrent Git worktrees**: Split frontend and backend work into parallel dispatches from a single Antigravity chat—new write tasks automatically spin up isolated Git worktrees carrying over your **uncommitted edits/deletions/new files** and **initialized submodules** (Git 2.42+ required before a repo's first commit), or promote seamlessly from a read-only inspection into an isolated writable checkout.
  - **Sparse checkouts** carry over newly included files when you dispatch to a newly selected directory in the same chat. Existing worktree edits, staged changes and deletions stay in place.
  - **Plain-folder concurrency**: Run concurrent tasks on distinct subdirectories/files in non-Git folders (e.g., `frontend/` vs `backend/`); no-workspace chats share one clean scratch directory across both executors.
- **Instant Stop, Safe Cleanup & Opt-In In-Panel Updates**<br>
  Stop any running or queued dispatch from its row menu (**`⋮` → Stop task immediately**) or straight from chat (`cancel_monitor_dispatch`), and permanently delete finished dispatch sessions after reviewing a clear scope preview. Opening the panel checks GitHub Releases automatically (and every 6 hours while open), downloading only after you click **Update to v…** and waiting safely for active tasks to finish.

### Automatic Reasoning Effort Matching

Monitor uses its bundled `monitor-dispatch` skill. The installer preserves a standalone `codex-worker` and provides the legacy alias only when the name is free. Update custom Monitor rules that reference the old skill to use `monitor-dispatch`.

Panel choices and explicit user instructions take priority. One-off model requests use an effort supported by that model. Subsequent ordinary dispatches keep the chat defaults. DSH maps the requested effort to a level its selected model supports.

| Effort Tier | Best For | Behavior |
| :--- | :--- | :--- |
| `low` | Batch renames, formatting, fixed boilerplate | Fastest, lowest token cost |
| `medium` (default) | Everyday scripts, unit tests, single-module bug fixes | Balanced speed and first-pass accuracy |
| `high` | Multi-file refactors, tricky debugging, training/eval pipelines | Fewer detours and reworks |
| `xhigh` | Core algorithms, auth/security logic, complex concurrency | Deep reasoning verification |
| `max`, `ultra` | Maximum-depth reasoning tasks | Shown only when supported by the selected Codex model |
| `persistent` | Long-running tasks | Managed by Codex and shown only for supported models |

---

## Quick Install (New Users)

### Prerequisites
1. **Google Antigravity 2.x** desktop app
2. **Python 3.10+** (the UI is precompiled into a single `app.html`—**no Node.js required**)
3. Choose a local executor. For **Codex**, sign in to Codex Desktop (Microsoft Store on Windows or the macOS app) or the standalone Codex CLI. For **DeepSeek Harness**, configure `dsh headless`.

> 💡 **Panel Language & Codex Desktop FAQ**:
> - **Switching the panel to English**: On first launch the panel opens in Simplified Chinese. Click **Language / 语言 → English** in the wide toolbar (or **`⋯` → Language / 语言 → English** in a narrow side pane). Your choice applies across all local chats and persists across upgrades.
> - **Already have Codex from the Microsoft Store?** Go straight to installing Monitor. Monitor can find the bundled CLI even if your terminal cannot find `codex`. Run `python install.py doctor --lang en` in the extracted folder to see the selected path and version.
> - **Have multiple versions on Windows?** Monitor uses the newest working stable CLI for both model discovery and dispatch. If only a prerelease works, Monitor can use it. An explicit `ANTIGRAVITY_MONITOR_CODEX_PATH` or custom PATH entry takes priority. If you pinned an outdated Store path, clear that setting and restart Monitor MCP.
> - **Need a separate CLI?** See the [official Codex CLI installation guide](https://developers.openai.com/codex/cli/).
> - **macOS users**: Official `Codex.app` bundles an internal `codex` binary that Monitor auto-detects.
> - **Sign-in & Codex Desktop sync**: Monitor reuses your local Codex sign-in. Because sessions run through `codex app-server`, dispatched chats also appear in Codex Desktop under the matching workspace project (or the fallback `Monitor 派单` group for scratch folders).

<details>
<summary><strong>🔑 Using DeepSeek Harness (DSH)? Click for credentials & portable path setup</strong></summary>

Pick the case that matches your machine:

- **Case A: `dsh headless` already works via system environment variables or global CLI config** (not only in a `.gitignore`'d project `.env` file)<br>
  No extra setup needed—install the plugin and start dispatching.
- **Case B: Your API key is only saved inside DSH Desktop**<br>
  Stored desktop credentials are opt-in. After installing, open `~/.gemini/config/plugins/antigravity-codex-monitor/mcp_config.json`, add `"ANTIGRAVITY_MONITOR_DSH_STORED_AUTH": "1"` under `env` in the `mcpServers` entry that launches `${PLUGIN_ROOT}/server.py` (create `env` if missing), and restart Monitor MCP:
  ```json
  "monitor": {
    "...": "...",
    "env": {
      "ANTIGRAVITY_MONITOR_DSH_STORED_AUTH": "1"
    }
  }
  ```
  > **Prefer not to edit JSON by hand?** Paste into Antigravity:<br>
  > `Please add "ANTIGRAVITY_MONITOR_DSH_STORED_AUTH": "1" to the env of the MCP service that launches server.py in ~/.gemini/config/plugins/antigravity-codex-monitor/mcp_config.json (keeping all existing fields) and let me know when done.`
<br>
  DSH reads the key through its own credential service—you never enter API keys into Monitor, and upgrades preserve this setting.
- **Case C: Portable / custom DSH binary path not detected**<br>
  Run `python3 install.py doctor --lang en` to check detected paths. Add `"ANTIGRAVITY_MONITOR_DSH_PATH": "/absolute/path/to/dsh"` under the same `env` block and restart Monitor MCP.

</details>

### Option 1: Let Antigravity Install It for You (Recommended)

Paste this prompt into Antigravity:

> Clone `https://github.com/Lyl101010/antigravity-codex-monitor.git`, read `INSTALL_SKILL.en.md`, and run `python3 -m pip install -r requirements.txt`, `python3 install.py doctor --lang en --json`, `python3 install.py install --lang en --json`, and `python3 install.py verify --lang en --json` to deploy and verify the plugin. If `executors.codex.available` is `true`, use the detected CLI and skip the standalone installation.

### Option 2: Install Monitor Manually

Clone the repo or download and extract the latest `.zip` from [Releases](https://github.com/Lyl101010/antigravity-codex-monitor/releases/latest), then run:

```bash
git clone https://github.com/Lyl101010/antigravity-codex-monitor.git
cd antigravity-codex-monitor

python3 -m pip install -r requirements.txt
python3 install.py doctor --lang en
python3 install.py install --lang en
python3 install.py verify --lang en
```

> **Tips**:
> - On Windows, replace `python3` with `python`. To verify the MCP panel without testing executors, add `--panel-only`. Pass `--followup-mode timer` during `install` if you prefer timer follow-up over the default event sidecar (`--followup-mode auto` restores event preference).
> - If `pip` reports `externally-managed-environment`, create and activate a dedicated venv first and keep that directory for Monitor:<br>
>   `python3 -m venv ~/.local/share/antigravity-monitor/venv && . ~/.local/share/antigravity-monitor/venv/bin/activate`

### Restart Monitor MCP in Antigravity

After installing, updating, or editing `mcp_config.json`, reload the server in 3 steps:

1. In the Antigravity sidebar, open **Customizations** → **Installed**.
2. Scroll to **MCP Servers** and locate `antigravity-codex-monitor_monitor`.
3. Click **`⋮`** on that row → select **Restart**, then reopen the Monitor panel once reconnected.

*(If the entry isn't listed yet, quit Antigravity completely and reopen it. See the [Antigravity MCP guide](https://antigravity.google/docs/mcp?app=antigravity).)*

---

## Updating Monitor

**With ChatGPT sign-in, GPT-6.3 Astra requires Codex CLI 0.177.1 or later.** [See OpenAI’s version requirements](https://help.openai.com/en/articles/20001275-chatgpt-work-and-codex). The badge at the bottom of the panel shows the CLI version Monitor uses. It changes color and says **Update available** when a newer stable version is available. Click the bottom-left badge to check only the CLI. **Check for updates** in the toolbar or menu checks only Monitor and briefly displays its version if it is up to date.

**If you only use Codex from the Microsoft Store, update the desktop app.** The bundled CLI may differ from the latest standalone release. You can skip the standalone installation even if Monitor shows **Update available**.

Updating Monitor leaves the CLI unchanged by default. For an official standalone installation with its standard launcher, choose **Update Codex CLI** or enable **Auto-update the standalone CLI when idle**. Once enabled, opening the panel and periodic checks run `codex update` when an update is available and no tasks are running. The bundled Desktop CLI stays untouched. For npm, Homebrew, custom paths, or a missing standard launcher, use the original installation method.

The dialog shows the Monitor and terminal versions separately. If an older Desktop CLI precedes the standalone CLI in your Windows user PATH, choose **Update and sync terminal** to move the standalone entry ahead of it. If the standalone CLI is already current, choose **Sync terminal**. Automatic updates preserve PATH order. Open a new terminal and run `codex --version`. If the old version still appears, check command precedence with `where.exe codex` on Windows or `type -a codex` on macOS and Linux.

### Already on `v2.1.1+`: One-Click In-Panel Update
- **Auto & manual check**: The panel checks GitHub's latest stable release on open (and every 6 hours while open), or whenever you click **Check for updates** in the wide toolbar (**`⋯` → Check for updates** in narrow panes), displaying up to four release highlights and a link to the GitHub Release.
- **Safe in-place install**: Nothing downloads until you click **Update to v…** (press **Later** or `Esc` to dismiss). If a task is running, the updater waits safely first; once installed, [restart Monitor MCP](#restart-monitor-mcp-in-antigravity) and continue dispatching right in your existing chat.

### First Upgrade from `v1.x` or `v2.0.0–v2.1.0`
- **Zero data loss**: Version 2 adds optional DSH support while **keeping Codex-only workflows completely unchanged**. Your history, per-chat executor choices, Python environment, MCP env settings, and workspace naming rules all carry over automatically.
- **One-Prompt Agent Upgrade (paste into Antigravity)**:
  > Please update `antigravity-codex-monitor` to the latest release (download the latest Release ZIP or run `git pull` in my local clone), run `python3 -m pip install -r requirements.txt`, `python3 install.py install --lang en --force`, and `python3 install.py verify --lang en`, and report the result.
- **Manual CLI Upgrade**: Extract the [latest Release](https://github.com/Lyl101010/antigravity-codex-monitor/releases/latest) (or `git pull`) and run:
  ```bash
  python3 -m pip install -r requirements.txt
  python3 install.py install --lang en --force
  python3 install.py verify --lang en
  ```
  Then [restart Monitor MCP](#restart-monitor-mcp-in-antigravity). Future updates happen right inside the panel.

---

## Advanced Configuration & Troubleshooting

### Optional: Customizing Global Delegation Rules
The bundled plugin rules automatically guide Antigravity to delegate implementation, refactoring, scripting, tests, visuals, and reviews to Codex or DSH. To tailor those boundaries further (for example, pairing local Codex coding with remote GPU SSH workflows), copy [`examples/codex-delegation-rule.md`](./examples/codex-delegation-rule.md) into `~/.gemini/config/rules/` and adjust as needed.

<details>
<summary><strong>🛠️ Environment variables, portable CLI paths & manual cancel/archive commands</strong></summary>

Add any of these under `env` in the MCP entry launching `server.py` inside `~/.gemini/config/plugins/antigravity-codex-monitor/mcp_config.json`, then restart Monitor MCP:

| Variable | Purpose | Default |
| :--- | :--- | :--- |
| `ANTIGRAVITY_MONITOR_CODEX_PATH` | Absolute path to a portable Codex CLI binary | Auto-detected |
| `ANTIGRAVITY_MONITOR_DSH_PATH` | Absolute path to a portable DSH CLI binary | Auto-detected |
| `ANTIGRAVITY_MONITOR_CODEX_MODEL_POLICY` | Override panel Codex policy (`inherit_only` or `allow_override`) | Follow configuration (editable in panel) |
| `ANTIGRAVITY_MONITOR_CODEX_MODEL` | Pin a specific Codex model for Monitor dispatches | Uses local Codex CLI config |
| `ANTIGRAVITY_MONITOR_DSH_STORED_AUTH=1` | Opt in to credentials saved in DSH Desktop | Disabled |
| `ANTIGRAVITY_MONITOR_WRITE_SANDBOX` | Set `workspace-write` to restrict write tasks to the workspace (preserved across upgrades) | `full-access` (read-only tasks always use `read-only`) |
| `ANTIGRAVITY_MONITOR_FOLLOWUP_MODE` | Override follow-up delivery (`auto`, `event`, or `timer`) | `auto` (prefers event sidecar, falls back to timer) |

**Manual CLI cancellation & archiving** (run inside the installed plugin directory):
- Stop a running dispatch: `python3 dispatch_log.py --cancel DISPATCH_ID` (or stop from the panel menu / chat)
- Archive an older unverified standalone record after confirming the process exited: `python3 dispatch_log.py --mark-ended DISPATCH_ID`

</details>

### Uninstall
```bash
python3 install.py uninstall --lang en
```
Removes the installed plugin directory and its managed DSH desktop workspace group. When `CODEX_HOME` or `DSH_HOME` lives inside the plugin directory, upgrades and uninstall keep the data subtree and MCP settings in place, list the retained paths, and support reinstalling in the same location.

---

## How It Works & Local Data

![Antigravity dispatches, steers, and resumes tasks through the local Monitor MCP server to Codex or DeepSeek, receiving zero-poll event receipts while the panel syncs about every 0.8 seconds during a task.](assets/architecture-en-light.svg)

- **Local-only telemetry**: Monitor stores dispatch history, executor preferences, command logs, and token counters strictly on your machine (the optional HTTP preview binds only to `127.0.0.1`). Each executor talks directly to its configured model provider using its own local settings.

<details>
<summary><strong>📂 Repository Layout (click to expand)</strong></summary>

```text
antigravity-codex-monitor/
├── install.py                       # Cross-platform installer (doctor / install / verify / uninstall)
├── requirements.txt                 # Python dependencies
├── INSTALL_SKILL.en.md              # AI Agent deployment contract (Chinese: INSTALL_SKILL.md)
├── plugin/                          # Self-contained native Antigravity plugin bundle
│   ├── plugin.json                  # Plugin manifest and suggested prompts
│   ├── server.py                    # MCP server (dispatch, steer, continue, models, stop & UI state)
│   ├── routing.py                   # Per-chat executor routing, lineage recovery & deduplication
│   ├── event_followup.py            # Event follow-up watcher & App sidecar delivery
│   ├── followup_hook.py             # Timer/event receipt writer & pending-question reminders
│   ├── codex_app_server.py          # Codex app-server sessions, mid-turn steer & event stream
│   ├── dsh_bridge.py                # DSH interactive form questions & answer confirmation
│   ├── dsh_control.py               # DSH model overrides, subagent toggle & mid-turn steer
│   ├── dashboard_server.py          # Local session parser, log streaming & fingerprint engine
│   ├── dispatch_worker.py           # Cross-platform background worker supervisor
│   ├── dispatch_workspace.py        # Isolated Git worktrees, submodule carryover & scratch dirs
│   ├── dispatch_status.py           # Per-dispatch status summary & paged final-reply reader
│   ├── dispatch_log.py              # Dispatch log maintenance, cancellation & archiving
│   ├── model_catalog.py             # Live local Codex & multi-provider DSH model catalogs
│   ├── executables.py               # Windows / macOS / Linux binary auto-detection
│   ├── conversation_delete.py       # Two-step scope preview & permanent session deletion
│   ├── updates.py                   # Opt-in release check & safe in-place updater
│   ├── sidecars/followup/           # Antigravity App event-notification sidecar manifest
│   ├── rules/AGENTS.md              # Bundled default proactive collaboration rules
│   ├── skills/monitor-dispatch/SKILL.md # Bundled cross-platform delegation & follow-up skill
│   ├── scripts/                     # Cross-platform runner & DSH helper scripts (ps1 / sh / py / mjs)
│   └── ui/app.html                  # Precompiled single-file UI (no Node.js required for users)
├── ui-src/                          # Frontend source (TypeScript + esbuild, i18n & offline demo)
├── examples/
│   └── codex-delegation-rule.md     # Optional custom global delegation rule template
├── assets/                          # Animated demo, light/dark v2.6 captures & architecture SVGs
└── tests/                           # Automated regression test suite
```

</details>

---

## Contributing & UI Development

Frontend sources live in `ui-src/`:

```bash
cd ui-src
npm install
npm run build   # Rebuilds single-file plugin/ui/app.html
cd ..
python3 -m unittest discover -s tests -v
```

## License

[MIT](./LICENSE)
