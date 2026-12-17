"""
AI Finance - Flask backend
Run:  pip install -r requirements.txt
      python app.py
Then open http://localhost:5000  (index.html must be in the same folder as app.py)

Optional: put ANTHROPIC_API_KEY in a .env file (see .env.example) to make the
AI Assistant use Claude. Without it, the assistant answers using built-in rules
over your own data.
"""
import json
import os
import random
import re
import secrets
import sqlite3
import statistics
import time
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from functools import wraps

from flask import Flask, g, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash
from finance_rules import is_unusual_amount

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

try:  # optional: load settings (e.g. ANTHROPIC_API_KEY) from a .env file
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE_DIR, ".env"))
except ImportError:
    pass

DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "finance.db"))
TOKEN_DAYS = 30
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CATS = ["Food", "Transport", "Shopping", "Bills", "Entertainment", "Others", "Salary"]

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024  # reject request bodies over 1 MB


def utcnow():
    """Naive UTC timestamp (datetime.utcnow() is deprecated in Python 3.12+)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------- DB
def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=15)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_):
    conn = g.pop("db", None)
    if conn:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
  email TEXT NOT NULL UNIQUE, password TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
  token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transactions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  type TEXT NOT NULL, category TEXT NOT NULL, amount REAL NOT NULL,
  date TEXT NOT NULL, note TEXT DEFAULT '', flagged INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS budgets(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  category TEXT NOT NULL, limit_amt REAL NOT NULL, UNIQUE(user_id, category));
CREATE TABLE IF NOT EXISTS investments(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL, type TEXT NOT NULL, invested REAL NOT NULL, current REAL NOT NULL);
CREATE TABLE IF NOT EXISTS goals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL, target REAL NOT NULL, saved REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS newsletter(email TEXT PRIMARY KEY);
CREATE INDEX IF NOT EXISTS idx_tx_user_date ON transactions(user_id, date);
"""


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")  # better behaviour with several users at once
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()


# ------------------------------------------------------------------ helpers
class ApiError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.msg, self.code = msg, code


@app.errorhandler(ApiError)
def handle_api_error(e):
    return jsonify(error=e.msg), e.code


@app.errorhandler(HTTPException)
def handle_http_error(e):
    # 404 / 405 / 413 ... -> JSON for the API so the frontend can always read the message
    if request.path.startswith("/api/"):
        return jsonify(error=e.description or e.name), e.code
    return e.description or e.name, e.code


@app.errorhandler(Exception)
def server_error(e):
    app.logger.exception("Unhandled error: %s", e)
    return jsonify(error="Server error"), 500


def body():
    return request.get_json(silent=True) or {}


def num(v, field, minimum=None, required=True):
    if v in (None, ""):
        if required:
            raise ApiError(f"{field} is required")
        return 0.0
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise ApiError(f"{field} must be a number")
    if n != n or n in (float("inf"), float("-inf")):
        raise ApiError(f"{field} must be a number")
    if minimum is not None and n < minimum:
        raise ApiError(f"{field} must be at least {minimum}")
    return n


def text(v, field, maxlen=100, required=True):
    v = (v or "").strip() if isinstance(v, str) else ""
    if required and not v:
        raise ApiError(f"{field} is required")
    return v[:maxlen]


def auth_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        header = request.headers.get("Authorization", "")
        token = header[7:] if header.startswith("Bearer ") else ""
        row = db().execute("SELECT user_id, created FROM sessions WHERE token=?", (token,)).fetchone()
        if not row or datetime.fromisoformat(row["created"]) < utcnow() - timedelta(days=TOKEN_DAYS):
            raise ApiError("Please log in again", 401)
        g.uid = row["user_id"]
        return fn(*a, **kw)
    return wrapper


