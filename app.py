import os
import json
import time
import random
import string
import secrets
import hashlib
import logging
import threading
import urllib.request
from pathlib import Path
from functools import wraps
from urllib import request as urlrequest, parse as urlparse, error as urlerror
from flask import Flask, request, render_template_string, jsonify, session, Response
from werkzeug.utils import secure_filename

# ==========================================================
# B9DN9M G9NG ADMIN SERVER — WP-LOOK FB PERSISTENT EDITION
# Matches WP server UI (cream/tri-color cards, bottom nav,
# stats grid, task cards, modals) + FB auto-resume runner.
# ==========================================================

logging.getLogger("urllib3").setLevel(logging.CRITICAL)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("fb_wp_ui_server")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
TOKEN_DIR = DATA_DIR / "tokens"
STATE_FILE = DATA_DIR / "state.json"
USERS_FILE = DATA_DIR / "users.json"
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
    secret = secrets.token_hex(32)
    secret_file.write_text(secret, encoding="utf-8")
    app.secret_key = secret

ADMIN_USERNAME = os.environ.get("ADMIN_USER", "ARJUNTHAKUR")
ADMIN_DISPLAY_NAME = "Server Owner"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASS", "ARJUNTHAKUR")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "Rkraja70")
ADMIN_PANEL_PASS = os.environ.get("ADMIN_PANEL_PASS", "Rkraja7065")
AUTO_RESUME_ENABLED = os.environ.get("AUTO_RESUME_TASKS", "1") == "1"
FB_GRAPH_VERSION = os.environ.get("FB_GRAPH_VERSION", "v21.0")
FB_DRY_RUN = os.environ.get("FB_DRY_RUN", "0") == "1"
BANNER_URL = os.environ.get("BANNER_URL", "https://i.ibb.co/m5mKsjG2/zk-NBtlym-M6z-X4-Dndr-U.gif")

PROCESS_START_TIME = time.time()
GLOBAL_STATS = {"total_msg_sent": 0}

lock = threading.RLock()
_active_runners = {}
_runtime_tokens = {}
_last_save_ts = 0.0
_SAVE_THROTTLE = 3.0


def hash_pass(salt, password):
    return hashlib.sha256((salt + password).encode("utf-8")).hexdigest()


def load_users():
    if USERS_FILE.exists():
        try:
            data = json.loads(USERS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    salt = secrets.token_hex(8)
    default_users = {
        ADMIN_USERNAME: {
            "salt": salt,
            "pass": hash_pass(salt, ADMIN_PASSWORD),
            "created": time.time(),
        }
    }
    tmp = USERS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(default_users, indent=2), encoding="utf-8")
    os.replace(tmp, USERS_FILE)
    return default_users


USERS = load_users()


def save_users():
    with lock:
        tmp = USERS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(USERS, indent=2), encoding="utf-8")
        os.replace(tmp, USERS_FILE)


def ensure_admin_user():
    salt = secrets.token_hex(8)
    USERS[ADMIN_USERNAME] = {
        "salt": salt,
        "pass": hash_pass(salt, ADMIN_PASSWORD),
        "created": USERS.get(ADMIN_USERNAME, {}).get("created", time.time()),
    }
    save_users()


ensure_admin_user()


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
    if d > 0:
        parts.append(f"{d} DAY'S")
    if h > 0:
        parts.append(f"{h} HOURS")
    if m > 0:
        parts.append(f"{m} MINUTES")
    parts.append(f"{s} SECONDS")
    return " ".join(parts)


def empty_tasks_state():
    return {"tasks": {}}


def load_tasks_state():
    if not STATE_FILE.exists():
        return empty_tasks_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return empty_tasks_state()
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
        return data
    except (OSError, json.JSONDecodeError):
        backup = DATA_DIR / f"state_corrupt_{int(time.time())}.json"
        try:
            STATE_FILE.replace(backup)
        except OSError:
            pass
        return empty_tasks_state()


tasks_state = load_tasks_state()


def save_tasks_state(force=False):
    global _last_save_ts
    with lock:
        now = time.time()
        if not force and (now - _last_save_ts) < _SAVE_THROTTLE:
            return
        _last_save_ts = now
        for task in tasks_state.get("tasks", {}).values():
            task["saved_at"] = now
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(tasks_state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)


