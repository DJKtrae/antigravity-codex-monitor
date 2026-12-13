"""Discover and install stable Monitor releases from the project's public GitHub repository."""
from contextlib import closing, contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib import request
from urllib.error import HTTPError
from urllib.parse import urlsplit
import zipfile

if __package__:
    from .monitor_language import active_language, localize
    from . import codex_context, dispatch_log, monitor_context
else:
    from monitor_language import active_language, localize
    import codex_context
    import dispatch_log
    import monitor_context


def install_lock(root):
    return dispatch_log.locked(root.parent / f".{root.name}.install.lock")


NAME = "antigravity-codex-monitor"
REPO = "Lyl101010/" + NAME
LATEST_API = f"https://api.github.com/repos/{REPO}/releases/latest"
LATEST_METADATA = f"https://github.com/{REPO}/releases/latest/download/monitor-update.json"
NOTICE_FILE = "major-upgrade.json"
MAX_ZIP = 32 * 1024 * 1024
MAX_UNPACKED = 128 * 1024 * 1024
MAJOR_MESSAGE = "2.x 新增 DeepSeek Harness（DSH）。你可以继续只用 Codex，也可以安装 DSH 后在每个对话中选择执行器。"


def version_number(value):
    if isinstance(value, str) and re.fullmatch(r"(?:0|[1-9]\d{0,7})(?:\.(?:0|[1-9]\d{0,7})){2}", value, re.ASCII):
        return tuple(map(int, value.split(".")))
    return ()


def installed_version(root):
    try:
        manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8-sig"))
    except (ValueError, OSError):
        return ""
    return manifest.get("version", "") if isinstance(manifest, dict) and manifest.get("name") == NAME else ""


def major_notice(old, new):
    previous, target = version_number(old), version_number(new)
    if previous and target and previous[0] == 1 and target[0] >= 2:
        return {"from_version": old, "to_version": new, "message": localize(MAJOR_MESSAGE), "message_key": MAJOR_MESSAGE}
    return None


def read_notice(root):
    try:
        record = json.loads((root / NOTICE_FILE).read_text(encoding="utf-8"))
        if isinstance(record, dict):
            return major_notice(record.get("from_version"), record.get("to_version"))
    except (OSError, ValueError):
        pass
    return None


class ReleaseRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        dest = urlsplit(newurl)
        if dest.scheme != "https" or dest.netloc not in {
            "api.github.com", "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"
        }:
            raise ValueError(localize("GitHub 下载地址异常"))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_github(url, accept):
    req = request.Request(url, headers={"Accept": accept, "User-Agent": NAME})
    opener = request.build_opener(ReleaseRedirect())
    try:
        return opener.open(req, timeout=10)
    except HTTPError as exc:
        if exc.code != 618 or not url.startswith(f"https://github.com/{REPO}/releases/"):
            raise
        exc.close()
        # An intermediate cache can retain GitHub's expired signed asset redirect.
        req = request.Request(f"{url}?refresh={time.time_ns()}", headers=req.headers)
        return opener.open(req, timeout=10)


def release_highlights(body):
    """Prefer the feature headings, or the lead phrases of a bulleted release."""
    if not isinstance(body, str):
        return []
    text = re.sub(r"<details\b[^>]*>.*?(?:</details>|$)|```.*?(?:```|$)", "", body, flags=re.I | re.S)
    section = re.search(r"(?im)^#{1,6}[^\w\n]+(?:这次(?:更新|修)了什么|更新(?:内容|亮点|摘要)|"
                        r"主要(?:变化|更新)|what['’]s (?:new|changed)|highlights)\s*$", text)
    if section:
        text = text[section.end():]
    highlights = []
    intro = ""
    use_bullets = True
    for raw in text.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line or line.startswith((">", "<", "!", "---")):
            continue
        heading = re.match(r"^#{1,6}\s+(.+)", line)
        bullet = re.match(r"^(?:[-*+]\s+|\d+[.)、]\s*)(.+)", line)
        if heading:
            line = re.sub(r"^[^\w]*(?:\d+[.)、]\s*)?", "", heading[1])
            if re.match(r"如何(?:升级|安装)|(?:升级|安装)(?:方法|说明)|下载(?:地址|方式)|"
                        r"English\b|installation\b|how to (?:install|upgrade)|full changelog", line, re.I):
                break
            use_bullets = bool(re.fullmatch(r"features|fixes|bug fixes|changes|新增功能|问题修复|"
                                            r"面板细节打磨|v?\d+\.\d+\.\d+", line, re.I))
            if use_bullets:
                continue
        elif bullet:
            if not use_bullets:
                continue
            line = bullet[1]
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"<[^>]+>|\*\*|__|`", "", line)
        line = re.split(r"[：。；]|:\s", line, maxsplit=1)[0].strip()
        if len(line) > 72:
            line = line[:71].rstrip() + "…"
        if not (heading or bullet):
            intro = intro or line
        elif line and line not in highlights:
            highlights.append(line)
            if len(highlights) == 4:
                break
    return highlights or ([intro] if intro else [])


