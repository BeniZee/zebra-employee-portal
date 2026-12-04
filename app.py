"""
Zebra Logistics — Employee Self-Service Portal server
-----------------------------------------------------
Serves the portal (index.html) and its API:
  - accounts, sign in / sign out (server-side sessions)
  - time card, web clock and time off, saved in a SQLite database
  - manager tools (approve time off, see who is clocked in, fix punches)
  - the AI Assistant (/chat), password reset by email, PDF time cards
  - automatic daily database backups

Run:
    pip install -r requirements.txt
    python app.py
Then open http://127.0.0.1:5050

Settings are read from environment variables or from a .env file next to
this file (see .env.example).
"""
import os
import re
import json
import time
import sqlite3
import secrets
import smtplib
import threading
from datetime import datetime, timedelta, date
from email.message import EmailMessage
from functools import wraps

from flask import Flask, request, jsonify, send_from_directory, Response, session, g
from werkzeug.security import generate_password_hash, check_password_hash

HERE = os.path.dirname(os.path.abspath(__file__))


# ---- settings (.env file + environment) -------------------------------------
def load_env_file():
    path = os.path.join(HERE, ".env")
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env_file()


def env_flag(name, default="0"):
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


PORT = int(os.environ.get("PORT", "5050"))  # 5000 is taken by AirPlay on macOS
HOST = os.environ.get("HOST", "127.0.0.1")
DB_FILE = os.environ.get("DB_FILE", os.path.join(HERE, "zebra.db"))
BACKUP_DIR = os.environ.get("BACKUP_DIR", os.path.join(HERE, "backups"))
BACKUP_KEEP = int(os.environ.get("BACKUP_KEEP", "14"))
SIGNUP_ENABLED = env_flag("SIGNUP_ENABLED", "1")
SECURE_COOKIES = env_flag("SECURE_COOKIES", "0")   # set to 1 when served over https
SHOW_RESET_CODE = env_flag("SHOW_RESET_CODE", "0")  # testing only: shows reset code on screen
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
SMTP_FROM = os.environ.get("SMTP_FROM", SMTP_USER)
SMTP_SSL = env_flag("SMTP_SSL", "0")               # 1 for port 465
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "").strip().lower()

MODEL = os.environ.get("AI_MODEL", "gpt-4o-mini")
API_KEY = os.environ.get("AI_API_KEY", "")
try:
    from openai import OpenAI
except ImportError:
    OpenAI = None
client = OpenAI(api_key=API_KEY) if (OpenAI and API_KEY) else None

DAILY_OT_AFTER = 8.0
CATS = ["Regular", "Overtime", "Holiday", "Vacation", "Sick", "Personal"]
JOBS = ["-", "Operations", "Logistics", "Admin"]
TIMEOFF_CATS = ["PTO", "Vacation", "Sick", "Personal", "Unpaid"]
PP_ANCHOR = date(2026, 11, 30)  # a Monday; pay periods are 14 days from here


def secret_key():
    """A random key kept in .secret_key so sessions survive restarts."""
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    path = os.path.join(HERE, ".secret_key")
    if os.path.exists(path):
        with open(path) as f:
            k = f.read().strip()
            if k:
                return k
    k = secrets.token_hex(32)
    with open(path, "w") as f:
        f.write(k)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return k


# static_folder=None: only the routes below are served, never the database,
# .env, .secret_key or this file.
app = Flask(__name__, static_folder=None)
app.config.update(
    SECRET_KEY=secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=SECURE_COOKIES,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    MAX_CONTENT_LENGTH=1024 * 1024,
)