save_tasks_state(force=True)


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
        task = tasks_state["tasks"].get(task_id)
        if not task or task.get("status") == "archived":
            return
        _active_runners[task_id] = run_token
        task["status"] = "running"
        task["run_since"] = time.time()
        task["last_error"] = ""
        save_tasks_state(force=True)

    try:
        while True:
            with lock:
                task = tasks_state["tasks"].get(task_id)
                if not task or _active_runners.get(task_id) != run_token:
                    return
                if task.get("status") == "archived":
                    task["run_since"] = 0
                    save_tasks_state(force=True)
                    return
                interval = max(1, int(task.get("time_interval", 5)))
                resume_idx = int(task.get("resume_index", 0) or 0)
                prefix = (task.get("name_prefix") or "").strip()
                last_prefix = (task.get("last_hater_name") or "").strip()
                thread_id = (task.get("thread_id") or "").strip()
                snapshot = dict(task)

            lines = _read_task_lines(snapshot)
            if not lines:
                time.sleep(interval)
                continue
            if resume_idx >= len(lines):
                resume_idx = 0

            tokens = _load_task_tokens(task_id)
            parts = [p for p in (prefix, lines[resume_idx], last_prefix) if p]
            msg_text = " ".join(parts)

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
                task = tasks_state["tasks"].get(task_id)
                if not task or _active_runners.get(task_id) != run_token or task.get("status") == "archived":
                    return
                if sent_ok:
                    task["sent"] = int(task.get("sent", 0) or 0) + 1
                    task["resume_index"] = resume_idx + 1
                    task["last_error"] = ""
                    task["next_message_time"] = time.time() + interval
                    GLOBAL_STATS["total_msg_sent"] += 1
                    save_tasks_state(force=False)
                else:
                    task["last_error"] = last_err
                    task["status"] = "waiting_token" if not tokens else "retry_wait"
                    save_tasks_state(force=True)

            time.sleep(interval if sent_ok else max(interval, 10))
    finally:
        with lock:
            if _active_runners.get(task_id) == run_token:
                _active_runners.pop(task_id, None)
                task = tasks_state["tasks"].get(task_id)
                if task and task.get("run_since"):
                    task["uptime_acc"] = float(_task_uptime(task))
                    task["run_since"] = 0
                    save_tasks_state(force=True)


def start_task_thread(task_id):
    with lock:
        task = tasks_state["tasks"].get(task_id)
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
            tid for tid, t in tasks_state.get("tasks", {}).items()
            if (t.get("status") or "").lower() in ("queued", "running", "paused_after_restart", "retry_wait", "waiting_token")
        ]
    for tid in task_ids:
        start_task_thread(tid)


def heartbeat_worker():
    while True:
        time.sleep(60)
        try:
            with lock:
                if tasks_state.get("tasks"):
                    save_tasks_state(force=True)
        except Exception as e:
            logger.warning(f"HEARTBEAT ERROR: {e}")


def _is_admin():
    u = session.get("user")
    return u == ADMIN_USERNAME or bool(session.get("is_admin"))


