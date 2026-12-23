import os
import sys
import json
import time
import random
import string
import logging
import threading
from pathlib import Path
from functools import wraps
from urllib import request as urlrequest, parse as urlparse, error as urlerror
from flask import Flask, request, render_template_string, redirect, url_for, session, flash
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

# ==========================================================
# B9DN9M G9NG ADMIN SERVER — WP-PARITY FB EDITION
# Matches WP server persistence, single-flight workers,
# heartbeat/cleanup, and auto-resume for FB/Graph tasks.
# ==========================================================

logging.getLogger("urllib3").setLevel(logging.CRITICAL)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("fb_server")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
TOKEN_DIR = DATA_DIR / "tokens"
STATE_FILE = DATA_DIR / "state.json"
DATA_DIR.mkdir(exist_ok=True)
UPLOAD_DIR.mkdir(exist_ok=True)
TOKEN_DIR.mkdir(exist_ok=True)

app = Flask(__name__)
app.debug = False

secret_file = DATA_DIR / "flask_secret.key"
if os.environ.get("FLASK_SECRET_KEY"):
    app.secret_key = os.environ["FLASK_SECRET_KEY"]
elif secret_file.exists():
    app.secret_key = secret_file.read_text(encoding="utf-8").strip()
else:
    secret = "".join(random.SystemRandom().choices(string.ascii_letters + string.digits, k=64))
    secret_file.write_text(secret, encoding="utf-8")
    app.secret_key = secret

valid_keys = set(filter(None, os.getenv("REGISTER_KEYS", "72918,68271").split(",")))
ADMIN_KEY = os.getenv("ADMIN_KEY", "Rkraja70")
ADMIN_PANEL_PASS = os.getenv("ADMIN_PANEL_PASS", "Rkraja7065")
AUTO_RESUME_ENABLED = os.getenv("AUTO_RESUME_TASKS", "1") == "1"
FB_GRAPH_VERSION = os.getenv("FB_GRAPH_VERSION", "v21.0")
FB_DRY_RUN = os.getenv("FB_DRY_RUN", "0") == "1"

SERVER_NAME = "🥷 B9DN9M G9NG ADMIN SERVER 🫠🥶"
HEADER_IMG = "https://i.ibb.co/BKTgNd2S/IMG-20261208-WA0045.jpg"
BG_IMG = "https://i.ibb.co/B2Sy3j3C/4860df4b08835d705a4a0f84b11ab658.jpg"

lock = threading.RLock()
_active_runners = {}
_runtime_tokens = {}
_last_save_ts = 0.0
_SAVE_THROTTLE = 3.0


def empty_state():
    return {"users": {}, "tasks": {}}


def _task_uptime(task):
    acc = float(task.get("uptime_acc", 0) or 0)
    run_since = float(task.get("run_since") or 0)
    if run_since:
        acc += max(0.0, time.time() - run_since)
    return int(acc)


def format_uptime_long(sec):
    sec = int(max(0, sec))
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


def load_state():
    if not STATE_FILE.exists():
        return empty_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return empty_state()
        data.setdefault("users", {})
        data.setdefault("tasks", {})

        for task in data["tasks"].values():
            status = (task.get("status") or "").lower()
            run_since = float(task.get("run_since") or 0)
            saved_at = float(task.get("saved_at") or run_since or time.time())
            if run_since:
                task["uptime_acc"] = float(task.get("uptime_acc", 0) or 0) + max(0.0, saved_at - run_since)
                task["run_since"] = 0

            if status == "archived":
                task["status"] = "archived"
            elif AUTO_RESUME_ENABLED and status in ("running", "queued", "paused_after_restart", "retry_wait", "waiting_token"):
                task["status"] = "queued"
                task["restored_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            elif status == "running":
                task["status"] = "paused_after_restart"
        return data
    except (OSError, json.JSONDecodeError):
        backup = DATA_DIR / f"state_corrupt_{int(time.time())}.json"
        try:
            STATE_FILE.replace(backup)
        except OSError:
            pass
        return empty_state()


state = load_state()


def save_state(force=False):
    global _last_save_ts
    with lock:
        now = time.time()
        if not force and (now - _last_save_ts) < _SAVE_THROTTLE:
            return
        _last_save_ts = now
        for task in state.get("tasks", {}).values():
            task["saved_at"] = now
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)