# ---- database ----------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT UNIQUE NOT NULL,
  first TEXT DEFAULT '', last TEXT DEFAULT '', emp_id TEXT DEFAULT '',
  password TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'employee',
  phone TEXT DEFAULT '', hire_date TEXT DEFAULT '', department TEXT DEFAULT '',
  session_ver INTEGER NOT NULL DEFAULT 1,
  created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS punches(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  day TEXT NOT NULL,
  in_t TEXT DEFAULT '-', out_t TEXT DEFAULT '-', ded TEXT DEFAULT '-',
  cat TEXT DEFAULT 'Regular', hours TEXT DEFAULT '-', job TEXT DEFAULT '-',
  updated TEXT,
  UNIQUE(user_id, day)
);
CREATE TABLE IF NOT EXISTS edits(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL, day TEXT NOT NULL, by_user INTEGER NOT NULL,
  what TEXT, comment TEXT, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS timeoff(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  category TEXT, kind TEXT, start_date TEXT, end_date TEXT,
  hours REAL, from_t TEXT, to_t TEXT, description TEXT, notify TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  decided_by INTEGER, decided_at TEXT, decision_note TEXT,
  created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reset_codes(
  email TEXT PRIMARY KEY, code_hash TEXT NOT NULL, expires REAL NOT NULL,
  tries INTEGER NOT NULL DEFAULT 0
);
"""


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_FILE, timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


@app.teardown_appcontext
def close_db(exc):
    d = g.pop("db", None)
    if d is not None:
        d.close()


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def init_db():
    con = sqlite3.connect(DB_FILE)
    con.executescript(SCHEMA)
    # one-time import of accounts from the old users.json file
    old = os.path.join(HERE, "users.json")
    if con.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0 and os.path.exists(old):
        try:
            with open(old) as f:
                for email, u in (json.load(f) or {}).items():
                    con.execute(
                        "INSERT OR IGNORE INTO users(email,first,last,emp_id,password,created) VALUES(?,?,?,?,?,?)",
                        (email.lower(), u.get("first", ""), u.get("last", ""), u.get("emp_id", ""),
                         u["password"], now_iso()))
            print("Imported accounts from users.json")
        except Exception as e:
            print("Could not import users.json:", e)
    if ADMIN_EMAIL:
        con.execute("UPDATE users SET role='admin' WHERE email=?", (ADMIN_EMAIL,))
    ensure_an_admin(con)
    con.commit()
    con.close()


def ensure_an_admin(con):
    """If nobody is a manager yet, the oldest account becomes one."""
    if con.execute("SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0] == 0:
        row = con.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
        if row:
            con.execute("UPDATE users SET role='admin' WHERE id=?", (row[0],))


# ---- backups -----------------------------------------------------------------
def backup_now():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    name = os.path.join(BACKUP_DIR, "zebra-%s.db" % datetime.now().strftime("%Y-%m-%d"))
    src = sqlite3.connect(DB_FILE)
    dst = sqlite3.connect(name)
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    files = sorted(f for f in os.listdir(BACKUP_DIR) if f.startswith("zebra-") and f.endswith(".db"))
    for f in files[:-BACKUP_KEEP]:
        os.remove(os.path.join(BACKUP_DIR, f))
    return name


def backup_loop():
    while True:
        try:
            today = os.path.join(BACKUP_DIR, "zebra-%s.db" % datetime.now().strftime("%Y-%m-%d"))
            if not os.path.exists(today):
                print("Backup saved:", backup_now())
        except Exception as e:
            print("Backup failed:", e)
        time.sleep(3600)


# ---- helpers -----------------------------------------------------------------
def ok(**kw):
    kw["ok"] = True
    return jsonify(kw)


def fail(msg, code=400):
    return jsonify({"ok": False, "error": msg}), code


def body():
    return request.get_json(silent=True) or {}


def password_problem(pw):
    if len(pw) < 8:
        return "Password must be at least 8 characters."
    kinds = sum(bool(re.search(p, pw)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^A-Za-z0-9]"))
    if kinds < 2:
        return "Password needs at least two kinds of characters (uppercase, lowercase, numbers or symbols)."
    return None


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    u = db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not u or u["session_ver"] != session.get("ver"):
        session.clear()
        return None
    return u


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        u = current_user()
        if not u:
            return fail("Please sign in again.", 401)
        g.user = u
        return fn(*a, **kw)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    @login_required
    def wrapper(*a, **kw):
        if g.user["role"] != "admin":
            return fail("Managers only.", 403)
        return fn(*a, **kw)
    return wrapper


@app.before_request
def json_only_for_writes():
    # Writes must be JSON: a plain cross-site form cannot send that, which
    # blocks forged requests from other websites (CSRF).
    if request.method in ("POST", "PUT", "DELETE") and not request.is_json:
        return fail("Expected JSON.", 415)


@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "same-origin"
    if request.path != "/":
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


def user_public(u):
    return {"id": u["id"], "email": u["email"], "first": u["first"], "last": u["last"],
            "name": (u["first"] + " " + u["last"]).strip() or u["email"],
            "emp_id": u["emp_id"], "role": u["role"], "phone": u["phone"],
            "hire_date": u["hire_date"], "department": u["department"]}


# ---- time math ---------------------------------------------------------------
TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})([ap])$")


def to_min(v):
    m = TIME_RE.match(str(v or "").strip().lower())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h < 1 or h > 12 or mi > 59:
        return None
    h %= 12
    if m.group(3) == "p":
        h += 12
    return h * 60 + mi


def ded_hours(v):
    v = str(v or "").strip()
    if not v or v == "-":
        return 0.0
    m = re.match(r"^(\d+):(\d{2})$", v)
    if m:
        return int(m.group(1)) + int(m.group(2)) / 60
    try:
        return float(v)
    except ValueError:
        return 0.0


def calc_hours(i, o, d):
    a, b = to_min(i), to_min(o)
    if a is None or b is None:
        return None
    mins = b - a
    if mins < 0:          # shift past midnight
        mins += 1440
    return max(mins / 60 - ded_hours(d), 0.0)


def fmt_clock(dt):
    h = dt.hour % 12 or 12
    return "%d:%02d%s" % (h, dt.minute, "a" if dt.hour < 12 else "p")


def period_start(d):
    n = (d - PP_ANCHOR).days // 14
    return PP_ANCHOR + timedelta(days=n * 14)


def parse_day(s):
    try:
        return datetime.strptime(str(s), "%Y-%m-%d").date()
    except ValueError:
        return None


def split_hours(r):
    try:
        h = float(r["hours"])
    except (TypeError, ValueError):
        return 0.0, 0.0, 0.0
    if r["cat"] == "Overtime":
        return 0.0, h, 0.0
    if r["cat"] == "Regular":
        return min(h, DAILY_OT_AFTER), max(h - DAILY_OT_AFTER, 0.0), 0.0
    return 0.0, 0.0, h


def is_missing(r):
    return (r["in"] not in ("-", "")) != (r["out"] not in ("-", ""))


def period_data(user_id, start):
    """14 day rows for one pay period, plus totals."""
    end = start + timedelta(days=13)
    saved = {r["day"]: r for r in db().execute(
        "SELECT * FROM punches WHERE user_id=? AND day BETWEEN ? AND ?",
        (user_id, start.isoformat(), end.isoformat()))}
    rows = []
    for i in range(14):
        day = (start + timedelta(days=i)).isoformat()
        r = saved.get(day)
        rows.append({"day": day,
                     "in": r["in_t"] if r else "-", "out": r["out_t"] if r else "-",
                     "ded": r["ded"] if r else "-", "cat": r["cat"] if r else "Regular",
                     "hours": r["hours"] if r else "-", "job": r["job"] if r else "-"})
    edits = db().execute("SELECT COUNT(*) FROM edits WHERE user_id=? AND day BETWEEN ? AND ?",
                         (user_id, start.isoformat(), end.isoformat())).fetchone()[0]
    reg = ot = oth = 0.0
    for r in rows:
        a, b, c = split_hours(r)
        reg, ot, oth = reg + a, ot + b, oth + c
    return {"start": start.isoformat(), "rows": rows, "edits": edits,
            "totals": {"regular": round(reg, 2), "overtime": round(ot, 2), "other": round(oth, 2),
                       "total": round(reg + ot + oth, 2),
                       "missing": sum(1 for r in rows if is_missing(r))}}


def open_punch(user_id):
    """The row the employee is clocked in on (today or an overnight shift from yesterday)."""
    today = date.today()
    for d in (today, today - timedelta(days=1)):
        r = db().execute("SELECT * FROM punches WHERE user_id=? AND day=? AND in_t!='-' AND out_t='-'",
                         (user_id, d.isoformat())).fetchone()
        if r:
            return r
    return None


def clock_status(user_id):
    r = open_punch(user_id)
    return {"clocked_in": bool(r), "since": r["in_t"] if r else None, "day": r["day"] if r else None}


def upsert_punch(user_id, day, fields):
    cur = db().execute("SELECT id FROM punches WHERE user_id=? AND day=?", (user_id, day)).fetchone()
    fields = dict(fields, updated=now_iso())
    if cur:
        sets = ",".join("%s=?" % k for k in fields)
        db().execute("UPDATE punches SET %s WHERE id=?" % sets, (*fields.values(), cur["id"]))
    else:
        cols = ["user_id", "day", *fields.keys()]
        db().execute("INSERT INTO punches(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))),
                     (user_id, day, *fields.values()))


def target_user_id(value):
    """Managers may work on another employee's records; employees only on their own."""
    if value in (None, "", g.user["id"]):
        return g.user["id"]
    try:
        uid = int(value)
    except (TypeError, ValueError):
        return None
    if uid != g.user["id"] and g.user["role"] != "admin":
        return None
    if not db().execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone():
        return None
    return uid


# ---- login attempt limits ------------------------------------------------------
FAILS = {}            # key -> [timestamps]
FAIL_LOCK = threading.Lock()
MAX_FAILS, FAIL_WINDOW = 5, 15 * 60


def client_ip():
    return request.remote_addr or "?"


def too_many(key, limit=MAX_FAILS):
    with FAIL_LOCK:
        cutoff = time.time() - FAIL_WINDOW
        FAILS[key] = [t for t in FAILS.get(key, []) if t > cutoff]
        if len(FAILS[key]) >= limit:
            return int((FAILS[key][0] + FAIL_WINDOW - time.time()) / 60) + 1
    return 0


def note_fail(*keys):
    with FAIL_LOCK:
        for k in keys:
            FAILS.setdefault(k, []).append(time.time())


# ---- pages -------------------------------------------------------------------
@app.route("/")
def index():
    resp = send_from_directory(HERE, "index.html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/health")
def health():
    return jsonify({"ok": True, "key_loaded": bool(API_KEY), "email_enabled": bool(SMTP_HOST),
                    "signup_enabled": SIGNUP_ENABLED})


# ---- accounts ----------------------------------------------------------------
@app.route("/signup", methods=["POST"])
def signup():
    if not SIGNUP_ENABLED:
        return fail("New accounts are created by your manager.", 403)
    d = body()
    email = (d.get("email") or "").strip().lower()
    pw = d.get("password") or ""
    first, last = (d.get("first") or "").strip()[:60], (d.get("last") or "").strip()[:60]
    if not EMAIL_RE.match(email):
        return fail("Please enter a valid email address.")
    if not first or not last:
        return fail("Please enter your first and last name.")
    problem = password_problem(pw)
    if problem:
        return fail(problem)
    con = db()
    if con.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
        return fail("An account with this email already exists.", 409)
    con.execute("INSERT INTO users(email,first,last,emp_id,password,hire_date,created) VALUES(?,?,?,?,?,?,?)",
                (email, first, last, (d.get("emp_id") or "").strip()[:30], generate_password_hash(pw),
                 date.today().isoformat(), now_iso()))
    ensure_an_admin(con)
    con.commit()
    return ok()


@app.route("/login", methods=["POST"])
def login():
    d = body()
    email = (d.get("email") or d.get("username") or "").strip().lower()
    pw = d.get("password") or ""
    wait = max(too_many("acct:" + email), too_many("ip:" + client_ip(), 20))
    if wait:
        return fail("Too many wrong tries. Please wait %d minute%s and try again."
                    % (wait, "" if wait == 1 else "s"), 429)
    u = db().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not u or not check_password_hash(u["password"], pw):
        note_fail("acct:" + email, "ip:" + client_ip())
        return fail("Wrong email or password.", 401)
    with FAIL_LOCK:
        FAILS.pop("acct:" + email, None)
    session.clear()
    session.permanent = True
    session["uid"], session["ver"] = u["id"], u["session_ver"]
    return ok(user=user_public(u), clock=clock_status(u["id"]))


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return ok()


@app.route("/session")
def get_session():
    u = current_user()
    if not u:
        return fail("Not signed in.", 401)
    return ok(user=user_public(u), clock=clock_status(u["id"]))


def send_email(to, subject, text):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = SMTP_FROM, to, subject
    msg.set_content(text)
    if SMTP_SSL:
        s = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15)
    else:
        s = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15)
        s.starttls()
    with s:
        if SMTP_USER:
            s.login(SMTP_USER, SMTP_PASS)
        s.send_message(msg)


