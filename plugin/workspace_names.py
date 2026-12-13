"""Human-readable workspace labels shared by the monitor and the DSH desktop bridge."""
from contextlib import closing
from functools import cache, lru_cache
import json
import os
from pathlib import Path
import re
import sqlite3
import unicodedata

import dispatch_workspace as ws
import dsh_groups
import routing


@cache
def policy():
    defaults = {"conversation_sources": ["antigravity_title", "first_dispatch"], "summary_length": 32,
                "untitled_conversation": "临时对话", "shared_scratch": "共享临时工作区", "untitled_project": "未命名项目"}
    values = read_json(Path(__file__).with_name("workspace-names.json"))
    for key in ("untitled_conversation", "shared_scratch", "untitled_project"):
        if isinstance(values.get(key), str) and values[key].strip():
            defaults[key] = values[key]
    length = values.get("summary_length")
    if type(length) is int and length > 0:
        defaults["summary_length"] = length
    sources = values.get("conversation_sources")
    if isinstance(sources, list):
        defaults["conversation_sources"] = [name for name in sources if name in defaults["conversation_sources"]]
    return defaults


def summary_db():
    return Path.home() / ".gemini/antigravity/conversation_summaries.db"


def readable(text):
    if not isinstance(text, str):
        return ""
    # Only reverse a recognizable UTF-8 misdecode if it round-trips to actual CJK text.
    if re.search(r"[ÃÂäåæçèéð][\x80-\xbf\u0152\u0153\u0160\u0161\u0178\u017d\u017e\u2010-\u203f]|[\ue000-\uf8ff]", text):
        for codec in ("cp1252", "latin1", "gbk"):
            try:
                decoded = text.encode(codec).decode("utf-8")
            except UnicodeError:
                continue
            if re.search(r"[\u3400-\u9fff]", decoded):
                text = decoded
                break
    if re.search(r"[\ufffd\ud800-\udfff\ue000-\uf8ff\x00-\x08\x0e-\x1f\x7f-\x9f]|\?{3,}", text):
        return ""
    text = re.sub(r"[\u202a-\u202e\u2066-\u2069\ufeff]", "", text)
    text = " ".join(unicodedata.normalize("NFC", text).split())
    if not text or not any(c.isalnum() or unicodedata.category(c) == "So" for c in text):
        return ""
    if re.fullmatch(r"(?:chat-[a-f0-9]{16,}|task-(?:[a-f0-9]{8}-\d{6}-[a-f0-9]+|[a-z0-9]{8})|[a-f0-9]{24,}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})", text, re.I):
        return ""
    return text


def prompt_title(prompt):
    first = next((line.strip() for line in (prompt or "").splitlines() if line.strip()), "")
    first = re.sub(r"(?:[A-Za-z]:[\\/]|/)[^\s，。；、\x60<>\"|]+", lambda m: re.split(r"[\\/]", m[0])[-1], first)
    title = readable(first)
    limit = policy()["summary_length"]
    return title if len(title) <= limit else title[:limit].rstrip() + "…"


def read_json(path):
    try:
        stat = path.stat()
        return _read_json(path, (stat.st_mtime_ns, stat.st_size, stat.st_ino))
    except (OSError, ValueError):
        return {}


@lru_cache(maxsize=32)
def _read_json(path, stamp):
    record = json.loads(path.read_text("utf-8-sig"))
    return record if isinstance(record, dict) else {}


