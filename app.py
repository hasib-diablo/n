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
    if request.method == "POST":
        expected = os.environ.get("DASHBOARD_PASSWORD", "")
        if not expected:
            return render_template("login.html", error="Set DASHBOARD_PASSWORD in your hosting environment first.")
        supplied = request.form.get("password", "")
        if secrets.compare_digest(supplied, expected):
            session.clear()
            session["authenticated"] = True
            session["csrf"] = secrets.token_urlsafe(32)
            return redirect(url_for("home"))
        return render_template("login.html", error="Incorrect password.")
    return render_template("login.html", error=None)

@app.post("/logout")
@login_required
@csrf_required
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.get("/")
@login_required
def home():
    return render_template("index.html", csrf=session.get("csrf", ""))


@app.post("/api/accounts/import")
@login_required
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
def logs():
    with LOCK:
        return jsonify({"lines": list(LOGS)})

@app.post("/api/start")
@login_required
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
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, threaded=True)