save_state(force=True)


def _save_task_tokens(task_id, tokens, persist=False):
    clean = [t.strip() for t in tokens if t and t.strip()]
    with lock:
        _runtime_tokens[task_id] = clean
    tfile = TOKEN_DIR / f"{task_id}.tokens"
    if persist and clean:
        tmp = tfile.with_suffix(".tmp")
        tmp.write_text("\n".join(clean), encoding="utf-8")
        os.replace(tmp, tfile)


def _load_task_tokens(task_id):
    with lock:
        mem = list(_runtime_tokens.get(task_id) or [])
    if mem:
        return mem
    tfile = TOKEN_DIR / f"{task_id}.tokens"
    if tfile.exists():
        toks = [ln.strip() for ln in tfile.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
        if toks:
            with lock:
                _runtime_tokens[task_id] = toks
            return toks
    return []


def _read_task_lines(task):
    fname = task.get("filename", "")
    if not fname:
        return []
    path = UPLOAD_DIR / fname
    if not path.exists():
        return []
    return [ln.strip() for ln in path.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]


def send_fb_message(thread_id, message_text, token):
    if FB_DRY_RUN:
        return True, "DRY_RUN_OK"
    if not token:
        return False, "NO_TOKEN"
    url = f"https://graph.facebook.com/{FB_GRAPH_VERSION}/me/messages?access_token={urlparse.quote(token)}"
    payload = json.dumps({
        "recipient": {"id": str(thread_id)},
        "message": {"text": message_text},
    }).encode("utf-8")
    req = urlrequest.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urlrequest.urlopen(req, timeout=15) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            return 200 <= resp.status < 300, body
    except urlerror.HTTPError as e:
        return False, f"HTTP_{e.code}: {e.read().decode('utf-8', errors='ignore')[:200]}"
    except Exception as e:
        return False, str(e)


def run_task_worker(task_id):
    run_token = f"{time.time_ns()}-{random.randint(1000, 9999)}"
    with lock:
        task = state["tasks"].get(task_id)
        if not task or task.get("status") == "archived":
            return
        _active_runners[task_id] = run_token
        task["status"] = "running"
        task["run_since"] = time.time()
        task["last_error"] = ""
        save_state(force=True)

    logger.info(f"[TASK {task_id}] STARTED")
    try:
        while True:
            with lock:
                task = state["tasks"].get(task_id)
                if not task or _active_runners.get(task_id) != run_token:
                    return
                if task.get("status") == "archived":
                    task["run_since"] = 0
                    save_state(force=True)
                    return
                interval = max(1, int(task.get("time_interval", 5)))
                resume_idx = int(task.get("resume_index", 0) or 0)
                prefix = (task.get("name_prefix") or "").strip()
                thread_id = (task.get("thread_id") or "").strip()
                task_snapshot = dict(task)

            lines = _read_task_lines(task_snapshot)
            if not lines:
                time.sleep(interval)
                continue

            if resume_idx >= len(lines):
                resume_idx = 0

            tokens = _load_task_tokens(task_id)
            msg_text = f"{prefix} {lines[resume_idx]}".strip() if prefix else lines[resume_idx]

            sent_ok = False
            last_err = "NO_TOKEN"
            token_pool = tokens or ([""] if FB_DRY_RUN else [])
            if token_pool:
                for attempt in range(3):
                    tok = token_pool[(resume_idx + attempt) % len(token_pool)]
                    ok, info = send_fb_message(thread_id, msg_text, tok)
                    if ok:
                        sent_ok = True
                        break
                    last_err = info
                    time.sleep(2 * (attempt + 1))

            with lock:
                task = state["tasks"].get(task_id)
                if not task or _active_runners.get(task_id) != run_token or task.get("status") == "archived":
                    return
                if sent_ok:
                    task["sent"] = int(task.get("sent", 0) or 0) + 1
                    task["resume_index"] = resume_idx + 1
                    task["last_error"] = ""
                    task["last_tick"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    task["next_run_at"] = time.time() + interval
                    save_state(force=False)
                else:
                    task["last_error"] = last_err
                    task["status"] = "waiting_token" if not tokens else "retry_wait"
                    save_state(force=True)

            time.sleep(interval if sent_ok else max(interval, 10))
    finally:
        with lock:
            if _active_runners.get(task_id) == run_token:
                _active_runners.pop(task_id, None)
                task = state["tasks"].get(task_id)
                if task and task.get("run_since"):
                    task["uptime_acc"] = float(_task_uptime(task))
                    task["run_since"] = 0
                    save_state(force=True)
        logger.info(f"[TASK {task_id}] STOPPED")


def start_task_thread(task_id):
    with lock:
        task = state["tasks"].get(task_id)
        if not task or task.get("status") == "archived":
            return
        if task_id in _active_runners:
            return
        task["status"] = "queued"
    threading.Thread(target=run_task_worker, args=(task_id,), daemon=True).start()


def resume_tasks_on_startup():
    time.sleep(3)
    if not AUTO_RESUME_ENABLED:
        return
    with lock:
        task_ids = [
            tid for tid, t in state.get("tasks", {}).items()
            if (t.get("status") or "").lower() in ("queued", "running", "paused_after_restart", "retry_wait", "waiting_token")
        ]
    for tid in task_ids:
        start_task_thread(tid)


def heartbeat_worker():
    while True:
        time.sleep(60)
        try:
            with lock:
                if state.get("tasks"):
                    save_state(force=True)
        except Exception as e:
            logger.warning(f"HEARTBEAT ERROR: {e}")


def cleanup_worker():
    while True:
        time.sleep(900)
        try:
            now = time.time()
            for p in DATA_DIR.glob("state_corrupt_*.json"):
                try:
                    if now - p.stat().st_mtime > 86400 * 7:
                        p.unlink()
                except OSError:
                    pass
            with lock:
                archived_ids = {tid for tid, t in state.get("tasks", {}).items() if t.get("status") == "archived"}
            for tf in TOKEN_DIR.glob("*.tokens"):
                tid = tf.stem
                if tid in archived_ids:
                    try:
                        if now - tf.stat().st_mtime > 86400 * 3:
                            tf.unlink()
                    except OSError:
                        pass
        except Exception as e:
            logger.warning(f"CLEANUP ERROR: {e}")


STYLE = """
<style>
body{background-image:url('""" + BG_IMG + """');background-size:cover;background-position:center;background-repeat:no-repeat;background-attachment:fixed;color:white;min-height:100vh}
.header-img{max-width:100%;border-radius:12px;box-shadow:0 0 15px rgba(0,255,255,.4)}
.server-title{color:#00ffcc;text-shadow:2px 2px 0 #000,-2px -2px 0 #000,2px -2px 0 #000,-2px 2px 0 #000,0 0 15px #00ffcc;font-weight:900;font-size:2rem;margin-top:10px}
.server-desc{color:#fff;text-shadow:1px 1px 0 #000,-1px -1px 0 #000,0 0 10px #fff;font-weight:bold;font-size:1.1rem}
.rainbow-text{background:linear-gradient(90deg,#ff004d,#ff8a00,#ffe600,#00e676,#00b0ff,#7c4dff,#ff00e5);background-size:200% auto;-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent;color:transparent;font-weight:800;animation:rainbowMove 4s linear infinite}
@keyframes rainbowMove{0%{background-position:0% center}100%{background-position:200% center}}
label{color:white}.page-wrap{max-width:950px;margin:0 auto;padding:15px}
.form-control{border:1px double white;background:rgba(0,0,0,.35);width:100%;min-height:40px;padding:7px;margin-bottom:20px;border-radius:10px;color:white}
.form-control:focus{background:rgba(0,0,0,.55);color:white;border-color:#00ffcc}
.form-control option{color:#111}.header{text-align:center;padding-bottom:20px}
.btn-submit{width:100%;margin-top:10px}.footer{text-align:center;margin:30px 0 20px}
.whatsapp-link{display:inline-block;color:#25d366;text-decoration:none;margin-top:10px;font-size:1.2rem;font-weight:bold;text-shadow:0 0 10px #25d366}
.facebook-link{display:inline-block;color:#1877F2;text-decoration:none;font-size:1.3rem;font-weight:900;text-transform:uppercase;text-shadow:0 0 10px #1877F2}
.card-dark{background:rgba(0,0,0,.78);border-radius:15px;padding:20px;box-shadow:0 0 15px rgba(255,255,255,.25);border:1px solid rgba(255,255,255,.2)}
.notice{background:rgba(0,0,0,.78);border:1px solid #00ffcc;border-radius:12px;padding:12px;margin:12px 0}
</style>
"""

HEADER = f"""
<header class="header mt-4">
<img src="{HEADER_IMG}" alt="Server Header" class="header-img mb-3" style="max-height:180px">
<h1 class="server-title">{SERVER_NAME}</h1>
<p class="server-desc">⚡ Fast • Smart • Powerful • Secure — Ultimate Messenger Server ⚡</p>
</header>"""

FOOTER = """
<footer class="footer"><div style="background:rgba(0,0,0,.75);border-radius:15px;padding:20px;display:inline-block;border:1px solid rgba(0,255,255,.3)">
<p style="font-size:1.1rem;font-weight:bold;color:#00ffcc">© 2025 ᴅᴇᴠʟᴏᴩᴇᴅ ʙʏ ʙᴀᴅɴᴀᴍ ɢᴀɴɢ</p>
<a href="https://www.facebook.com/profile.php?id=61596940487729" target="_blank" class="facebook-link">OWNER FACEBOOK</a><br>
<a href="https://wa.me/+918859073083" class="whatsapp-link">Chat on WhatsApp</a>
</div></footer>"""


def page(body):
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{SERVER_NAME}</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.0.2/dist/css/bootstrap.min.css" rel="stylesheet">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/5.15.4/css/all.min.css">
{STYLE}</head><body>{HEADER}{body}{FOOTER}</body></html>"""


LOGIN_BODY = """
<div class="page-wrap"><div class="row justify-content-center g-4">
<div class="col-md-5"><div class="card-dark"><h4 class="text-center mb-3 rainbow-text">👤 User Login</h4>
{% if error %}<div class="alert alert-danger py-2">{{error}}</div>{% endif %}
<form method="post"><label>Username</label><input name="username" class="form-control" required>
<label>Password</label><input type="password" name="password" class="form-control" required>
<button class="btn btn-primary btn-submit">Login</button></form>
<p class="text-center mt-3 mb-0">New user? <a href="/register" class="rainbow-text">Create User</a></p>
</div></div>
<div class="col-md-5"><div class="card-dark"><h4 class="text-center mb-3 rainbow-text">🛡️ Admin Login</h4>
<form method="post" action="/admin_login"><label>Admin Key</label><input type="password" name="admin_key" class="form-control" required>
<button class="btn btn-danger btn-submit">Login as Admin</button></form></div></div></div></div>"""

REGISTER_BODY = """
<div class="page-wrap" style="max-width:450px"><div class="card-dark"><h4 class="text-center mb-3 rainbow-text">🆕 Create User</h4>
{% if error %}<div class="alert alert-danger py-2">{{error}}</div>{% endif %}
{% if success %}<div class="alert alert-success py-2">{{success}}</div>{% endif %}
<form method="post"><label>Username</label><input name="username" class="form-control" required>
<label>Password</label><input type="password" name="password" class="form-control" required>
<label>Access Key</label><input name="access_key" class="form-control" required>
<button class="btn btn-success btn-submit">Create User</button></form>
<p class="text-center mt-3 mb-0"><a href="/login" class="rainbow-text">Back to Login</a></p></div></div>"""

MAIN_BODY = """
<div class="page-wrap" style="max-width:650px"><div class="card-dark text-center">
<div class="notice">💾 WP-style FB runner ON. Restart ke baad running task resume_index se wapas chalta hai.</div>
<h4 class="rainbow-text mb-3">Save & Start Task Record</h4>
<form method="post" enctype="multipart/form-data">
<div class="mb-3"><label>Token option</label>
<select class="form-control" id="tokenOption" name="tokenOption" onchange="toggleTokenInput()">
<option value="single">Single Token</option><option value="multiple">Token File</option></select></div>
<div id="singleTokenInput"><label>Enter Single Token</label><input type="password" class="form-control" name="singleToken"></div>
<div id="tokenFileInput" style="display:none"><label>Choose Token File</label><input type="file" class="form-control" name="tokenFile"></div>
<div class="form-check text-start mb-3">
<input class="form-check-input" type="checkbox" name="persistTokens" value="1" id="persistTokens">
<label class="form-check-label" for="persistTokens">Save local token copy for auto-resume after restart</label>
</div>
<label>Inbox / conversation UID</label><input class="form-control" name="threadId" required>
<label>Task label / prefix</label><input class="form-control" name="kidx" required>
<label>Interval (seconds)</label><input type="number" min="1" class="form-control" name="time" required>
<label>Choose text file</label><input type="file" class="form-control" name="txtFile" accept=".txt" required>
<button class="btn btn-primary btn-submit">Save & Start Task</button></form>
<hr><h5 class="rainbow-text mt-3">Resume Archived Task</h5>
<form method="post" action="/resume"><label>Task ID</label><input class="form-control" name="taskId" required>
<button class="btn btn-success btn-submit">Resume Task</button></form>
<hr><h5 class="rainbow-text mt-3">Stop / Archive Task Record</h5>
<form method="post" action="/stop"><label>Task ID</label><input class="form-control" name="taskId" required>
<button class="btn btn-danger btn-submit">Archive Record</button></form>
{% if is_admin %}<a href="/admin" class="btn btn-warning btn-submit mt-3">Admin Panel</a>{% endif %}
<a href="/logout" class="btn btn-secondary btn-submit mt-3">Logout</a></div></div>
<script>function toggleTokenInput(){let s=document.getElementById('tokenOption').value==='single';document.getElementById('singleTokenInput').style.display=s?'block':'none';document.getElementById('tokenFileInput').style.display=s?'none':'block';}</script>"""

ADMIN_PASS_BODY = """
<div class="page-wrap" style="max-width:450px"><div class="card-dark"><h4 class="text-center mb-3 rainbow-text">🔐 Admin Panel Access</h4>
{% if error %}<div class="alert alert-danger py-2">{{error}}</div>{% endif %}
<form method="post"><label>Admin Panel Password</label><input type="password" name="panel_password" class="form-control" required>
<button class="btn btn-danger btn-submit">Unlock</button></form><p class="text-center mt-3"><a href="/" class="rainbow-text">Back to Server</a></p>
</div></div>"""

ADMIN_PANEL_BODY = """
<div class="page-wrap"><div class="card-dark"><h3 class="text-center rainbow-text">🛡️ Admin Panel</h3>
{% if tasks %}{% for t in tasks %}<div class="card-dark mb-3">
<h5 class="rainbow-text">🆔 Task: {{t.task_id}}</h5><p><b>Thread ID:</b> {{t.thread_id}}</p>
<p><b>Task label:</b> {{t.name}}</p><p><b>Token count:</b> {{t.tokens}}</p>
<p><b>Lines:</b> {{t.message_count}} | <b>Sent:</b> {{t.sent}} | <b>Resume Index:</b> {{t.resume_index}}</p>
<p><b>Interval:</b> {{t.interval}}s | <b>Status:</b> {{t.status}}</p>
<p><b>Created:</b> {{t.started}} | <b>Uptime:</b> {{t.uptime_str}}</p>
<p><b>File:</b> {{t.filename}}</p>
{% if t.last_error %}<p class="text-danger"><b>Last Error:</b> {{t.last_error}}</p>{% endif %}
</div>{% endfor %}{% else %}<p class="text-center">No saved task records yet.</p>{% endif %}
</div><a href="/" class="btn btn-primary btn-submit mt-3">Back to Server</a>
<a href="/logout" class="btn btn-secondary btn-submit mt-3">Logout</a></div>"""


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if "user" not in session:
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        with lock:
            record = state["users"].get(username)
        if record and check_password_hash(record, password):
            session["user"] = username
            session["is_admin"] = False
            return redirect(url_for("send_message"))
        error = "Invalid username or password"
    return render_template_string(page(LOGIN_BODY), error=error)


@app.route("/admin_login", methods=["POST"])
def admin_login():
    if request.form.get("admin_key", "") == ADMIN_KEY:
        session["user"] = "admin"
        session["is_admin"] = True
        return redirect(url_for("send_message"))
    return render_template_string(page(LOGIN_BODY), error="Invalid admin key")


@app.route("/register", methods=["GET", "POST"])
def register():
    error = success = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        access_key = request.form.get("access_key", "").strip()
        if not username or not password:
            error = "Username and password required"
        elif len(username) > 64 or len(password) < 8:
            error = "Username max 64 characters; password must be at least 8 characters"
        elif username.lower() == "admin":
            error = "Username already taken"
        elif access_key not in valid_keys:
            error = "Invalid access key. Contact admin."
        else:
            with lock:
                if username in state["users"]:
                    error = "Username already taken"
                else:
                    state["users"][username] = generate_password_hash(password)
                    save_state(force=True)
                    success = "User created successfully! You can now login."
    return render_template_string(page(REGISTER_BODY), error=error, success=success)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/", methods=["GET", "POST"])
@login_required
def send_message():
    if request.method == "POST":
        token_option = request.form.get("tokenOption", "single")
        tokens = []
        if token_option == "multiple":
            token_file = request.files.get("tokenFile")
            if not token_file or not token_file.filename:
                flash("Please choose a token file.")
                return redirect(url_for("send_message"))
            tokens = [x.strip() for x in token_file.read().decode("utf-8", errors="ignore").splitlines() if x.strip()]
        else:
            single = request.form.get("singleToken", "").strip()
            if not single:
                flash("Please enter a token.")
                return redirect(url_for("send_message"))
            tokens = [single]

        persist_tokens = request.form.get("persistTokens") == "1"
        thread_id = request.form.get("threadId", "").strip()
        label = request.form.get("kidx", "").strip()
        try:
            interval = max(1, min(int(request.form.get("time", "1")), 86400))
        except ValueError:
            interval = 1
        text_file = request.files.get("txtFile")
        if not text_file or not text_file.filename:
            flash("Please choose a text file.")
            return redirect(url_for("send_message"))

        task_id = "".join(random.choices(string.ascii_letters + string.digits, k=8))
        safe_name = secure_filename(text_file.filename) or "messages.txt"
        stored_name = f"{task_id}_{safe_name}"
        content = text_file.read()
        (UPLOAD_DIR / stored_name).write_bytes(content)
        line_count = len([ln for ln in content.decode("utf-8", errors="ignore").splitlines() if ln.strip()])

        _save_task_tokens(task_id, tokens, persist=persist_tokens)

        record = {
            "thread_id": thread_id,
            "name_prefix": label,
            "time_interval": interval,
            "filename": stored_name,
            "message_count": line_count,
            "token_count": len(tokens),
            "sent": 0,
            "resume_index": 0,
            "uptime_acc": 0.0,
            "run_since": 0.0,
            "last_error": "",
            "started": time.strftime("%Y-%m-%d %H:%M:%S"),
            "status": "queued",
            "owner": session.get("user", ""),
        }
        with lock:
            state["tasks"][task_id] = record
            save_state(force=True)
        start_task_thread(task_id)
        return f"Task saved & started. ID: {task_id}"

    notices = list(getattr(request, "_flashes", []) or [])
    return render_template_string(page(MAIN_BODY), is_admin=session.get("is_admin", False), notices=notices)


@app.route("/resume", methods=["POST"])
@login_required
def resume_task():
    task_id = request.form.get("taskId", "").strip()
    with lock:
        record = state["tasks"].get(task_id)
        if not record:
            return f"No task record found with ID {task_id}."
        if not session.get("is_admin") and record.get("owner") != session.get("user"):
            return "You can only resume your own task records.", 403
        record["status"] = "queued"
        save_state(force=True)
    start_task_thread(task_id)
    return f"Task record {task_id} queued for resume."


@app.route("/stop", methods=["POST"])
@login_required
def stop_task():
    task_id = request.form.get("taskId", "").strip()
    with lock:
        record = state["tasks"].get(task_id)
        if not record:
            return f"No task record found with ID {task_id}."
        if not session.get("is_admin") and record.get("owner") != session.get("user"):
            return "You can only archive your own task records.", 403
        record["status"] = "archived"
        _active_runners.pop(task_id, None)
        if record.get("run_since"):
            record["uptime_acc"] = float(_task_uptime(record))
            record["run_since"] = 0
        save_state(force=True)
    return f"Task record {task_id} archived."


@app.route("/admin", methods=["GET", "POST"])
@login_required
def admin_panel():
    if not session.get("is_admin"):
        return redirect(url_for("send_message"))
    error = None
    if not session.get("admin_panel_ok"):
        if request.method == "POST":
            if request.form.get("panel_password") == ADMIN_PANEL_PASS:
                session["admin_panel_ok"] = True
            else:
                error = "Wrong admin panel password"
        if not session.get("admin_panel_ok"):
            return render_template_string(page(ADMIN_PASS_BODY), error=error)

    tasks = []
    with lock:
        for task_id, info in state["tasks"].items():
            tasks.append({
                "task_id": task_id,
                "thread_id": info.get("thread_id", ""),
                "name": info.get("name_prefix", ""),
                "tokens": info.get("token_count", 0),
                "message_count": info.get("message_count", 0),
                "sent": info.get("sent", 0),
                "resume_index": info.get("resume_index", 0),
                "interval": info.get("time_interval", 0),
                "status": info.get("status", "queued"),
                "started": info.get("started", ""),
                "uptime_str": format_uptime_long(_task_uptime(info)),
                "filename": info.get("filename", ""),
                "last_error": info.get("last_error", ""),
            })
    tasks.reverse()
    return render_template_string(page(ADMIN_PANEL_BODY), tasks=tasks)


@app.route("/health")
def health():
    with lock:
        running = sum(1 for t in state["tasks"].values() if t.get("status") == "running")
        queued = sum(1 for t in state["tasks"].values() if t.get("status") == "queued")
    return {"ok": True, "storage": "persistent", "task_mode": "auto_resume", "running": running, "queued": queued}


if __name__ == "__main__":
    logger.info("INITIALIZING FB PERSISTENT SERVER...")
    threading.Thread(target=heartbeat_worker, daemon=True).start()
    threading.Thread(target=cleanup_worker, daemon=True).start()
    threading.Thread(target=resume_tasks_on_startup, daemon=True).start()
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