def email_later(to_list, subject, text):
    """Send in the background so the page does not wait; does nothing until email is set up."""
    if not SMTP_HOST or not to_list:
        return

    def run():
        for to in to_list:
            try:
                send_email(to, subject, text)
            except Exception as e:
                print("[email] to %s failed: %s" % (to, e))
    threading.Thread(target=run, daemon=True).start()


@app.route("/forgot", methods=["POST"])
def forgot():
    email = (body().get("email") or "").strip().lower()
    if too_many("forgot:" + client_ip(), 10):
        return fail("Too many requests. Please wait a few minutes.", 429)
    note_fail("forgot:" + client_ip())
    resp = {"ok": True, "email_enabled": bool(SMTP_HOST)}
    u = db().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if u:
        code = "%06d" % secrets.randbelow(1000000)
        db().execute("INSERT OR REPLACE INTO reset_codes(email,code_hash,expires,tries) VALUES(?,?,?,0)",
                     (email, generate_password_hash(code), time.time() + 900))
        db().commit()
        if SMTP_HOST:
            try:
                send_email(email, "Your Zebra portal reset code",
                           "Hello %s,\n\nYour password reset code is: %s\n\nIt expires in 15 minutes. "
                           "If you did not ask for this, you can ignore this email.\n" % (u["first"], code))
            except Exception as e:
                print("[reset] email to %s failed: %s" % (email, e))
                return fail("Could not send the email right now. Please try again later.", 502)
        else:
            print("[reset] code for %s: %s  (email is not set up)" % (email, code))
            if SHOW_RESET_CODE:
                resp["demo_code"] = code
    # Same answer whether or not the account exists, so emails cannot be guessed.
    return jsonify(resp)