def new_session(uid):
    token = secrets.token_urlsafe(32)
    # drop expired sessions so the table doesn't grow forever
    db().execute("DELETE FROM sessions WHERE created < ?",
                 ((utcnow() - timedelta(days=TOKEN_DAYS)).isoformat(),))
    db().execute("INSERT INTO sessions(token,user_id,created) VALUES(?,?,?)",
                 (token, uid, utcnow().isoformat()))
    db().commit()
    return token


def ym(d):  # "2026-11-23" -> "2026-11"
    return d[:7]


def shift_month(year, month, delta):
    idx = year * 12 + (month - 1) + delta
    return idx // 12, idx % 12 + 1


def pct_change(cur, prev):
    if prev == 0:
        return 100.0 if cur > 0 else 0.0
    return round((cur - prev) / abs(prev) * 100, 1)


def inr(n):
    s = f"{int(round(abs(n))):,}"
    # Indian digit grouping
    digits = s.replace(",", "")
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts + [tail])
    return ("-" if n < 0 else "") + "₹" + s


def is_unusual(uid, category, amount, exclude_id=None):
    """Flag an expense that is far above this user's normal spend in the category."""
    rows = db().execute(
        "SELECT id, amount FROM transactions WHERE user_id=? AND type='expense' AND category=?",
        (uid, category)).fetchall()
    prior = [r["amount"] for r in rows if r["id"] != exclude_id]
    return is_unusual_amount(amount, prior)


_attempts = {}  # (ip, email) -> [timestamps]; simple in-memory brute-force guard


def throttle(email, limit=8, window=300):
    key = (request.remote_addr, email)
    now = time.time()
    hits = [t for t in _attempts.get(key, []) if now - t < window]
    if len(hits) >= limit:
        _attempts[key] = hits
        raise ApiError("Too many attempts. Please wait a few minutes and try again.", 429)
    hits.append(now)
    _attempts[key] = hits
    if len(_attempts) > 5000:  # keep memory bounded
        _attempts.clear()


def clear_attempts(email):
    _attempts.pop((request.remote_addr, email), None)


# --------------------------------------------------------------------- pages
@app.get("/api/health")
def health():
    return jsonify(ok=True, ai=bool(os.environ.get("ANTHROPIC_API_KEY")))


@app.get("/")
def index():
    for name in ("index.html", "index__.html"):
        if os.path.exists(os.path.join(BASE_DIR, name)):
            return send_from_directory(BASE_DIR, name)
    return "Place index.html next to app.py", 404


# ---------------------------------------------------------------------- auth
@app.post("/api/auth/register")
def register():
    d = body()
    name = text(d.get("name"), "Name")
    email = text(d.get("email"), "Email", 150).lower()
    password = d.get("password") or ""
    if not EMAIL_RE.match(email):
        raise ApiError("Enter a valid email")
    if len(password) < 6:
        raise ApiError("Password must be at least 6 characters")
    if db().execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
        raise ApiError("Email already registered", 409)
    cur = db().execute("INSERT INTO users(name,email,password) VALUES(?,?,?)",
                       (name, email, generate_password_hash(password)))
    db().commit()
    return jsonify(token=new_session(cur.lastrowid), name=name)


@app.post("/api/auth/login")
def login():
    d = body()
    email = text(d.get("email"), "Email", 150).lower()
    throttle(email)
    row = db().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not row or not check_password_hash(row["password"], d.get("password") or ""):
        raise ApiError("Invalid email or password", 401)
    clear_attempts(email)
    return jsonify(token=new_session(row["id"]), name=row["name"])


@app.post("/api/auth/logout")
def logout():
    header = request.headers.get("Authorization", "")
    token = header[7:] if header.startswith("Bearer ") else ""
    if token:
        db().execute("DELETE FROM sessions WHERE token=?", (token,))
        db().commit()
    return jsonify(ok=True)


@app.post("/api/newsletter")
def newsletter():
    email = text(body().get("email"), "Email", 150).lower()
    if not EMAIL_RE.match(email):
        raise ApiError("Enter a valid email")
    db().execute("INSERT OR IGNORE INTO newsletter(email) VALUES(?)", (email,))
    db().commit()
    return jsonify(ok=True)


