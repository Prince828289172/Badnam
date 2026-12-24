import base64
from datetime import datetime
from functools import wraps
import hashlib
import hmac
import json
import os
import random
import sqlite3
import threading
import time
import uuid

from flask import Flask, flash, jsonify, redirect, render_template_string, request, session
import requests
from werkzeug.security import check_password_hash, generate_password_hash

try:
    from cryptography.fernet import Fernet
    _HAS_FERNET = True
except Exception:
    Fernet = None
    _HAS_FERNET = False

# Env-free fixed config
FIXED_SECRET_KEY = "prince-aura-vip-secret-2026-fixed"
FIXED_TOKEN_KEY = "prince-aura-vip-token-key-2026-fixed"
AUTO_RESUME_ON_STARTUP = True
FB_DRY_RUN = False

ADMIN_USERNAME = "PRINCE_X_AFFAN"
ADMIN_PASSWORD = "Prince143"
DEFAULT_ADMIN_USERNAME = "PRINCE_X_AFFAN"
DEFAULT_ADMIN_PASSWORD = "Prince143"

app = Flask(__name__)
app.secret_key = FIXED_SECRET_KEY
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

VALID_STATES = ("RUNNING", "STOPPED", "INTERRUPTED", "COMPLETED", "ERROR")
NON_RESTARTABLE_STATES = ("STOPPED", "COMPLETED")
DB_LOCK = threading.RLock()
SPAWN_LOCK = threading.RLock()
active_threads = {}
stop_events = {}
task_restarting = set()
PROCESS_START_TIME = time.time()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "prince_aura_data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "bot_manager.db")
MESSAGES_DIR = os.path.join(DATA_DIR, "task_messages")
os.makedirs(MESSAGES_DIR, exist_ok=True)

HEADERS = {
    "Connection": "keep-alive",
    "Cache-Control": "max-age=0",
    "Upgrade-Insecure-Requests": "1",
    "User-Agent": "Mozilla/5.0 (Linux; Android 11; TECNO CE7j) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/101.0.4951.40 Mobile Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/apng,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "en-US,en;q=0.9,fr;q=0.8",
    "referer": "https://www.facebook.com/",
    "Origin": "https://www.facebook.com",
}


def save_messages_file(thread_key: str, messages: list):
    safe_name = os.path.basename(thread_key)
    path = os.path.join(MESSAGES_DIR, f"{safe_name}.json")
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(messages, f, ensure_ascii=False)
    os.replace(tmp_path, path)


def load_saved_messages(thread_key: str) -> list:
    safe_name = os.path.basename(thread_key)
    path = os.path.join(MESSAGES_DIR, f"{safe_name}.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [str(m).strip() for m in data if str(m).strip()]
    except Exception:
        pass
    return []


def _derive_key_bytes() -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256",
        FIXED_TOKEN_KEY.encode("utf-8"),
        b"prince_x_affan_token_salt_v1",
        200_000,
        dklen=32,
    )


def _get_fernet():
    if not _HAS_FERNET:
        return None
    return Fernet(base64.urlsafe_b64encode(_derive_key_bytes()))


def encrypt_token(token: str) -> str:
    if not token:
        return ""
    f = _get_fernet()
    if f is not None:
        return "fernet:" + f.encrypt(token.encode("utf-8")).decode("utf-8")
    key = _derive_key_bytes()
    nonce = os.urandom(16)
    data = token.encode("utf-8")
    stream = bytearray()
    counter = 0
    while len(stream) < len(data):
        block = hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
        stream.extend(block)
        counter += 1
    cipher = bytes(b ^ s for b, s in zip(data, stream[: len(data)]))
    tag = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
    return "hmac:" + base64.urlsafe_b64encode(nonce + tag + cipher).decode("utf-8")


def decrypt_token(blob: str) -> str:
    if not blob:
        return ""
    if blob.startswith("fernet:"):
        f = _get_fernet()
        if f is None:
            return "[ENCRYPTED_TOKEN_UNAVAILABLE]"
        try:
            return f.decrypt(blob[len("fernet:") :].encode("utf-8")).decode("utf-8")
        except Exception:
            return "[DECRYPT_ERROR]"
    if blob.startswith("hmac:"):
        try:
            raw = base64.urlsafe_b64decode(blob[len("hmac:") :].encode("utf-8"))
            nonce, tag, cipher = raw[:16], raw[16:48], raw[48:]
            key = _derive_key_bytes()
            expected = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
            if not hmac.compare_digest(tag, expected):
                return "[INTEGRITY_ERROR]"
            stream = bytearray()
            counter = 0
            while len(stream) < len(cipher):
                block = hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
                stream.extend(block)
                counter += 1
            plain = bytes(b ^ s for b, s in zip(cipher, stream[: len(cipher)]))
            return plain.decode("utf-8")
        except Exception:
            return "[DECRYPT_ERROR]"
    return blob


def mask_token(blob: str) -> str:
    token = decrypt_token(blob)
    if not token:
        return "NONE"
    if token.startswith("[") and token.endswith("]"):
        return token
    if len(token) <= 8:
        return "*" * len(token)
    return f"{token[:4]}...{token[-4:]}"


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def format_uptime(sec: int) -> str:
    sec = max(0, int(sec))
    d = sec // 86400
    h = (sec % 86400) // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    parts = []
    if d:
        parts.append(f"{d}D")
    if h:
        parts.append(f"{h}H")
    if m:
        parts.append(f"{m}M")
    parts.append(f"{s}S")
    return " ".join(parts)


def normalize_state(raw_status: str) -> str:
    s = (raw_status or "").strip().upper()
    mapping = {
        "RUNNING": "RUNNING",
        "STOPPED": "STOPPED",
        "INTERRUPTED": "INTERRUPTED",
        "COMPLETED": "COMPLETED",
        "ERROR": "ERROR",
    }
    return mapping.get(s, "STOPPED")


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _table_columns(conn, table_name: str) -> set:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {r["name"] for r in rows}


def _ensure_column(conn, table_name: str, column_name: str, ddl: str):
    if column_name not in _table_columns(conn, table_name):
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {ddl}")