@app.route("/reset", methods=["POST"])
def reset_password():
    d = body()
    email = (d.get("email") or "").strip().lower()
    code = (d.get("code") or "").strip()
    pw = d.get("password") or ""
    con = db()
    rec = con.execute("SELECT * FROM reset_codes WHERE email=?", (email,)).fetchone()
    if not rec or time.time() > rec["expires"] or rec["tries"] >= 5:
        return fail("Invalid or expired reset code. Please ask for a new one.")
    if not check_password_hash(rec["code_hash"], code):
        con.execute("UPDATE reset_codes SET tries=tries+1 WHERE email=?", (email,))
        con.commit()
        return fail("Incorrect reset code.")
    problem = password_problem(pw)
    if problem:
        return fail(problem)
    con.execute("UPDATE users SET password=?, session_ver=session_ver+1 WHERE email=?",
                (generate_password_hash(pw), email))
    con.execute("DELETE FROM reset_codes WHERE email=?", (email,))
    con.commit()
    return ok()


@app.route("/api/profile", methods=["POST"])
@login_required
def update_profile():
    d = body()
    phone = (d.get("phone") or "").strip()[:30]
    email = (d.get("email") or g.user["email"]).strip().lower()
    if email != g.user["email"]:
        if not EMAIL_RE.match(email):
            return fail("Please enter a valid email address.")
        if email != (d.get("confirm_email") or "").strip().lower():
            return fail("The two email addresses do not match.")
        if db().execute("SELECT 1 FROM users WHERE email=? AND id!=?", (email, g.user["id"])).fetchone():
            return fail("That email is already used by another account.", 409)
    db().execute("UPDATE users SET phone=?, email=? WHERE id=?", (phone, email, g.user["id"]))
    db().commit()
    u = db().execute("SELECT * FROM users WHERE id=?", (g.user["id"],)).fetchone()
    return ok(user=user_public(u))


