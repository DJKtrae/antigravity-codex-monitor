"""Wake the owning Antigravity conversation on a committed Monitor transition."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import time

from dispatch_log import locked
import followup_hook
import monitor_context
import routing
import run_models


def watched(db, dispatch):
    if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='event_watches'").fetchone():
        return False
    return db.execute("SELECT 1 FROM event_watches WHERE dispatch=?", (dispatch,)).fetchone() is not None


def requested_mode(override=""):
    return override or os.environ.get("ANTIGRAVITY_MONITOR_FOLLOWUP_MODE", "auto")


def host_state(conversation):
    """agentapi addresses App chats. CLI conversations use timer follow-up."""
    brain = run_models.brain_roots()[0]
    directory = brain / conversation
    source = brain.parent / "conversation_summaries.db"
    if (directory.name != conversation or directory.resolve() != brain.resolve() / conversation
            or not directory.is_dir() or not source.is_file()):
        return None, None
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
            row = db.execute("SELECT status FROM conversation_summaries WHERE conversation_id=?",
                             (conversation,)).fetchone()
    except sqlite3.Error:
        return None, None
    return (row[0], directory) if row else (None, None)


def install_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS event_watches (
        dispatch TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE, owner TEXT NOT NULL,
        dirty INTEGER NOT NULL DEFAULT 1, delivered TEXT NOT NULL DEFAULT '')""")
    db.execute("CREATE INDEX IF NOT EXISTS event_owner ON event_watches(owner,dirty)")
    db.execute("""CREATE TABLE IF NOT EXISTS event_listeners (
        owner TEXT PRIMARY KEY, port INTEGER NOT NULL, pid INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS event_outbox (
        id TEXT PRIMARY KEY, dispatch TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        prompt TEXT NOT NULL, attempted_ms INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS event_confirmations (
        id TEXT PRIMARY KEY, dispatch TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS event_job_change AFTER UPDATE OF status,interaction_revision ON jobs
        WHEN NEW.status!=OLD.status OR NEW.interaction_revision!=OLD.interaction_revision
        BEGIN UPDATE event_watches SET dirty=1 WHERE dispatch=NEW.id; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS event_child AFTER INSERT ON jobs WHEN NEW.parent_dispatch_id!=''
        BEGIN INSERT OR IGNORE INTO event_watches(dispatch,owner)
        SELECT NEW.id,owner FROM event_watches WHERE dispatch=NEW.parent_dispatch_id AND owner=NEW.conversation; END""")


def legacy_table(db):
    return db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='event_upgrade_calls'").fetchone() is not None


def arm_upgrade_call(conversation, dispatch):
    """The v2.4.6 MCP process can still insert its first job after the files are upgraded."""
    routing.identity(conversation)
    routing.identity(dispatch)
    if not host_state(conversation)[0]:
        return False
    with routing.connection(True) as db:
        if not listener_ready(db):
            return False
        if db.execute("SELECT 1 FROM jobs WHERE id=?", (dispatch,)).fetchone():
            return watched(db, dispatch) and db.execute(
                "SELECT owner FROM event_watches WHERE dispatch=?", (dispatch,)).fetchone()[0] == conversation
        db.execute("""CREATE TABLE IF NOT EXISTS event_upgrade_calls (
            owner TEXT, dispatch TEXT, created INTEGER NOT NULL, submitted INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(owner,dispatch))""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS event_upgrade_submit AFTER INSERT ON jobs
            WHEN EXISTS (SELECT 1 FROM event_upgrade_calls WHERE owner=NEW.conversation AND dispatch=NEW.id
                AND submitted=0 AND created >= NEW.created-120000)
            BEGIN
                INSERT OR IGNORE INTO event_watches(dispatch,owner) VALUES (NEW.id,NEW.conversation);
                UPDATE event_upgrade_calls SET submitted=1 WHERE owner=NEW.conversation AND dispatch=NEW.id;
            END""")
        now = routing.now_ms()
        db.execute("""DELETE FROM event_upgrade_calls WHERE created<? AND
            (submitted=0 OR NOT EXISTS (SELECT 1 FROM jobs WHERE jobs.id=event_upgrade_calls.dispatch
            AND jobs.conversation=event_upgrade_calls.owner AND status IN ('pending','running')))""", (now-120000,))
        db.execute("INSERT OR REPLACE INTO event_upgrade_calls(owner,dispatch,created) VALUES (?,?,?)",
                   (conversation, dispatch, now))
        port = db.execute("SELECT port FROM event_listeners WHERE owner='*'").fetchone()[0]
    signal((port,))
    return True


