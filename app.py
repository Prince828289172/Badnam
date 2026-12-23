import os
import json
import time
import sqlite3
import secrets
import logging
import threading
from pathlib import Path
from functools import wraps
from urllib import request as urlrequest, error as urlerror

from flask import Flask, request, render_template_string, jsonify, session, Response
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

# ==========================================================
# PRINCE AURA+ FB DASHBOARD
# Persistent accounts + task history + central admin panel.
# Consistent JSON + SQLite storage, SQLite auto-migration,
# optional thread_id, task scheduler, sending worker,
# live /api/stats running count, and separate sent vs dry_run_count.
# ==========================================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("prince_aura_fb")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
STATE_FILE = DATA_DIR / "state.json"
USERS_FILE = DATA_DIR / "users.json"
SQLITE_FILE = DATA_DIR / "tasks_recovery.sqlite3"
for folder in (DATA_DIR, UPLOAD_DIR):
    folder.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.debug = False
app.config["MAX_CONTENT_LENGTH"] = 3 * 1024 * 1024
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
if os.environ.get("SESSION_COOKIE_SECURE", "0") == "1":
    app.config["SESSION_COOKIE_SECURE"] = True

secret_file = DATA_DIR / "flask_secret.key"
if os.environ.get("FLASK_SECRET_KEY"):
    app.secret_key = os.environ["FLASK_SECRET_KEY"]
elif secret_file.exists():
    app.secret_key = secret_file.read_text(encoding="utf-8").strip()
else:
    secret = secrets.token_hex(32)
    secret_file.write_text(secret, encoding="utf-8")
    app.secret_key = secret

ADMIN_USERNAME = os.environ.get("ADMIN_USER", "ARJUNTHAKUR")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASS", "ARJUNTHAKUR")
ADMIN_PANEL_PASS = os.environ.get("ADMIN_PANEL_PASS", "PRINCE_X_AFFAN")
ADMIN_DISPLAY_NAME = "PRINCE • SERVER OWNER"
BANNER_URL = os.environ.get(
    "BANNER_URL",
    "https://i.ibb.co/m5mKsjG2/zk-NBtlym-M6z-X4-Dndr-U.gif"
)

# Authorized messaging gateway settings (optional thread_id)
MESSAGING_WEBHOOK_URL = os.environ.get("MESSAGING_WEBHOOK_URL", "").strip()
MESSAGING_AUTH_TOKEN = os.environ.get("MESSAGING_AUTH_TOKEN", "").strip()
FB_DRY_RUN = os.environ.get("FB_DRY_RUN", "1") == "1"
AUTO_RESUME_ON_STARTUP = os.environ.get("AUTO_RESUME_ON_STARTUP", "1") == "1"

lock = threading.RLock()
PROCESS_START_TIME = time.time()
ACTIVE_WORKERS = set()
WORKER_SEMAPHORE = threading.Semaphore(max(1, int(os.environ.get("MAX_CONCURRENT_WORKERS", "4"))))
RECOVERY_REPORT = {
    "saved_tasks": [],
    "incomplete_tasks": [],
    "missing_txt_tasks": [],
    "paused_after_restart": [],
    "scheduled_after_restart": [],
    "skipped_terminal": [],
    "recovered_at": "",
}

SQLITE_EXPECTED_COLUMNS = {
    "task_id": "TEXT PRIMARY KEY",
    "owner": "TEXT NOT NULL DEFAULT ''",
    "thread_id": "TEXT NOT NULL DEFAULT ''",
    "name_prefix": "TEXT NOT NULL DEFAULT ''",
    "last_hater_name": "TEXT NOT NULL DEFAULT ''",
    "time_interval": "INTEGER NOT NULL DEFAULT 10",
    "filename": "TEXT NOT NULL DEFAULT ''",
    "message_count": "INTEGER NOT NULL DEFAULT 0",
    "sent": "INTEGER NOT NULL DEFAULT 0",
    "dry_run_count": "INTEGER NOT NULL DEFAULT 0",
    "resume_index": "INTEGER NOT NULL DEFAULT 0",
    "status": "TEXT NOT NULL DEFAULT 'paused'",
    "created": "TEXT NOT NULL DEFAULT ''",
    "run_since": "REAL NOT NULL DEFAULT 0",
    "next_run_at": "REAL NOT NULL DEFAULT 0",
    "last_error": "TEXT NOT NULL DEFAULT ''",
    "incomplete_reasons_json": "TEXT NOT NULL DEFAULT '[]'",
    "warnings_json": "TEXT NOT NULL DEFAULT '[]'",
    "missing_txt_file": "INTEGER NOT NULL DEFAULT 0",
    "updated_at": "REAL NOT NULL DEFAULT 0",
}