# -------------------------------------------------------------- transactions
def tx_json(r):
    return {"id": r["id"], "type": r["type"], "category": r["category"], "amount": r["amount"],
            "date": r["date"], "note": r["note"], "flagged": bool(r["flagged"])}


@app.get("/api/transactions")
@auth_required
def list_transactions():
    rows = db().execute("SELECT * FROM transactions WHERE user_id=? ORDER BY date DESC, id DESC LIMIT 500",
                        (g.uid,)).fetchall()
    return jsonify([tx_json(r) for r in rows])


@app.post("/api/transactions")
@auth_required
def add_transaction():
    d = body()
    ttype = d.get("type")
    if ttype not in ("income", "expense"):
        raise ApiError("Type must be income or expense")
    category = text(d.get("category"), "Category", 40)
    if category not in CATS:
        raise ApiError("Invalid category")
    amount = num(d.get("amount"), "Amount", 0.01)
    day = d.get("date") or date.today().isoformat()
    try:
        day = date.fromisoformat(str(day)[:10]).isoformat()
    except ValueError:
        raise ApiError("Invalid date")
    note = text(d.get("note"), "Note", 200, required=False)
    flagged = ttype == "expense" and is_unusual(g.uid, category, amount)
    cur = db().execute(
        "INSERT INTO transactions(user_id,type,category,amount,date,note,flagged) VALUES(?,?,?,?,?,?,?)",
        (g.uid, ttype, category, amount, day, note, int(flagged)))
    db().commit()
    return jsonify(id=cur.lastrowid, flagged=flagged), 201


@app.delete("/api/transactions/<int:tid>")
@auth_required
def delete_transaction(tid):
    db().execute("DELETE FROM transactions WHERE id=? AND user_id=?", (tid, g.uid))
    db().commit()
    return jsonify(ok=True)


# ------------------------------------------------------------------- budgets
def budgets_data(uid):
    month = date.today().isoformat()[:7]
    spent = {r["category"]: r["s"] for r in db().execute(
        "SELECT category, SUM(amount) s FROM transactions "
        "WHERE user_id=? AND type='expense' AND substr(date,1,7)=? GROUP BY category", (uid, month))}
    out = []
    for r in db().execute("SELECT * FROM budgets WHERE user_id=? ORDER BY id", (uid,)):
        s = spent.get(r["category"], 0)
        out.append({"id": r["id"], "category": r["category"], "limit": r["limit_amt"], "spent": s,
                    "pct": round(s / r["limit_amt"] * 100) if r["limit_amt"] else 0})
    return out


@app.get("/api/budgets")
@auth_required
def list_budgets():
    return jsonify(budgets_data(g.uid))


@app.post("/api/budgets")
@auth_required
def save_budget():
    d = body()
    category = text(d.get("category"), "Category", 40)
    if category not in CATS[:6]:
        raise ApiError("Invalid category")
    limit = num(d.get("limit"), "Limit", 1)
    db().execute(
        "INSERT INTO budgets(user_id,category,limit_amt) VALUES(?,?,?) "
        "ON CONFLICT(user_id,category) DO UPDATE SET limit_amt=excluded.limit_amt",
        (g.uid, category, limit))
    db().commit()
    return jsonify(ok=True), 201


@app.delete("/api/budgets/<int:bid>")
@auth_required
def delete_budget(bid):
    db().execute("DELETE FROM budgets WHERE id=? AND user_id=?", (bid, g.uid))
    db().commit()
    return jsonify(ok=True)


# --------------------------------------------------------------- investments
@app.get("/api/investments")
@auth_required
def list_investments():
    rows = db().execute("SELECT * FROM investments WHERE user_id=? ORDER BY id", (g.uid,)).fetchall()
    return jsonify([dict(id=r["id"], name=r["name"], type=r["type"],
                         invested=r["invested"], current=r["current"]) for r in rows])


