"""FlowDesk - Intelligent Enterprise Workflow Management.

A small Flask + SQLite application where employees raise requests (leave,
purchases, IT support, access), and the system:

* scores each request and assigns a priority + SLA deadline automatically,
* routes it through the right approval chain (manager -> admin when needed),
* balances approver workload (same department first, then least loaded),
* keeps a full audit trail and shows live analytics to managers/admins.

Run:  python app.py        then open http://127.0.0.1:5000
"""
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta
from functools import wraps

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import intelligence

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
FMT = "%Y-%m-%d %H:%M:%S"

ROLES = ["employee", "manager", "admin"]
DEPARTMENTS = ["Engineering", "Sales", "HR", "Finance", "IT", "Operations"]
STATUSES = ["Pending", "Approved", "Rejected", "Cancelled"]
CATEGORIES = intelligence.CATEGORIES

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
app.config["DATABASE"] = os.environ.get(
    "WORKFLOW_DB", os.path.join(BASE_DIR, "workflow.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'employee',
    department TEXT NOT NULL DEFAULT 'Operations',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL,
    amount REAL NOT NULL DEFAULT 0,
    priority TEXT NOT NULL,
    score INTEGER NOT NULL,
    reasons TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'Pending',
    requester_id INTEGER NOT NULL REFERENCES users(id),
    route TEXT NOT NULL DEFAULT '',
    stage INTEGER NOT NULL DEFAULT 0,
    approver_id INTEGER REFERENCES users(id),
    due_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
    actor_id INTEGER REFERENCES users(id),
    action TEXT NOT NULL,
    comment TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_requests_status ON requests(status);
CREATE INDEX IF NOT EXISTS idx_requests_approver ON requests(approver_id);
CREATE INDEX IF NOT EXISTS idx_requests_requester ON requests(requester_id);
"""


# --------------------------------------------------------------------------
# Database helpers
# --------------------------------------------------------------------------
def now():
    return datetime.now()


def now_str():
    return now().strftime(FMT)


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    """Create tables and, on first run, load demo users and requests."""
    db = get_db()
    db.executescript(SCHEMA)
    if db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        seed_demo(db)
    db.commit()


def seed_demo(db):
    people = [
        ("Alice Admin", "admin@example.com", "admin123", "admin", "IT"),
        ("Mark Manager", "manager.eng@example.com", "manager123", "manager", "Engineering"),
        ("Maya Manager", "manager.sales@example.com", "manager123", "manager", "Sales"),
        ("Eve Engineer", "employee1@example.com", "employee123", "employee", "Engineering"),
        ("Sam Sales", "employee2@example.com", "employee123", "employee", "Sales"),
    ]
    for name, email, pw, role, dept in people:
        db.execute(
            "INSERT INTO users (name, email, password_hash, role, department, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (name, email, generate_password_hash(pw), role, dept, now_str()))
    db.commit()

    def user(email):
        return db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()

    eve, sam = user("employee1@example.com"), user("employee2@example.com")
    create_request(db, eve, "Annual leave 20-24 Jan", "Family trip, flights booked.", "Leave", 0)
    create_request(db, eve, "Production server down - need access", "Urgent: API outage, I am blocked "
                   "and need elevated access immediately.", "Access", 0)
    create_request(db, sam, "New CRM licences for the team", "20 seats for the new client-facing "
                   "CRM rollout.", "Purchase", 120000)
    create_request(db, sam, "Replacement laptop", "Current laptop battery no longer holds charge.",
                   "IT Support", 65000)


# --------------------------------------------------------------------------
# Workflow engine
# --------------------------------------------------------------------------
def log(db, request_id, actor_id, action, comment=""):
    db.execute(
        "INSERT INTO history (request_id, actor_id, action, comment, created_at) VALUES (?,?,?,?,?)",
        (request_id, actor_id, action, comment, now_str()))


def pick_approver(db, role, department, exclude_id):
    """Choose the best approver: same department first, then least loaded."""
    rows = db.execute(
        """SELECT u.id, u.name, u.department,
                  (SELECT COUNT(*) FROM requests r
                    WHERE r.approver_id = u.id AND r.status = 'Pending') AS load
             FROM users u WHERE u.role = ? AND u.id != ?""",
        (role, exclude_id)).fetchall()
    if not rows:
        return None
    rows = sorted(rows, key=lambda r: (r["department"] != department, r["load"], r["id"]))
    return rows[0]


def create_request(db, requester, title, description, category, amount):
    score, priority, reasons = intelligence.analyze(title, description, category, amount)
    route = intelligence.build_route(requester["role"], amount, priority)
    created = now()
    due = created + timedelta(hours=intelligence.SLA_HOURS[priority])
    cur = db.execute(
        """INSERT INTO requests (title, description, category, amount, priority, score, reasons,
                                 status, requester_id, route, stage, due_at, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,'Pending',?,?,0,?,?,?)""",
        (title, description, category, amount, priority, score, "|".join(reasons),
         requester["id"], ",".join(route), due.strftime(FMT), created.strftime(FMT),
         created.strftime(FMT)))
    rid = cur.lastrowid
    log(db, rid, requester["id"], "submitted",
        f"Auto-priority {priority} (score {score}); SLA {intelligence.SLA_HOURS[priority]}h")

    if not route:
        close_request(db, rid, "Approved", None, "Auto-approved: no approval needed for this requester")
    else:
        assign_stage(db, rid, route[0], requester)
    db.commit()
    return rid


def assign_stage(db, rid, role, requester):
    approver = pick_approver(db, role, requester["department"], requester["id"])
    db.execute("UPDATE requests SET approver_id=?, updated_at=? WHERE id=?",
               (approver["id"] if approver else None, now_str(), rid))
    if approver:
        log(db, rid, None, "assigned", f"Routed to {role}: {approver['name']} "
            f"({approver['department']}, {approver['load']} pending)")
    else:
        log(db, rid, None, "assigned", f"No available {role}; any admin can action this request")


def close_request(db, rid, status, actor_id, comment):
    stamp = now_str()
    db.execute("UPDATE requests SET status=?, approver_id=NULL, updated_at=?, closed_at=? WHERE id=?",
               (status, stamp, stamp, rid))
    log(db, rid, actor_id, status.lower() if status != "Approved" else "approved", comment)


def advance(db, req, actor, comment):
    """Record an approval and move to the next stage, or finish."""
    route = [r for r in req["route"].split(",") if r]
    stage = req["stage"]
    log(db, req["id"], actor["id"], "stage approved",
        f"{route[stage].title()} approval" + (f": {comment}" if comment else ""))
    if stage + 1 < len(route):
        requester = db.execute("SELECT * FROM users WHERE id=?", (req["requester_id"],)).fetchone()
        db.execute("UPDATE requests SET stage=?, updated_at=? WHERE id=?",
                   (stage + 1, now_str(), req["id"]))
        assign_stage(db, req["id"], route[stage + 1], requester)
    else:
        close_request(db, req["id"], "Approved", actor["id"], "Final approval granted")


def can_view(user, req):
    return user["role"] in ("manager", "admin") or req["requester_id"] == user["id"]


def can_act(user, req):
    return (req["status"] == "Pending" and user["id"] != req["requester_id"]
            and (user["id"] == req["approver_id"] or user["role"] == "admin"))


def human_delta(delta):
    minutes = int(delta.total_seconds() // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h"
    return f"{hours // 24}d"


def decorate(row):
    """Turn a sqlite row into a dict with display helpers for templates."""
    d = dict(row)
    d["overdue"] = False
    d["due_text"] = ""
    if d["status"] == "Pending":
        delta = datetime.strptime(d["due_at"], FMT) - now()
        d["overdue"] = delta.total_seconds() < 0
        d["due_text"] = ("Overdue by " if d["overdue"] else "Due in ") + human_delta(abs(delta))
    d["reasons_list"] = [r for r in (d.get("reasons") or "").split("|") if r]
    d["route_list"] = [r for r in (d.get("route") or "").split(",") if r]
    return d


REQUEST_SELECT = """
    SELECT r.*, u.name AS requester_name, u.department AS requester_department,
           a.name AS approver_name
      FROM requests r
      JOIN users u ON u.id = r.requester_id
      LEFT JOIN users a ON a.id = r.approver_id
"""


def compute_stats(db):
    one = lambda sql: db.execute(sql).fetchone()[0]
    by = lambda col: {r[0]: r[1] for r in db.execute(
        f"SELECT {col}, COUNT(*) FROM requests GROUP BY {col}")}
    pending = db.execute("SELECT due_at FROM requests WHERE status='Pending'").fetchall()
    overdue = sum(1 for r in pending if datetime.strptime(r["due_at"], FMT) < now())
    closed = db.execute(
        "SELECT COUNT(*) FROM requests WHERE closed_at IS NOT NULL AND status IN ('Approved','Rejected')"
    ).fetchone()[0]
    met = db.execute(
        "SELECT COUNT(*) FROM requests WHERE closed_at IS NOT NULL AND closed_at <= due_at"
        " AND status IN ('Approved','Rejected')").fetchone()[0]
    avg_hours = db.execute(
        "SELECT AVG((julianday(closed_at) - julianday(created_at)) * 24) FROM requests"
        " WHERE closed_at IS NOT NULL AND status IN ('Approved','Rejected')").fetchone()[0]
    return {
        "total": one("SELECT COUNT(*) FROM requests"),
        "pending": len(pending),
        "overdue": overdue,
        "by_status": by("status"),
        "by_category": by("category"),
        "by_priority": by("priority"),
        "sla_met_pct": round(100 * met / closed) if closed else None,
        "avg_resolution_hours": round(avg_hours, 1) if avg_hours is not None else None,
    }


# --------------------------------------------------------------------------
# Auth, CSRF and request hooks
# --------------------------------------------------------------------------
def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(16)
    return session["csrf_token"]


@app.before_request
def load_user_and_check_csrf():
    uid = session.get("user_id")
    g.user = None
    if uid is not None:
        g.user = get_db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if g.user is None:
            session.clear()
    if request.method == "POST":
        sent = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not expected or not secrets.compare_digest(sent, expected):
            abort(400, "Invalid or missing CSRF token. Reload the page and try again.")


@app.context_processor
def inject_globals():
    return {"user": g.get("user"), "csrf_token": csrf_token, "STATUSES": STATUSES,
            "CATEGORIES": CATEGORIES}


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def roles_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if g.user is None:
                return redirect(url_for("login"))
            if g.user["role"] not in roles:
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
def error_page(err):
    return render_template("error.html", err=err), err.code


# --------------------------------------------------------------------------
# Routes: auth
# --------------------------------------------------------------------------
@app.route("/")
def index():
    return redirect(url_for("dashboard" if g.user else "login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        row = get_db().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if row and check_password_hash(row["password_hash"], password):
            session.clear()
            session["user_id"] = row["id"]
            return redirect(url_for("dashboard"))
        flash("Invalid email or password.", "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/register", methods=["GET", "POST"])
def register():
    form = {}
    if request.method == "POST":
        form = {k: request.form.get(k, "").strip() for k in ("name", "email", "department")}
        form["email"] = form["email"].lower()
        password = request.form.get("password", "")
        errors = []
        if len(form["name"]) < 2:
            errors.append("Please enter your name.")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", form["email"]):
            errors.append("Please enter a valid email address.")
        if len(password) < 6:
            errors.append("Password must be at least 6 characters.")
        if form["department"] not in DEPARTMENTS:
            errors.append("Please choose a department.")
        db = get_db()
        if not errors and db.execute("SELECT 1 FROM users WHERE email=?", (form["email"],)).fetchone():
            errors.append("An account with that email already exists.")
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            db.execute(
                "INSERT INTO users (name, email, password_hash, role, department, created_at)"
                " VALUES (?,?,?,'employee',?,?)",
                (form["name"], form["email"], generate_password_hash(password),
                 form["department"], now_str()))
            db.commit()
            flash("Account created. You can sign in now.", "success")
            return redirect(url_for("login"))
    return render_template("register.html", departments=DEPARTMENTS, form=form)


# --------------------------------------------------------------------------
# Routes: dashboard and requests
# --------------------------------------------------------------------------
@app.route("/dashboard")
@login_required
def dashboard():
    db, me = get_db(), g.user
    mine = [decorate(r) for r in db.execute(
        REQUEST_SELECT + " WHERE r.requester_id=? ORDER BY r.created_at DESC LIMIT 10", (me["id"],))]
    counts = {s: db.execute("SELECT COUNT(*) FROM requests WHERE requester_id=? AND status=?",
                            (me["id"], s)).fetchone()[0] for s in STATUSES}
    queue, stats = [], None
    if me["role"] in ("manager", "admin"):
        if me["role"] == "admin":
            where, params = "r.status='Pending' AND r.requester_id != ?", (me["id"],)
        else:
            where, params = "r.status='Pending' AND r.approver_id = ?", (me["id"],)
        queue = [decorate(r) for r in db.execute(
            REQUEST_SELECT + f" WHERE {where} ORDER BY r.score DESC, r.due_at ASC", params)]
        stats = compute_stats(db)
    return render_template("dashboard.html", mine=mine, counts=counts, queue=queue, stats=stats)


@app.route("/requests")
@login_required
def requests_list():
    db, me = get_db(), g.user
    clauses, params = [], []
    if me["role"] == "employee":
        clauses.append("r.requester_id = ?")
        params.append(me["id"])
    status = request.args.get("status", "")
    category = request.args.get("category", "")
    q = request.args.get("q", "").strip()
    if status in STATUSES:
        clauses.append("r.status = ?")
        params.append(status)
    if category in CATEGORIES:
        clauses.append("r.category = ?")
        params.append(category)
    if q:
        clauses.append("(r.title LIKE ? OR r.description LIKE ?)")
        params += [f"%{q}%", f"%{q}%"]
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = [decorate(r) for r in db.execute(
        REQUEST_SELECT + where +
        " ORDER BY CASE r.status WHEN 'Pending' THEN 0 ELSE 1 END, r.score DESC, r.created_at DESC"
        " LIMIT 200", params)]
    return render_template("requests.html", rows=rows,
                           filters={"status": status, "category": category, "q": q})


@app.route("/requests/new", methods=["GET", "POST"])
@login_required
def new_request():
    form = {}
    if request.method == "POST":
        form = {k: request.form.get(k, "").strip() for k in ("title", "description", "category", "amount")}
        errors = []
        if len(form["title"]) < 3:
            errors.append("Title must be at least 3 characters.")
        if form["category"] not in CATEGORIES:
            errors.append("Please choose a category.")
        try:
            amount = float(form["amount"] or 0)
            if amount < 0 or amount > 1e9:
                raise ValueError
        except ValueError:
            amount = 0
            errors.append("Amount must be a number between 0 and 1,000,000,000.")
        if len(form["title"]) > 150 or len(form["description"]) > 2000:
            errors.append("Title (150) or description (2000) is too long.")
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            rid = create_request(get_db(), g.user, form["title"], form["description"],
                                 form["category"], amount)
            flash("Request submitted and routed automatically.", "success")
            return redirect(url_for("request_detail", rid=rid))
    return render_template("new_request.html", form=form)


@app.route("/api/analyze")
@login_required
def api_analyze():
    """Live preview used by the new-request form."""
    try:
        amount = max(0.0, float(request.args.get("amount") or 0))
    except ValueError:
        amount = 0.0
    category = request.args.get("category", "Other")
    score, priority, reasons = intelligence.analyze(
        request.args.get("title", ""), request.args.get("description", ""), category, amount)
    route = intelligence.build_route(g.user["role"], amount, priority)
    return jsonify(score=score, priority=priority, reasons=reasons, route=route,
                   sla_hours=intelligence.SLA_HOURS[priority])


@app.route("/requests/<int:rid>")
@login_required
def request_detail(rid):
    db = get_db()
    row = db.execute(REQUEST_SELECT + " WHERE r.id=?", (rid,)).fetchone()
    if row is None:
        abort(404)
    if not can_view(g.user, row):
        abort(403)
    history = db.execute(
        """SELECT h.*, u.name AS actor_name FROM history h
             LEFT JOIN users u ON u.id = h.actor_id
            WHERE h.request_id=? ORDER BY h.id""", (rid,)).fetchall()
    return render_template(
        "request_detail.html", r=decorate(row), history=history,
        can_act=can_act(g.user, row),
        can_cancel=row["status"] == "Pending" and row["requester_id"] == g.user["id"])


@app.route("/requests/<int:rid>/action", methods=["POST"])
@login_required
def request_action(rid):
    db, me = get_db(), g.user
    req = db.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
    if req is None:
        abort(404)
    if not can_view(me, req):
        abort(403)
    action = request.form.get("action", "")
    comment = request.form.get("comment", "").strip()[:1000]

    if action == "comment":
        if not comment:
            flash("Comment cannot be empty.", "error")
        else:
            log(db, rid, me["id"], "comment", comment)
            db.commit()
    elif action in ("approve", "reject"):
        if not can_act(me, req):
            abort(403)
        if action == "reject":
            if not comment:
                flash("Please give a reason when rejecting a request.", "error")
                return redirect(url_for("request_detail", rid=rid))
            close_request(db, rid, "Rejected", me["id"], comment)
            flash("Request rejected.", "success")
        else:
            advance(db, req, me, comment)
            flash("Request approved.", "success")
        db.commit()
    elif action == "cancel":
        if not (req["status"] == "Pending" and req["requester_id"] == me["id"]):
            abort(403)
        close_request(db, rid, "Cancelled", me["id"], comment or "Cancelled by requester")
        db.commit()
        flash("Request cancelled.", "success")
    else:
        abort(400)
    return redirect(url_for("request_detail", rid=rid))


# --------------------------------------------------------------------------
# Routes: admin
# --------------------------------------------------------------------------
@app.route("/admin/users", methods=["GET", "POST"])
@roles_required("admin")
def admin_users():
    db = get_db()
    if request.method == "POST":
        uid = request.form.get("user_id", type=int)
        role = request.form.get("role", "")
        dept = request.form.get("department", "")
        target = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if target is None or role not in ROLES or dept not in DEPARTMENTS:
            abort(400)
        if target["id"] == g.user["id"] and role != "admin":
            flash("You cannot remove your own admin role.", "error")
        else:
            db.execute("UPDATE users SET role=?, department=? WHERE id=?", (role, dept, uid))
            db.commit()
            flash(f"Updated {target['name']}.", "success")
        return redirect(url_for("admin_users"))
    users = db.execute(
        """SELECT u.*, (SELECT COUNT(*) FROM requests r
                         WHERE r.approver_id = u.id AND r.status='Pending') AS load
             FROM users u ORDER BY u.role, u.name""").fetchall()
    return render_template("admin_users.html", users=users, roles=ROLES, departments=DEPARTMENTS)


@app.route("/api/stats")
@roles_required("manager", "admin")
def api_stats():
    return jsonify(compute_stats(get_db()))


with app.app_context():
    init_db()

if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