@app.route("/api/password", methods=["POST"])
@login_required
def change_password():
    d = body()
    if not check_password_hash(g.user["password"], d.get("current") or ""):
        return fail("Your current password is not correct.")
    pw = d.get("new") or ""
    problem = password_problem(pw)
    if problem:
        return fail(problem)
    # bumping session_ver signs out every other device
    db().execute("UPDATE users SET password=?, session_ver=session_ver+1 WHERE id=?",
                 (generate_password_hash(pw), g.user["id"]))
    db().commit()
    session["ver"] = g.user["session_ver"] + 1
    return ok()


# ---- time card & web clock -----------------------------------------------------
@app.route("/api/timecard")
@login_required
def get_timecard():
    uid = target_user_id(request.args.get("user"))
    if uid is None:
        return fail("Not allowed.", 403)
    d = parse_day(request.args.get("start")) or date.today()
    return ok(**period_data(uid, period_start(d)))


@app.route("/api/timecard", methods=["PUT"])
@login_required
def save_timecard_row():
    d = body()
    uid = target_user_id(d.get("user"))
    if uid is None:
        return fail("Not allowed.", 403)
    day = parse_day(d.get("day"))
    if not day:
        return fail("Bad date.")

    def clean_time(v):
        v = str(v or "").strip().lower()
        if v in ("", "-"):
            return "-"
        if to_min(v) is None:
            raise ValueError("Times must look like 7:00a or 5:30p.")
        return v

    try:
        i, o = clean_time(d.get("in")), clean_time(d.get("out"))
    except ValueError as e:
        return fail(str(e))
    ded = str(d.get("ded") or "-").strip()[:10] or "-"
    cat = d.get("cat") if d.get("cat") in CATS else "Regular"
    job = d.get("job") if d.get("job") in JOBS else "-"
    calc = calc_hours(i, o, ded)
    if calc is not None:
        hours = "%.2f" % calc
    else:
        hv = str(d.get("hours") or "").strip()
        if hv in ("", "-"):
            hours = "-"
        else:
            try:
                hours = "%.2f" % float(hv)
            except ValueError:
                return fail("Hours must be a number.")
            if not 0 <= float(hours) <= 24:
                return fail("Hours must be between 0 and 24.")
    old = db().execute("SELECT * FROM punches WHERE user_id=? AND day=?", (uid, day.isoformat())).fetchone()
    upsert_punch(uid, day.isoformat(), {"in_t": i, "out_t": o, "ded": ded, "cat": cat, "hours": hours, "job": job})
    before = "%s-%s %s" % (old["in_t"], old["out_t"], old["hours"]) if old else "empty"
    db().execute("INSERT INTO edits(user_id,day,by_user,what,comment,at) VALUES(?,?,?,?,?,?)",
                 (uid, day.isoformat(), g.user["id"], "%s -> %s-%s %s" % (before, i, o, hours),
                  (d.get("comment") or "").strip()[:300], now_iso()))
    db().commit()
    return ok(**period_data(uid, period_start(day)))


@app.route("/api/punch", methods=["POST"])
@login_required
def punch():
    direction = body().get("dir")
    uid, now = g.user["id"], datetime.now()
    stamp = fmt_clock(now)
    open_row = open_punch(uid)
    if direction == "in":
        if open_row:
            return fail("You are already clocked in (since %s)." % open_row["in_t"])
        today = db().execute("SELECT * FROM punches WHERE user_id=? AND day=?",
                             (uid, now.date().isoformat())).fetchone()
        if today and today["out_t"] != "-":
            return fail("You already clocked in and out today. Ask your manager, or fix it on your Time Card.")
        upsert_punch(uid, now.date().isoformat(), {"in_t": stamp, "out_t": "-", "hours": "-", "cat": "Regular"})
    elif direction == "out":
        if not open_row:
            return fail("You are not clocked in.")
        hours = calc_hours(open_row["in_t"], stamp, open_row["ded"])
        upsert_punch(uid, open_row["day"], {"out_t": stamp, "hours": "%.2f" % (hours or 0)})
    else:
        return fail("Unknown punch.")
    db().commit()
    return ok(time=stamp, clock=clock_status(uid))


