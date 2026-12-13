"""Compact repository orientation prepended to a fresh dispatch prompt.

The pack carries only names, counts and git metadata: no file contents, no
prompts, no paths outside the working directory. It gives a new CLI process a
cheap starting map so it does not have to rediscover the repo from zero.
"""
import os
from pathlib import Path
import subprocess

HEADER = "## 上下文包（Monitor 自动生成，仅用于定位，以实际代码为准）"
DEFAULT_CHARS = 3000


def enabled():
    return os.environ.get("ANTIGRAVITY_MONITOR_CONTEXT_PACK", "1") != "0"


def _git(cwd, *args, timeout=8):
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def build(cwd, *, max_chars=None):
    """Return a bounded markdown block, or "" when there is nothing to say."""
    try:
        directory = Path(cwd).resolve()
    except (OSError, TypeError):
        return ""
    if not directory.is_dir():
        return ""
    try:
        limit = int(max_chars or os.environ.get("ANTIGRAVITY_MONITOR_CONTEXT_PACK_CHARS", DEFAULT_CHARS))
    except (TypeError, ValueError):
        limit = DEFAULT_CHARS
    limit = max(200, limit)
    lines = []
    top = _git(directory, "rev-parse", "--show-toplevel")
    repo = directory
    if top is not None and top.returncode == 0 and top.stdout.strip():
        repo = Path(top.stdout.strip())
        branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        head = _git(repo, "rev-parse", "--short", "HEAD")
        lines.append("仓库：{0}（{1}）".format(repo.name, repo))
        lines.append("分支：{0} · HEAD：{1}".format(
            branch.stdout.strip() if branch and branch.returncode == 0 else "?",
            head.stdout.strip() if head and head.returncode == 0 else "?"))
        status = _git(repo, "status", "--porcelain")
        if status is not None and status.returncode == 0:
            changed = [line[3:].strip() for line in status.stdout.splitlines() if line.strip()]
            detail = "（如 " + ", ".join(changed[:6]) + "）" if changed else ""
            lines.append("未提交改动：{0} 个文件{1}".format(len(changed), detail))
        log = _git(repo, "log", "-5", "--pretty=%h %s")
        if log is not None and log.returncode == 0 and log.stdout.strip():
            lines.append("最近提交：" + "；".join(line.strip() for line in log.stdout.splitlines()[:5]))
        tracked = _git(repo, "ls-files")
        if tracked is not None and tracked.returncode == 0:
            files = [line for line in tracked.stdout.splitlines() if line.strip()]
            counts = {}
            for name in files:
                suffix = Path(name).suffix.lower() or "(no ext)"
                counts[suffix] = counts.get(suffix, 0) + 1
            summary = ", ".join("{0}×{1}".format(key, value)
                                for key, value in sorted(counts.items(), key=lambda item: -item[1])[:6])
            lines.append("受版本控制文件：{0} 个（{1}）".format(len(files), summary))
    else:
        lines.append("目录：{0}（非 Git 仓库）".format(directory))
        try:
            entries = sorted(item.name + ("/" if item.is_dir() else "")
                             for item in directory.iterdir() if not item.name.startswith("."))
        except OSError:
            entries = []
        if entries:
            lines.append("顶层内容：" + ", ".join(entries[:15]))
    if (repo / ".codegraph").is_dir():
        lines.append("已有 codegraph 索引：可用 codegraph query/impact/callers 定位符号，改代码后运行 codegraph sync。")
    if len(lines) < 2:
        return ""
    return (HEADER + "\n" + "\n".join(lines))[:limit]


def prompt_with_pack(prompt, cwd, *, resume=False, continuation=False, max_chars=None):
    """Prepend the pack to a fresh task prompt; continuations keep their context."""
    if not enabled() or resume or continuation:
        return prompt, 0
    pack = build(cwd, max_chars=max_chars)
    if not pack:
        return prompt, 0
    return pack + "\n\n---\n\n" + prompt, len(pack)