def localized_highlights(body):
    """New releases use two level-two language headings in both metadata transports."""
    text = body if isinstance(body, str) else ""
    headings = list(re.finditer(r"(?im)^##[ \t]+(English|简体中文|中文)[ \t]*\r?$", text))
    if not headings:
        legacy = release_highlights(text)
        # Old releases may contain only one language. Link to the full notes in the other view.
        return {"zh-CN": legacy, "en": [] if any(re.search(r"[\u3400-\u9fff]", s) for s in legacy) else legacy}
    # Earlier bilingual releases put Chinese notes before their only "English" heading.
    prefix = text[:headings[0].start()]
    by_language = {"zh-CN": release_highlights(prefix) if headings[0][1].lower() == "english" else [], "en": []}
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        by_language["en" if heading[1].lower() == "english" else "zh-CN"] = release_highlights(text[heading.end():end])
    return by_language


def latest_release():
    try:
        response = open_github(LATEST_API, "application/vnd.github+json")
    except HTTPError as exc:
        if exc.code not in (403, 429):
            raise
        exc.close()
        response = open_github(LATEST_METADATA, "application/json")
    with response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError(localize("GitHub 版本信息过大"))
    release = json.loads(raw)
    if not isinstance(release, dict) or release.get("draft") is not False or release.get("prerelease") is not False:
        raise ValueError(localize("GitHub 暂无可用的正式版"))
    tag = release.get("tag_name")
    if not isinstance(tag, str) or not tag.startswith("v") or not version_number(tag[1:]):
        raise ValueError(localize("GitHub 正式版的版本号无效"))
    asset_name = f"{NAME}-{tag}.zip"
    url = f"https://github.com/{REPO}/releases/download/{tag}/{asset_name}"
    for asset in release.get("assets") or []:
        if not isinstance(asset, dict) or asset.get("name") != asset_name or asset.get("state") != "uploaded":
            continue
        size = asset.get("size")
        digest = asset.get("digest") or ""
        if (asset.get("browser_download_url") == url and type(size) is int and 0 < size <= MAX_ZIP
                and isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
            summaries = localized_highlights(release.get("body"))
            return {"version": tag[1:], "url": url, "size": size, "digest": digest[7:],
                    "highlights": summaries["zh-CN"], "localized_highlights": summaries}
    raise ValueError(localize("GitHub 正式版安装包尚未就绪，请稍后再试"))


def fetch_package(release, destination):
    digest = hashlib.sha256()
    actual = 0
    with open_github(release["url"], "application/octet-stream") as response, destination.open("xb") as target:
        while chunk := response.read(128 * 1024):
            actual += len(chunk)
            if actual > release["size"]:
                raise ValueError(localize("安装包大小与正式发布记录不一致"))
            digest.update(chunk)
            target.write(chunk)
    if actual != release["size"] or digest.hexdigest() != release["digest"]:
        raise ValueError(localize("安装包校验失败，已停止更新"))


def extract_package(archive, dest, version):
    # Only unpack an installer and its plugin into this new temporary directory.
    # Other release assets (e.g. screenshots) are not needed to install the update.
    with zipfile.ZipFile(archive) as bundle:
        infos = bundle.infolist()
        if len(infos) > 2048 or sum(i.file_size for i in infos) > MAX_UNPACKED:
            raise ValueError(localize("安装包超出大小限制"))
        prefix = f"{NAME}-v{version}/" if f"{NAME}-v{version}/install.py" in bundle.namelist() else ""
        seen = set()
        for info in infos:
            if info.is_dir() or not info.filename.startswith(prefix):
                continue
            rel = info.filename[len(prefix):]
            if rel not in {"install.py", "requirements.txt"} and not rel.startswith("plugin/"):
                continue
            parts = rel.split("/")
            if (any(not part or part in {".", ".."} or part.endswith((".", " "))
                    or re.fullmatch(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])(?:\..*)?", part, re.I)
                    or re.search(r'[\\:<>"|?*\x00-\x1f]', part) for part in parts)
                    or stat.S_IFMT(info.external_attr >> 16) not in {0, stat.S_IFREG}
                    or rel.casefold() in seen):
                raise ValueError(localize("安装包包含无效路径"))
            seen.add(rel.casefold())
            path = dest.joinpath(*parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(info) as src, path.open("xb") as dst:
                shutil.copyfileobj(src, dst)
    if not (dest / "install.py").is_file() or installed_version(dest / "plugin") != version:
        raise ValueError(localize("安装包中的插件名称或版本不匹配"))


def running_dispatches(db, log):
    if db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone():
        # A manual compaction owns its CLI after the dispatch has finished.
        if db.execute("PRAGMA user_version").fetchone()[0] >= 16 and codex_context.active_compaction(
                db, time.time_ns() // 1_000_000):
            return True
        for updated, raw in db.execute("SELECT updated,trace FROM jobs WHERE status='running'"):
            trace = json.loads(raw)
            pid = trace.get("worker") or trace.get("launch_pid")
            if (pid and dispatch_log.worker_alive(pid)) or time.time_ns() // 1_000_000 - updated < 15000:
                return True
    return any(dispatch_log.active(log, row) is True for row in dispatch_log.running(log))


def active_jobs():
    import routing
    routing.reap_interrupted()
    with routing.connection() as db:
        return running_dispatches(db, dispatch_log.log_path())


class TasksRunning(RuntimeError):
    pass


class UpdateViaDshHost(ValueError):
    """A DSH-hosted Monitor must be upgraded by its DSH package manager."""
    code = "update_via_dsh_host"

    def __init__(self, profile=""):
        self.profile = profile
        command = "dsh plugin add antigravity-codex-monitor"
        if profile:
            command += f" --profile {profile}"
        self.instructions = command
        super().__init__(localize(
            "DSH 宿主请通过 DSH 包管理器更新 Monitor，不要使用反重力更新器。请在 DSH 配置下运行：{0}",
            command))


@contextmanager
def idle_dispatches(home):
    # Both gates already exist in older launchers. A routed worker must commit its
    # row, and a standalone launcher must publish its lease, before executing a CLI.
    home.mkdir(parents=True, exist_ok=True)
    log = home / "codex-worker-dispatches.json"
    with closing(sqlite3.connect(home / "antigravity-monitor.sqlite", timeout=12)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower():
                raise TasksRunning(localize("有任务正在启动，请在任务结束后重试更新。")) from exc
            raise
        with dispatch_log.locked(log.with_suffix(".json.os-lock")):
            if running_dispatches(db, log):
                raise TasksRunning(localize("有任务正在运行，请在任务结束后重试更新。"))
            yield


class MonitorUpdates:
    def __init__(self, root):
        self.root = root
        self.loaded_version = installed_version(root)
        self.check_lock = threading.Lock()
        self.apply_lock = threading.Lock()
        self.checked_at = float("-inf")
        self.latest = None
        self.check_error = ""

    def local_state(self):
        installed = installed_version(self.root)
        return {"installed_version": installed, "reload_required": bool(installed and installed != self.loaded_version),
                "upgrade_notice": read_notice(self.root)}

    def check(self, manual=False):
        state = self.local_state()
        with self.check_lock:
            # Several panels can open at once. Coalesce that burst without putting GitHub on the live poll.
            if (manual and self.check_error) or time.monotonic() - self.checked_at >= 60:
                try:
                    self.latest = latest_release()
                    self.check_error = ""
                except (ValueError, OSError, http.client.HTTPException) as exc:
                    self.check_error = str(exc)
                self.checked_at = time.monotonic()
            version = self.latest["version"] if self.latest else ""
            if self.check_error:
                state["check_error"] = localize("暂时无法检查 GitHub 版本")
            elif version:
                state["latest_release_version"] = version
            if version_number(state["installed_version"]) and version_number(version) > version_number(state["installed_version"]):
                state.update(available_version=version, release_highlights=self.latest.get("highlights", []),
                             localized_highlights=self.latest.get("localized_highlights"),
                             major_update=major_notice(state["installed_version"], version))
        return state

    def acknowledge(self, from_version, to_version):
        with install_lock(self.root):
            notice = read_notice(self.root)
            if notice and (notice["from_version"], notice["to_version"]) == (from_version, to_version):
                (self.root / NOTICE_FILE).unlink(missing_ok=True)
        return self.local_state()

    def install(self, version):
        context = monitor_context.resolve()
        if context["host"] == "dsh":
            # DSH packages own their install layout and lockfile; the
            # Antigravity install.py expects mcp_config.json and would fail.
            raise UpdateViaDshHost(context["profile"])
        if not version_number(version):
            raise ValueError(localize("无效的更新版本"))
        if not self.apply_lock.acquire(blocking=False):
            raise ValueError(localize("另一个面板正在更新，请稍后刷新"))
        try:
            current = installed_version(self.root)
            if not version_number(current) or not (self.root / "mcp_config.json").is_file():
                raise ValueError(localize("请从已安装的 Monitor 面板更新"))
            if current == version:
                return self.local_state()
            if version_number(version) <= version_number(current) or current != self.loaded_version:
                raise ValueError(localize("本机版本已变化，请重新加载 Monitor MCP"))
            if active_jobs():
                return {**self.local_state(), "waiting_for_tasks": True}
            release = latest_release()
            if release["version"] != version:
                # The user approved exactly the version shown on the button.
                with self.check_lock:
                    self.latest, self.check_error, self.checked_at = release, "", time.monotonic()
                raise ValueError(localize("GitHub 正式版已变化，请重新检查后选择新版"))
            with tempfile.TemporaryDirectory(prefix="ag-monitor-update-") as tmp:
                work = Path(tmp)
                fetch_package(release, work / "release.zip")
                package = work / "source"
                package.mkdir()
                extract_package(work / "release.zip", package, version)
                if active_jobs():
                    return {**self.local_state(), "waiting_for_tasks": True}
                cmd = [sys.executable, "-B", str(package / "install.py"), "install", "--force",
                       "--target-dir", str(self.root), "--update-from", current, "--json", "--lang", active_language()]
                result = subprocess.run(cmd, cwd=package, stdin=subprocess.DEVNULL, capture_output=True,
                                        encoding="utf-8", errors="replace", timeout=150, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
                if result.returncode:
                    # A second host can finish the same update while this one downloads.
                    with install_lock(self.root):
                        if installed_version(self.root) == version:
                            return self.local_state()
                    lines = result.stderr.strip().splitlines()
                    reason = localize("安装器未能完成更新")
                    if lines:
                        try:
                            failure = json.loads(lines[-1])
                            if failure.get("waiting_for_tasks"):
                                return {**self.local_state(), "waiting_for_tasks": True}
                            reason = failure.get("error") or reason
                        except (ValueError, AttributeError):
                            pass
                    raise ValueError(str(reason)[:400])
            if installed_version(self.root) != version:
                raise ValueError(localize("更新后的版本验收失败"))
            return self.local_state()
        finally:
            self.apply_lock.release()


monitor = MonitorUpdates(Path(__file__).resolve().parent)


def update_result(action, *args):
    try:
        return action(*args)
    except subprocess.TimeoutExpired:
        return {"error": localize("安装器响应超时，请核对本机版本后重试")}
    except (ValueError, OSError, RuntimeError, http.client.HTTPException, zipfile.BadZipFile) as exc:
        result = {"error": str(exc)[:400]}
        if getattr(exc, "code", None):
            result["code"] = exc.code
        if getattr(exc, "profile", None) is not None:
            result["profile"] = exc.profile
        if getattr(exc, "instructions", None):
            result["instructions"] = exc.instructions
        return result