def upgrade_notices(conversation):
    with routing.connection() as db:
        if not legacy_table(db) or not db.execute(
            "SELECT 1 FROM event_upgrade_calls WHERE owner=? AND submitted=1", (conversation,)).fetchone():
            return []
    with routing.connection(True) as db:
        ids = [row[0] for row in db.execute("""SELECT u.dispatch FROM event_upgrade_calls u
            JOIN event_watches w ON w.owner=u.owner AND w.dispatch=u.dispatch
            WHERE u.owner=? AND u.submitted=1""", (conversation,))]
        db.execute("UPDATE event_upgrade_calls SET submitted=2 WHERE owner=? AND submitted=1", (conversation,))
    return [{"systemMessage": {"systemMessage": f"Monitor dispatch {dispatch} is registered for event delivery. "
             "Wait for Monitor's receipt in this chat. Do not schedule a timer for this dispatch."}} for dispatch in ids]


def register(conversation, dispatch):
    with routing.connection(True) as db:
        return register_in_transaction(db, conversation, dispatch)


def listener_ready(db):
    if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='event_listeners'").fetchone():
        return False
    listener = db.execute("SELECT pid FROM event_listeners WHERE owner='*'").fetchone()
    return bool(listener and routing.worker_alive(listener[0]))


def available(db, conversation):
    return listener_ready(db) and bool(host_state(conversation)[0])


def wait_for_start(conversation, dispatch, mode, timeout=30):
    if requested_mode(mode) not in ("auto", "event"):
        return
    root = Path(__file__).resolve().parent
    config_dir = Path.home() / ".gemini/config"
    if root.parent != (config_dir / "plugins").resolve() or not host_state(conversation)[0]:
        return
    try:
        config = json.loads((config_dir / "config.json").read_text(encoding="utf-8-sig"))
        enabled = config["sidecars"][root.name + "/followup"]["enabled"]
    except (OSError, ValueError, KeyError, TypeError):
        return
    if enabled is not True:
        return
    # The sidecar registers under the same SQLite writer lock used to submit a dispatch.
    # Wait outside that lock and release each read before checking again.
    deadline = time.monotonic() + timeout
    while True:
        with routing.connection() as db:
            if listener_ready(db):
                return
            if (db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone()
                    and db.execute("SELECT 1 FROM jobs WHERE id=?", (dispatch,)).fetchone()):
                return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(.15, remaining))


def register_in_transaction(db, conversation, dispatch):
    if not available(db, conversation):
        return False
    # Include a fast panel continuation created between dispatch submission and registration.
    db.execute("""WITH RECURSIVE chain(id) AS (
        SELECT id FROM jobs WHERE conversation=? AND id=?
        UNION SELECT j.id FROM jobs j JOIN chain c ON j.parent_dispatch_id=c.id WHERE j.conversation=?)
        INSERT OR IGNORE INTO event_watches(dispatch,owner) SELECT id,? FROM chain""",
               (conversation, dispatch, conversation, conversation))

    return db.execute("SELECT 1 FROM event_watches WHERE dispatch=? AND owner=?", (dispatch, conversation)).fetchone() is not None


def switch(conversation, dispatch, mode):
    routing.identity(conversation)
    routing.identity(dispatch)
    result = dict(dispatch_id=dispatch, followup_mode="timer")
    dsh_host = monitor_context.resolve()["host"] == "dsh"
    if dsh_host:
        # A DSH conversation has no Antigravity artifacts directory. Keep the
        # timer contract, but point at the status tool instead of a file.
        result["followup_channel"] = "timer"
        result["followup_tool"] = "get_dispatch_status"
        result["followup_hint"] = "Use get_dispatch_status with the dispatch ID to check progress."
    else:
        result["followup_artifact"] = followup_hook.receipt_filename(dispatch)
    with routing.connection(True) as db:
        if not db.execute("SELECT 1 FROM jobs WHERE id=? AND conversation=?", (dispatch, conversation)).fetchone():
            raise ValueError("Dispatch not found in this conversation.")
        if mode in ("auto", "event"):
            if dsh_host and not watched(db, dispatch):
                import dsh_followup
                if dsh_followup.bound(dispatch, db=db) and dsh_followup.host_available(db=db):
                    result.update(followup_mode="event", followup_channel="dsh_host",
                                  followup_kinds=list(dsh_followup.TERMINAL))
                    return result
            if register_in_transaction(db, conversation, dispatch):
                result["followup_mode"] = "event"
                return result
            result["followup_fallback"] = "Monitor event sidecar or App conversation status unavailable."
        # Both an explicit timer selection and a fallback must let the timer hook take ownership.
        if watched(db, dispatch):
            install_schema(db)
            db.execute("DELETE FROM event_outbox WHERE dispatch=? AND attempted_ms=0", (dispatch,))
            db.execute("DELETE FROM event_watches WHERE dispatch=? AND owner=?", (dispatch, conversation))
    return result