@app.post("/api/investments")
@auth_required
def add_investment():
    d = body()
    name = text(d.get("name"), "Name", 80)
    itype = text(d.get("type"), "Type", 30)
    invested = num(d.get("invested"), "Invested", 1)
    current = num(d.get("current"), "Current value", 0)
    db().execute("INSERT INTO investments(user_id,name,type,invested,current) VALUES(?,?,?,?,?)",
                 (g.uid, name, itype, invested, current))
    db().commit()
    return jsonify(ok=True), 201


@app.delete("/api/investments/<int:iid>")
@auth_required
def delete_investment(iid):
    db().execute("DELETE FROM investments WHERE id=? AND user_id=?", (iid, g.uid))
    db().commit()
    return jsonify(ok=True)


# --------------------------------------------------------------------- goals
@app.get("/api/goals")
@auth_required
def list_goals():
    rows = db().execute("SELECT * FROM goals WHERE user_id=? ORDER BY id", (g.uid,)).fetchall()
    return jsonify([dict(id=r["id"], name=r["name"], target=r["target"], saved=r["saved"]) for r in rows])


@app.post("/api/goals")
@auth_required
def add_goal():
    d = body()
    name = text(d.get("name"), "Goal name", 80)
    target = num(d.get("target"), "Target", 1)
    saved = num(d.get("saved"), "Saved", 0, required=False)
    db().execute("INSERT INTO goals(user_id,name,target,saved) VALUES(?,?,?,?)",
                 (g.uid, name, target, saved))
    db().commit()
    return jsonify(ok=True), 201


@app.patch("/api/goals/<int:gid>/add")
@auth_required
def fund_goal(gid):
    amount = num(body().get("amount"), "Amount", 0.01)
    cur = db().execute("UPDATE goals SET saved = saved + ? WHERE id=? AND user_id=?", (amount, gid, g.uid))
    db().commit()
    if cur.rowcount == 0:
        raise ApiError("Goal not found", 404)
    return jsonify(ok=True)


@app.delete("/api/goals/<int:gid>")
@auth_required
def delete_goal(gid):
    db().execute("DELETE FROM goals WHERE id=? AND user_id=?", (gid, g.uid))
    db().commit()
    return jsonify(ok=True)


# ----------------------------------------------------------------- dashboard
def dashboard_data(uid):
    rows = db().execute("SELECT type, category, amount, date, flagged FROM transactions WHERE user_id=?",
                        (uid,)).fetchall()
    today = date.today()
    cur_key = f"{today.year}-{today.month:02d}"
    py, pm = shift_month(today.year, today.month, -1)
    prev_key = f"{py}-{pm:02d}"

    per_month = {}
    for r in rows:
        m = per_month.setdefault(ym(r["date"]), {"income": 0.0, "expense": 0.0})
        m[r["type"]] += r["amount"]

    cur = per_month.get(cur_key, {"income": 0.0, "expense": 0.0})
    prev = per_month.get(prev_key, {"income": 0.0, "expense": 0.0})
    total_income = sum(r["amount"] for r in rows if r["type"] == "income")
    total_expense = sum(r["amount"] for r in rows if r["type"] == "expense")
    balance = total_income - total_expense
    savings = cur["income"] - cur["expense"]
    prev_savings = prev["income"] - prev["expense"]
    prev_balance = balance - savings

    # category split (this month, or all time if nothing yet this month)
    cats = {}
    for r in rows:
        if r["type"] == "expense" and ym(r["date"]) == cur_key:
            cats[r["category"]] = cats.get(r["category"], 0) + r["amount"]
    if not cats:
        for r in rows:
            if r["type"] == "expense":
                cats[r["category"]] = cats.get(r["category"], 0) + r["amount"]
    cats = dict(sorted(cats.items(), key=lambda kv: -kv[1]))

    months = []
    for i in range(5, -1, -1):
        y, m = shift_month(today.year, today.month, -i)
        key = f"{y}-{m:02d}"
        v = per_month.get(key, {"income": 0.0, "expense": 0.0})
        months.append({"label": date(y, m, 1).strftime("%b"), "month": date(y, m, 1).strftime("%B %Y"),
                       "income": v["income"], "expense": v["expense"]})

    data = {
        "hasData": bool(rows),
        "balance": balance, "income": cur["income"], "expenses": cur["expense"], "savings": savings,
        "change": {
            "balance": pct_change(balance, prev_balance),
            "income": pct_change(cur["income"], prev["income"]),
            "expenses": pct_change(cur["expense"], prev["expense"]),
            "savings": pct_change(savings, prev_savings),
        },
        "cats": cats, "months": months,
    }
    data["insights"] = make_insights(uid, data, rows, cur_key)
    return data