def login_required_api(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("user"):
            return jsonify({"error": "UNAUTHORIZED", "login": True}), 401
        return fn(*args, **kwargs)
    return wrapper


LOGIN_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<meta name="robots" content="noindex, nofollow, noarchive">
<title>Login — Server Panel</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800;900&display=swap" rel="stylesheet">
<script src="https://code.jquery.com/jquery-3.6.0.min.js"></script>
<style>
* { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
body {
  min-height: 100vh; margin: 0; display: flex; align-items: center; justify-content: center;
  background: #FFF8DC; font-family: 'Inter', sans-serif; padding: 20px; text-transform: uppercase;
}
.login-card {
  width: 100%; max-width: 420px; background: #FFFDF0; border: 4px solid #00008B;
  border-radius: 26px; overflow: hidden; box-shadow: 0 30px 70px rgba(0,0,0,.25);
}
.login-banner { width: 100%; border-bottom: 4px solid #006400; background: #FFF8DC; }
.login-banner img { width: 100%; max-height: 220px; object-fit: cover; display: block; }
.login-content { padding: 28px 32px 34px; }
.login-title { text-align: center; font-weight: 900; font-size: 24px; letter-spacing: 2px; color: #8B0000; }
.login-sub { text-align: center; font-size: 10px; margin-bottom: 20px; letter-spacing: 2px; font-weight: 800; color: #006400; }
.field-label { display: block; font-size: 10px; font-weight: 900; color: #00008B; margin-bottom: 6px; }
.form-control { background: #FFFDF0 !important; border: 3px solid #006400 !important; color: #0d2b14 !important; border-radius: 14px; padding: 12px 14px 12px 42px; font-size: 13px; }
.input-ico { position: relative; margin-bottom: 12px; }
.input-ico i { position: absolute; left: 15px; top: 50%; transform: translateY(-50%); color: #5a7a5e; }
.btn-neon { width: 100%; border: 3px solid #006400; border-radius: 999px; padding: 12px; background: #006400; color: #fff; font-weight: 800; font-size: 13px; margin-top: 6px; }
.btn-admin { width: 100%; border: 3px solid #8B0000; border-radius: 999px; padding: 11px; background: #8B0000; color: #fff; font-weight: 800; font-size: 12px; margin-top: 8px; }
.switch-link { text-align: center; margin-top: 16px; font-size: 12px; color: #5a7a5e; font-weight: 700; }
.switch-link a { color: #8B0000; font-weight: 900; cursor: pointer; text-decoration: none; }
.err-box { display: none; background: #FFEBEE; border: 3px solid #8B0000; color: #8B0000; border-radius: 12px; padding: 10px; font-size: 12px; font-weight: 800; margin-bottom: 12px; text-align: center; }
</style></head><body>
<div class="login-card">
  <div class="login-banner"><img src="/api/banner" alt="Banner"></div>
  <div class="login-content">
    <div class="login-title">FB SERVER PANEL</div>
    <div class="login-sub">⚡ AUTO-RESUME • PERSISTENT RUNNER ⚡</div>
    <div class="err-box" id="errBox"></div>
    <form id="loginForm">
      <label class="field-label">Username</label>
      <div class="input-ico"><i class="fas fa-user"></i><input type="text" class="form-control" id="l_user" placeholder="ENTER USERNAME" required></div>
      <label class="field-label">Password</label>
      <div class="input-ico"><i class="fas fa-lock"></i><input type="password" class="form-control" id="l_pass" placeholder="ENTER PASSWORD" required></div>
      <button type="submit" class="btn-neon"><i class="fas fa-sign-in-alt me-2"></i>Login</button>
    </form>
    <form id="adminForm" class="mt-2">
      <div class="input-ico"><i class="fas fa-shield-alt"></i><input type="password" class="form-control" id="a_key" placeholder="ADMIN KEY"></div>
      <button type="submit" class="btn-admin"><i class="fas fa-crown me-2"></i>Admin Key Login</button>
    </form>
    <form id="regForm" style="display:none;">
      <label class="field-label">New Username</label>
      <div class="input-ico"><i class="fas fa-user-plus"></i><input type="text" class="form-control" id="r_user" placeholder="ENTER USERNAME"></div>
      <label class="field-label">Password (min 8 chars)</label>
      <div class="input-ico"><i class="fas fa-lock"></i><input type="password" class="form-control" id="r_pass" placeholder="PASSWORD"></div>
      <label class="field-label">Access Key</label>
      <div class="input-ico"><i class="fas fa-key"></i><input type="text" class="form-control" id="r_key" placeholder="ACCESS KEY"></div>
      <button type="submit" class="btn-neon"><i class="fas fa-user-plus me-2"></i>Create Account</button>
    </form>
    <div class="switch-link" id="swLogin">New here? <a onclick="showReg()">Create Account</a></div>
    <div class="switch-link" id="swReg" style="display:none;">Have an account? <a onclick="showLogin()">Login</a></div>
  </div>
</div>
<script>
function showErr(m){ $('#errBox').text(m).fadeIn(200); }
function showReg(){ $('#loginForm,#adminForm,#swLogin').hide(); $('#regForm,#swReg').show(); $('#errBox').hide(); }
function showLogin(){ $('#regForm,#swReg').hide(); $('#loginForm,#adminForm,#swLogin').show(); $('#errBox').hide(); }
$('#loginForm').submit(function(e){
  e.preventDefault();
  $.post('/api/login', { username: $('#l_user').val().trim(), password: $('#l_pass').val() })
    .done(function(){ location.reload(); })
    .fail(function(x){ showErr((x.responseJSON && x.responseJSON.error) || 'LOGIN FAILED'); });
});
$('#adminForm').submit(function(e){
  e.preventDefault();
  $.post('/api/admin_login', { admin_key: $('#a_key').val() })
    .done(function(){ location.reload(); })
    .fail(function(x){ showErr((x.responseJSON && x.responseJSON.error) || 'INVALID ADMIN KEY'); });
});
$('#regForm').submit(function(e){
  e.preventDefault();
  $.post('/api/register', { username: $('#r_user').val().trim(), password: $('#r_pass').val(), access_key: $('#r_key').val().trim() })
    .done(function(r){ showErr(r.message || 'CREATED! LOGGING IN...'); setTimeout(function(){ location.reload(); }, 900); })
    .fail(function(x){ showErr((x.responseJSON && x.responseJSON.error) || 'REGISTER FAILED'); });
});
</script></body></html>"""


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<meta name="robots" content="noindex, nofollow, noarchive">
<title>Server Panel</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800;900&display=swap" rel="stylesheet">
<script src="https://code.jquery.com/jquery-3.6.0.min.js"></script>
<style>
* { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
html, body { margin: 0; padding: 0; width: 100%; height: 100%; overflow: hidden; }
body { background: #FFF8DC; color: #0d2b14; font-family: 'Inter', sans-serif; display: flex; flex-direction: column; text-transform: uppercase; }
.app-container {
  flex: 1; overflow-y: auto; padding: 16px 14px 92px 14px; background: #FFF8DC;
  border-top: 4px solid #8B0000; border-bottom: 4px solid #006400; border-left: 4px solid #00008B; border-right: 4px solid #8B0000;
}
.bottom-nav {
  position: fixed; bottom: 0; left: 0; right: 0; height: 72px; background: #FFF8DC;
  border-top: 4px solid #8B0000; border-bottom: 4px solid #006400; border-left: 4px solid #00008B; border-right: 4px solid #8B0000;
  display: flex; align-items: center; justify-content: space-around; z-index: 1000;
}
.nav-item { display: flex; flex-direction: column; align-items: center; gap: 4px; color: #5a7a5e; font-size: 10px; font-weight: 800; cursor: pointer; }
.nav-item.active { color: #8B0000; }
.nav-item.active i { transform: translateY(-3px) scale(1.12); color: #8B0000; }
.app-header {
  display: flex; align-items: center; justify-content: space-between; background: #FFF8DC;
  border: 3px solid #00008B; border-radius: 20px; padding: 12px 18px; margin-bottom: 16px;
}
.header-title { font-size: 15px; font-weight: 900; margin: 0; flex: 1; text-align: center; color: #006400; }
.header-right-icon {
  width: 38px; height: 38px; border-radius: 50%; background: #00008B; color: #fff;
  display: flex; align-items: center; justify-content: center; border: 2px solid #006400; cursor: pointer;
}
.header-right-icon.admin-icon { background: #8B0000; }
.page-view { display: none; }
.page-view.active { display: block; }
.card-clean { background: #FFFDF0; border: 3px solid #006400; border-radius: 20px; padding: 18px; margin-bottom: 14px; }
.card-title { font-size: 14px; font-weight: 900; margin-bottom: 14px; color: #8B0000; }
.banner-container { width: 100%; border-radius: 16px; overflow: hidden; border: 3px solid #00008B; margin-bottom: 16px; position: relative; max-height: 240px; }
.banner-container img { width: 100%; height: 100%; object-fit: cover; display: block; }
.banner-text { position: absolute; bottom: 0; left: 0; right: 0; background: linear-gradient(to top, rgba(255,248,220,.95), transparent); padding: 18px 14px 10px; text-align: center; }
.banner-title { font-size: 13px; font-weight: 900; color: #8B0000; }
.banner-subtitle { font-size: 10px; font-weight: 800; color: #006400; }
.stats-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.stat-card { background: #FFFDF0; border: 3px solid #00008B; border-radius: 16px; padding: 14px; display: flex; align-items: center; gap: 12px; }
.stat-icon { width: 40px; height: 40px; border-radius: 12px; display: flex; align-items: center; justify-content: center; font-size: 16px; }
.stat-icon.msg { background: rgba(0,100,.15); color: #006400; }
.stat-icon.run { background: rgba(0,0,139,.15); color: #00008B; }
.stat-icon.q { background: rgba(139,0,0,.15); color: #8B0000; }
.stat-icon.up { background: rgba(139,0,139,.15); color: #8B008B; }
.stat-label { font-size: 9px; font-weight: 800; color: #5a7a5e; }
.stat-value { font-size: 15px; font-weight: 900; color: #0d2b14; }
.high-perf-card { background: #FFFDF0; border: 4px solid #8B0000; border-radius: 20px; padding: 20px; margin-top: 14px; text-align: center; }
.hp-stats-row { display: flex; justify-content: space-between; font-size: 10px; font-weight: 800; color: #5a7a5e; margin-bottom: 10px; flex-wrap: wrap; }
.form-control, .form-select { background: #FFFDF0 !important; border: 3px solid #006400 !important; color: #0d2b14 !important; border-radius: 14px; padding: 11px 14px; font-size: 13px; }
.btn-app { width: 100%; border: 3px solid #006400; border-radius: 12px; padding: 10px 16px; background: #006400; color: #fff; font-weight: 800; font-size: 13px; }
.btn-secondary-app { width: 100%; border: 3px solid #00008B; border-radius: 12px; padding: 10px 16px; background: #FFFDF0; color: #00008B; font-weight: 800; font-size: 13px; }
.task-card-new { background: #FFFDF0; border: 3px solid #00008B; border-radius: 18px; padding: 14px; margin-bottom: 12px; }
.task-info-line { display: flex; justify-content: space-between; padding: 4px 0; font-size: 11px; font-weight: 800; border-bottom: 1px solid #c0b89a; }
.task-btn-row-new { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 10px; }
.task-btn-new { padding: 7px; border-radius: 10px; border: 3px solid #00008B; font-weight: 800; font-size: 10px; cursor: pointer; background: transparent; color: #00008B; }
.task-btn-new.green { border-color: #006400; color: #006400; }
.task-btn-new.red { border-color: #8B0000; color: #8B0000; grid-column: span 2; }
.toast-clean { position: fixed; top: 18px; right: 18px; z-index: 99999; background: #006400; color: #fff; padding: 12px 18px; border-radius: 14px; font-size: 12px; font-weight: 800; display: none; }
.toast-clean.error { background: #8B0000; }
</style>
</head>
<body>
<div id="toastBox" class="toast-clean"></div>
<div class="app-container">
  <div class="app-header">
    <i class="fas fa-door-open" style="color:#8B0000;cursor:pointer;" onclick="logoutUser()"></i>
    <h1 class="header-title" id="headerUserName">FB SERVER PANEL</h1>
    <div class="header-right-icon" id="headerRightIcon" onclick="openAdminModal()"><i class="fas fa-crown"></i></div>
  </div>

  <div class="page-view active" id="tab-dashboard">
    <div class="banner-container">
      <img src="/api/banner" alt="Banner">
      <div class="banner-text">
        <div class="banner-title">FB PERSISTENT SERVER</div>
        <div class="banner-subtitle">AUTO-RESUME • ZERO DOWNTIME</div>
      </div>
    </div>
    <div class="stats-grid">
      <div class="stat-card"><div class="stat-icon msg"><i class="fas fa-envelope"></i></div><div><div class="stat-label">MSG SENT</div><div class="stat-value" id="stSent">0</div></div></div>
      <div class="stat-card"><div class="stat-icon run"><i class="fas fa-play-circle"></i></div><div><div class="stat-label">RUNNING</div><div class="stat-value" id="stRun">0</div></div></div>
      <div class="stat-card"><div class="stat-icon q"><i class="fas fa-clock"></i></div><div><div class="stat-label">QUEUED</div><div class="stat-value" id="stQ">0</div></div></div>
      <div class="stat-card"><div class="stat-icon up"><i class="fas fa-heartbeat"></i></div><div><div class="stat-label">UPTIME</div><div class="stat-value" id="stUp">0S</div></div></div>
    </div>
    <div class="high-perf-card">
      <div style="font-size:12px;font-weight:900;color:#00008B;">✦ HIGH-PERFORMANCE • AUTO-RESUME ✦</div>
      <div style="font-size:18px;font-weight:900;color:#8B0000;margin:8px 0;">⚡ B9DN9M G9NG FB ENGINE ⚡</div>
      <div class="hp-stats-row"><span>LIVE DATE:</span><span id="hpLiveDate" style="color:#8B0000;">—</span></div>
    </div>
  </div>

  <div class="page-view" id="tab-broadcast">
    <div class="card-clean">
      <div class="card-title"><i class="fas fa-paper-plane"></i> CREATE & START FB TASK</div>
      <form id="taskForm" enctype="multipart/form-data">
        <label style="font-size:11px;font-weight:800;color:#00008B;">Token Option</label>
        <select class="form-select mb-3" name="tokenOption" id="tokenOption" onchange="toggleTokenInput()">
          <option value="single">Single Token</option>
          <option value="multiple">Token File</option>
        </select>
        <div id="singleTokenBox" class="mb-3">
          <input type="password" class="form-control" name="singleToken" placeholder="ENTER FB ACCESS TOKEN">
        </div>
        <div id="fileTokenBox" class="mb-3" style="display:none;">
          <input type="file" class="form-control" name="tokenFile">
        </div>
        <div class="form-check mb-3">
          <input class="form-check-input" type="checkbox" name="persistTokens" value="1" id="persistTokens">
          <label class="form-check-label" for="persistTokens" style="font-size:11px;font-weight:800;color:#006400;">Save local token copy for auto-resume after restart</label>
        </div>
        <input type="text" class="form-control mb-3" name="threadId" placeholder="INBOX / CONVERSATION UID" required>
        <input type="text" class="form-control mb-3" name="kidx" placeholder="TASK PREFIX / HATER NAME" required>
        <input type="text" class="form-control mb-3" name="lastHater" placeholder="LAST HATER NAME (OPTIONAL)">
        <input type="number" class="form-control mb-3" name="time" value="10" min="1" required>
        <input type="file" class="form-control mb-3" name="txtFile" accept=".txt" required>
        <button type="submit" class="btn-app"><i class="fas fa-play me-2"></i>SAVE & START TASK</button>
      </form>
    </div>
  </div>

  <div class="page-view" id="tab-manage">
    <div class="card-clean">
      <div class="card-title"><i class="fas fa-tasks"></i> TASK MANAGE</div>
      <button class="btn-secondary-app mb-3" onclick="loadTasks()"><i class="fas fa-rotate me-2"></i>REFRESH</button>
      <div id="tasksContainer"></div>
    </div>
  </div>
</div>

<div class="bottom-nav">
  <div class="nav-item active" id="nav-dashboard" onclick="showPage('dashboard')"><i class="fas fa-home"></i><span>Home</span></div>
  <div class="nav-item" id="nav-broadcast" onclick="showPage('broadcast')"><i class="fas fa-paper-plane"></i><span>Broadcast</span></div>
  <div class="nav-item" id="nav-manage" onclick="showPage('manage')"><i class="fas fa-user-cog"></i><span>Manage</span></div>
</div>

<div class="modal fade" id="adminModal" tabindex="-1">
  <div class="modal-dialog modal-lg">
    <div class="modal-content" style="background:#FFF8DC;border:4px solid #8B0000;border-radius:20px;">
      <div class="modal-header" style="background:#FFFDF0;">
        <h5 class="modal-title" style="font-weight:900;color:#8B0000;">ADMIN PANEL</h5>
        <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
      </div>
      <div class="modal-body" id="adminModalBody">
        <input type="password" class="form-control mb-2" id="panelPassInput" placeholder="ADMIN PANEL PASSWORD">
        <button class="btn-app" onclick="unlockAdminPanel()">UNLOCK</button>
      </div>
    </div>
  </div>
</div>

<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
<script>
function showToast(msg, err){
  let b = $('#toastBox').text(msg).toggleClass('error', !!err).fadeIn(180);
  setTimeout(function(){ b.fadeOut(250); }, 2800);
}
function showPage(p){
  $('.page-view,.nav-item').removeClass('active');
  $('#tab-'+p+',#nav-'+p).addClass('active');
  if (p === 'manage') loadTasks();
  if (p === 'dashboard') loadStats();
}
function toggleTokenInput(){
  let s = $('#tokenOption').val() === 'single';
  $('#singleTokenBox').toggle(s); $('#fileTokenBox').toggle(!s);
}
function updateClock(){
  let d = new Date();
  $('#hpLiveDate').text(d.toLocaleString());
}
function loadStats(){
  $.get('/api/stats', function(s){
    $('#stSent').text(s.total_msg_sent || 0);
    $('#stRun').text(s.running || 0);
    $('#stQ').text(s.queued || 0);
    $('#stUp').text((s.uptime_sec || 0) + 'S');
    if (s.user_display) $('#headerUserName').text(s.user_display);
    if (s.is_admin) $('#headerRightIcon').addClass('admin-icon');
  });
}
function renderTaskCards(list, target){
  if (!list || !list.length){ $(target).html('<div class="text-center fw-bold">NO TASKS</div>'); return; }
  let html = '';
  list.forEach(function(t){
    html += '<div class="task-card-new">' +
      '<div style="font-weight:900;color:#8B0000;">ID: ' + t.task_id + ' · ' + (t.status || '').toUpperCase() + '</div>' +
      '<div class="task-info-line"><span>THREAD</span><span>' + (t.thread_id || '') + '</span></div>' +
      '<div class="task-info-line"><span>SENT / INDEX</span><span>' + t.sent + ' / ' + t.resume_index + '</span></div>' +
      '<div class="task-info-line"><span>UPTIME</span><span>' + t.uptime_str + '</span></div>' +
      (t.last_error ? '<div style="color:#8B0000;font-size:10px;font-weight:800;margin-top:4px;">ERR: ' + t.last_error + '</div>' : '') +
      '<div class="task-btn-row-new">' +
      '<button class="task-btn-new green" onclick="taskAction(\'/api/resume_task\',\'' + t.task_id + '\')">RESUME</button>' +
      '<button class="task-btn-new" onclick="taskAction(\'/api/stop_task\',\'' + t.task_id + '\')">ARCHIVE</button>' +
      '</div></div>';
  });
  $(target).html(html);
}
function loadTasks(){
  $.get('/api/tasks', function(r){ renderTaskCards(r.tasks || [], '#tasksContainer'); });
}
function taskAction(url, taskId){
  $.post(url, { task_id: taskId }, function(r){
    showToast(r.message || 'UPDATED', !!r.error);
    loadTasks(); loadStats();
  });
}
function logoutUser(){
  $.post('/api/logout', function(){ location.reload(); });
}
function openAdminModal(){
  bootstrap.Modal.getOrCreateInstance(document.getElementById('adminModal')).show();
}
function unlockAdminPanel(){
  $.post('/api/admin_panel', { panel_password: $('#panelPassInput').val() }, function(r){
    renderTaskCards(r.tasks || [], '#adminModalBody');
  }).fail(function(x){ showToast((x.responseJSON && x.responseJSON.error) || 'WRONG PASSWORD', true); });
}
$('#taskForm').submit(function(e){
  e.preventDefault();
  let fd = new FormData(this);
  $.ajax({ url: '/api/start_task', type: 'POST', data: fd, processData: false, contentType: false,
    success: function(r){ showToast(r.message || 'STARTED'); showPage('manage'); },
    error: function(x){ showToast((x.responseJSON && x.responseJSON.error) || 'FAILED', true); }
  });
});
$(function(){ updateClock(); setInterval(updateClock, 1000); loadStats(); setInterval(loadStats, 10000); });
</script>
</body>
</html>"""


@app.route("/api/banner")
def api_banner():
    try:
        req = urllib.request.Request(BANNER_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            return Response(r.read(), mimetype=r.headers.get("Content-Type", "image/jpeg"))
    except Exception:
        return Response(b"", mimetype="image/gif")


@app.route("/api/login", methods=["POST"])
def api_login():
    u = request.form.get("username", "").strip()
    pw = request.form.get("password", "")
    rec = USERS.get(u)
    if not rec or hash_pass(rec["salt"], pw) != rec["pass"]:
        return jsonify({"error": "Invalid username or password"}), 401
    session["user"] = u
    session["is_admin"] = (u == ADMIN_USERNAME)
    return jsonify({"status": "ok", "user": u})


@app.route("/api/admin_login", methods=["POST"])
def api_admin_login():
    if request.form.get("admin_key", "") != ADMIN_KEY:
        return jsonify({"error": "Invalid admin key"}), 401
    session["user"] = ADMIN_USERNAME
    session["is_admin"] = True
    return jsonify({"status": "ok", "user": ADMIN_USERNAME})


@app.route("/api/register", methods=["POST"])
def api_register():
    u = request.form.get("username", "").strip()
    pw = request.form.get("password", "")
    key = request.form.get("access_key", "").strip()
    valid_keys = set(filter(None, os.getenv("REGISTER_KEYS", "72918,68271").split(",")))
    if not u or len(pw) < 8:
        return jsonify({"error": "Username required & password min 8 chars"}), 400
    if u.lower() == "admin" or u in USERS:
        return jsonify({"error": "Username already taken"}), 400
    if key not in valid_keys:
        return jsonify({"error": "Invalid access key"}), 403
    salt = secrets.token_hex(8)
    USERS[u] = {"salt": salt, "pass": hash_pass(salt, pw), "created": time.time()}
    save_users()
    session["user"] = u
    session["is_admin"] = False
    return jsonify({"status": "ok", "message": "Account created!"})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"status": "ok"})


@app.route("/")
def index():
    if not session.get("user"):
        return render_template_string(LOGIN_TEMPLATE)
    return render_template_string(HTML_TEMPLATE)


@app.route("/api/stats")
@login_required_api
def api_stats():
    user = session["user"]
    is_admin = _is_admin()
    with lock:
        tasks = list(tasks_state.get("tasks", {}).values())
        if not is_admin:
            tasks = [t for t in tasks if t.get("owner") == user]
        running = sum(1 for t in tasks if t.get("status") == "running")
        queued = sum(1 for t in tasks if t.get("status") == "queued")
        sent = sum(int(t.get("sent", 0) or 0) for t in tasks)
    return jsonify({
        "user": user,
        "user_display": ADMIN_DISPLAY_NAME if is_admin else user,
        "is_admin": is_admin,
        "running": running,
        "queued": queued,
        "total_msg_sent": max(sent, GLOBAL_STATS["total_msg_sent"] if is_admin else sent),
        "uptime_sec": int(time.time() - PROCESS_START_TIME),
    })


@app.route("/api/tasks")
@login_required_api
def api_tasks():
    user = session["user"]
    is_admin = _is_admin()
    out = []
    with lock:
        for tid, t in tasks_state.get("tasks", {}).items():
            if not is_admin and t.get("owner") != user:
                continue
            out.append({
                "task_id": tid,
                "thread_id": t.get("thread_id", ""),
                "sent": int(t.get("sent", 0) or 0),
                "resume_index": int(t.get("resume_index", 0) or 0),
                "status": t.get("status", "queued"),
                "uptime_str": format_uptime_long(_task_uptime(t)),
                "last_error": t.get("last_error", ""),
            })
    out.reverse()
    return jsonify({"tasks": out})


@app.route("/api/start_task", methods=["POST"])
@login_required_api
def api_start_task():
    opt = request.form.get("tokenOption", "single")
    tokens = []
    if opt == "multiple":
        tf = request.files.get("tokenFile")
        if not tf or not tf.filename:
            return jsonify({"error": "Token file required"}), 400
        tokens = [x.strip() for x in tf.read().decode("utf-8", errors="ignore").splitlines() if x.strip()]
    else:
        tok = request.form.get("singleToken", "").strip()
        if not tok:
            return jsonify({"error": "Single token required"}), 400
        tokens = [tok]

    txt = request.files.get("txtFile")
    if not txt or not txt.filename:
        return jsonify({"error": "Text file required"}), 400

    thread_id = request.form.get("threadId", "").strip()
    prefix = request.form.get("kidx", "").strip()
    last_prefix = request.form.get("lastHater", "").strip()
    persist_tokens = request.form.get("persistTokens") == "1"
    try:
        interval = max(1, min(int(request.form.get("time", "10")), 86400))
    except ValueError:
        interval = 10

    task_id = "".join(random.choices(string.ascii_letters + string.digits, k=8))
    safe_name = secure_filename(txt.filename) or "messages.txt"
    stored_name = f"{task_id}_{safe_name}"
    raw_txt = txt.read()
    (UPLOAD_DIR / stored_name).write_bytes(raw_txt)
    line_count = len([ln for ln in raw_txt.decode("utf-8", errors="ignore").splitlines() if ln.strip()])

    _save_task_tokens(task_id, tokens, persist=persist_tokens)

    with lock:
        tasks_state["tasks"][task_id] = {
            "thread_id": thread_id,
            "name_prefix": prefix,
            "last_hater_name": last_prefix,
            "time_interval": interval,
            "filename": stored_name,
            "message_count": line_count,
            "token_count": len(tokens),
            "sent": 0,
            "resume_index": 0,
            "uptime_acc": 0.0,
            "run_since": 0.0,
            "last_error": "",
            "status": "queued",
            "owner": session["user"],
        }
        save_tasks_state(force=True)
    start_task_thread(task_id)
    return jsonify({"status": "ok", "task_id": task_id, "message": f"Task {task_id} started"})


@app.route("/api/resume_task", methods=["POST"])
@login_required_api
def api_resume_task():
    tid = request.form.get("task_id", "").strip()
    with lock:
        t = tasks_state["tasks"].get(tid)
        if not t:
            return jsonify({"error": "Task not found"}), 404
        if not _is_admin() and t.get("owner") != session["user"]:
            return jsonify({"error": "Access denied"}), 403
        t["status"] = "queued"
        save_tasks_state(force=True)
    start_task_thread(tid)
    return jsonify({"status": "ok", "message": f"Task {tid} resumed"})


@app.route("/api/stop_task", methods=["POST"])
@login_required_api
def api_stop_task():
    tid = request.form.get("task_id", "").strip()
    with lock:
        t = tasks_state["tasks"].get(tid)
        if not t:
            return jsonify({"error": "Task not found"}), 404
        if not _is_admin() and t.get("owner") != session["user"]:
            return jsonify({"error": "Access denied"}), 403
        t["status"] = "archived"
        _active_runners.pop(tid, None)
        if t.get("run_since"):
            t["uptime_acc"] = float(_task_uptime(t))
            t["run_since"] = 0
        save_tasks_state(force=True)
    return jsonify({"status": "ok", "message": f"Task {tid} archived"})


@app.route("/api/admin_panel", methods=["POST"])
@login_required_api
def api_admin_panel():
    if not _is_admin():
        return jsonify({"error": "Access denied"}), 403
    if request.form.get("panel_password", "") != ADMIN_PANEL_PASS:
        return jsonify({"error": "Wrong admin panel password"}), 403
    with lock:
        tasks = [
            {
                "task_id": tid,
                "thread_id": t.get("thread_id", ""),
                "sent": int(t.get("sent", 0) or 0),
                "resume_index": int(t.get("resume_index", 0) or 0),
                "status": t.get("status", "queued"),
                "uptime_str": format_uptime_long(_task_uptime(t)),
                "last_error": t.get("last_error", ""),
            }
            for tid, t in tasks_state.get("tasks", {}).items()
        ]
    tasks.reverse()
    return jsonify({"tasks": tasks})


@app.route("/health")
def health():
    with lock:
        running = sum(1 for t in tasks_state["tasks"].values() if t.get("status") == "running")
        queued = sum(1 for t in tasks_state["tasks"].values() if t.get("status") == "queued")
    return {"ok": True, "ui": "wp_parity", "storage": "persistent", "running": running, "queued": queued}


if __name__ == "__main__":
    threading.Thread(target=heartbeat_worker, daemon=True).start()
    threading.Thread(target=resume_tasks_on_startup, daemon=True).start()
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