# ---- time off ----------------------------------------------------------------
def timeoff_rows(where, args):
    rows = db().execute(
        "SELECT t.*, u.first, u.last, u.email FROM timeoff t JOIN users u ON u.id=t.user_id "
        "WHERE %s ORDER BY t.start_date DESC, t.id DESC" % where, args).fetchall()
    return [{k: r[k] for k in r.keys()} for r in rows]


@app.route("/api/timeoff")
@login_required
def my_timeoff():
    return ok(requests=timeoff_rows("t.user_id=?", (g.user["id"],)))


@app.route("/api/timeoff", methods=["POST"])
@login_required
def new_timeoff():
    d = body()
    cat = d.get("category") if d.get("category") in TIMEOFF_CATS else None
    kind = d.get("kind") if d.get("kind") in ("single", "multi", "partial") else None
    start = parse_day(d.get("start"))
    if not cat or not kind or not start:
        return fail("Please choose a category and a date.")
    end = parse_day(d.get("end")) if kind == "multi" else start
    if not end or end < start:
        return fail("The end date must be on or after the start date.")
    if (end - start).days > 60:
        return fail("A single request can cover at most 60 days.")
    from_t = to_t = None
    if kind == "partial":
        from_t, to_t = (d.get("from") or "").strip().lower(), (d.get("to") or "").strip().lower()
        hrs = calc_hours(from_t, to_t, "-")
        if hrs is None:
            return fail("Enter the start and end times, like 9:00a and 1:00p.")
    else:
        try:
            hrs = float(d.get("hours") or 0)
        except (TypeError, ValueError):
            return fail("Hours must be a number.")
        if hrs > 24:
            return fail("Hours per day must be 24 or less.")
        if kind == "multi":
            hrs = hrs * ((end - start).days + 1)
    if hrs <= 0:
        return fail("Please enter the hours.")
    notify = bool(d.get("notify"))
    db().execute("INSERT INTO timeoff(user_id,category,kind,start_date,end_date,hours,from_t,to_t,description,"
                 "notify,created) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (g.user["id"], cat, kind, start.isoformat(), end.isoformat(), round(hrs, 2), from_t, to_t,
                  (d.get("description") or "").strip()[:500], json.dumps(notify), now_iso()))
    db().commit()
    if notify:
        managers = [r[0] for r in db().execute("SELECT email FROM users WHERE role='admin' AND id!=?", (g.user["id"],))]
        email_later(managers, "Time off request from %s %s" % (g.user["first"], g.user["last"]),
                    "%s %s asked for %s time off: %s to %s, %.2f hours.\n%s\n\n"
                    "Open the Manager page in the portal to approve or reject it.\n"
                    % (g.user["first"], g.user["last"], cat, start.isoformat(), end.isoformat(), hrs,
                       (d.get("description") or "").strip()[:500]))
    return ok(requests=timeoff_rows("t.user_id=?", (g.user["id"],)))


@app.route("/api/timeoff/<int:rid>/cancel", methods=["POST"])
@login_required
def cancel_timeoff(rid):
    cur = db().execute("UPDATE timeoff SET status='cancelled' WHERE id=? AND user_id=? AND status='pending'",
                       (rid, g.user["id"]))
    db().commit()
    if not cur.rowcount:
        return fail("Only pending requests can be cancelled.")
    return ok(requests=timeoff_rows("t.user_id=?", (g.user["id"],)))


# ---- manager tools ---------------------------------------------------------------
@app.route("/api/admin/overview")
@admin_required
def admin_overview():
    start = period_start(date.today())
    people = []
    for u in db().execute("SELECT * FROM users ORDER BY last, first").fetchall():
        p = period_data(u["id"], start)
        people.append(dict(user_public(u), clock=clock_status(u["id"]), hours=p["totals"]["total"],
                           overtime=p["totals"]["overtime"], missing=p["totals"]["missing"]))
    return ok(period_start=start.isoformat(), people=people,
              requests=timeoff_rows("t.status!='cancelled'", ()))


@app.route("/api/admin/timeoff/<int:rid>", methods=["POST"])
@admin_required
def decide_timeoff(rid):
    d = body()
    status = d.get("status")
    if status not in ("approved", "conditional", "rejected", "pending"):
        return fail("Unknown decision.")
    cur = db().execute("UPDATE timeoff SET status=?, decided_by=?, decided_at=?, decision_note=? WHERE id=?",
                       (status, g.user["id"], now_iso(), (d.get("note") or "").strip()[:300], rid))
    db().commit()
    if not cur.rowcount:
        return fail("Request not found.", 404)
    if status != "pending":
        r = db().execute("SELECT t.*, u.email, u.first FROM timeoff t JOIN users u ON u.id=t.user_id WHERE t.id=?",
                         (rid,)).fetchone()
        word = {"approved": "approved", "conditional": "conditionally approved", "rejected": "rejected"}[status]
        note = (d.get("note") or "").strip()
        email_later([r["email"]], "Your time off request was %s" % word,
                    "Hello %s,\n\nYour %s time off request (%s to %s) was %s.%s\n"
                    % (r["first"], r["category"], r["start_date"], r["end_date"], word,
                       ("\nManager note: " + note) if note else ""))
    return ok()