def make_insights(uid, d, rows, cur_key):
    if not rows:
        return ["Add a few transactions to start getting personalised insights."]
    tips = []
    if d["cats"]:
        top, amt = next(iter(d["cats"].items()))
        total = sum(d["cats"].values()) or 1
        tips.append(f"{top} is your biggest expense at {inr(amt)} ({round(amt / total * 100)}% of spending).")
    if d["income"] > 0:
        rate = d["savings"] / d["income"] * 100
        if rate >= 20:
            tips.append(f"Great job! You're saving {rate:.0f}% of your income this month.")
        elif rate >= 0:
            tips.append(f"You're saving {rate:.0f}% of your income. Aim for at least 20%.")
        else:
            tips.append(f"You've spent {inr(-d['savings'])} more than you earned this month.")
    ch = d["change"]["expenses"]
    if ch >= 15:
        tips.append(f"Spending is up {ch}% versus last month — review your recent purchases.")
    elif ch <= -10:
        tips.append(f"Nice! Spending is down {abs(ch)}% versus last month.")
    for b in budgets_data(uid):
        if b["pct"] >= 100:
            tips.append(f"You've exceeded your {b['category']} budget ({inr(b['spent'])} of {inr(b['limit'])}).")
        elif b["pct"] >= 80:
            tips.append(f"You've used {b['pct']}% of your {b['category']} budget.")
    flagged = sum(1 for r in rows if r["flagged"] and ym(r["date"]) == cur_key)
    if flagged:
        tips.append(f"{flagged} unusual transaction(s) this month were flagged — please verify them.")
    return tips[:6] or ["Your finances look healthy. Keep it up!"]


@app.get("/api/dashboard")
@auth_required
def dashboard():
    return jsonify(dashboard_data(g.uid))


