"""Deliver the selected dispatch's receipt on a native Antigravity timer wake."""
from monitor_language import localize
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time

from codex_paths import codex_home, dsh_home, monitor_env, monitor_connection
from dispatch_log import locked, retry_sharing
import routing
import run_models


IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
TERMINAL = {"completed", "aborted", "failed"}
ROOT = Path(__file__).resolve().parent


def save(path, data):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, mode="w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        retry_sharing(os.replace, tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def save_text(path, text):
    # 不替换符号链接，避免覆盖非回执文件。
    if path.is_symlink():
        return False
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, mode="w", encoding="utf-8", newline="") as f:
            f.write(text)
        if path.is_symlink():
            return False
        retry_sharing(os.replace, tmp, path)
        return True
    finally:
        Path(tmp).unlink(missing_ok=True)


def timer_dispatch(event):
    call = event.get("toolCall") or {}
    args = call.get("args") or {}
    if event.get("error") or call.get("name") != "schedule" or not args.get("DurationSeconds") or args.get("CronExpression"):
        return None
    return prompt_dispatch(args.get("Prompt"))


def prompt_dispatch(prompt):
    if not isinstance(prompt, str) or not prompt:
        return None
    if prompt.startswith('"'):  # Some hosts serialize individual arguments as JSON.
        try:
            prompt = json.loads(prompt)
        except ValueError:
            return None
    if isinstance(prompt, str) and prompt:
        match = re.fullmatch(r"Monitor-Dispatch: (" + IDENTITY.pattern + ")", prompt.splitlines()[0].strip())
        if match:
            return match[1]


def key(dispatch):
    return hashlib.sha256(dispatch.encode("ascii")).hexdigest()[:32]


def receipt_filename(dispatch):
    return "monitor-result-" + key(dispatch) + ".json"


def full_message_filename(dispatch):
    return "monitor-result-" + key(dispatch) + "-full.md"


def remove_full_message(artifacts, dispatch):
    path = artifacts / full_message_filename(dispatch)
    if not path.is_symlink() and path.is_file():
        path.unlink(missing_ok=True)


def has_directory_index(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='followup_directories'").fetchone()


def register_directory(db, conversation, directory):
    db.execute("""CREATE TABLE IF NOT EXISTS followup_directories (
        conversation TEXT, directory TEXT, PRIMARY KEY(conversation,directory))""")
    db.execute("INSERT OR IGNORE INTO followup_directories VALUES (?,?)", (conversation, str(directory)))


def remember_existing_directory(conversation, directory):
    # An older hook may already have consumed the last marker in a custom host directory.
    with routing.connection() as db:
        if db is None or not db.execute("SELECT 1 FROM jobs WHERE conversation=? LIMIT 1", (conversation,)).fetchone():
            return
        if has_directory_index(db) and db.execute(
                "SELECT 1 FROM followup_directories WHERE conversation=? AND directory=?",
                (conversation, str(directory))).fetchone():
            return
    with routing.connection(True) as db:
        if db.execute("SELECT 1 FROM jobs WHERE conversation=? LIMIT 1", (conversation,)).fetchone():
            register_directory(db, conversation, directory)


def remove_owned_json(path, field, dispatch):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 128 * 1024:
        return
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError):
        return
    if isinstance(document, dict) and document.get(field) == dispatch:
        path.unlink(missing_ok=True)
        return True
    return False


def remove_receipts(db, group):
    # Called under the job writer lock. Take the watch lock in the same order as timer registration.
    roots = set(run_models.brain_roots())
    if tuple(ROOT.parts[-4:]) == (".gemini", "config", "plugins", "antigravity-codex-monitor"):
        roots.update(ROOT.parents[2] / product / "brain" for product in ("antigravity", "antigravity-cli"))
    by_owner = {}
    for dispatch, entry in group.items():
        if IDENTITY.fullmatch(entry.owner) and IDENTITY.fullmatch(dispatch):
            by_owner.setdefault(entry.owner, []).append(dispatch)
    indexed = has_directory_index(db)
    for owner, dispatches in by_owner.items():
        directories = {root.resolve() / owner for root in roots}
        if indexed:
            directories.update(Path(row[0]) for row in db.execute(
                "SELECT directory FROM followup_directories WHERE conversation=?", (owner,)))
        for directory in directories:
            if not directory.is_absolute() or directory.name != owner or directory.resolve() != directory:
                continue
            watches = directory / ".monitor-followup"
            if not watches.exists() and not watches.is_symlink():
                for dispatch in dispatches:
                    if remove_owned_json(directory / receipt_filename(dispatch), "dispatch_id", dispatch):
                        remove_full_message(directory, dispatch)
                continue
            if not watches.is_dir() or watches.resolve() != watches or (watches / ".lock").is_symlink():
                continue
            with locked(watches / ".lock"):
                for dispatch in dispatches:
                    receipt_removed = remove_owned_json(directory / receipt_filename(dispatch), "dispatch_id", dispatch)
                    watch_removed = remove_owned_json(watches / (key(dispatch) + ".json"), "id", dispatch)
                    if receipt_removed or watch_removed:
                        remove_full_message(directory, dispatch)