@app.route("/api/admin/users/<int:uid>", methods=["POST"])
@admin_required
def admin_update_user(uid):
    d = body()
    con = db()
    u = con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not u:
        return fail("Employee not found.", 404)
    if "role" in d:
        role = d["role"] if d["role"] in ("admin", "employee") else None
        if not role:
            return fail("Unknown role.")
        if uid == g.user["id"] and role != "admin":
            return fail("You cannot remove your own manager access.")
        con.execute("UPDATE users SET role=? WHERE id=?", (role, uid))
    for field in ("emp_id", "department", "hire_date", "first", "last"):
        if field in d:
            con.execute("UPDATE users SET %s=? WHERE id=?" % field, (str(d[field]).strip()[:60], uid))
    temp = None
    if d.get("reset_password"):
        temp = "Zebra-" + secrets.token_hex(3) + "!"
        con.execute("UPDATE users SET password=?, session_ver=session_ver+1 WHERE id=?",
                    (generate_password_hash(temp), uid))
    con.commit()
    return ok(temp_password=temp)


@app.route("/api/admin/backup", methods=["POST"])
@admin_required
def admin_backup():
    return ok(file=os.path.basename(backup_now()))


# ---- AI Assistant ----------------------------------------------------------------
SYSTEM_PROMPT = (
    "You are the Zebra Logistics Employee Self-Service Assistant. "
    "You help employees with their hours, time card, clocking in and out, "
    "time-off (PTO) requests, pay questions, and profile/personal information. "
    "Be concise, friendly and professional. "
    "If the employee writes in Spanish, reply in Spanish. "
    "If they write in Amharic, reply in Amharic. Otherwise reply in English. "
    "Use only the employee data given below for figures. Pay amounts and pay "
    "stubs are not in the portal yet; say so if asked."
)


def employee_context(u):
    p = period_data(u["id"], period_start(date.today()))
    t = p["totals"]
    end = (parse_day(p["start"]) + timedelta(days=13)).isoformat()
    c = clock_status(u["id"])
    pending = db().execute("SELECT COUNT(*) FROM timeoff WHERE user_id=? AND status='pending'",
                           (u["id"],)).fetchone()[0]
    upcoming = db().execute("SELECT category,start_date,end_date,hours FROM timeoff WHERE user_id=? "
                            "AND status='approved' AND end_date>=? ORDER BY start_date LIMIT 5",
                            (u["id"], date.today().isoformat())).fetchall()
    days = "; ".join("%s %s-%s %s h (%s)" % (r["day"], r["in"], r["out"], r["hours"], r["cat"])
                     for r in p["rows"] if r["hours"] != "-" or r["in"] != "-")
    return (
        "Employee: %s (ID %s). Today: %s.\n"
        "Current pay period %s to %s: total %.2f h, regular %.2f h, overtime %.2f h "
        "(after 8 h/day), other paid %.2f h, missing punches %d.\n"
        "Days with punches: %s.\n"
        "Clock status: %s.\nPending time-off requests: %d. Upcoming approved time off: %s."
        % ((u["first"] + " " + u["last"]).strip(), u["emp_id"] or "-", date.today().isoformat(),
           p["start"], end, t["total"], t["regular"], t["overtime"], t["other"], t["missing"],
           days or "none",
           ("clocked in since %s" % c["since"]) if c["clocked_in"] else "clocked out",
           pending, ", ".join("%s %s to %s (%.1f h)" % tuple(r) for r in upcoming) or "none"))


@app.route("/chat", methods=["POST"])
@login_required
def chat():
    data = body()
    user_msg = (data.get("message") or "").strip()[:2000]
    history = data.get("history") or []
    if not user_msg:
        return jsonify({"reply": "Please type a message."}), 400
    if client is None:
        return jsonify({
            "reply": "⚠️ The assistant is running, but no API key is set. "
                     "Set AI_API_KEY in the .env file and restart the server "
                     "to enable full assistant replies."
        }), 200
    messages = [{"role": "system", "content": SYSTEM_PROMPT + "\n\n" + employee_context(g.user)}]
    for h in history[-10:]:
        if isinstance(h, dict) and h.get("role") in ("user", "assistant") and isinstance(h.get("content"), str):
            messages.append({"role": h["role"], "content": h["content"][:2000]})
    messages.append({"role": "user", "content": user_msg})
    try:
        resp = client.chat.completions.create(model=MODEL, messages=messages, temperature=0.4, max_tokens=400)
        reply = resp.choices[0].message.content.strip()
    except Exception as e:
        print("[chat] error:", e)
        return jsonify({"reply": "Sorry, the assistant is not available right now. Please try again later."}), 502
    return jsonify({"reply": reply})