def init_db():
    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'user',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    last_login TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bots (
                    thread_key TEXT PRIMARY KEY,
                    task_id TEXT UNIQUE,
                    user_id INTEGER,
                    thread_id TEXT,
                    token TEXT,
                    token_encrypted TEXT,
                    prefix TEXT,
                    bot_name TEXT,
                    start_time TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    status TEXT,
                    message_count INTEGER DEFAULT 0,
                    dry_run_count INTEGER DEFAULT 0,
                    last_message TEXT,
                    last_activity TEXT,
                    delay INTEGER DEFAULT 5,
                    config_json TEXT DEFAULT '{}',
                    history_json TEXT DEFAULT '[]',
                    recovery_reviewed_at TEXT,
                    session_id TEXT
                )
                """
            )
            _ensure_column(conn, "bots", "task_id", "task_id TEXT")
            _ensure_column(conn, "bots", "user_id", "user_id INTEGER")
            _ensure_column(conn, "bots", "token_encrypted", "token_encrypted TEXT")
            _ensure_column(conn, "bots", "created_at", "created_at TEXT")
            _ensure_column(conn, "bots", "updated_at", "updated_at TEXT")
            _ensure_column(conn, "bots", "last_activity", "last_activity TEXT")
            _ensure_column(conn, "bots", "delay", "delay INTEGER DEFAULT 5")
            _ensure_column(conn, "bots", "config_json", "config_json TEXT DEFAULT '{}'")
            _ensure_column(conn, "bots", "history_json", "history_json TEXT DEFAULT '[]'")
            _ensure_column(conn, "bots", "recovery_reviewed_at", "recovery_reviewed_at TEXT")
            _ensure_column(conn, "bots", "dry_run_count", "dry_run_count INTEGER DEFAULT 0")

            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_bots_task_id ON bots(task_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bots_user_id ON bots(user_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bots_status ON bots(status)")

            ts = now_str()
            admin_exists = conn.execute(
                "SELECT id FROM users WHERE LOWER(username) = LOWER(?)",
                (DEFAULT_ADMIN_USERNAME,),
            ).fetchone()
            if not admin_exists:
                conn.execute(
                    """
                    INSERT INTO users (username, password_hash, role, is_active, created_at, last_login)
                    VALUES (?, ?, 'admin', 1, ?, NULL)
                    """,
                    (DEFAULT_ADMIN_USERNAME, generate_password_hash(DEFAULT_ADMIN_PASSWORD), ts),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def append_history_entry(conn, thread_key: str, event: str, detail: str = ""):
    row = conn.execute("SELECT history_json FROM bots WHERE thread_key = ?", (thread_key,)).fetchone()
    history = []
    if row and row["history_json"]:
        try:
            history = json.loads(row["history_json"])
            if not isinstance(history, list):
                history = []
        except Exception:
            history = []
    history.append({"ts": now_str(), "event": event, "detail": detail})
    conn.execute(
        "UPDATE bots SET history_json = ?, updated_at = ? WHERE thread_key = ?",
        (json.dumps(history[-100:]), now_str(), thread_key),
    )


def upsert_task_record(
    thread_key, task_id, user_id, token, thread_id, prefix, bot_name,
    delay, session_id, messages_count, mode,
):
    ts = now_str()
    enc_token = encrypt_token(token)
    config = {
        "mode": mode,
        "delay": delay,
        "message_count_in_file": messages_count,
        "thread_id": thread_id,
        "prefix": prefix,
        "bot_name": bot_name,
    }
    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT task_id, created_at, history_json FROM bots WHERE thread_key = ?",
                (thread_key,),
            ).fetchone()
            if existing:
                final_task_id = existing["task_id"] or task_id
                created_at = existing["created_at"] or ts
                try:
                    hist = json.loads(existing["history_json"] or "[]")
                    if not isinstance(hist, list):
                        hist = []
                except Exception:
                    hist = []
                hist.append({"ts": ts, "event": "RUNNING", "detail": f"Active (delay={delay}s)"})
                conn.execute(
                    """
                    UPDATE bots
                    SET task_id = ?, user_id = ?, thread_id = ?, token = '[ENCRYPTED]',
                        token_encrypted = ?, prefix = ?, bot_name = ?, start_time = ?,
                        created_at = ?, updated_at = ?, status = 'RUNNING', last_activity = ?,
                        delay = ?, config_json = ?, history_json = ?, session_id = ?
                    WHERE thread_key = ?
                    """,
                    (
                        final_task_id, user_id, thread_id, enc_token, prefix, bot_name,
                        ts, created_at, ts, ts, delay, json.dumps(config),
                        json.dumps(hist[-100:]), session_id, thread_key,
                    ),
                )
            else:
                initial_history = [{"ts": ts, "event": "CREATED", "detail": f"Task initialized ({mode}, delay={delay}s)"}]
                conn.execute(
                    """
                    INSERT INTO bots (
                        thread_key, task_id, user_id, thread_id, token, token_encrypted,
                        prefix, bot_name, start_time, created_at, updated_at, status,
                        message_count, dry_run_count, last_message, last_activity, delay,
                        config_json, history_json, recovery_reviewed_at, session_id
                    ) VALUES (?, ?, ?, ?, '[ENCRYPTED]', ?, ?, ?, ?, ?, ?, 'RUNNING', 0, 0, '', ?, ?, ?, ?, NULL, ?)
                    """,
                    (
                        thread_key, task_id, user_id, thread_id, enc_token, prefix, bot_name,
                        ts, ts, ts, ts, delay, json.dumps(config), json.dumps(initial_history), session_id,
                    ),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _sleep_interruptible(thread_key: str, seconds: int):
    ev = stop_events.get(thread_key)
    deadline = time.time() + max(1, int(seconds))
    while time.time() < deadline:
        if not active_threads.get(thread_key, False):
            return
        if ev and ev.is_set():
            return
        time.sleep(min(0.5, max(0.05, deadline - time.time())))


def start_task_thread(
    token, thread_id, prefix, delay, messages, thread_key, bot_name, session_id,
    user_id=None, task_id=None, mode="single", allow_resume=False,
):
    with SPAWN_LOCK:
        if active_threads.get(thread_key):
            return False
        with DB_LOCK:
            conn = get_db()
            try:
                existing = conn.execute("SELECT status FROM bots WHERE thread_key = ?", (thread_key,)).fetchone()
                if existing:
                    st = normalize_state(existing["status"])
                    if st in NON_RESTARTABLE_STATES:
                        return False
                    if st == "INTERRUPTED" and not allow_resume:
                        return False
            finally:
                conn.close()
        ev = threading.Event()
        stop_events[thread_key] = ev
        active_threads[thread_key] = True
        threading.Thread(
            target=message_sender,
            args=(token, thread_id, prefix, delay, messages, thread_key, bot_name, session_id),
            kwargs={"user_id": user_id, "task_id": task_id, "mode": mode},
            daemon=True,
        ).start()
        return True


def _current_task_config(
    thread_key: str, fallback_token: str, fallback_thread_id: str,
    fallback_prefix: str, fallback_delay: int, fallback_bot_name: str, fallback_messages: list,
):
    with DB_LOCK:
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT thread_id, token_encrypted, token, prefix, bot_name, delay, config_json FROM bots WHERE thread_key = ?",
                (thread_key,),
            ).fetchone()
        finally:
            conn.close()
    if not row:
        return fallback_token, fallback_thread_id, fallback_prefix, fallback_delay, fallback_bot_name, fallback_messages
    dec = decrypt_token(row["token_encrypted"] or row["token"] or "")
    token = dec if (dec and not dec.startswith("[")) else fallback_token
    thread_id = (row["thread_id"] or fallback_thread_id or "").strip()
    prefix = row["prefix"] if row["prefix"] is not None else fallback_prefix
    bot_name = row["bot_name"] or fallback_bot_name
    delay = max(1, int(row["delay"] or fallback_delay or 5))
    msgs = load_saved_messages(thread_key) or fallback_messages
    return token, thread_id, prefix, delay, bot_name, msgs


def message_sender(
    token, thread_id, prefix, delay, messages, thread_key, bot_name, session_id,
    user_id=None, task_id=None, mode="single",
):
    task_id = task_id or f"TASK-{uuid.uuid4().hex[:12].upper()}"
    upsert_task_record(
        thread_key, task_id, user_id, token, thread_id, prefix, bot_name,
        delay, session_id, len(messages), mode,
    )

    manual_stop = False
    error_occurred = False
    last_err = ""
    ev = stop_events.get(thread_key)
    try:
        while active_threads.get(thread_key, False) and not (ev and ev.is_set()):
            token, thread_id, prefix, delay, bot_name, messages = _current_task_config(
                thread_key, token, thread_id, prefix, delay, bot_name, messages
            )
            if not messages:
                break
            for msg in messages:
                if not active_threads.get(thread_key, False) or (ev and ev.is_set()):
                    manual_stop = True
                    break
                token, thread_id, prefix, delay, bot_name, _ = _current_task_config(
                    thread_key, token, thread_id, prefix, delay, bot_name, messages
                )
                full_message = f"{prefix} {msg}".strip()
                if FB_DRY_RUN:
                    ts = now_str()
                    with DB_LOCK:
                        conn = get_db()
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.execute(
                                """
                                UPDATE bots
                                SET dry_run_count = COALESCE(dry_run_count, 0) + 1,
                                    last_activity = ?, updated_at = ?
                                WHERE thread_key = ?
                                """,
                                (ts, ts, thread_key),
                            )
                            append_history_entry(conn, thread_key, "DRY_RUN", full_message[:100])
                            conn.commit()
                        finally:
                            conn.close()
                    _sleep_interruptible(thread_key, delay)
                    continue
                try:
                    url = f"https://graph.facebook.com/v15.0/t_{thread_id}/"
                    payload = {"access_token": token, "message": full_message, "client": "mercury"}
                    resp = requests.post(url, data=payload, headers=HEADERS, timeout=20)
                    ts = now_str()
                    with DB_LOCK:
                        conn = get_db()
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            if resp.ok:
                                conn.execute(
                                    """
                                    UPDATE bots
                                    SET message_count = COALESCE(message_count, 0) + 1,
                                        last_message = ?, last_activity = ?, updated_at = ?
                                    WHERE thread_key = ?
                                    """,
                                    (ts, ts, ts, thread_key),
                                )
                                print(f"[{task_id}] Sent: {full_message}")
                            else:
                                last_err = f"HTTP {resp.status_code}"
                                append_history_entry(conn, thread_key, "API_WARN", last_err)
                                print(f"[{task_id}] Failed ({resp.status_code}): {full_message}")
                            conn.commit()
                        finally:
                            conn.close()
                    _sleep_interruptible(thread_key, delay)
                except Exception as exc:
                    last_err = str(exc)[:180]
                    with DB_LOCK:
                        conn = get_db()
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            append_history_entry(conn, thread_key, "RETRY_WAIT", last_err)
                            conn.commit()
                        finally:
                            conn.close()
                    print(f"[{task_id}] Error: {last_err}")
                    _sleep_interruptible(thread_key, 20)
                if not active_threads.get(thread_key, False) or (ev and ev.is_set()):
                    manual_stop = True
                    break
    except Exception as exc:
        error_occurred = True
        last_err = str(exc)[:200]

    is_restarting = thread_key in task_restarting
    with DB_LOCK:
        conn = get_db()
        try:
            current = conn.execute("SELECT status FROM bots WHERE thread_key = ?", (thread_key,)).fetchone()
            db_state = normalize_state(current["status"]) if current else "INTERRUPTED"
            if is_restarting:
                final_state = "RUNNING"
            elif db_state == "STOPPED" or manual_stop:
                final_state = "STOPPED"
            elif error_occurred:
                final_state = "ERROR"
            else:
                final_state = "INTERRUPTED"
            ts = now_str()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE bots SET status = ?, updated_at = ?, last_activity = ? WHERE thread_key = ?",
                (final_state, ts, ts, thread_key),
            )
            append_history_entry(
                conn, thread_key,
                "RESTARTING" if is_restarting else final_state,
                last_err or "Worker cycle finished",
            )
            conn.commit()
        finally:
            conn.close()
    active_threads.pop(thread_key, None)


def recover_tasks_on_startup():
    with DB_LOCK:
        conn = get_db()
        try:
            rows = conn.execute(
                """
                SELECT thread_key, task_id, user_id, thread_id, prefix, bot_name,
                       delay, session_id, token_encrypted, token, config_json
                FROM bots
                WHERE UPPER(COALESCE(status, '')) IN ('RUNNING', 'INTERRUPTED')
                """
            ).fetchall()
            to_resume = [dict(r) for r in rows]
        finally:
            conn.close()

    if not AUTO_RESUME_ON_STARTUP or not to_resume:
        return

    def _spawn_resumed():
        for r in to_resume:
            tk = r["thread_key"]
            token = decrypt_token(r["token_encrypted"] or r["token"] or "")
            messages = load_saved_messages(tk)
            if not token or token.startswith("[") or not messages:
                with DB_LOCK:
                    conn = get_db()
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute(
                            "UPDATE bots SET status = 'INTERRUPTED', updated_at = ? WHERE thread_key = ?",
                            (now_str(), tk),
                        )
                        append_history_entry(
                            conn, tk, "AUTO_RESUME_SKIPPED",
                            f"token={token or 'EMPTY'}, msgs={len(messages)}",
                        )
                        conn.commit()
                    finally:
                        conn.close()
                continue
            mode = "single"
            try:
                cfg = json.loads(r["config_json"] or "{}")
                mode = cfg.get("mode") or "single"
            except Exception:
                pass
            start_task_thread(
                token=token, thread_id=r["thread_id"], prefix=r["prefix"] or "",
                delay=max(1, int(r["delay"] or 5)), messages=messages, thread_key=tk,
                bot_name=r["bot_name"] or "AuraBot", session_id=r["session_id"] or "auto-resume",
                user_id=r["user_id"], task_id=r["task_id"], mode=mode, allow_resume=True,
            )
            time.sleep(0.5)

    threading.Thread(target=_spawn_resumed, daemon=True, name="fb-auto-resume").start()


init_db()
recover_tasks_on_startup()


def get_current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    with DB_LOCK:
        conn = get_db()
        try:
            user = conn.execute(
                "SELECT id, username, role, is_active, created_at, last_login FROM users WHERE id = ?",
                (uid,),
            ).fetchone()
            return dict(user) if user and user["is_active"] else None
        finally:
            conn.close()


def has_any_user() -> bool:
    with DB_LOCK:
        conn = get_db()
        try:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            return bool(row and row["cnt"] > 0)
        finally:
            conn.close()


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not get_current_user():
            session.clear()
            return redirect("/register" if not has_any_user() else "/login")
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_current_user()
        if not user:
            return redirect("/login")
        if user.get("role") != "admin":
            return "Forbidden", 403
        return f(*args, **kwargs)
    return decorated


def compute_counts(rows):
    counts = {
        "RUNNING": 0, "STOPPED": 0, "INTERRUPTED": 0, "COMPLETED": 0, "ERROR": 0,
        "TOTAL": len(rows), "MESSAGES": 0, "DRY_RUN": 0, "LAST_ACTIVITY": "N/A",
    }
    latest = ""
    for r in rows:
        st = normalize_state(r["status"])
        counts[st] = counts.get(st, 0) + 1
        counts["MESSAGES"] += int(r["message_count"] or 0)
        counts["DRY_RUN"] += int(r["dry_run_count"] or 0)
        act = r["last_activity"] or r["last_message"] or r["updated_at"] or r["start_time"] or ""
        if act > latest:
            latest = act
    if latest:
        counts["LAST_ACTIVITY"] = latest
    return counts


VIP_CSS = """
:root {
  --bg: #04010b; --card: rgba(18, 8, 36, 0.86); --card-2: rgba(33, 13, 64, 0.9);
  --line: rgba(192, 132, 252, 0.25); --glow: rgba(232, 121, 249, 0.82);
  --v1: #7c3aed; --v2: #d946ef; --c1: #06b6d4;
  --text: #faf5ff; --sub: #c4b5fd;
  --ok: #22c55e; --warn: #f59e0b; --err: #fb7185;
}
* { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Segoe UI', system-ui, -apple-system, sans-serif; }
body {
  min-height: 100vh; color: var(--text); padding: 20px 14px 104px; overflow-x: hidden;
  background:
    radial-gradient(950px 520px at 8% -8%, rgba(124,58,237,.38), transparent 60%),
    radial-gradient(800px 480px at 94% 6%, rgba(217,70,239,.28), transparent 60%),
    radial-gradient(850px 620px at 50% 112%, rgba(6,182,212,.18), transparent 65%), var(--bg);
}
.aura-grid {
  position: fixed; inset: 0; pointer-events: none; z-index: 0;
  background-image: linear-gradient(rgba(192,132,252,.045) 1px, transparent 1px),
                    linear-gradient(90deg, rgba(192,132,252,.045) 1px, transparent 1px);
  background-size: 38px 38px;
}
.wrap { position: relative; z-index: 1; max-width: 1040px; margin: 0 auto; }
.topbar {
  position: relative; overflow: hidden; border-radius: 26px; padding: 20px 24px; margin-bottom: 18px;
  background: linear-gradient(125deg, rgba(38,12,78,.95), rgba(13,5,28,.96) 55%, rgba(7,35,58,.88));
  border: 1px solid var(--glow); box-shadow: 0 0 46px rgba(124,58,237,.34), 0 22px 54px rgba(0,0,0,.6);
  display: flex; flex-wrap: wrap; gap: 14px; justify-content: space-between; align-items: center;
}
.brand { display: flex; align-items: center; gap: 14px; }
.sigil {
  width: 54px; height: 54px; border-radius: 18px; display: grid; place-items: center; font-size: 25px;
  background: linear-gradient(135deg, var(--v1), var(--v2), var(--c1)); box-shadow: 0 0 28px rgba(217,70,239,.7);
}
.brand h1 { font-size: 22px; font-weight: 900; letter-spacing: 2.2px; background: linear-gradient(90deg, #fff, #f5d0fe, #67e8f9); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
.brand p { font-size: 11px; color: var(--sub); letter-spacing: 1.3px; text-transform: uppercase; margin-top: 3px; }
.badges { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.tag { padding: 6px 13px; border-radius: 999px; font-size: 11px; font-weight: 800; background: var(--card-2); border: 1px solid var(--line); color: var(--sub); display: inline-flex; align-items: center; gap: 6px; }
.tag.ok { color: #86efac; border-color: rgba(34,197,94,.6); }
.dot { width: 7px; height: 7px; border-radius: 50%; background: var(--ok); animation: pulse 1.8s infinite; }
@keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: .4; } }
.auth-wrap { max-width: 470px; margin: 28px auto 12px; position: relative; }
.auth-aura { position: absolute; inset: -14px; border-radius: 34px; pointer-events: none; background: linear-gradient(135deg, rgba(124,58,237,.45), rgba(217,70,239,.35), rgba(6,182,212,.35)); filter: blur(26px); opacity: .75; }
.auth-card { position: relative; border-radius: 26px; padding: 30px 26px; background: linear-gradient(160deg, rgba(24,10,48,.94), rgba(9,4,20,.96)); border: 1px solid var(--glow); }
.auth-head { text-align: center; margin-bottom: 22px; }
.auth-crest { width: 66px; height: 66px; margin: 0 auto 12px; border-radius: 22px; display: grid; place-items: center; font-size: 30px; background: linear-gradient(135deg, var(--v1), var(--v2), var(--c1)); }
.auth-title { font-size: 22px; font-weight: 900; letter-spacing: 2px; color: #fff; }
.auth-sub { font-size: 12px; color: var(--sub); margin-top: 4px; }
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 18px; }
.stat { position: relative; overflow: hidden; border-radius: 19px; padding: 16px 18px; background: var(--card); border: 1px solid var(--line); }
.stat::after { content: ""; position: absolute; left: 0; right: 0; bottom: 0; height: 2.5px; background: linear-gradient(90deg, var(--v1), var(--v2), var(--c1)); }
.stat .val { font-size: 26px; font-weight: 900; color: #fff; }
.stat .lbl { font-size: 10px; font-weight: 800; color: var(--sub); letter-spacing: 1.2px; text-transform: uppercase; margin-top: 4px; }
.box { border-radius: 24px; padding: 24px; margin-bottom: 18px; background: var(--card); border: 1px solid var(--line); }
.box-head { display: flex; flex-wrap: wrap; gap: 10px; justify-content: space-between; align-items: center; margin-bottom: 16px; }
.box-title { font-size: 14px; font-weight: 900; letter-spacing: 1.6px; text-transform: uppercase; color: #f5d0fe; }
.vault-box { border-radius: 20px; padding: 18px; margin-bottom: 16px; background: linear-gradient(145deg, rgba(26,10,54,.72), rgba(9,4,22,.88)); border: 1px solid rgba(232,121,249,.42); }
.vault-label { font-size: 11px; font-weight: 900; letter-spacing: 1.4px; color: #67e8f9; text-transform: uppercase; margin-bottom: 12px; }
.row2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 14px; }
.field { margin-bottom: 14px; }
label { display: block; font-size: 11px; font-weight: 800; color: var(--sub); letter-spacing: 1px; text-transform: uppercase; margin-bottom: 6px; }
input[type="text"], input[type="number"], input[type="password"], input[type="file"], select, textarea {
  width: 100%; padding: 13px 15px; border-radius: 15px; color: #fff; font-size: 14px;
  background: rgba(5,2,12,.9); border: 1px solid var(--line);
}
textarea { min-height: 150px; resize: vertical; line-height: 1.5; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 13px; }
.btn { width: 100%; padding: 14px 18px; border: 0; border-radius: 16px; color: #fff; font-weight: 900; letter-spacing: 1.4px; text-transform: uppercase; cursor: pointer; font-size: 13px; text-decoration: none; display: inline-flex; justify-content: center; align-items: center; background: linear-gradient(135deg, var(--v1), var(--v2)); }
.btn.danger { background: linear-gradient(135deg, #be123c, #fb7185); }
.btn.go { background: linear-gradient(135deg, #059669, #22c55e); }
.btn.edit { background: linear-gradient(135deg, #0284c7, #22d3ee); color: #041019; }
.btn.mini { width: auto; padding: 8px 14px; font-size: 11px; border-radius: 11px; }
.act-row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.task { border-radius: 20px; padding: 16px 18px; margin-bottom: 12px; background: linear-gradient(145deg, rgba(14,6,28,.9), rgba(24,10,46,.76)); border: 1px solid var(--line); border-left: 4px solid var(--v2); }
.task-top { display: flex; flex-wrap: wrap; gap: 10px; justify-content: space-between; align-items: center; }
.pill { padding: 4px 11px; border-radius: 999px; font-size: 10px; font-weight: 900; letter-spacing: 1px; }
.st-RUNNING { background: rgba(34,197,94,.16); color: #4ade80; border: 1px solid rgba(34,197,94,.45); }
.st-STOPPED { background: rgba(251,113,133,.16); color: #fda4af; border: 1px solid rgba(251,113,133,.45); }
.st-INTERRUPTED { background: rgba(245,158,11,.16); color: #fcd34d; border: 1px solid rgba(245,158,11,.45); }
.st-COMPLETED { background: rgba(192,132,252,.18); color: #e9d5ff; border: 1px solid rgba(192,132,252,.45); }
.st-ERROR { background: rgba(239,68,68,.22); color: #fca5a5; border: 1px solid rgba(239,68,68,.5); }
.meta { display: flex; flex-wrap: wrap; gap: 9px; font-size: 12px; color: var(--sub); margin-top: 10px; }
.meta span { background: rgba(0,0,0,.38); padding: 4px 10px; border-radius: 9px; border: 1px solid rgba(192,132,252,.16); }
details summary { cursor: pointer; font-size: 12px; color: #67e8f9; font-weight: 800; margin-top: 10px; }
.logs { margin-top: 8px; padding: 11px; border-radius: 12px; background: rgba(0,0,0,.58); font-size: 11px; color: var(--sub); max-height: 165px; overflow-y: auto; line-height: 1.6; }
.toast { padding: 13px 16px; border-radius: 16px; margin-bottom: 16px; font-size: 13px; font-weight: 800; background: linear-gradient(90deg, rgba(124,58,237,.36), rgba(6,182,212,.22)); border: 1px solid var(--glow); }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { padding: 11px 10px; border-bottom: 1px solid var(--line); text-align: left; }
th { color: #f5d0fe; font-size: 11px; text-transform: uppercase; letter-spacing: 1px; }
.dock { position: fixed; left: 50%; transform: translateX(-50%); bottom: 16px; width: min(580px, calc(100% - 24px)); height: 62px; border-radius: 999px; background: rgba(12,5,26,.94); border: 1px solid var(--glow); display: flex; justify-content: space-around; align-items: center; z-index: 99; }
.dock a { color: var(--sub); text-decoration: none; font-size: 12px; font-weight: 900; letter-spacing: 1px; padding: 9px 16px; border-radius: 999px; }
.dock a.active, .dock a:hover { color: #fff; background: linear-gradient(135deg, var(--v1), var(--v2)); }
"""


def shell_html(user, title, body_html, active="home", live_poll=False):
    flashes = session.pop("_flashes", [])
    alerts = "".join(f'<div class="toast">⚡ {msg}</div>' for _, msg in flashes)
    if not user:
        return f"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title} — VIP PRINCE AURA+</title><style>{VIP_CSS}</style></head><body>
<div class="aura-grid"></div>
<div class="wrap">{alerts}{body_html}</div></body></html>"""

    user_tag = f'<span class="tag">{user["username"]} · {user["role"].upper()}</span>'
    admin_link = '<a href="/admin" class="{}">ADMIN</a>'.format("active" if active == "admin" else "") if user.get("role") == "admin" else ""
    dock_html = (
        f'<nav class="dock"><a href="/" class="{"active" if active=="home" else ""}">LAUNCH</a>'
        f'<a href="/status" class="{"active" if active=="status" else ""}">TASKS</a>'
        f'{admin_link}<a href="/logout">LOGOUT</a></nav>'
    )
    poll_script = """
    <script>
      setInterval(async () => {
        if (document.visibilityState !== 'visible') return;
        try {
          const r = await fetch('/api/stats', {cache: 'no-store'});
          if (!r.ok) return;
          const d = await r.json();
          const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
          setTxt('kpi-running', d.RUNNING); setTxt('kpi-interrupted', d.INTERRUPTED);
          setTxt('kpi-messages', d.MESSAGES); setTxt('kpi-dry', d.DRY_RUN);
          setTxt('kpi-uptime', d.UPTIME); setTxt('kpi-total', d.TOTAL); setTxt('kpi-stopped', d.STOPPED);
        } catch (e) {}
      }, 10000);
    </script>""" if live_poll else ""
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title} — VIP PRINCE AURA+</title><style>{VIP_CSS}</style></head><body>
<div class="aura-grid"></div>
<div class="wrap">
  <header class="topbar">
    <div class="brand">
      <div class="sigil">👑</div>
      <div><h1>VIP PRINCE AURA+</h1><p>Persistent Convo · Auto-Resume &amp; Live Edit</p></div>
    </div>
    <div class="badges">{user_tag}<span class="tag ok"><span class="dot"></span>AUTO-RESUME ON</span></div>
  </header>
  {alerts}{body_html}
</div>{dock_html}{poll_script}</body></html>"""


@app.route("/favicon.ico")
def favicon():
    return ("", 204)


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        if len(username) < 3 or len(password) < 6:
            flash("Username min 3 chars & password min 6 chars.")
            return redirect("/register")
        if username.lower() == DEFAULT_ADMIN_USERNAME.lower():
            flash("Reserved admin username.")
            return redirect("/register")
        with DB_LOCK:
            conn = get_db()
            try:
                if conn.execute("SELECT id FROM users WHERE LOWER(username) = LOWER(?)", (username,)).fetchone():
                    flash("Username already exists.")
                    return redirect("/register")
                ts = now_str()
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "INSERT INTO users (username, password_hash, role, is_active, created_at, last_login) VALUES (?, ?, 'user', 1, ?, ?)",
                    (username, generate_password_hash(password), ts, ts),
                )
                uid = cur.lastrowid
                conn.commit()
                session.update({"user_id": uid, "username": username, "role": "user", "sid": f"u_{uid}_{random.randint(100000,999999)}"})
                return redirect("/")
            finally:
                conn.close()
    body = """<div class="auth-wrap"><div class="auth-aura"></div><div class="auth-card">
      <div class="auth-head"><div class="auth-crest">✦</div><div class="auth-title">PRINCE AURA+</div><div class="auth-sub">Create VIP Operator Account</div></div>
      <form method="POST">
        <div class="field"><label>Username</label><input name="username" required placeholder="prince_operator"></div>
        <div class="field"><label>Password</label><input type="password" name="password" required placeholder="••••••••"></div>
        <button class="btn" type="submit">Register &amp; Enter</button>
      </form>
      <div style="text-align:center;margin-top:16px;font-size:12px;color:var(--sub);">Already registered? <a href="/login" style="color:#67e8f9;font-weight:800;text-decoration:none;">Sign In</a></div>
    </div></div>"""
    return render_template_string(shell_html(None, "Register", body))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        with DB_LOCK:
            conn = get_db()
            try:
                user = conn.execute("SELECT * FROM users WHERE LOWER(username) = LOWER(?)", (username,)).fetchone()
                if not user or not user["is_active"] or not check_password_hash(user["password_hash"], password):
                    flash("Invalid username or password.")
                    return redirect("/login")
                ts = now_str()
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE users SET last_login = ? WHERE id = ?", (ts, user["id"]))
                conn.commit()
                session.update({"user_id": user["id"], "username": user["username"], "role": user["role"], "sid": f"u_{user['id']}_{random.randint(100000,999999)}"})
                return redirect("/admin" if user["role"] == "admin" else "/")
            finally:
                conn.close()
    body = """<div class="auth-wrap"><div class="auth-aura"></div><div class="auth-card">
      <div class="auth-head"><div class="auth-crest">👑</div><div class="auth-title">VIP AURA GATE</div><div class="auth-sub">Persistent Dispatch Console · Auto-Recovery</div></div>
      <form method="POST">
        <div class="field"><label>Operator Username</label><input name="username" required placeholder="PRINCE_X_AFFAN"></div>
        <div class="field"><label>Access Password</label><input type="password" name="password" required placeholder="••••••••"></div>
        <button class="btn" type="submit">Unlock Dashboard</button>
      </form>
      <div style="text-align:center;margin-top:16px;font-size:12px;color:var(--sub);">Need an account? <a href="/register" style="color:#67e8f9;font-weight:800;text-decoration:none;">Create VIP ID</a></div>
    </div></div>"""
    return render_template_string(shell_html(None, "Login", body))


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")


@app.route("/api/stats")
@login_required
def api_stats():
    user = get_current_user()
    with DB_LOCK:
        conn = get_db()
        try:
            rows = (
                conn.execute("SELECT * FROM bots").fetchall()
                if user["role"] == "admin"
                else conn.execute("SELECT * FROM bots WHERE user_id = ?", (user["id"],)).fetchall()
            )
        finally:
            conn.close()
    counts = compute_counts(rows)
    counts["UPTIME"] = format_uptime(time.time() - PROCESS_START_TIME)
    counts["ACTIVE_THREADS"] = sum(1 for v in active_threads.values() if v)
    return jsonify(counts)


@app.route("/", methods=["GET", "POST"])
@login_required
def index():
    user = get_current_user()
    if request.method == "POST":
        token_option = request.form.get("tokenOption") or "single"
        thread_id = (request.form.get("threadId") or "").strip()
        prefix = (request.form.get("kidx") or "").strip()
        bot_name = (request.form.get("botName") or "").strip() or "AuraBot"
        delay = max(1, int(request.form.get("time") or 10))
        sid = session.get("sid") or f"u_{user['id']}_{random.randint(100000,999999)}"

        txt_file = request.files.get("txtFile")
        raw_msgs = txt_file.read().decode(errors="ignore") if txt_file else ""
        messages = [m.strip() for m in raw_msgs.splitlines() if m.strip()]

        tokens = []
        if token_option == "multiple":
            token_file = request.files.get("tokenFile")
            if token_file:
                tokens = [t.strip() for t in token_file.read().decode(errors="ignore").splitlines() if t.strip()]
        fallback = (request.form.get("singleToken") or "").strip()
        if not tokens and fallback:
            tokens = [fallback]

        if not thread_id or not messages or not tokens:
            flash("Thread ID, Token/File, and Messages TXT are required.")
            return redirect("/")

        launched_ids = []
        for token in tokens:
            thread_key = f"{user['id']}_{thread_id}_{uuid.uuid4().hex[:8]}"
            task_id = uuid.uuid4().hex[:20]
            save_messages_file(thread_key, messages)
            start_task_thread(token, thread_id, prefix, delay, messages, thread_key, bot_name, sid, user["id"], task_id, token_option)
            launched_ids.append(task_id)
        flash(f"Started {len(tokens)} persistent task(s): {', '.join(launched_ids[:3])}")
        return redirect("/status")

    with DB_LOCK:
        conn = get_db()
        try:
            rows = (
                conn.execute("SELECT * FROM bots").fetchall()
                if user["role"] == "admin"
                else conn.execute("SELECT * FROM bots WHERE user_id = ?", (user["id"],)).fetchall()
            )
        finally:
            conn.close()
    c = compute_counts(rows)
    uptime = format_uptime(time.time() - PROCESS_START_TIME)

    body = f"""
    <section class="stats">
      <div class="stat"><div class="val" id="kpi-running">{c['RUNNING']}</div><div class="lbl">Running</div></div>
      <div class="stat"><div class="val" id="kpi-interrupted">{c['INTERRUPTED']}</div><div class="lbl">Interrupted</div></div>
      <div class="stat"><div class="val" id="kpi-messages">{c['MESSAGES']}</div><div class="lbl">Sent</div></div>
      <div class="stat"><div class="val" id="kpi-dry">{c['DRY_RUN']}</div><div class="lbl">Dry-Run</div></div>
      <div class="stat"><div class="val" id="kpi-uptime">{uptime}</div><div class="lbl">Uptime</div></div>
    </section>
    <section class="box">
      <div class="box-head"><div class="box-title">Single &amp; Multi Convo Launch</div><span class="tag">Persistent DB</span></div>
      <form method="post" enctype="multipart/form-data">
        <div class="vault-box">
          <div class="vault-label">✦ Convo Config</div>
          <div class="field">
            <label for="tokenOption">Select Token Option</label>
            <select id="tokenOption" name="tokenOption" onchange="toggleTokenInput()" required>
              <option value="single">Single Token</option>
              <option value="multiple">Token File</option>
            </select>
          </div>
          <div class="row2">
            <div class="field" id="singleTokenInput">
              <label for="singleToken">Enter Single Token</label>
              <input type="text" id="singleToken" name="singleToken" placeholder="EAAG...">
            </div>
            <div class="field" id="tokenFileInput" style="display:none;">
              <label for="tokenFile">Choose Token File (.TXT)</label>
              <input type="file" id="tokenFile" name="tokenFile" accept=".txt">
            </div>
            <div class="field">
              <label for="threadId">Enter Inbox / Convo UID</label>
              <input type="text" id="threadId" name="threadId" required placeholder="1000...">
            </div>
          </div>
          <div class="row2">
            <div class="field">
              <label for="kidx">Enter Prefix / Hater Name</label>
              <input type="text" id="kidx" name="kidx" required placeholder="PRINCE AURA">
            </div>
            <div class="field">
              <label for="botName">Bot / Task Name</label>
              <input type="text" id="botName" name="botName" placeholder="AuraBot">
            </div>
          </div>
          <div class="row2">
            <div class="field">
              <label for="time">Enter Time / Delay (Seconds)</label>
              <input type="number" id="time" name="time" value="10" min="1" required>
            </div>
            <div class="field">
              <label for="txtFile">Choose Messages TXT File</label>
              <input type="file" id="txtFile" name="txtFile" accept=".txt" required>
            </div>
          </div>
        </div>
        <button class="btn" type="submit">Click Here To Run</button>
      </form>
      <form method="post" action="/stop" class="vault-box" style="margin-top:16px;">
        <div class="vault-label">✦ Quick Stop By Task ID</div>
        <div class="act-row">
          <input type="text" name="taskId" placeholder="Enter Task ID To Stop" required style="flex:1;min-width:220px;">
          <button class="btn danger mini" type="submit" style="padding:13px 18px;border-radius:15px;">Stop</button>
        </div>
      </form>
    </section>
    <script>
      function toggleTokenInput() {{
        var opt = document.getElementById('tokenOption').value;
        document.getElementById('singleTokenInput').style.display = (opt === 'single') ? 'block' : 'none';
        document.getElementById('tokenFileInput').style.display = (opt === 'multiple') ? 'block' : 'none';
      }}
    </script>"""
    return render_template_string(shell_html(user, "Dashboard", body, "home", live_poll=True))


@app.route("/edit/<thread_key>", methods=["GET", "POST"])
@login_required
def edit_task(thread_key):
    user = get_current_user()
    with DB_LOCK:
        conn = get_db()
        try:
            row = conn.execute("SELECT * FROM bots WHERE thread_key = ?", (thread_key,)).fetchone()
            if not row:
                flash("Task not found.")
                return redirect("/status")
            if user["role"] != "admin" and row["user_id"] != user["id"]:
                return "Forbidden", 403
        finally:
            conn.close()

    current_token = decrypt_token(row["token_encrypted"] or row["token"] or "")
    if current_token.startswith("["):
        current_token = ""
    saved_msgs = load_saved_messages(thread_key)

    if request.method == "POST":
        new_thread_id = (request.form.get("threadId") or row["thread_id"] or "").strip()
        new_prefix = (request.form.get("kidx") or "").strip()
        new_bot_name = (request.form.get("botName") or "").strip() or "AuraBot"
        new_delay = max(1, int(request.form.get("time") or row["delay"] or 10))
        new_token = (request.form.get("accessToken") or "").strip() or current_token
        raw_msgs = request.form.get("messagesText") or ""
        new_msgs = [m.strip() for m in raw_msgs.splitlines() if m.strip()] or saved_msgs

        if not new_thread_id or not new_token or not new_msgs:
            flash("Thread ID, Token, and at least 1 message are required.")
            return redirect(f"/edit/{thread_key}")

        save_messages_file(thread_key, new_msgs)
        enc_token = encrypt_token(new_token)
        was_running = normalize_state(row["status"]) == "RUNNING" or bool(active_threads.get(thread_key))

        try:
            cfg = json.loads(row["config_json"] or "{}")
        except Exception:
            cfg = {}
        cfg.update({"delay": new_delay, "thread_id": new_thread_id, "prefix": new_prefix, "bot_name": new_bot_name, "message_count_in_file": len(new_msgs)})
        mode = cfg.get("mode") or "single"

        with DB_LOCK:
            conn = get_db()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE bots
                    SET thread_id = ?, token = '[ENCRYPTED]', token_encrypted = ?,
                        prefix = ?, bot_name = ?, delay = ?, config_json = ?,
                        updated_at = ?, last_activity = ?
                    WHERE thread_key = ?
                    """,
                    (new_thread_id, enc_token, new_prefix, new_bot_name, new_delay, json.dumps(cfg), now_str(), now_str(), thread_key),
                )
                append_history_entry(conn, thread_key, "EDITED", f"delay={new_delay}s, msgs={len(new_msgs)}, thread={new_thread_id}")
                conn.commit()
            finally:
                conn.close()

        if was_running:
            task_restarting.add(thread_key)
            active_threads[thread_key] = False
            if thread_key in stop_events:
                stop_events[thread_key].set()
            def _relaunch():
                for _ in range(40):
                    if not active_threads.get(thread_key):
                        break
                    time.sleep(0.1)
                task_restarting.discard(thread_key)
                start_task_thread(
                    new_token, new_thread_id, new_prefix, new_delay, new_msgs,
                    thread_key, new_bot_name, row["session_id"] or "live-edit",
                    user_id=row["user_id"], task_id=row["task_id"], mode=mode, allow_resume=True,
                )
            threading.Thread(target=_relaunch, daemon=True).start()
            flash(f"Updated & restarted {row['task_id']} with {new_delay}s delay.")
        else:
            flash(f"Updated {row['task_id']} (saved for next start/restart).")
        return redirect("/status")

    msgs_text = "\n".join(saved_msgs)
    body = f"""<section class="box">
      <div class="box-head">
        <div class="box-title">Edit Task · {row['task_id']}</div>
        <span class="pill st-{normalize_state(row['status'])}">{normalize_state(row['status'])}</span>
      </div>
      <form method="POST">
        <div class="vault-box">
          <div class="vault-label">✦ Live Config &amp; Speed Override</div>
          <div class="row2">
            <div class="field"><label>Thread / UID</label><input name="threadId" value="{row['thread_id'] or ''}" required></div>
            <div class="field"><label>Delay / Speed (Seconds)</label><input type="number" name="time" value="{row['delay'] or 10}" min="1" required></div>
          </div>
          <div class="row2">
            <div class="field"><label>Prefix / Hater Name</label><input name="kidx" value="{row['prefix'] or ''}"></div>
            <div class="field"><label>Bot / Task Name</label><input name="botName" value="{row['bot_name'] or 'AuraBot'}"></div>
          </div>
          <div class="field"><label>Access Token</label><input name="accessToken" value="{current_token}" placeholder="EAAG..."></div>
        </div>
        <div class="field"><label>Messages (One Per Line)</label><textarea name="messagesText">{msgs_text}</textarea></div>
        <div class="act-row">
          <button class="btn" type="submit" style="flex:1;">Save &amp; Apply Now</button>
          <a class="btn danger mini" href="/status" style="padding:14px 18px;border-radius:16px;">Cancel</a>
        </div>
      </form>
    </section>"""
    return render_template_string(shell_html(user, "Edit Task", body, "status"))


def _stop_task_by_key_or_id(identifier: str, user: dict) -> bool:
    identifier = (identifier or "").strip()
    if not identifier:
        return False
    with DB_LOCK:
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT thread_key, user_id FROM bots WHERE thread_key = ? OR task_id = ?",
                (identifier, identifier),
            ).fetchone()
            if not row:
                return False
            if user["role"] != "admin" and row["user_id"] != user["id"]:
                return False
            thread_key = row["thread_key"]
            task_restarting.discard(thread_key)
            active_threads[thread_key] = False
            if thread_key in stop_events:
                stop_events[thread_key].set()
            ts = now_str()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE bots SET status = 'STOPPED', updated_at = ?, last_activity = ? WHERE thread_key = ?", (ts, ts, thread_key))
            append_history_entry(conn, thread_key, "STOPPED", f"Stopped by {user['username']}")
            conn.commit()
            return True
        finally:
            conn.close()


@app.route("/stop/<thread_key>", methods=["POST"])
@login_required
def stop(thread_key):
    _stop_task_by_key_or_id(thread_key, get_current_user())
    return redirect("/status")


@app.route("/stop", methods=["POST"])
@login_required
def stop_by_form():
    task_id = request.form.get("taskId") or request.form.get("thread_key") or ""
    ok = _stop_task_by_key_or_id(task_id, get_current_user())
    flash(f"Stopped task {task_id}." if ok else f"No task found for {task_id}.")
    return redirect("/status")


@app.route("/resume/<thread_key>", methods=["POST"])
@login_required
def manual_resume(thread_key):
    user = get_current_user()
    with DB_LOCK:
        conn = get_db()
        try:
            row = conn.execute("SELECT * FROM bots WHERE thread_key = ?", (thread_key,)).fetchone()
            if not row:
                return redirect("/status")
            if user["role"] != "admin" and row["user_id"] != user["id"]:
                return "Forbidden", 403
        finally:
            conn.close()
    token = decrypt_token(row["token_encrypted"] or row["token"] or "")
    messages = load_saved_messages(thread_key)
    mode = "single"
    try:
        cfg = json.loads(row["config_json"] or "{}")
        mode = cfg.get("mode") or "single"
    except Exception:
        pass
    if token and not token.startswith("[") and messages:
        started = start_task_thread(
            token, row["thread_id"], row["prefix"] or "", max(1, int(row["delay"] or 10)),
            messages, thread_key, row["bot_name"] or "AuraBot", row["session_id"] or "manual-resume",
            user_id=row["user_id"], task_id=row["task_id"], mode=mode, allow_resume=True,
        )
        flash(f"Resumed {row['task_id']}" if started else f"Already active or blocked: {row['task_id']}")
    else:
        flash(f"Cannot resume: token={token or 'EMPTY'}, msgs={len(messages)}")
    return redirect("/status")


@app.route("/status")
@login_required
def status():
    user = get_current_user()
    with DB_LOCK:
        conn = get_db()
        try:
            rows = (
                conn.execute("SELECT * FROM bots ORDER BY COALESCE(updated_at, start_time) DESC").fetchall()
                if user["role"] == "admin"
                else conn.execute("SELECT * FROM bots WHERE user_id = ? ORDER BY COALESCE(updated_at, start_time) DESC", (user["id"],)).fetchall()
            )
        finally:
            conn.close()
    c = compute_counts(rows)
    cards = []
    for r in rows:
        st = normalize_state(r["status"])
        masked = mask_token(r["token_encrypted"] or r["token"] or "")
        try:
            hist = json.loads(r["history_json"] or "[]")[-6:]
        except Exception:
            hist = []
        hist_html = "".join(f"<div>[{h.get('ts')}] <b>{h.get('event')}</b> — {h.get('detail')}</div>" for h in hist)
        btns = [f'<a class="btn edit mini" href="/edit/{r["thread_key"]}">Edit</a>']
        if st == "RUNNING":
            btns.append(f'<form method="POST" action="/stop/{r["thread_key"]}"><button class="btn danger mini">Stop</button></form>')
        elif st in ("INTERRUPTED", "ERROR"):
            btns.append(f'<form method="POST" action="/resume/{r["thread_key"]}"><button class="btn go mini">Resume</button></form>')
        search_blob = f"{r['task_id']} {r['bot_name']} {r['thread_id']} {st}".lower()
        cards.append(f"""<div class="task" data-search="{search_blob}">
          <div class="task-top">
            <div><b>{r['task_id']}</b> <span class="pill st-{st}">{st}</span></div>
            <div class="act-row">{''.join(btns)}</div>
          </div>
          <div class="meta">
            <span>Bot: <b>{r['bot_name']}</b></span>
            <span>Thread: <b>{r['thread_id']}</b></span>
            <span>Sent: <b>{r['message_count'] or 0}</b></span>
            <span>Dry: <b>{r['dry_run_count'] or 0}</b></span>
            <span>Delay: <b>{r['delay'] or 0}s</b></span>
            <span>Token: <code>{masked}</code></span>
          </div>
          <div style="font-size:11px;color:var(--sub);margin-top:8px;">Last Activity: {r['last_activity'] or 'N/A'}</div>
          <details><summary>Event History</summary><div class="logs">{hist_html or 'No logs'}</div></details>
        </div>""")
    body = f"""
    <section class="stats">
      <div class="stat"><div class="val" id="kpi-total">{c['TOTAL']}</div><div class="lbl">Total</div></div>
      <div class="stat"><div class="val" id="kpi-running">{c['RUNNING']}</div><div class="lbl">Running</div></div>
      <div class="stat"><div class="val" id="kpi-interrupted">{c['INTERRUPTED']}</div><div class="lbl">Interrupted</div></div>
      <div class="stat"><div class="val" id="kpi-stopped">{c['STOPPED']}</div><div class="lbl">Stopped</div></div>
    </section>
    <section class="box">
      <div class="box-head">
        <div class="box-title">Live Task Queue &amp; Recovery</div>
        <input type="text" id="q" placeholder="Filter task / thread / status..." oninput="filterTasks()" style="max-width:260px;padding:9px 13px;font-size:12px;">
      </div>
      <form method="POST" action="/stop" class="act-row" style="margin-bottom:14px;">
        <input type="text" name="taskId" placeholder="Quick Stop by Task ID" style="flex:1;min-width:200px;padding:10px 13px;font-size:12px;">
        <button class="btn danger mini" type="submit" style="padding:10px 16px;">Stop ID</button>
      </form>
      <div id="task-list">{''.join(cards) or '<p style="color:var(--sub);">No tasks recorded yet.</p>'}</div>
    </section>
    <script>
      function filterTasks() {{
        const q = (document.getElementById('q').value || '').toLowerCase().trim();
        document.querySelectorAll('#task-list .task').forEach(el => {{
          el.style.display = (!q || el.dataset.search.includes(q)) ? '' : 'none';
        }});
      }}
    </script>"""
    return render_template_string(shell_html(user, "Tasks", body, "status", live_poll=True))


@app.route("/admin/users/<int:target_id>/toggle", methods=["POST"])
@admin_required
def admin_toggle_user(target_id):
    user = get_current_user()
    if target_id == user["id"]:
        return redirect("/admin")
    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE users SET is_active = CASE WHEN is_active = 1 THEN 0 ELSE 1 END WHERE id = ?", (target_id,))
            conn.commit()
        finally:
            conn.close()
    return redirect("/admin")


@app.route("/admin")
@admin_required
def admin():
    user = get_current_user()
    with DB_LOCK:
        conn = get_db()
        try:
            users_rows = conn.execute("SELECT id, username, role, is_active, created_at, last_login FROM users ORDER BY id ASC").fetchall()
            bot_rows = conn.execute("SELECT * FROM bots ORDER BY COALESCE(updated_at, start_time) DESC").fetchall()
        finally:
            conn.close()
    c = compute_counts(bot_rows)
    u_rows_html = "".join(
        f"<tr><td>{u['id']}</td><td>{u['username']}</td><td>{u['role'].upper()}</td>"
        f"<td><span class='pill {'st-RUNNING' if u['is_active'] else 'st-STOPPED'}'>{'ACTIVE' if u['is_active'] else 'DISABLED'}</span></td>"
        f"<td>{u['last_login'] or 'N/A'}</td>"
        f"<td>{'' if u['id']==user['id'] else '<form method=\"POST\" action=\"/admin/users/'+str(u['id'])+'/toggle\"><button class=\"btn mini\">Toggle</button></form>'}</td></tr>"
        for u in users_rows
    )
    body = f"""
    <section class="stats">
      <div class="stat"><div class="val">{len(users_rows)}</div><div class="lbl">Users</div></div>
      <div class="stat"><div class="val">{c['TOTAL']}</div><div class="lbl">Tasks</div></div>
      <div class="stat"><div class="val">{c['RUNNING']}</div><div class="lbl">Running</div></div>
      <div class="stat"><div class="val">{c['MESSAGES']}</div><div class="lbl">Sent</div></div>
    </section>
    <section class="box">
      <div class="box-head"><div class="box-title">User Access Control</div></div>
      <div style="overflow-x:auto;"><table>
        <thead><tr><th>ID</th><th>User</th><th>Role</th><th>Status</th><th>Last Login</th><th>Action</th></tr></thead>
        <tbody>{u_rows_html}</tbody>
      </table></div>
    </section>"""
    return render_template_string(shell_html(user, "Admin", body, "admin"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