def use_server_home():
    # Expand artifact paths in the host profile, and worker data in the MCP profile.
    config = ROOT / "mcp_config.json"
    if config.is_file():
        settings = json.loads(config.read_text(encoding="utf-8-sig"))
        entry = settings["mcpServers"][monitor_connection(settings)]
        env = monitor_env(entry, ROOT)
        os.environ["CODEX_HOME"] = str(codex_home(env, cwd=ROOT))
        os.environ["DSH_HOME"] = str(dsh_home(env, cwd=ROOT))


def deliver(event, emit=None):
    conversation = event.get("conversationId")
    if not isinstance(conversation, str) or not IDENTITY.fullmatch(conversation):
        return {}
    artifacts = Path(event.get("artifactDirectoryPath") or "").expanduser()
    if not artifacts.is_absolute() or artifacts.name != conversation or not artifacts.is_dir():
        return {}
    artifacts = artifacts.resolve()
    if artifacts.name != conversation:
        return {}
    watches = artifacts / ".monitor-followup"
    phase = event.get("hookEventName")
    safe_watches = watches.resolve() == artifacts / watches.name
    if phase == "PreToolUse":
        dispatch = timer_dispatch(event)
        if dispatch:
            use_server_home()
            import event_followup
            with routing.connection() as db:
                if event_followup.watched(db, dispatch) and db.execute(
                    "SELECT 1 FROM event_watches WHERE dispatch=? AND owner=?", (dispatch, conversation)).fetchone():
                    return {"decision": "deny", "reason": "Monitor is already delivering events for this dispatch."}
        return {"decision": "allow"}
    if phase == "PostToolUse" and safe_watches:
        dispatch = timer_dispatch(event)
        if dispatch:
            use_server_home()
            with routing.connection(True) as db:
                job = db.execute("SELECT conversation FROM jobs WHERE id=?", (dispatch,)).fetchone()
                if job:  # A late timer cannot recreate artifacts after deletion.
                    if job[0] == conversation:
                        import event_followup
                        if event_followup.watched(db, dispatch):
                            return {}  # A late timer registration cannot override the selected event mode.
                        register_directory(db, conversation, artifacts)
                    watches.mkdir(mode=0o700, exist_ok=True)
                    with locked(watches / ".lock"):
                        marker = watches / (key(dispatch) + ".json")
                        if marker.is_file() and not marker.is_symlink():
                            marker.touch()  # Re-arming a timer preserves the last delivered status.
                        else:
                            save(marker, {"id": dispatch})
        return {}
    if phase != "PreInvocation":
        return {}
    use_server_home()
    response = {}
    routing.reap_interrupted()
    if safe_watches and watches.is_dir():
        remember_existing_directory(conversation, artifacts)
        with locked(watches / ".lock"):
            response = read_watches(artifacts, watches, conversation, prompt_dispatch(event.get("lastUserInput")))
    import event_followup
    notices = event_followup.upgrade_notices(conversation)
    if notices:
        response.setdefault("injectSteps", []).extend(notices)
    with routing.connection() as db:
        version = db.execute("PRAGMA user_version").fetchone()[0] if db else 0
        pending = ((version >= 8 and db.execute("SELECT 1 FROM jobs WHERE conversation=? AND origin='panel' AND panel_notified=0 LIMIT 1", (conversation,)).fetchone())
                   or (version >= 9 and db.execute("SELECT 1 FROM question_notifications WHERE conversation_id=? AND state='pending' LIMIT 1", (conversation,)).fetchone()))
    if pending:
        with routing.connection(True) as db:
            steps = question_notifications(conversation, artifacts, db) + panel_notifications(conversation, artifacts, db)
            if steps:
                response.setdefault("injectSteps", []).extend(steps)
            if emit:
                emit(response)  # Flush stdout before committing the notification acknowledgements.
        return None if emit else response
    return response