# ---- PDF time card -----------------------------------------------------------------
def latin1(s):
    return str(s).encode("latin-1", "replace").decode("latin-1")


@app.route("/timecard.pdf", methods=["POST"])
@login_required
def timecard_pdf():
    try:
        from fpdf import FPDF
    except Exception:
        return fail("PDF engine not installed. Run: pip install fpdf2", 503)
    d = body()
    uid = target_user_id(d.get("user"))
    if uid is None:
        return fail("Not allowed.", 403)
    u = db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    start = period_start(parse_day(d.get("start")) or date.today())
    p = period_data(uid, start)
    rows = p["rows"]
    week1, week2 = rows[:7], rows[7:]
    md = lambda s: "%d/%d" % (parse_day(s).month, parse_day(s).day)
    label = lambda s: parse_day(s).strftime("%a ") + md(s)
    end = start + timedelta(days=13)

    def sums(w):
        reg = ot = oth = 0.0
        for r in w:
            a, b, c = split_hours(r)
            reg, ot, oth = reg + a, ot + b, oth + c
        return reg, ot, oth

    def week_line(lbl, w):
        reg, ot, oth = sums(w)
        s = "%s:  %.2f hrs  (Regular %.2f  -  Overtime %.2f" % (lbl, reg + ot + oth, reg, ot)
        return s + ("  -  Other %.2f)" % oth if oth else ")")

    widths = [110, 70, 70, 80, 90, 60]
    pdf = FPDF(orientation="P", unit="pt", format="Letter")
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 16)
    pdf.set_text_color(29, 94, 57)
    pdf.cell(0, 22, "Time Card - Zebra Logistics", ln=1)
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(90, 90, 90)
    name = (u["first"] + " " + u["last"]).strip() or u["email"]
    pdf.cell(0, 16, latin1("%s  -  ID %s  -  %s to %s" % (name, u["emp_id"] or "-",
                                                          start.strftime("%m/%d/%Y"), end.strftime("%m/%d/%Y"))), ln=1)
    pdf.ln(6)

    def header():
        pdf.set_fill_color(46, 125, 80)
        pdf.set_text_color(255, 255, 255)
        pdf.set_font("Helvetica", "B", 10)
        for i, h in enumerate(["Date", "In", "Out", "Deducted", "Category", "Hours"]):
            pdf.cell(widths[i], 16, h, border=1, fill=True)
        pdf.ln(16)
        pdf.set_text_color(0, 0, 0)

    def put_rows(w):
        pdf.set_font("Helvetica", "", 10)
        for r in w:
            clocked = r["hours"] not in ("-", "")
            cells = [label(r["day"]), r["in"], r["out"], r["ded"], r["cat"] if clocked else "-", r["hours"]]
            for i, c in enumerate(cells):
                pdf.cell(widths[i], 16, latin1(c), border=1)
            pdf.ln(16)

    header()
    put_rows(week1)
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(sum(widths), 16, week_line("Week %s - %s" % (md(week1[0]["day"]), md(week1[-1]["day"])), week1), border=1, ln=1)
    put_rows(week2)
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(sum(widths), 16, week_line("Week %s - %s" % (md(week2[0]["day"]), md(week2[-1]["day"])), week2), border=1, ln=1)
    pdf.ln(8)
    t = p["totals"]
    pdf.cell(0, 16, "Total Regular Hours:  %.2f" % t["regular"], ln=1)
    pdf.set_text_color(194, 90, 0)
    pdf.cell(0, 16, "Total Overtime Hours (after 8 hrs/day):  %.2f" % t["overtime"], ln=1)
    pdf.set_text_color(0, 0, 0)
    if t["other"]:
        pdf.cell(0, 16, "Total Other Paid Hours:  %.2f" % t["other"], ln=1)
    pdf.cell(0, 16, "TOTAL HOURS:  %.2f" % t["total"], ln=1)
    resp = Response(bytes(pdf.output()), mimetype="application/pdf")
    resp.headers["Content-Disposition"] = "attachment; filename=TimeCard_Zebra_%s.pdf" % start.isoformat()
    return resp


# ---- start -----------------------------------------------------------------------
init_db()
if os.environ.get("BACKUPS", "1") != "0":
    threading.Thread(target=backup_loop, daemon=True).start()

if __name__ == "__main__":
    print("Zebra portal on http://%s:%d  (assistant key: %s, email: %s)"
          % (HOST, PORT, "set" if API_KEY else "MISSING", "set" if SMTP_HOST else "not set"))
    if env_flag("FLASK_DEBUG"):
        # Debugger only on request: it allows running code from the browser.
        app.run(host=HOST, port=PORT, debug=True)
    else:
        try:
            from waitress import serve
            serve(app, host=HOST, port=PORT, threads=8)
        except ImportError:
            print("(waitress not installed - using the simple test server)")
            app.run(host=HOST, port=PORT)