# ---------------------------------------------------------------- sample data
@app.post("/api/seed")
@auth_required
def seed():
    uid = g.uid
    if db().execute("SELECT 1 FROM transactions WHERE user_id=? LIMIT 1", (uid,)).fetchone():
        raise ApiError("Sample data can only be loaded into an empty account")
    rnd = random.Random(42)
    today = date.today()
    plan = [  # category, note, (min, max), how many per month
        ("Food", "Groceries", (400, 1800), 6), ("Food", "Restaurant", (250, 1200), 3),
        ("Transport", "Cab / fuel", (80, 700), 6), ("Shopping", "Clothes & gadgets", (800, 4500), 2),
        ("Bills", "Rent", (15000, 15000), 1), ("Bills", "Electricity & internet", (1200, 2400), 2),
        ("Entertainment", "Movies & subscriptions", (200, 900), 3), ("Others", "Miscellaneous", (100, 1000), 2),
    ]
    inserts = []
    for i in range(5, -1, -1):
        y, m = shift_month(today.year, today.month, -i)
        last_day = today.day if i == 0 else monthrange(y, m)[1]
        inserts.append(("income", "Salary", 80000.0, date(y, m, 1).isoformat(), "Monthly salary"))
        for cat, note, (lo, hi), n in plan:
            for _ in range(n):
                dd = rnd.randint(1, last_day)
                inserts.append(("expense", cat, float(rnd.randint(lo, hi)), date(y, m, dd).isoformat(), note))
    # one deliberately unusual purchase this month
    inserts.append(("expense", "Shopping", 32000.0, today.isoformat(), "Laptop accessories"))

    inserts.sort(key=lambda t: t[3])
    seen = {}  # flag outliers using only earlier data, in date order
    for ttype, cat, amt, dt, note in inserts:
        flagged = 0
        if ttype == "expense":
            prior = seen.setdefault(cat, [])
            if len(prior) >= 3:
                mean, sd = statistics.mean(prior), statistics.pstdev(prior)
                flagged = int(amt > max(mean * 3, mean + 3 * sd))
            prior.append(amt)
        db().execute(
            "INSERT INTO transactions(user_id,type,category,amount,date,note,flagged) VALUES(?,?,?,?,?,?,?)",
            (uid, ttype, cat, amt, dt, note, flagged))

    for cat, lim in (("Food", 9000), ("Transport", 3000), ("Shopping", 6000), ("Entertainment", 2500)):
        db().execute("INSERT OR REPLACE INTO budgets(user_id,category,limit_amt) VALUES(?,?,?)", (uid, cat, lim))
    for name, typ, inv, cur in (("Nifty 50 Index Fund", "Mutual Fund", 50000, 56500),
                                ("Reliance Industries", "Stock", 30000, 33200),
                                ("Bitcoin", "Crypto", 15000, 12800)):
        db().execute("INSERT INTO investments(user_id,name,type,invested,current) VALUES(?,?,?,?,?)",
                     (uid, name, typ, inv, cur))
    for name, target, saved in (("Emergency Fund", 200000, 85000), ("Goa Trip", 40000, 12000),
                                ("New Laptop", 90000, 30000)):
        db().execute("INSERT INTO goals(user_id,name,target,saved) VALUES(?,?,?,?)", (uid, name, target, saved))
    db().commit()
    return jsonify(ok=True), 201


# ------------------------------------------------------------------ assistant
def rule_based_reply(uid, message):
    q = message.lower()
    d = dashboard_data(uid)
    if not d["hasData"]:
        return "I don't have any data yet. Add some transactions (or load sample data from Settings) and ask me again!"

    cats = d["cats"]
    total_spend = sum(cats.values())
    budgets = budgets_data(uid)

    # spending in a specific category
    for c in CATS:
        if c.lower() in q and any(w in q for w in ("spend", "spent", "how much", "on")):
            amt = cats.get(c, 0)
            return f"You've spent {inr(amt)} on {c} this month."

    if any(w in q for w in ("overspend", "too much", "cut", "reduce", "where")):
        if not cats:
            return "No spending recorded yet."
        top, amt = next(iter(cats.items()))
        over = [b for b in budgets if b["pct"] >= 100]
        msg = f"Your biggest category is {top} at {inr(amt)} ({round(amt / (total_spend or 1) * 100)}% of spending)."
        if over:
            msg += "\nOver budget: " + ", ".join(f"{b['category']} ({b['pct']}%)" for b in over) + "."
        else:
            msg += "\nYou're within all your budgets."
        return msg

    if any(w in q for w in ("save", "saving", "savings")):
        rate = d["savings"] / d["income"] * 100 if d["income"] else 0
        return (f"This month you earned {inr(d['income'])} and spent {inr(d['expenses'])}, "
                f"so you saved {inr(d['savings'])} ({rate:.0f}% of income).")

    if "budget" in q:
        if not budgets:
            return "You haven't set any budgets yet. Create one from the Budget tab."
        return "Budget status:\n" + "\n".join(
            f"• {b['category']}: {inr(b['spent'])} of {inr(b['limit'])} ({b['pct']}%)" for b in budgets)

    if "goal" in q:
        rows = db().execute("SELECT * FROM goals WHERE user_id=?", (uid,)).fetchall()
        if not rows:
            return "You have no goals yet. Add one from the Goals tab."
        return "Goal progress:\n" + "\n".join(
            f"• {r['name']}: {inr(r['saved'])} of {inr(r['target'])} ({min(100, round(r['saved'] / r['target'] * 100))}%)"
            for r in rows)

    if any(w in q for w in ("invest", "portfolio", "stock", "return")):
        rows = db().execute("SELECT invested, current FROM investments WHERE user_id=?", (uid,)).fetchall()
        if not rows:
            return "No investments recorded yet."
        inv, cur = sum(r["invested"] for r in rows), sum(r["current"] for r in rows)
        return f"Your portfolio: {inr(inv)} invested, now worth {inr(cur)} ({(cur - inv) / inv * 100:+.1f}%)."

    if any(w in q for w in ("unusual", "fraud", "suspicious", "flag")):
        rows = db().execute("SELECT * FROM transactions WHERE user_id=? AND flagged=1 ORDER BY date DESC LIMIT 5",
                            (uid,)).fetchall()
        if not rows:
            return "No unusual transactions detected."
        return "Flagged transactions:\n" + "\n".join(
            f"• {r['date']} {r['category']} {inr(r['amount'])} {r['note'] or ''}" for r in rows)

    if any(w in q for w in ("balance", "income", "earn")):
        return (f"Total balance: {inr(d['balance'])}. This month — income {inr(d['income'])}, "
                f"expenses {inr(d['expenses'])}.")

    return ("Here's your snapshot:\n" + "\n".join("• " + t for t in d["insights"]) +
            "\n\nTry asking: \"Where am I overspending?\", \"How much did I save?\" or \"Show my goals\".")