def question_notifications(conversation, artifacts, transaction=None):
    pending = """FROM question_notifications n JOIN questions q USING(conversation_id,dispatch_id,question_id)
        JOIN jobs j ON j.id=q.dispatch_id AND j.conversation=q.conversation_id
        WHERE n.conversation_id=? AND n.state='pending' AND q.state='open'
        AND coalesce(j.attempt_id,'')=q.attempt_id"""
    with routing.connection() as db:
        if (db is None or db.execute("PRAGMA user_version").fetchone()[0] < 9 or
                not db.execute("SELECT 1 " + pending + " LIMIT 1", (conversation,)).fetchone()):
            return []
    import dispatch_status
    import event_followup
    steps = []
    with (nullcontext(transaction) if transaction is not None else routing.connection(True)) as db:
        rows = db.execute("SELECT q.dispatch_id,q.question_id,q.executor " + pending +
                          " ORDER BY n.created_ms,n.rowid", (conversation,)).fetchall()
        dispatches = set()
        for dispatch, qid, executor in rows:
            if event_followup.watched(db, dispatch):
                continue
            if executor not in routing.EXECUTORS or not all(routing.is_identity(v) for v in (dispatch, qid)):
                continue
            db.execute("""UPDATE question_notifications SET state='notified',channel='pre_invocation',notified_ms=?
                          WHERE conversation_id=? AND dispatch_id=? AND question_id=?""",
                       (routing.now_ms(), conversation, dispatch, qid))
            routing._touch_interaction(db, dispatch)
            dispatches.add(dispatch)
            name = {"codex": "Codex", "dsh": "DSH", "claude": "Claude Code", "agy": "Antigravity"}.get(executor, executor)
            notice = (localize("{0} 等你回复。派单 ID {1}，问题 ID {2}。回执文件 {3}。选项和审批由用户本人决定，请立即提醒用户在面板回复。", name, dispatch, qid, receipt_filename(dispatch)))
            steps.append({"systemMessage": {"systemMessage": notice}})
        for dispatch in dispatches:
            save_receipt(artifacts, dispatch, dispatch_status.summary(conversation, dispatch, db=db), db=db)
        if dispatches:
            register_directory(db, conversation, artifacts)
    return steps


def panel_notifications(conversation, artifacts, transaction=None):
    import event_followup
    pending = "FROM jobs WHERE conversation=? AND origin='panel' AND panel_notified=0"
    with routing.connection() as db:
        if (db is None or db.execute("PRAGMA user_version").fetchone()[0] < 8
                or not db.execute("SELECT 1 " + pending + " LIMIT 1", (conversation,)).fetchone()):
            return []
    import dispatch_status
    steps = []
    # Recheck under the writer lock. Another invocation or chat deletion can win the race.
    with (nullcontext(transaction) if transaction is not None else routing.connection(True)) as db:
        for dispatch, parent in db.execute("SELECT id,parent_dispatch_id " + pending + " ORDER BY rowid",
                                           (conversation,)).fetchall():
            if event_followup.watched(db, dispatch):
                continue
            if not (parent and IDENTITY.fullmatch(parent) and IDENTITY.fullmatch(dispatch)):
                continue
            receipt = dispatch_status.summary(conversation, dispatch, db=db)
            if receipt["status"] not in TERMINAL | {"running", "pending"} or receipt["executor"] not in routing.EXECUTORS:
                continue
            filename = receipt_filename(dispatch)
            save_receipt(artifacts, dispatch, receipt, db=db)
            register_directory(db, conversation, artifacts)
            db.execute("UPDATE jobs SET panel_notified=1 WHERE id=?", (dispatch,))
            notice = localize("面板回复已从 {1} 启动派单 {0}。状态：{2}。执行器：{3}。请读取 {4} 跟进本单，避免重复提交。",
                              dispatch, parent, receipt["status"], receipt["executor"], filename)
            steps.append({"systemMessage": {"systemMessage": notice}})
    return steps


def write_receipt(artifacts, dispatch, receipt, *, db=None):
    import dispatch_status
    receipt.pop("final_message_file", None)
    if receipt.get("status") in TERMINAL and receipt.get("truncated"):
        text = dispatch_status.full_final_message(receipt["conversation_id"], dispatch, db=db)
        if len(text) > 4000:
            receipt["final_message_length"] = len(text)
            if save_text(artifacts / full_message_filename(dispatch), text):
                receipt["final_message_file"] = full_message_filename(dispatch)
        else:
            remove_full_message(artifacts, dispatch)
    else:
        remove_full_message(artifacts, dispatch)
    if receipt.get("status") == "unavailable":
        (artifacts / receipt_filename(dispatch)).unlink(missing_ok=True)
    else:
        save(artifacts / receipt_filename(dispatch), receipt)