def pending_ports(db):
    """Collect endpoints under the writer lock, then signal only after a successful commit."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='event_listeners'").fetchone():
        return ()
    row = db.execute("""SELECT port FROM event_listeners WHERE owner='*'
        AND EXISTS (SELECT 1 FROM event_watches WHERE dirty=1)""").fetchone()
    return (row[0],) if row else ()


def signal(ports):
    if ports:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                for port in ports:
                    sock.sendto(b'1', ("127.0.0.1", port))
        except OSError:
            # Rows are durable. A missed datagram is recovered by the local receiver.
            pass


def stage(db, conversation, artifacts):
    import dispatch_status
    rows = db.execute("SELECT dispatch,delivered FROM event_watches WHERE owner=? AND dirty=1 ORDER BY rowid",
                      (conversation,)).fetchall()
    for dispatch, previous in rows:
        receipt = dispatch_status.summary(conversation, dispatch, db=db, reconcile=False)
        status = receipt["interaction_state"]
        questions = [q["question_id"] for q in receipt["pending_questions"]]
        actionable = bool(questions) or status in followup_hook.TERMINAL
        if status in followup_hook.TERMINAL and db.execute(
                "SELECT 1 FROM jobs WHERE parent_dispatch_id=? AND conversation=? LIMIT 1",
                (dispatch, conversation)).fetchone() and previous:
            actionable = False
        question_versions = {q["question_id"]: q["revision"] for q in receipt["pending_questions"]}
        token = json.dumps([receipt["attempt_id"], status, question_versions], sort_keys=True)
        changed = token != previous
        if questions and previous:
            old_attempt, old_status, old_questions = json.loads(previous)
            if old_attempt == receipt["attempt_id"] and old_status == status and isinstance(old_questions, dict):
                changed = any(old_questions.get(qid) != rev for qid, rev in question_versions.items())
        if actionable and changed:
            event_id = hashlib.sha256(json.dumps([conversation, dispatch, token]).encode()).hexdigest()
            filename = followup_hook.receipt_filename(dispatch)
            # Only fixed text and validated identifiers reach the host command wrapper.
            prompt = (f"Monitor event {event_id}. Dispatch {dispatch} is {status}. "
                      f"Read {filename} in this conversation's artifacts. "
                      "Match the dispatch ID. Show any open question and wait for the user. "
                      "Otherwise verify and report the result once. Monitor handles the next event.")
            db.execute("""INSERT OR IGNORE INTO event_outbox(id,dispatch,prompt) SELECT ?,?,?
                          WHERE NOT EXISTS (SELECT 1 FROM event_confirmations WHERE id=?)""",
                       (event_id, dispatch, prompt, event_id))
            followup_hook.save_receipt(artifacts, dispatch, receipt, db=db)
            followup_hook.register_directory(db, conversation, artifacts)
            db.execute("UPDATE jobs SET panel_notified=1 WHERE id=? AND origin='panel' AND panel_notified=0", (dispatch,))
            for qid in questions:
                db.execute("""UPDATE question_notifications SET state='notified',channel='event',notified_ms=?
                    WHERE conversation_id=? AND dispatch_id=? AND question_id=? AND state='pending'""",
                           (routing.now_ms(), conversation, dispatch, qid))
        db.execute("UPDATE event_watches SET dirty=0,delivered=? WHERE dispatch=?",
                   (token if actionable else previous, dispatch))


def accepted(events_dir, owner, prompt):
    """Reconcile a possibly interrupted send against this sidecar's host-owned journal."""
    expected = {"recipientId": owner, "content": prompt}
    try:
        files = list(events_dir.iterdir())
    except FileNotFoundError:
        return False
    unreadable = None
    for path in files:
        if path.suffix == ".json":
            try:
                entry = json.loads(path.read_bytes())
                if not entry.get("error") and entry.get("payload", {}).get("sendMessage") == expected:
                    return True
            except (OSError, ValueError) as exc:
                unreadable = exc
    if unreadable:
        raise unreadable
    return False


def acknowledge(event_id):
    with routing.connection(True) as db:
        db.execute("""INSERT OR IGNORE INTO event_confirmations SELECT id,dispatch FROM event_outbox
                      WHERE id=?""", (event_id,))
        db.execute("DELETE FROM event_outbox WHERE id=?", (event_id,))