def llm_reply(uid, message, history):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    try:
        import anthropic
    except ImportError:
        return None
    d = dashboard_data(uid)
    context = {
        "balance": d["balance"], "this_month": {"income": d["income"], "expenses": d["expenses"],
                                                "savings": d["savings"]},
        "change_vs_last_month_pct": d["change"], "spending_by_category": d["cats"],
        "last_6_months": d["months"], "budgets": budgets_data(uid),
        "insights": d["insights"],
    }
    system = ("You are the AI Finance Assistant inside a personal finance app. Answer briefly and concretely "
              "using only the user's data below. Amounts are in Indian rupees (₹). If data is missing, say so. "
              "You are not a licensed financial advisor.\n\nUSER DATA:\n" + json.dumps(context, ensure_ascii=False))
    msgs = []
    for m in history[-6:]:
        role, content = m.get("role"), (m.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] += "\n" + content
        else:
            msgs.append({"role": role, "content": content})
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    if msgs and msgs[-1]["role"] == "user":
        msgs[-1]["content"] += "\n" + message
    else:
        msgs.append({"role": "user", "content": message})
    try:
        client = anthropic.Anthropic(api_key=key)
        resp = client.messages.create(model=os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5"),
                                      max_tokens=600, system=system, messages=msgs)
        return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip() or None
    except Exception as e:
        app.logger.warning("Claude call failed, using built-in answers instead: %s", e)
        return None  # fall back to rules


@app.post("/api/assistant")
@auth_required
def assistant():
    d = body()
    message = text(d.get("message"), "Message", 500)
    history = d.get("history") if isinstance(d.get("history"), list) else []
    reply = llm_reply(g.uid, message, history) or rule_based_reply(g.uid, message)
    return jsonify(reply=reply)


# ----------------------------------------------------------------------- main
init_db()

if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")  # set HOST=0.0.0.0 to open it to other devices
    port = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("DEBUG") == "1"
    print(f"\n  AI Finance is running ->  http://localhost:{port}\n")
    if debug:
        app.run(host=host, port=port, debug=True)
    else:
        try:  # production-grade server if installed (works on Windows, Mac and Linux)
            from waitress import serve
            serve(app, host=host, port=port)
        except ImportError:
            app.run(host=host, port=port)