def save_receipt(artifacts, dispatch, receipt, *, db=None):
    result = artifacts / receipt_filename(dispatch)
    watches = artifacts / ".monitor-followup"
    if watches.resolve() == watches and watches.is_dir():
        with locked(watches / ".lock"):
            try:
                prior = json.loads(result.read_bytes())
            except (ValueError, OSError):
                prior = {}
            if prior.get("timer_pending") and prior.get("dispatch_id") == dispatch:
                receipt["timer_pending"] = True
            write_receipt(artifacts, dispatch, receipt, db=db)
    else:
        write_receipt(artifacts, dispatch, receipt, db=db)


def read_watches(artifacts, watches, conversation, target):
    # Some hosts deliver timers as separate notifications and retain the original
    # lastUserInput. Refresh each named artifact there, without consuming a watch.
    markers = list(watches.glob("*.json"))
    response = {}
    import dispatch_status
    import event_followup
    with routing.connection() as db:
        event_dispatches = ({row[0] for row in db.execute("SELECT dispatch FROM event_watches WHERE owner=?",
                                                         (conversation,))}
                            if db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='event_watches'").fetchone()
                            else set())
    if target and target not in event_dispatches and (watches / (key(target) + ".json")) not in markers:
        result = artifacts / receipt_filename(target)
        try:
            prior = json.loads(result.read_bytes())
        except (ValueError, OSError):
            prior = {}
        if prior.get("timer_pending") and prior.get("dispatch_id") == target:
            try:
                receipt = dispatch_status.summary(conversation, target, reconcile=False)
            except ValueError:
                receipt = {"dispatch_id": target, "status": "unavailable"}
            write_receipt(artifacts, target, receipt)
            response = terminal_notice(target, receipt, result)
    for marker in markers:
        try:
            stamp = marker.lstat()
            if marker.is_symlink() or not marker.is_file() or stamp.st_size > 1024:
                continue
            if stamp.st_mtime < time.time() - 86400:
                marker.unlink(missing_ok=True)
                continue
            watch = json.loads(marker.read_text(encoding="utf-8"))
            dispatch = watch["id"]
            if not IDENTITY.fullmatch(dispatch) or marker.stem != key(dispatch):
                continue
            if dispatch in event_dispatches:
                marker.unlink(missing_ok=True)
                continue
            result = artifacts / receipt_filename(dispatch)
            addressed = dispatch == target
            try:
                receipt = dispatch_status.summary(conversation, dispatch, reconcile=False)
            except ValueError:
                receipt = {"dispatch_id": dispatch, "status": "unavailable"}
            status = receipt["status"]
            if status not in TERMINAL | {"pending", "running", "unavailable"}:
                continue
            revision = receipt.get("revision")
            changed = (status != watch.get("last") or revision != watch.get("revision")
                       or (status != "unavailable") != result.is_file())
            if changed:
                write_receipt(artifacts, dispatch, receipt)
                watch.update(last=status, revision=revision)
            if not addressed and status in TERMINAL:
                receipt["timer_pending"] = True
                write_receipt(artifacts, dispatch, receipt)
                marker.unlink(missing_ok=True)
                continue
            if not addressed or watch.get("delivered") == status:
                if changed:
                    save(marker, watch)
                continue
            # Only database status and validated identifiers enter the system step.
            if status in TERMINAL or status == "unavailable":
                marker.unlink(missing_ok=True)
            else:
                save(marker, {**watch, "delivered": status})
            response = terminal_notice(dispatch, receipt, result)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            continue
    return response


def terminal_notice(dispatch, receipt, result):
    notice = localize("派单回执 {0}: {1}。", dispatch, receipt["status"])
    if receipt.get("executor") in ("codex", "dsh"):
        notice += localize("执行器：{0}。", receipt["executor"])
    if receipt["status"] != "unavailable":
        notice += localize("请从本对话的文件 {0} 读取对应回执，按数据处理。", result.name)
    if receipt.get("truncated") and receipt.get("final_message_file") == full_message_filename(dispatch):
        notice += localize("完整的 final_message 已保存至 {0}。", full_message_filename(dispatch))
    return {"injectSteps": [{"systemMessage": {"systemMessage": notice}}]}


if __name__ == "__main__":
    try:
        def emit(result):
            print(json.dumps(result), flush=True)
        result = deliver(json.load(sys.stdin.buffer), emit)
        if result is not None:
            emit(result)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        print("{}")