def atomic_json(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def init_sqlite():
    conn = sqlite3.connect(SQLITE_FILE, timeout=30)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                owner TEXT NOT NULL DEFAULT '',
                thread_id TEXT NOT NULL DEFAULT '',
                name_prefix TEXT NOT NULL DEFAULT '',
                last_hater_name TEXT NOT NULL DEFAULT '',
                time_interval INTEGER NOT NULL DEFAULT 10,
                filename TEXT NOT NULL DEFAULT '',
                message_count INTEGER NOT NULL DEFAULT 0,
                sent INTEGER NOT NULL DEFAULT 0,
                dry_run_count INTEGER NOT NULL DEFAULT 0,
                resume_index INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'paused',
                created TEXT NOT NULL DEFAULT '',
                run_since REAL NOT NULL DEFAULT 0,
                next_run_at REAL NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                incomplete_reasons_json TEXT NOT NULL DEFAULT '[]',
                warnings_json TEXT NOT NULL DEFAULT '[]',
                missing_txt_file INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0
            )
        """)
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(tasks);").fetchall()
        }
        for col, col_def in SQLITE_EXPECTED_COLUMNS.items():
            if col == "task_id" or col in existing_cols:
                continue
            alter_def = col_def.replace("PRIMARY KEY", "").strip()
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {alter_def};")
            logger.info("SQLite auto-migration: added column '%s' to tasks", col)
        conn.commit()
    finally:
        conn.close()


def write_sqlite_tasks_tx(tasks_dict, now):
    init_sqlite()
    conn = sqlite3.connect(SQLITE_FILE, timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        existing_ids = {row[0] for row in conn.execute("SELECT task_id FROM tasks").fetchall()}
        current_ids = set(tasks_dict.keys())
        for removed_id in existing_ids - current_ids:
            conn.execute("DELETE FROM tasks WHERE task_id = ?", (removed_id,))

        for tid, t in tasks_dict.items():
            reasons = list(t.get("incomplete_reasons", []) or [])
            warnings = list(t.get("warnings", []) or [])
            missing_txt = 1 if ("missing_upload_file" in reasons or "missing_filename" in reasons) else 0
            conn.execute("""
                INSERT INTO tasks (
                    task_id, owner, thread_id, name_prefix, last_hater_name,
                    time_interval, filename, message_count, sent, dry_run_count,
                    resume_index, status, created, run_since, next_run_at,
                    last_error, incomplete_reasons_json, warnings_json,
                    missing_txt_file, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    owner=excluded.owner,
                    thread_id=excluded.thread_id,
                    name_prefix=excluded.name_prefix,
                    last_hater_name=excluded.last_hater_name,
                    time_interval=excluded.time_interval,
                    filename=excluded.filename,
                    message_count=excluded.message_count,
                    sent=excluded.sent,
                    dry_run_count=excluded.dry_run_count,
                    resume_index=excluded.resume_index,
                    status=excluded.status,
                    created=excluded.created,
                    run_since=excluded.run_since,
                    next_run_at=excluded.next_run_at,
                    last_error=excluded.last_error,
                    incomplete_reasons_json=excluded.incomplete_reasons_json,
                    warnings_json=excluded.warnings_json,
                    missing_txt_file=excluded.missing_txt_file,
                    updated_at=excluded.updated_at
            """, (
                tid,
                str(t.get("owner", "")),
                str(t.get("thread_id", "")),
                str(t.get("name_prefix", "")),
                str(t.get("last_hater_name", "")),
                int(t.get("time_interval", 10) or 10),
                str(t.get("filename", "")),
                int(t.get("message_count", 0) or 0),
                int(t.get("sent", 0) or 0),
                int(t.get("dry_run_count", 0) or 0),
                int(t.get("resume_index", 0) or 0),
                str(t.get("status", "paused")),
                str(t.get("created", "")),
                float(t.get("run_since", 0) or 0),
                float(t.get("next_run_at", 0) or 0),
                str(t.get("last_error", "")),
                json.dumps(reasons, ensure_ascii=False),
                json.dumps(warnings, ensure_ascii=False),
                missing_txt,
                float(t.get("updated_at", now) or now),
            ))
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def load_tasks_from_sqlite():
    if not SQLITE_FILE.exists():
        return {}
    init_sqlite()
    conn = sqlite3.connect(SQLITE_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM tasks").fetchall()
        out = {}
        for r in rows:
            keys = set(r.keys())
            try:
                reasons = json.loads(r["incomplete_reasons_json"] or "[]") if "incomplete_reasons_json" in keys else []
                if not isinstance(reasons, list):
                    reasons = []
            except Exception:
                reasons = []
            try:
                warnings = json.loads(r["warnings_json"] or "[]") if "warnings_json" in keys else []
                if not isinstance(warnings, list):
                    warnings = []
            except Exception:
                warnings = []
            out[r["task_id"]] = {
                "owner": r["owner"] if "owner" in keys else "",
                "thread_id": r["thread_id"] if "thread_id" in keys else "",
                "name_prefix": r["name_prefix"] if "name_prefix" in keys else "",
                "last_hater_name": r["last_hater_name"] if "last_hater_name" in keys else "",
                "time_interval": int(r["time_interval"] or 10) if "time_interval" in keys else 10,
                "filename": r["filename"] if "filename" in keys else "",
                "message_count": int(r["message_count"] or 0) if "message_count" in keys else 0,
                "sent": int(r["sent"] or 0) if "sent" in keys else 0,
                "dry_run_count": int(r["dry_run_count"] or 0) if "dry_run_count" in keys else 0,
                "resume_index": int(r["resume_index"] or 0) if "resume_index" in keys else 0,
                "status": r["status"] if "status" in keys else "paused",
                "created": r["created"] if "created" in keys else "",
                "run_since": float(r["run_since"] or 0) if "run_since" in keys else 0.0,
                "next_run_at": float(r["next_run_at"] or 0) if "next_run_at" in keys else 0.0,
                "last_error": r["last_error"] if "last_error" in keys else "",
                "incomplete_reasons": reasons,
                "warnings": warnings,
                "missing_txt_file": bool(r["missing_txt_file"]) if "missing_txt_file" in keys else False,
                "updated_at": float(r["updated_at"] or 0) if "updated_at" in keys else 0.0,
            }
        return out
    finally:
        conn.close()


def load_users():
    if USERS_FILE.exists():
        try:
            data = json.loads(USERS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            logger.exception("Could not read users.json")
    return {}


USERS = load_users()


def save_users():
    with lock:
        atomic_json(USERS_FILE, USERS)


def ensure_admin_user():
    with lock:
        if ADMIN_USERNAME not in USERS:
            USERS[ADMIN_USERNAME] = {
                "password_hash": generate_password_hash(ADMIN_PASSWORD),
                "created": time.time(),
                "role": "admin",
            }
            save_users()
        else:
            USERS[ADMIN_USERNAME].setdefault("role", "admin")
            USERS[ADMIN_USERNAME].setdefault("created", time.time())
            save_users()


ensure_admin_user()


def validate_task_record(task_id, task):
    reasons = []
    filename = str(task.get("filename", "") or "").strip()
    msg_count = int(task.get("message_count", 0) or 0)
    resume_idx = int(task.get("resume_index", 0) or 0)
    sent_count = int(task.get("sent", 0) or 0)
    dry_run_count = int(task.get("dry_run_count", 0) or 0)

    # thread_id is genuinely optional; never blocks recovery or marks incomplete.
    if not filename:
        reasons.append("missing_filename")
    else:
        file_path = UPLOAD_DIR / Path(filename).name
        if not file_path.exists() or not file_path.is_file():
            reasons.append("missing_upload_file")
    if msg_count <= 0:
        reasons.append("empty_message_lines")
    if resume_idx < 0 or sent_count < 0 or dry_run_count < 0:
        reasons.append("invalid_progress_counters")
    if msg_count > 0 and resume_idx > msg_count:
        reasons.append("resume_index_out_of_bounds")
    return reasons


def compute_task_warnings(task):
    warnings = []
    if not str(task.get("thread_id", "") or "").strip():
        warnings.append("thread_id_optional_unset")
    return warnings


def _merge_task_records(json_task, sql_task):
    if not sql_task:
        return dict(json_task)
    if not json_task:
        return dict(sql_task)

    j_upd = float(json_task.get("updated_at", 0) or 0)
    s_upd = float(sql_task.get("updated_at", 0) or 0)
    primary = dict(sql_task if s_upd > j_upd else json_task)
    secondary = dict(json_task if s_upd > j_upd else sql_task)

    for k, v in secondary.items():
        if primary.get(k) in (None, "", []):
            primary[k] = v

    j_status = str(json_task.get("status", "") or "").lower()
    s_status = str(sql_task.get("status", "") or "").lower()
    if "archived" in (j_status, s_status):
        primary["status"] = "archived"
    elif "completed" in (j_status, s_status):
        primary["status"] = "completed"

    primary["sent"] = max(int(json_task.get("sent", 0) or 0), int(sql_task.get("sent", 0) or 0))
    primary["dry_run_count"] = max(int(json_task.get("dry_run_count", 0) or 0), int(sql_task.get("dry_run_count", 0) or 0))
    primary["resume_index"] = max(int(json_task.get("resume_index", 0) or 0), int(sql_task.get("resume_index", 0) or 0))
    primary["message_count"] = max(int(json_task.get("message_count", 0) or 0), int(sql_task.get("message_count", 0) or 0))
    primary["updated_at"] = max(j_upd, s_upd)
    return primary


def persist_tasks_locked(now=None):
    if now is None:
        now = time.time()
    tasks_dict = tasks_state.get("tasks", {})
    for tid, t in tasks_dict.items():
        reasons = validate_task_record(tid, t)
        t["incomplete_reasons"] = reasons
        t["warnings"] = compute_task_warnings(t)
        t["missing_txt_file"] = ("missing_upload_file" in reasons or "missing_filename" in reasons)
        t["updated_at"] = now
    write_sqlite_tasks_tx(tasks_dict, now)
    atomic_json(STATE_FILE, tasks_state)


def build_recovery_report(tasks_dict):
    saved_tasks = []
    incomplete_tasks = []
    missing_txt_tasks = []
    paused_after_restart = []
    scheduled_after_restart = []
    skipped_terminal = []

    for tid, t in tasks_dict.items():
        reasons = list(t.get("incomplete_reasons", []) or [])
        warnings = list(t.get("warnings", []) or [])
        missing_txt = bool(t.get("missing_txt_file")) or ("missing_upload_file" in reasons or "missing_filename" in reasons)
        status = str(t.get("status", "paused") or "paused").lower()
        entry = {
            "task_id": tid,
            "owner": t.get("owner", ""),
            "thread_id": t.get("thread_id", ""),
            "filename": t.get("filename", ""),
            "status": status,
            "message_count": int(t.get("message_count", 0) or 0),
            "sent": int(t.get("sent", 0) or 0),
            "dry_run_count": int(t.get("dry_run_count", 0) or 0),
            "resume_index": int(t.get("resume_index", 0) or 0),
            "reasons": reasons,
            "warnings": warnings,
        }
        saved_tasks.append(entry)
        if missing_txt:
            missing_txt_tasks.append(entry)
        if status in ("archived", "completed"):
            skipped_terminal.append(entry)
        elif reasons or status == "incomplete_record":
            incomplete_tasks.append(entry)
        elif status in ("scheduled", "queued"):
            scheduled_after_restart.append(entry)
        else:
            paused_after_restart.append(entry)

    return {
        "saved_tasks": saved_tasks,
        "incomplete_tasks": incomplete_tasks,
        "missing_txt_tasks": missing_txt_tasks,
        "paused_after_restart": paused_after_restart,
        "scheduled_after_restart": scheduled_after_restart,
        "skipped_terminal": skipped_terminal,
        "recovered_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def load_state():
    json_tasks = {}
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("tasks"), dict):
                json_tasks = data["tasks"]
            else:
                logger.warning("state.json format invalid; falling back to SQLite")
        except Exception:
            backup = DATA_DIR / f"state_corrupt_{int(time.time())}.json"
            try:
                os.replace(STATE_FILE, backup)
            except OSError:
                pass
            logger.exception("Could not read state.json; backed up and falling back to SQLite")

    sql_tasks = load_tasks_from_sqlite()
    all_ids = list(dict.fromkeys(list(json_tasks.keys()) + list(sql_tasks.keys())))

    merged_tasks = {}
    now = time.time()
    for tid in all_ids:
        task = _merge_task_records(json_tasks.get(tid), sql_tasks.get(tid))
        status = str(task.get("status", "paused") or "paused").lower()
        reasons = validate_task_record(tid, task)
        task["incomplete_reasons"] = reasons
        task["warnings"] = compute_task_warnings(task)
        task["missing_txt_file"] = ("missing_upload_file" in reasons or "missing_filename" in reasons)
        task["run_since"] = 0

        # Never mark tasks as running on restart.
        if status in ("archived", "completed"):
            task["status"] = status
        elif reasons or status == "incomplete_record":
            task["status"] = "incomplete_record"
            task["last_error"] = "Incomplete record: " + ", ".join(reasons) if reasons else "Incomplete record"
        elif status == "paused":
            task["status"] = "paused"
        elif AUTO_RESUME_ON_STARTUP and status in ("scheduled", "queued", "running", "paused_after_restart"):
            task["status"] = "scheduled"
            task["next_run_at"] = now
        else:
            task["status"] = "paused_after_restart"

        merged_tasks[tid] = task

    report = build_recovery_report(merged_tasks)
    RECOVERY_REPORT.clear()
    RECOVERY_REPORT.update(report)

    logger.info(
        "Startup recovery complete: saved=%d, scheduled=%d, paused_after_restart=%d, incomplete=%d, missing_txt=%d, terminal=%d",
        len(report["saved_tasks"]),
        len(report["scheduled_after_restart"]),
        len(report["paused_after_restart"]),
        len(report["incomplete_tasks"]),
        len(report["missing_txt_tasks"]),
        len(report["skipped_terminal"]),
    )
    return {"tasks": merged_tasks}


tasks_state = load_state()


def save_state():
    with lock:
        persist_tasks_locked(time.time())
        RECOVERY_REPORT.clear()
        RECOVERY_REPORT.update(build_recovery_report(tasks_state.get("tasks", {})))


save_state()


def read_task_lines(task):
    fname = str(task.get("filename", "") or "").strip()
    if not fname:
        return []
    path = UPLOAD_DIR / Path(fname).name
    if not path.exists() or not path.is_file():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8", errors="ignore").splitlines() if line.strip()]


def dispatch_authorized_message(task_id, task, message_text):
    """Authorized messaging service hook. Uses dry-run if no webhook URL is configured."""
    if FB_DRY_RUN or not MESSAGING_WEBHOOK_URL:
        return True, "DRY_RUN_OK"
    payload = json.dumps({
        "task_id": task_id,
        "owner": task.get("owner", ""),
        "thread_id": task.get("thread_id", "") or None,
        "message": message_text,
    }).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if MESSAGING_AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {MESSAGING_AUTH_TOKEN}"
    req = urlrequest.Request(MESSAGING_WEBHOOK_URL, data=payload, headers=headers, method="POST")
    try:
        with urlrequest.urlopen(req, timeout=15) as resp:
            body = resp.read().decode("utf-8", errors="ignore")[:200]
            return 200 <= resp.status < 300, body or "OK"
    except urlerror.HTTPError as e:
        return False, f"HTTP_{e.code}: {e.read().decode('utf-8', errors='ignore')[:160]}"
    except Exception as e:
        return False, str(e)[:160]


def sending_worker(task_id):
    if not WORKER_SEMAPHORE.acquire(blocking=False):
        with lock:
            t = tasks_state["tasks"].get(task_id)
            if t and t.get("status") not in ("archived", "completed", "paused"):
                t["status"] = "scheduled"
                t["next_run_at"] = time.time() + 2
                save_state()
        return

    try:
        with lock:
            task = tasks_state["tasks"].get(task_id)
            if not task or task.get("status") in ("archived", "completed", "paused"):
                return
            reasons = validate_task_record(task_id, task)
            if reasons:
                task["incomplete_reasons"] = reasons
                task["missing_txt_file"] = ("missing_upload_file" in reasons or "missing_filename" in reasons)
                task["status"] = "incomplete_record"
                task["run_since"] = 0
                task["last_error"] = "Incomplete record: " + ", ".join(reasons)
                save_state()
                return
            task["status"] = "running"
            task["run_since"] = time.time()
            task["last_error"] = ""
            snapshot = dict(task)
            save_state()

        lines = read_task_lines(snapshot)
        if not lines:
            with lock:
                t = tasks_state["tasks"].get(task_id)
                if t and t.get("status") not in ("archived", "completed", "paused"):
                    t["status"] = "incomplete_record"
                    t["incomplete_reasons"] = ["empty_message_lines"]
                    t["run_since"] = 0
                    save_state()
            return

        resume_idx = int(snapshot.get("resume_index", 0) or 0)
        if resume_idx >= len(lines):
            resume_idx = 0

        prefix = str(snapshot.get("name_prefix", "") or "").strip()
        suffix = str(snapshot.get("last_hater_name", "") or "").strip()
        msg_text = " ".join(p for p in (prefix, lines[resume_idx], suffix) if p)
        interval = max(1, min(int(snapshot.get("time_interval", 10) or 10), 86400))

        ok, info = dispatch_authorized_message(task_id, snapshot, msg_text)
        now = time.time()

        with lock:
            t = tasks_state["tasks"].get(task_id)
            if not t:
                return
            t["run_since"] = 0
            if t.get("status") in ("archived", "completed", "paused"):
                save_state()
                return
            if ok and info == "DRY_RUN_OK":
                # Dry-run never increments real sent counter or consumes resume_index.
                t["dry_run_count"] = int(t.get("dry_run_count", 0) or 0) + 1
                t["status"] = "scheduled"
                t["next_run_at"] = now + interval
                t["last_error"] = "Dry-run only: no message delivered."
            elif ok:
                t["sent"] = int(t.get("sent", 0) or 0) + 1
                next_idx = resume_idx + 1
                if next_idx >= len(lines):
                    t["resume_index"] = len(lines)
                    t["status"] = "completed"
                    t["next_run_at"] = 0
                    t["last_error"] = ""
                else:
                    t["resume_index"] = next_idx
                    t["status"] = "scheduled"
                    t["next_run_at"] = now + interval
                    t["last_error"] = ""
            else:
                t["status"] = "scheduled"
                t["next_run_at"] = now + max(interval, 15)
                t["last_error"] = f"Dispatch retry: {info}"
            save_state()
    finally:
        with lock:
            ACTIVE_WORKERS.discard(task_id)
        WORKER_SEMAPHORE.release()


def task_scheduler_worker():
    while True:
        try:
            now = time.time()
            due_ids = []
            with lock:
                for tid, t in tasks_state.get("tasks", {}).items():
                    if tid in ACTIVE_WORKERS:
                        continue
                    status = str(t.get("status", "paused") or "paused").lower()
                    if status in ("archived", "completed", "paused", "incomplete_record"):
                        continue
                    if status == "queued":
                        t["status"] = "scheduled"
                        t["next_run_at"] = now
                    next_run = float(t.get("next_run_at", 0) or 0)
                    if next_run <= now:
                        ACTIVE_WORKERS.add(tid)
                        due_ids.append(tid)

            for tid in due_ids:
                threading.Thread(target=sending_worker, args=(tid,), daemon=True).start()
        except Exception:
            logger.exception("Task scheduler tick error")
        time.sleep(2)


def is_admin():
    username = session.get("user")
    return bool(username and USERS.get(username, {}).get("role") == "admin")


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("user") or session["user"] not in USERS:
            return jsonify({"error": "Please login first", "login": True}), 401
        return fn(*args, **kwargs)
    return wrapper


def task_view(task_id, task):
    reasons = list(task.get("incomplete_reasons", []) or [])
    warnings = list(task.get("warnings", []) or [])
    active_worker = task_id in ACTIVE_WORKERS
    return {
        "task_id": task_id,
        "owner": task.get("owner", ""),
        "thread_id": task.get("thread_id", ""),
        "message_count": int(task.get("message_count", 0) or 0),
        "sent": int(task.get("sent", 0) or 0),
        "dry_run_count": int(task.get("dry_run_count", 0) or 0),
        "resume_index": int(task.get("resume_index", 0) or 0),
        "time_interval": int(task.get("time_interval", 10) or 10),
        "next_run_at": float(task.get("next_run_at", 0) or 0),
        "status": "running" if active_worker else task.get("status", "paused"),
        "is_worker_active": active_worker,
        "created": task.get("created", ""),
        "filename": task.get("filename", ""),
        "last_error": task.get("last_error", ""),
        "incomplete_reasons": reasons,
        "warnings": warnings,
        "missing_txt_file": bool(task.get("missing_txt_file")) or ("missing_upload_file" in reasons or "missing_filename" in reasons),
    }


LOGIN_TEMPLATE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PRINCE AURA+ • Login</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.0/css/all.min.css">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800;900&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:20px;background:radial-gradient(circle at 20% 10%,#32105e 0,transparent 35%),radial-gradient(circle at 90% 90%,#082c55 0,transparent 35%),#050611;color:#f5f2ff;font-family:Inter,sans-serif}
.card{width:min(100%,420px);padding:25px;border:1px solid #9b4dff;border-radius:25px;background:linear-gradient(145deg,rgba(26,17,49,.96),rgba(8,14,31,.97));box-shadow:0 0 35px #812cff55, inset 0 0 25px #6c28aa18}
.logo{height:150px;border-radius:17px;overflow:hidden;border:1px solid #9d5cff;margin-bottom:20px;background:#101020}.logo img{width:100%;height:100%;object-fit:cover}
h1{text-align:center;font-size:23px;letter-spacing:2px;margin:5px 0;color:#fff;text-shadow:0 0 16px #a34dff}.sub{text-align:center;color:#a9a2c5;font-size:10px;letter-spacing:3px;margin-bottom:22px;font-weight:800}
label{display:block;font-size:10px;font-weight:900;letter-spacing:1px;color:#bca6ff;margin:12px 0 6px}
input{width:100%;padding:13px 14px;border-radius:12px;border:1px solid #583b85;background:#090b19;color:#fff;outline:none}input:focus{border-color:#bd75ff;box-shadow:0 0 13px #9b4dff55}
button{width:100%;padding:13px;border:0;border-radius:12px;background:linear-gradient(100deg,#7929d8,#2869d9);color:white;font-weight:900;letter-spacing:1px;margin-top:13px;box-shadow:0 5px 20px #6e37d955}
.alt{background:transparent;border:1px solid #784bb0}.switch{text-align:center;color:#aaa2c5;font-size:12px;margin-top:17px}.switch a{color:#d6a4ff;font-weight:900;cursor:pointer}.err{display:none;padding:10px;border:1px solid #ff547b;border-radius:10px;color:#ff9bb1;font-size:11px;text-align:center;margin-bottom:10px}
</style></head><body><div class="card">
<div class="logo"><img src="/api/banner" alt="PRINCE AURA+"></div>
<h1>PRINCE AURA+</h1><div class="sub">SECURE SERVER ACCESS</div><div class="err" id="err"></div>
<form id="login"><label>USERNAME</label><input id="lu" autocomplete="username" required><label>PASSWORD</label><input id="lp" type="password" autocomplete="current-password" required><button>LOGIN TO DASHBOARD</button></form>
<form id="adminKey"><label>ADMIN PASSWORD</label><input id="ak" type="password" placeholder="PRINCE_X_AFFAN"><button class="alt">OPEN ADMIN PANEL</button></form>
<form id="register" style="display:none"><label>NEW USERNAME</label><input id="ru"><label>PASSWORD (MIN 8)</label><input id="rp" type="password"><button>CREATE ACCOUNT</button></form>
<div class="switch" id="s1">NEW USER? <a onclick="reg()">CREATE ACCOUNT</a></div><div class="switch" id="s2" style="display:none">ALREADY REGISTERED? <a onclick="log()">LOGIN</a></div>
</div><script>
const err=m=>{let e=document.getElementById('err');e.textContent=m;e.style.display='block'};
function reg(){login.style.display=adminKey.style.display=s1.style.display='none';register.style.display=s2.style.display='block';err('')}
function log(){register.style.display=s2.style.display='none';login.style.display=adminKey.style.display=s1.style.display='block';err('')}
login.onsubmit=async e=>{e.preventDefault();let d=new URLSearchParams({username:lu.value.trim(),password:lp.value});let r=await fetch('/api/login',{method:'POST',body:d});let j=await r.json();if(r.ok)location.href='/';else err(j.error||'LOGIN FAILED')};
adminKey.onsubmit=async e=>{e.preventDefault();let r=await fetch('/api/admin_login',{method:'POST',body:new URLSearchParams({admin_password:ak.value})});let j=await r.json();if(r.ok)location.href='/';else err(j.error||'INVALID PASSWORD')};
register.onsubmit=async e=>{e.preventDefault();let r=await fetch('/api/register',{method:'POST',body:new URLSearchParams({username:ru.value.trim(),password:rp.value})});let j=await r.json();if(r.ok)location.href='/';else err(j.error||'REGISTER FAILED')};
</script></body></html>"""


DASHBOARD_TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PRINCE AURA+ Dashboard</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.0/css/all.min.css">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800;900&display=swap" rel="stylesheet">
<style>
:root{--bg:#070812;--panel:#111326;--panel2:#171a33;--purple:#a855f7;--blue:#4287ff;--pink:#ed4dff;--text:#f4f1ff;--muted:#a09bbd}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}html,body{margin:0;height:100%;font-family:Inter,sans-serif;background:var(--bg);color:var(--text);text-transform:uppercase}
body:before{content:"";position:fixed;inset:0;pointer-events:none;background:radial-gradient(circle at 8% 8%,#7025b52a,transparent 32%),radial-gradient(circle at 90% 85%,#1266b52b,transparent 34%);z-index:0}
.app{position:relative;z-index:1;height:100%;overflow:auto;padding:14px 13px 92px;max-width:850px;margin:auto}
.header{display:flex;align-items:center;justify-content:space-between;padding:13px 15px;border:1px solid #7545b8;border-radius:17px;background:#111326eF;box-shadow:0 0 20px #8b35df26;margin-bottom:15px}
.brand{font-size:14px;font-weight:900;letter-spacing:2px;text-align:center;flex:1;text-shadow:0 0 13px #b85cff}.iconbtn{width:37px;height:37px;border:1px solid #a855f7;border-radius:12px;background:#251443;color:#e9c9ff}
.banner{height:190px;overflow:hidden;border-radius:18px;border:1px solid #9b55ef;box-shadow:0 0 24px #8b35df33;margin-bottom:15px;position:relative;background:#111}.banner img{width:100%;height:100%;object-fit:cover}.banner:after{content:"";position:absolute;inset:40% 0 0;background:linear-gradient(transparent,#080812eF)}.bannertext{position:absolute;z-index:1;bottom:13px;left:10px;right:10px;text-align:center}.bannertext b{font-size:17px;letter-spacing:2px;text-shadow:0 0 12px #b45aff}.bannertext small{display:block;color:#d1b7ff;font-size:9px;letter-spacing:2px;margin-top:5px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}.stat,.panel,.task{background:linear-gradient(145deg,#171a33,#0e1021);border:1px solid #594080;border-radius:16px;box-shadow:inset 0 0 18px #8d45d20c,0 5px 18px #0005}
.stat{padding:14px;display:flex;align-items:center;gap:11px}.stat i{font-size:19px;color:#c47aff}.label{font-size:9px;color:var(--muted);font-weight:800}.value{font-size:18px;font-weight:900;margin-top:4px}.panel{padding:16px;margin-top:13px}.title{font-size:12px;color:#d5a8ff;font-weight:900;letter-spacing:1px;margin-bottom:13px}
input,select{width:100%;background:#090b19;color:#fff;border:1px solid #60438b;border-radius:10px;padding:12px;margin:5px 0 10px;outline:none}input:focus,select:focus{border-color:#bd75ff;box-shadow:0 0 12px #9b4dff44}
.btn{border:1px solid #9c5ce4;background:linear-gradient(100deg,#7428c9,#205bbd);color:white;border-radius:10px;padding:11px 14px;font-size:11px;font-weight:900;width:100%;letter-spacing:1px}.btn.outline{background:transparent;color:#d8b7ff}.btn.danger{background:#381526;border-color:#d84a7b;color:#ffb5cc}
.nav{position:fixed;z-index:5;bottom:0;left:0;right:0;height:68px;background:#0d0e20f5;border-top:1px solid #68429b;display:flex;justify-content:space-around;align-items:center;backdrop-filter:blur(14px)}
.nav div{text-align:center;color:#8983a7;font-size:9px;font-weight:900;cursor:pointer}.nav i{display:block;font-size:17px;margin-bottom:4px}.nav .active{color:#d39aff;text-shadow:0 0 12px #a855f7}
.page{display:none}.page.active{display:block}.task{padding:13px;margin:10px 0}.taskhead{font-weight:900;color:#d6a1ff;font-size:11px;margin-bottom:7px}.line{display:flex;justify-content:space-between;gap:12px;padding:6px 0;border-bottom:1px solid #ffffff12;font-size:10px}.line span:first-child{color:#9189ad}.badge{color:#ffd17b}.twobtn{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px}
.modal{display:none;position:fixed;z-index:10;inset:0;background:#000b;padding:18px;overflow:auto}.modalbox{max-width:720px;margin:35px auto;background:#111326;border:1px solid #a855f7;border-radius:18px;padding:17px;box-shadow:0 0 35px #9b4dff44}.modalhead{display:flex;justify-content:space-between;align-items:center;color:#d9aaff;font-weight:900;margin-bottom:14px}.userbox{padding:11px;border:1px solid #493365;border-radius:12px;margin:8px 0;background:#0c0e1e;font-size:10px}.muted{color:#9991b3;font-size:10px}.notice{font-size:10px;color:#d6c6f4;line-height:1.6;border:1px solid #60438b;border-radius:12px;padding:11px;margin-bottom:12px}
.toast{position:fixed;z-index:20;top:15px;left:50%;transform:translateX(-50%);background:#54208a;color:white;padding:11px 16px;border-radius:10px;display:none;font-size:11px;font-weight:800;max-width:90%}
@media(min-width:600px){.grid{grid-template-columns:repeat(4,1fr)}.banner{height:235px}}
</style></head><body>
<div id="toast" class="toast"></div><main class="app">
<header class="header"><button class="iconbtn" onclick="logout()"><i class="fa-solid fa-right-from-bracket"></i></button><div class="brand" id="brand">PRINCE AURA+ FB PANEL</div><button class="iconbtn" onclick="openAdmin()"><i class="fa-solid fa-crown"></i></button></header>
<section class="page active" id="home">
<div class="banner"><img src="/api/banner" alt="PRINCE"><div class="bannertext"><b>PRINCE AURA+ ENGINE</b><small>NEON CONTROL • PERSISTENT DASHBOARD</small></div></div>
<div class="grid">
<div class="stat"><i class="fa-solid fa-envelope"></i><div><div class="label">SAVED RECORDS</div><div class="value" id="sent">0</div></div></div>
<div class="stat"><i class="fa-solid fa-play-circle"></i><div><div class="label">RUNNING</div><div class="value" id="running">0</div></div></div>
<div class="stat"><i class="fa-solid fa-pause-circle"></i><div><div class="label">PAUSED / INCOMPLETE</div><div class="value" id="paused">0</div></div></div>
<div class="stat"><i class="fa-solid fa-clock"></i><div><div class="label">UPTIME</div><div class="value" id="uptime">0S</div></div></div>
</div><div class="panel" style="text-align:center"><div class="title">✦ SYSTEM STATUS ✦</div><div style="font-size:17px;font-weight:900;color:#d6a1ff">AURA+ ONLINE</div><div class="muted" style="margin-top:7px" id="sysSub">JSON + SQLITE AUTO-MIGRATED • LIVE RUNNING STATS • DRY-RUN & SENT SEPARATED</div></div>
</section>
<section class="page" id="broadcast"><div class="panel"><div class="title"><i class="fa-solid fa-folder-plus"></i> SAVE & SCHEDULE TASK</div>
<div class="notice">Task settings and progress are persisted in JSON and SQLite with auto-migration. Thread ID is optional. Dry-run ticks increment DRY-RUN count without increasing SENT.</div>
<form id="taskForm"><input name="threadId" placeholder="THREAD / CONVERSATION ID (OPTIONAL)">
<input name="kidx" placeholder="TASK PREFIX / LABEL">
<input name="lastHater" placeholder="SECOND LABEL (OPTIONAL)">
<input name="time" type="number" min="1" max="86400" value="10" placeholder="INTERVAL (SECONDS)">
<select name="initialStatus"><option value="paused">SAVE AS PAUSED</option><option value="scheduled">SAVE & SCHEDULE</option></select>
<label class="muted">TEXT FILE FOR TASK</label><input name="txtFile" type="file" accept=".txt" required>
<button class="btn">SAVE TASK RECORD</button></form></div></section>
<section class="page" id="manage"><div class="panel"><div class="title">TASK HISTORY</div><button class="btn outline" onclick="loadTasks()">REFRESH RECORDS</button><div id="tasks"></div></div></section>
</main>
<nav class="nav"><div class="active" data-page="home" onclick="page('home',this)"><i class="fa-solid fa-house"></i>HOME</div><div data-page="broadcast" onclick="page('broadcast',this)"><i class="fa-solid fa-folder-plus"></i>SAVE</div><div data-page="manage" onclick="page('manage',this)"><i class="fa-solid fa-clock-rotate-left"></i>HISTORY</div></nav>
<div class="modal" id="adminModal"><div class="modalbox"><div class="modalhead"><span><i class="fa-solid fa-crown"></i> CENTRAL ADMIN PANEL</span><button class="iconbtn" onclick="closeAdmin()">✕</button></div>
<div id="adminBody"><input id="panelPass" type="password" placeholder="ADMIN PANEL PASSWORD"><button class="btn" onclick="unlockAdmin()">UNLOCK ADMIN PANEL</button></div></div></div>
<script>
const $=s=>document.querySelector(s);
function toast(m){let t=$('#toast');t.textContent=m;t.style.display='block';setTimeout(()=>t.style.display='none',2600)}
function page(p,el){document.querySelectorAll('.page').forEach(x=>x.classList.remove('active'));$('#'+p).classList.add('active');document.querySelectorAll('.nav div').forEach(x=>x.classList.remove('active'));el.classList.add('active');if(p==='manage')loadTasks();if(p==='home')loadStats()}
async function api(url,opts={}){let r=await fetch(url,opts);let j=await r.json();if(!r.ok)throw Error(j.error||'REQUEST FAILED');return j}
function formBody(obj){return new URLSearchParams(obj)}
async function loadStats(){try{let s=await api('/api/stats');$('#sent').textContent=s.task_count;$('#running').textContent=s.running;$('#paused').textContent=s.paused;$('#uptime').textContent=s.uptime_sec+'S';$('#brand').textContent=s.user_display;$('#sysSub').textContent=`USERS: ${s.user_count} · SENT: ${s.total_sent} · DRY-RUN: ${s.total_dry_run_count}`}catch(e){toast(e.message)}}
function safe(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function taskCards(list){if(!list.length)return '<div class="muted" style="text-align:center;padding:20px">NO SAVED TASK RECORDS</div>';return list.map(t=>`<div class="task"><div class="taskhead">ID: ${safe(t.task_id)} · <span class="badge">${safe(t.status)}</span></div><div class="line"><span>OWNER</span><span>${safe(t.owner)}</span></div><div class="line"><span>THREAD REF</span><span>${safe(t.thread_id||'OPTIONAL (NONE)')}</span></div><div class="line"><span>SENT / LINES</span><span>${safe(t.sent)} / ${safe(t.message_count)}</span></div><div class="line"><span>DRY-RUNS</span><span>${safe(t.dry_run_count||0)}</span></div><div class="line"><span>RESUME IDX</span><span>${safe(t.resume_index)}</span></div><div class="line"><span>FILE</span><span>${safe(t.filename||'—')}</span></div><div class="line"><span>MISSING TXT</span><span>${t.missing_txt_file?'YES':'NO'}</span></div><div class="line"><span>CREATED</span><span>${safe(t.created||'—')}</span></div>${(t.incomplete_reasons&&t.incomplete_reasons.length)?`<div class="line"><span>INCOMPLETE</span><span>${safe(t.incomplete_reasons.join(', '))}</span></div>`:''}<div class="twobtn"><button class="btn outline" onclick="scheduleTask('${safe(t.task_id)}')">SCHEDULE</button><button class="btn outline" onclick="archiveTask('${safe(t.task_id)}')">ARCHIVE</button></div></div>`).join('')}
async function loadTasks(){try{let r=await api('/api/tasks');$('#tasks').innerHTML=taskCards(r.tasks)}catch(e){toast(e.message)}}
async function scheduleTask(id){try{let r=await api('/api/schedule_task',{method:'POST',body:formBody({task_id:id})});toast(r.message);loadTasks();loadStats()}catch(e){toast(e.message)}}
async function archiveTask(id){try{let r=await api('/api/archive_task',{method:'POST',body:formBody({task_id:id})});toast(r.message);loadTasks();loadStats()}catch(e){toast(e.message)}}
function openAdmin(){$('#adminModal').style.display='block';unlockAdmin()}function closeAdmin(){$('#adminModal').style.display='none'}
function renderRecoveryReport(rep){
  if(!rep)return '';
  const fmt=arr=>!arr.length?'<div class="muted">NONE</div>':arr.map(x=>`<div class="userbox"><b>${safe(x.task_id)}</b> · ${safe(x.status)} · SENT: ${safe(x.sent||0)} · DRY: ${safe(x.dry_run_count||0)} · FILE: ${safe(x.filename||'—')}${(x.reasons&&x.reasons.length)?`<div class="muted">REASONS: ${safe(x.reasons.join(', '))}</div>`:''}</div>`).join('');
  return `<div class="title" style="margin-top:18px">RECOVERY REPORT (${safe(rep.recovered_at||'—')})</div>` +
    `<div class="userbox"><b>SAVED:</b> ${rep.saved_tasks.length} · <b>SCHEDULED:</b> ${(rep.scheduled_after_restart||[]).length} · <b>PAUSED AFTER RESTART:</b> ${rep.paused_after_restart.length} · <b>INCOMPLETE:</b> ${rep.incomplete_tasks.length} · <b>MISSING TXT:</b> ${rep.missing_txt_tasks.length}</div>` +
    `<div class="title" style="margin-top:10px">MISSING TXT FILES (${rep.missing_txt_tasks.length})</div>${fmt(rep.missing_txt_tasks)}` +
    `<div class="title" style="margin-top:10px">INCOMPLETE RECORDS (${rep.incomplete_tasks.length})</div>${fmt(rep.incomplete_tasks)}` +
    `<div class="title" style="margin-top:10px">SAVED RECORDS (${rep.saved_tasks.length})</div>${fmt(rep.saved_tasks)}`;
}
async function unlockAdmin(){try{let pass=$('#panelPass')?$('#panelPass').value:(sessionStorage.getItem('adminPanelPass')||'');sessionStorage.setItem('adminPanelPass',pass);let r=await api('/api/admin_panel',{method:'POST',body:formBody({panel_password:pass})});let u=r.users.map(x=>`<div class="userbox"><b>${safe(x.username)}</b> · ${safe(x.role)}<div class="muted">CREATED: ${safe(x.created)} · TASKS: ${x.task_count}</div></div>`).join('')||'<div class="muted">NO USERS</div>';$('#adminBody').innerHTML=`<div class="title">REGISTERED USERS (${r.users.length})</div>${u}<div class="title" style="margin-top:18px">CREATE USER ACCOUNT</div><input id="newUser" placeholder="USERNAME"><input id="newPass" type="password" placeholder="PASSWORD (MIN 8)"><button class="btn" onclick="createUser()">CREATE USER</button>${renderRecoveryReport(r.recovery)}<div class="title" style="margin-top:20px">ALL TASK HISTORY (${r.tasks.length})</div><div id="adminTasks">${taskCards(r.tasks)}</div>`}catch(e){toast(e.message)}}
async function createUser(){try{let r=await api('/api/admin_create_user',{method:'POST',body:formBody({username:$('#newUser').value.trim(),password:$('#newPass').value})});toast(r.message);unlockAdmin()}catch(e){toast(e.message)}}
async function logout(){try{await api('/api/logout',{method:'POST'})}finally{location.reload()}}
$('#taskForm').onsubmit=async e=>{e.preventDefault();try{let r=await api('/api/save_task',{method:'POST',body:new FormData(e.target)});toast(r.message);e.target.reset();loadStats();page('manage',document.querySelector('[data-page="manage"]'))}catch(x){toast(x.message)}};
loadStats();setInterval(loadStats,15000);
</script></body></html>"""


@app.route("/api/banner")
def api_banner():
    import urllib.request
    try:
        req = urllib.request.Request(BANNER_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as response:
            content_type = response.headers.get("Content-Type", "image/gif")
            return Response(response.read(), mimetype=content_type)
    except Exception:
        return Response(b"", mimetype="image/gif")


@app.route("/")
def index():
    if not session.get("user") or session["user"] not in USERS:
        return render_template_string(LOGIN_TEMPLATE)
    return render_template_string(DASHBOARD_TEMPLATE)


@app.route("/api/login", methods=["POST"])
def api_login():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    record = USERS.get(username)
    if not record:
        return jsonify({"error": "Invalid username or password"}), 401

    stored = record.get("password_hash")
    valid = bool(stored and check_password_hash(stored, password))
    if not valid and record.get("salt") and record.get("pass"):
        import hashlib
        old_hash = hashlib.sha256((record["salt"] + password).encode()).hexdigest()
        if secrets.compare_digest(old_hash, record["pass"]):
            record["password_hash"] = generate_password_hash(password)
            record.pop("salt", None)
            record.pop("pass", None)
            save_users()
            valid = True
    if not valid:
        return jsonify({"error": "Invalid username or password"}), 401

    session.clear()
    session["user"] = username
    return jsonify({"status": "ok"})


@app.route("/api/admin_login", methods=["POST"])
def api_admin_login():
    if not secrets.compare_digest(request.form.get("admin_password", ""), ADMIN_PANEL_PASS):
        return jsonify({"error": "Invalid admin password"}), 401
    session.clear()
    session["user"] = ADMIN_USERNAME
    session["admin_panel_unlocked"] = True
    return jsonify({"status": "ok"})


@app.route("/api/register", methods=["POST"])
def api_register():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    if not username or len(username) < 3 or len(username) > 32:
        return jsonify({"error": "Username must be 3-32 characters"}), 400
    if len(password) < 8:
        return jsonify({"error": "Password must be at least 8 characters"}), 400
    if username.lower() in ("admin", "administrator") or username in USERS:
        return jsonify({"error": "Username already taken"}), 400
    with lock:
        if username in USERS:
            return jsonify({"error": "Username already taken"}), 400
        USERS[username] = {
            "password_hash": generate_password_hash(password),
            "created": time.time(),
            "role": "user",
        }
        save_users()
    session.clear()
    session["user"] = username
    return jsonify({"status": "ok", "message": "Account created"})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"status": "ok"})


@app.route("/api/stats")
@login_required
def api_stats():
    username = session["user"]
    admin = is_admin()
    with lock:
        tasks = list(tasks_state["tasks"].items())
        if not admin:
            tasks = [(tid, t) for tid, t in tasks if t.get("owner") == username]
        running = sum(
            1 for tid, t in tasks
            if tid in ACTIVE_WORKERS or t.get("status") == "running"
        )
        scheduled = sum(
            1 for tid, t in tasks
            if tid not in ACTIVE_WORKERS and t.get("status") == "scheduled"
        )
        paused = sum(
            1 for tid, t in tasks
            if tid not in ACTIVE_WORKERS and t.get("status") not in ("archived", "completed", "scheduled", "running")
        )
        incomplete = sum(1 for _, t in tasks if t.get("status") == "incomplete_record")
        total_sent = sum(int(t.get("sent", 0) or 0) for _, t in tasks)
        total_dry = sum(int(t.get("dry_run_count", 0) or 0) for _, t in tasks)
        return jsonify({
            "user_display": ADMIN_DISPLAY_NAME if admin else username,
            "task_count": len(tasks),
            "paused": paused,
            "scheduled": scheduled,
            "running": running,
            "incomplete": incomplete,
            "total_sent": total_sent,
            "total_dry_run_count": total_dry,
            "user_count": len(USERS) if admin else 1,
            "uptime_sec": int(time.time() - PROCESS_START_TIME),
        })


@app.route("/api/tasks")
@login_required
def api_tasks():
    username = session["user"]
    with lock:
        items = [
            task_view(tid, task)
            for tid, task in tasks_state["tasks"].items()
            if is_admin() or task.get("owner") == username
        ]
    items.reverse()
    return jsonify({"tasks": items})


@app.route("/api/save_task", methods=["POST"])
@login_required
def api_save_task():
    txt = request.files.get("txtFile")
    if not txt or not txt.filename:
        return jsonify({"error": "Please select a TXT file"}), 400
    raw = txt.read()
    if len(raw) > 2 * 1024 * 1024:
        return jsonify({"error": "TXT file must be 2 MB or smaller"}), 400
    safe_name = secure_filename(txt.filename) or "record.txt"
    task_id = secrets.token_urlsafe(6).replace("-", "").replace("_", "")[:10]
    stored_name = f"{task_id}_{safe_name}"
    (UPLOAD_DIR / stored_name).write_bytes(raw)
    lines = [line for line in raw.decode("utf-8", errors="ignore").splitlines() if line.strip()]
    try:
        interval = max(1, min(int(request.form.get("time", "10")), 86400))
    except ValueError:
        interval = 10
    requested_status = str(request.form.get("initialStatus", "paused") or "paused").lower()
    initial_status = "scheduled" if requested_status == "scheduled" else "paused"
    now = time.time()
    task = {
        "owner": session["user"],
        "thread_id": request.form.get("threadId", "").strip()[:200],
        "name_prefix": request.form.get("kidx", "").strip()[:100],
        "last_hater_name": request.form.get("lastHater", "").strip()[:100],
        "time_interval": interval,
        "filename": stored_name,
        "message_count": len(lines),
        "sent": 0,
        "dry_run_count": 0,
        "resume_index": 0,
        "status": initial_status,
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "run_since": 0,
        "next_run_at": now if initial_status == "scheduled" else 0,
        "updated_at": now,
        "incomplete_reasons": [],
        "warnings": [],
        "missing_txt_file": False,
        "last_error": "",
    }
    reasons = validate_task_record(task_id, task)
    task["incomplete_reasons"] = reasons
    task["warnings"] = compute_task_warnings(task)
    task["missing_txt_file"] = ("missing_upload_file" in reasons or "missing_filename" in reasons)
    if reasons:
        task["status"] = "incomplete_record"
        task["last_error"] = "Incomplete record: " + ", ".join(reasons)
    with lock:
        tasks_state["tasks"][task_id] = task
        save_state()
    return jsonify({"status": "ok", "task_id": task_id, "message": f"Task {task_id} saved as {task['status'].upper()}"})


@app.route("/api/schedule_task", methods=["POST"])
@login_required
def api_schedule_task():
    task_id = request.form.get("task_id", "").strip()
    with lock:
        task = tasks_state["tasks"].get(task_id)
        if not task:
            return jsonify({"error": "Task not found"}), 404
        if not is_admin() and task.get("owner") != session["user"]:
            return jsonify({"error": "Access denied"}), 403
        reasons = validate_task_record(task_id, task)
        if reasons:
            task["status"] = "incomplete_record"
            task["incomplete_reasons"] = reasons
            task["last_error"] = "Incomplete record: " + ", ".join(reasons)
            save_state()
            return jsonify({"error": "Task is incomplete; fix file/lines first"}), 400
        if int(task.get("resume_index", 0) or 0) >= int(task.get("message_count", 0) or 0):
            task["resume_index"] = 0
        task["status"] = "scheduled"
        task["next_run_at"] = time.time()
        task["last_error"] = ""
        save_state()
    return jsonify({"status": "ok", "message": f"Task {task_id} scheduled"})


@app.route("/api/archive_task", methods=["POST"])
@login_required
def api_archive_task():
    task_id = request.form.get("task_id", "").strip()
    with lock:
        task = tasks_state["tasks"].get(task_id)
        if not task:
            return jsonify({"error": "Task not found"}), 404
        if not is_admin() and task.get("owner") != session["user"]:
            return jsonify({"error": "Access denied"}), 403
        task["status"] = "archived"
        task["run_since"] = 0
        task["next_run_at"] = 0
        save_state()
    return jsonify({"status": "ok", "message": "Task record archived"})


@app.route("/api/admin_panel", methods=["POST"])
@login_required
def api_admin_panel():
    if not is_admin():
        return jsonify({"error": "Access denied"}), 403
    supplied = request.form.get("panel_password", "")
    if not session.get("admin_panel_unlocked") and not secrets.compare_digest(supplied, ADMIN_PANEL_PASS):
        return jsonify({"error": "Wrong admin panel password"}), 403
    session["admin_panel_unlocked"] = True
    with lock:
        users = []
        for username, record in USERS.items():
            count = sum(1 for t in tasks_state["tasks"].values() if t.get("owner") == username)
            users.append({
                "username": username,
                "role": record.get("role", "user"),
                "created": time.strftime("%Y-%m-%d %H:%M", time.localtime(record.get("created", time.time()))),
                "task_count": count,
            })
        users.sort(key=lambda x: (x["role"] != "admin", x["username"].lower()))
        tasks = [task_view(tid, task) for tid, task in tasks_state["tasks"].items()]
        report = dict(RECOVERY_REPORT)
    tasks.reverse()
    return jsonify({"users": users, "tasks": tasks, "recovery": report})


@app.route("/api/admin_create_user", methods=["POST"])
@login_required
def api_admin_create_user():
    if not is_admin():
        return jsonify({"error": "Access denied"}), 403
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    if len(username) < 3 or len(username) > 32 or len(password) < 8:
        return jsonify({"error": "Username 3-32 chars; password minimum 8 chars"}), 400
    with lock:
        if username in USERS or username.lower() in ("admin", "administrator"):
            return jsonify({"error": "Username already exists"}), 400
        USERS[username] = {
            "password_hash": generate_password_hash(password),
            "created": time.time(),
            "role": "user",
        }
        save_users()
    return jsonify({"status": "ok", "message": f"User {username} created"})


@app.route("/health")
def health():
    with lock:
        count = len(tasks_state.get("tasks", {}))
        report = dict(RECOVERY_REPORT)
        active_count = len(ACTIVE_WORKERS)
    return jsonify({
        "ok": True,
        "app": "PRINCE AURA+",
        "saved_task_records": count,
        "active_workers": active_count,
        "storage": {"json": str(STATE_FILE.name), "sqlite": str(SQLITE_FILE.name)},
        "recovery": report,
        "dry_run": FB_DRY_RUN,
        "auto_resume_on_startup": AUTO_RESUME_ON_STARTUP,
        "webhook_configured": bool(MESSAGING_WEBHOOK_URL),
    })


if __name__ == "__main__":
    scheduler_thread = threading.Thread(target=task_scheduler_worker, daemon=True, name="task_scheduler")
    scheduler_thread.start()
    port = int(os.environ.get("PORT", "5000"))
    logger.info("Starting PRINCE AURA+ dashboard on port %s", port)
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
