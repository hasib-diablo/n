import os
import sys
import time
import signal
import secrets
import threading
import subprocess
from collections import deque
from functools import wraps
from flask import Flask, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import generate_password_hash, check_password_hash
import sqlite3, re

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOGS = deque(maxlen=1200)
LOCK = threading.RLock()
BOT = None
READER = None
STARTED_AT = None

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
app.secret_key = os.environ.get("SESSION_SECRET") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "true").lower() == "true")
DB_PATH = os.environ.get("USER_DB_PATH") or ("/data/users.db" if os.path.isdir("/data") else os.path.join(BASE_DIR, "users.db"))

def db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user',
            created_at TEXT NOT NULL
        )""")
        admin_name = os.environ.get("ADMIN_USERNAME", "admin").strip().lower()
        admin_pass = os.environ.get("DASHBOARD_PASSWORD", "")
        if admin_pass:
            row = conn.execute("SELECT id FROM users WHERE username=?", (admin_name,)).fetchone()
            if row:
                conn.execute("UPDATE users SET password_hash=?, role='admin' WHERE username=?",
                             (generate_password_hash(admin_pass), admin_name))
            else:
                conn.execute("INSERT INTO users(username,password_hash,role,created_at) VALUES(?,?,?,?)",
                             (admin_name, generate_password_hash(admin_pass), "admin", time.strftime("%Y-%m-%d %H:%M:%S")))

init_db()

def add_log(line):
    stamp = time.strftime("%H:%M:%S")
    with LOCK:
        LOGS.append(f"[{stamp}] {line.rstrip()}")

def read_output(proc):
    try:
        for line in iter(proc.stdout.readline, ""):
            if not line:
                break
            add_log(line)
    except Exception as exc:
        add_log(f"[dashboard] Log reader stopped: {exc}")

def bot_running():
    return BOT is not None and BOT.poll() is None

def admin_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if session.get("role") != "admin":
            return jsonify({"error": "Admin permission required"}), 403
        return fn(*args, **kwargs)
    return wrapped

def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("authenticated"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required"}), 401
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapped

def csrf_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not secrets.compare_digest(str(request.headers.get("X-CSRF-Token", "") or request.form.get("csrf", "")), str(session.get("csrf", ""))):
            return jsonify({"error": "Invalid request token"}), 403
        return fn(*args, **kwargs)
    return wrapped

@app.after_request
def security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Cache-Control"] = "no-store"
    return response

@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "DIABLO Web Control"})

@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("authenticated"):
        return redirect(url_for("home"))
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        with db() as conn:
            user = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["authenticated"] = True
            session["username"] = user["username"]
            session["role"] = user["role"]
            session["csrf"] = secrets.token_urlsafe(32)
            return redirect(url_for("home"))
        error = "Invalid username or password."
    return render_template("login.html", error=error)

@app.route("/register", methods=["GET", "POST"])
def register():
    if session.get("authenticated"):
        return redirect(url_for("home"))
    error = None
    success = None
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")
        if not re.fullmatch(r"[a-z0-9_]{3,24}", username):
            error = "Username must be 3–24 characters (letters, numbers, underscore)."
        elif len(password) < 8:
            error = "Password must be at least 8 characters."
        elif password != confirm:
            error = "Passwords do not match."
        else:
            try:
                with db() as conn:
                    conn.execute("INSERT INTO users(username,password_hash,role,created_at) VALUES(?,?,?,?)",
                                 (username, generate_password_hash(password), "user", time.strftime("%Y-%m-%d %H:%M:%S")))
                success = "Registration complete. You can now log in."
            except sqlite3.IntegrityError:
                error = "That username is already registered."
    return render_template("register.html", error=error, success=success)

@app.post("/logout")
@login_required
@csrf_required
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.get("/")
@login_required
def home():
    return render_template("index.html", csrf=session.get("csrf", ""), username=session.get("username", ""), role=session.get("role", "user"))


@app.post("/api/accounts/import")
@login_required
@admin_required
@csrf_required
def import_accounts():
    upload = request.files.get("accounts")
    if not upload or not upload.filename.lower().endswith(".json"):
        return jsonify({"ok": False, "message": "Choose an accounts JSON file."}), 400
    try:
        import json
        data = json.loads(upload.read().decode("utf-8"))
        if not isinstance(data, list) or not data:
            raise ValueError("Expected a non-empty JSON list.")
        valid = [a for a in data if isinstance(a, dict) and str(a.get("uid", "")).strip() and str(a.get("password", "")).strip()]
        if len(valid) != len(data):
            raise ValueError("Every account must contain uid and password.")
        target = os.path.join(BASE_DIR, "accounts.json")
        temp = target + ".upload.tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(valid, f, indent=2, ensure_ascii=False)
        os.replace(temp, target)
        add_log(f"[dashboard] Imported {len(valid)} account record(s).")
        return jsonify({"ok": True, "message": f"Imported {len(valid)} account(s)."})
    except Exception as exc:
        return jsonify({"ok": False, "message": f"Invalid accounts file: {exc}"}), 400

@app.get("/api/status")
@login_required
def status():
    count = 0
    accounts_file = os.path.join(BASE_DIR, "accounts.json")
    try:
        import json
        with open(accounts_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        count = len(data) if isinstance(data, list) else 0
    except Exception:
        pass
    return jsonify({"running": bot_running(), "pid": BOT.pid if bot_running() else None, "accounts": count, "started_at": STARTED_AT})

@app.get("/api/logs")
@login_required
@admin_required
def logs():
    with LOCK:
        return jsonify({"lines": list(LOGS)})

@app.post("/api/start")
@login_required
@admin_required
@csrf_required
def start():
    global BOT, READER, STARTED_AT
    with LOCK:
        if bot_running():
            return jsonify({"ok": False, "message": "Bot is already running."}), 409
        accounts_file = os.path.join(BASE_DIR, "accounts.json")
        if not os.path.isfile(accounts_file):
            return jsonify({"ok": False, "message": "accounts.json not found. Add valid accounts before starting."}), 400
        command = [sys.executable, os.path.join(BASE_DIR, "main3.py"), "--autoload"]
        try:
            BOT = subprocess.Popen(command, cwd=BASE_DIR, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, encoding="utf-8", errors="replace")
            STARTED_AT = time.strftime("%Y-%m-%d %H:%M:%S")
            READER = threading.Thread(target=read_output, args=(BOT,), daemon=True)
            READER.start()
            add_log("[dashboard] main3.py started in autoload mode.")
            return jsonify({"ok": True, "message": "Bot process started.", "pid": BOT.pid})
        except Exception as exc:
            BOT = None
            add_log(f"[dashboard] Start failed: {exc}")
            return jsonify({"ok": False, "message": "Could not start bot process."}), 500

@app.post("/api/stop")
@login_required
@admin_required
@csrf_required
def stop():
    global BOT
    with LOCK:
        if not bot_running():
            return jsonify({"ok": False, "message": "Bot is not running."}), 409
        try:
            BOT.terminate()
            try:
                BOT.wait(timeout=12)
            except subprocess.TimeoutExpired:
                BOT.kill()
                BOT.wait(timeout=5)
            add_log("[dashboard] Bot process stopped.")
            return jsonify({"ok": True, "message": "Bot stopped."})
        except Exception as exc:
            add_log(f"[dashboard] Stop failed: {exc}")
            return jsonify({"ok": False, "message": "Could not stop bot process."}), 500

@app.post("/api/restart")
@login_required
@admin_required
@csrf_required
def restart():
    global BOT
    with LOCK:
        if bot_running():
            try:
                BOT.terminate()
                try:
                    BOT.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    BOT.kill()
                    BOT.wait(timeout=5)
                add_log("[dashboard] Existing bot process stopped for restart.")
            except Exception as exc:
                add_log(f"[dashboard] Restart stop failed: {exc}")
                return jsonify({"ok": False, "message": "Could not stop the existing bot process."}), 500
    return start()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "25067"))
    app.run(host="0.0.0.0", port=port, threaded=True)