class WorkspaceNames:
    def __init__(self, conversations):
        self.root = ws.scratch_root()
        self.titles = {}
        self.prompts = {}
        self.shared = False
        ids = set(filter(None, conversations))
        if ids:
            try:
                with closing(sqlite3.connect(summary_db().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                    db.text_factory = lambda value: value.decode("utf-8", errors="replace")
                    slots = ",".join("?" for _ in ids)
                    self.titles = dict(db.execute(f"SELECT conversation_id,title FROM conversation_summaries WHERE conversation_id IN ({slots})", tuple(ids)))
            except sqlite3.Error:
                pass
            with routing.connection() as db:
                if db is not None:
                    ordered = sorted(ids)
                    for start in range(0, len(ordered), 300):
                        group = ordered[start:start + 300]
                        slots = ",".join("(?)" for _ in group)
                        self.prompts.update(db.execute(f"""WITH wanted(cid) AS (VALUES {slots})
                            SELECT cid,(SELECT prompt FROM jobs WHERE conversation=cid
                            ORDER BY created,rowid LIMIT 1) FROM wanted""", group))
                    self.shared = len(db.execute("SELECT DISTINCT conversation FROM jobs WHERE cwd=? LIMIT 2", (str(self.root),)).fetchall()) > 1
        registry = read_json(dsh_groups.home() / "storages/workspace.json")
        self.native = {ws.workspace_path(group["path"]): (wid, group["title"])
                       for wid, group in registry.get("tables", {}).get("workspaces", {}).items()
                       if isinstance(group, dict) and isinstance(group.get("path"), str) and isinstance(group.get("title"), str)}

    def resolve(self, conversation, cwd, project="", prompt=""):
        path = ws.workspace_path(cwd) if cwd else None
        managed = path is not None and ws.scratch_session(path, self.root)
        sources = {"antigravity_title": readable(self.titles.get(conversation)),
                   "first_dispatch": prompt_title(self.prompts.get(conversation) or prompt)}
        chat = next((sources[k] for k in policy()["conversation_sources"] if sources.get(k)), "")
        if path == self.root and self.shared:
            title = policy()["shared_scratch"]
        elif managed:
            title = chat or policy()["untitled_conversation"]
        else:
            project_name = readable(project) if path or project != "unknown" else ""
            title = project_name or (readable(path.name) if path else "") or chat or policy()["untitled_project"]
        existing = self.native.get(path)
        if existing:
            wid, current = existing
            legacy = {"Antigravity · scratch"} if path == self.root else set()
            if managed and conversation:
                legacy.update((path.name, "Antigravity · " + conversation[:8], "对话工作区 · " + conversation[:8]))
            last = dsh_groups.title_record(wid).get("title")
            custom = readable(current)
            if current not in legacy and current != last and custom:
                normalized = " ".join(unicodedata.normalize("NFC", current).split())
                title = current if normalized == custom else custom
        return title

    def for_dispatch(self, conversation, cwd, prompt=""):
        from dashboard_server import _resolve_repo_identity
        project = _resolve_repo_identity(str(cwd))[2]
        return self.resolve(conversation, cwd, project, prompt)

    def sync_title(self, cwd, title):
        existing = self.native.get(ws.workspace_path(cwd)) if cwd else None
        if existing and existing[1] != title:
            dsh_groups.request_title(existing[0], existing[1], title)


def apply_titles(sessions, *, sync=True):
    names = WorkspaceNames(s.get("conversation_id") for s in sessions)
    for session in sessions:
        cwd, cid = session.get("cwd"), session.get("conversation_id")
        turns = session.get("turns") or [{}]
        prompt = turns[0].get("prompt") or ""
        first_line = next((line.strip() for line in prompt.splitlines() if line.strip()), "")
        clean = readable(first_line)
        if first_line != clean:
            session["display_title"] = (clean or readable(names.titles.get(cid)) or "协作任务")[:180]
        if not cid:
            original = session.get("project")
            if original:
                session["project"] = readable(original) or policy()["untitled_project"]
            continue
        if cwd and ws.scratch_session(cwd, names.root):
            shared = ws.workspace_path(cwd) == names.root and names.shared
            session["project_key"] = os.path.normcase(str(names.root)) if shared else "conversation:" + cid
        title = names.resolve(cid, cwd, session.get("project"), prompt)
        session["project"] = title
        try:
            if sync:
                names.sync_title(cwd, title)
        except OSError:
            # A temporarily unwritable DSH queue must not hide history in the monitor.
            pass


def sync_history():
    with routing.connection() as db:
        if db is None:
            return
        rows = db.execute("SELECT conversation,trace FROM jobs WHERE executor='dsh' ORDER BY started").fetchall()
    names = WorkspaceNames(r["conversation"] for r in rows)
    for row in rows:
        trace = json.loads(row["trace"])
        cwd = trace.get("workdir")
        if cwd and trace.get("session_id") and ws.workspace_path(cwd) in names.native:
            names.sync_title(cwd, names.for_dispatch(row["conversation"], cwd))


if __name__ == "__main__":
    sync_history()