def deliver_one(owner, agentapi, events_dir):
    with routing.connection() as db:
        row = db.execute("""SELECT o.* FROM event_outbox o JOIN event_watches w USING(dispatch)
                            WHERE w.owner=? ORDER BY o.rowid LIMIT 1""", (owner,)).fetchone()
    if row is None:
        return
    event_id, prompt, attempted = row["id"], row["prompt"], row["attempted_ms"]
    if attempted:
        if accepted(events_dir, owner, prompt):
            acknowledge(event_id)
            return
        # An orphaned agentapi process may still finish after its parent exits.
        if routing.now_ms() - attempted < 90000:
            return
    if host_state(owner)[0] != "CASCADE_RUN_STATUS_IDLE":
        return
    with routing.connection(True) as db:
        if not db.execute("""UPDATE event_outbox SET attempted_ms=? WHERE id=? AND EXISTS
                          (SELECT 1 FROM event_watches WHERE dispatch=event_outbox.dispatch AND owner=?)""",
                          (routing.now_ms(), event_id, owner)).rowcount:
            return
    response = subprocess.run([agentapi, "send-message", owner, prompt], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=60)
    if response.returncode:
        raise RuntimeError(f"agentapi exited {response.returncode} for event {event_id}")
    delivered = json.loads(response.stdout).get("response", {}).get("sendMessage")
    if delivered != {"recipientId": owner, "content": prompt}:
        raise ValueError(f"Unconfirmed agentapi response for event {event_id}")
    acknowledge(event_id)


def process_owner(owner, idle_since, agentapi, events_dir):
    with routing.connection() as db:
        pending = db.execute("""SELECT 1 FROM event_outbox JOIN event_watches USING(dispatch)
                                WHERE owner=? LIMIT 1""", (owner,)).fetchone()
    status, artifacts = host_state(owner)
    if status != "CASCADE_RUN_STATUS_IDLE":
        idle_since.pop(owner, None)
        return
    now = time.monotonic()
    if now - idle_since.setdefault(owner, now) < .75:
        return
    if not pending:
        with routing.connection(True) as db:
            stage(db, owner, artifacts)
    deliver_one(owner, agentapi, events_dir)
    idle_since.pop(owner, None)


def serve(agentapi, events_dir):
    idle_since = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        with routing.connection(True) as db:
            install_schema(db)
            db.execute("INSERT OR REPLACE INTO event_listeners VALUES ('*',?,?)",
                       (sock.getsockname()[1], os.getpid()))
        recover_at = time.monotonic()
        try:
            while True:
                if time.monotonic() >= recover_at:
                    routing.reap_interrupted()
                    recover_at = time.monotonic() + 60
                with routing.connection() as db:
                    owners = [r[0] for r in db.execute("""SELECT owner FROM event_watches WHERE dirty=1
                        UNION SELECT owner FROM event_outbox JOIN event_watches USING(dispatch)""")]
                    # A still-loaded v2.4.6 writer does not signal the socket after a commit.
                    active_legacy = legacy_table(db) and db.execute("""SELECT 1 FROM event_upgrade_calls u
                        LEFT JOIN jobs j ON j.id=u.dispatch AND j.conversation=u.owner
                        WHERE (u.submitted=0 AND u.created>=?) OR j.status IN ('pending','running') LIMIT 1""",
                        (routing.now_ms()-120000,)).fetchone()
                for owner in owners:
                    try:
                        process_owner(owner, idle_since, agentapi, events_dir)
                    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                        print(f"Monitor delivery pending for {owner}: {exc}", file=sys.stderr, flush=True)
                sock.settimeout(.35 if owners or active_legacy else 60)
                try:
                    sock.recv(1024)
                except socket.timeout:
                    pass
        finally:
            with routing.connection(True) as db:
                db.execute("DELETE FROM event_listeners WHERE owner='*' AND pid=?", (os.getpid(),))


if __name__ == "__main__":
    followup_hook.use_server_home()
    data_dir = Path(os.environ["ANTIGRAVITY_EXECUTABLE_DATA_DIR"])
    agentapi = shutil.which("agentapi")
    if not data_dir.is_absolute() or not agentapi:
        sys.exit("Monitor event follow-up must run as an Antigravity App sidecar.")
    directory = routing.database().parent
    directory.mkdir(parents=True, exist_ok=True)
    with locked(directory / ".monitor-event-sidecar.lock", wait=False):
        serve(agentapi, data_dir.parent / "events")
