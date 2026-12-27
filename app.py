# -*- coding: utf-8 -*-
"""Dream Academy Manager, Flask app.

Runs locally on the laptop; coaches reach it from anywhere through a
Cloudflare quick tunnel (started automatically if cloudflared.exe is present).
"""
import io
import json
import os
import re
import secrets
import subprocess
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from functools import wraps

from flask import (Flask, abort, jsonify, redirect, render_template, request,
                   send_file, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import database as db
import excel_io
import assistant as ai
import push
from i18n import translate

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
EXPORTS_DIR = os.path.join(BASE_DIR, "exports")

# On Linux hosts (e.g. PythonAnywhere) pin the clock to Jordan time so
# "today" and training-day defaults match the academy, not UTC.
if os.name != "nt":
    os.environ["TZ"] = "<+03>-3"   # Jordan is UTC+3 all year; needs no tz database and beats a preset TZ
    import time as _time
    if hasattr(_time, "tzset"):
        _time.tzset()

app = Flask(__name__)


def _secret_key():
    """Random key that signs logins, created once per machine and never committed."""
    path = os.path.join(BASE_DIR, "secret.key")
    if not os.path.exists(path):
        tmp = f"{path}.{secrets.token_hex(4)}"
        with open(tmp, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    with open(path) as f:
        return f.read().strip()


app.secret_key = _secret_key()
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.json.ensure_ascii = False

# bump this string whenever the UI changes so you can confirm a fresh load
BUILD = "v16.1 · 2026-12-28"
# changes whenever a stylesheet or font does, so phones can keep them for good
ASSET_V = int(max(e.stat().st_mtime for e in os.scandir(os.path.join(BASE_DIR, "static"))))


@app.after_request
def _no_cache(resp):
    """Never let the browser serve a stale page, this is why UI changes
    sometimes 'don't show up' after a deploy."""
    ct = resp.headers.get("Content-Type", "")
    if ct.startswith("text/html"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    elif request.path.startswith("/static/") and request.args.get("v"):
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


PUBLIC_URL = {"url": None}  # filled by the cloudflared thread
_last_backup_check = {"date": None}

DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
DAY_AR = {"Sunday": "الأحد", "Monday": "الاثنين", "Tuesday": "الثلاثاء", "Wednesday": "الأربعاء",
          "Thursday": "الخميس", "Friday": "الجمعة", "Saturday": "السبت"}


# ---------------- auth ----------------

def is_local_request():
    """True only for the laptop itself. Tunnel traffic arrives from 127.0.0.1 too,
    so anything with Cloudflare headers or a non-local Host is treated as remote."""
    if request.remote_addr not in ("127.0.0.1", "::1"):
        return False
    if request.headers.get("Cf-Connecting-Ip") or request.headers.get("Cf-Ray"):
        return False
    host = (request.host or "").split(":")[0]
    return host in ("127.0.0.1", "localhost", "::1")


def client_ip():
    """The visitor's address. PythonAnywhere and the tunnel sit in front of the app,
    so remote_addr alone would be the same for everyone."""
    if (request.host or "").split(":")[0].endswith(".pythonanywhere.com"):
        return request.headers.get("X-Real-IP") or request.remote_addr
    if request.remote_addr in ("127.0.0.1", "::1"):
        return request.headers.get("Cf-Connecting-Ip") or request.remote_addr
    return request.remote_addr


def current_role():
    if session.get("role") == "player":
        return "player"
    if is_local_request():
        return "admin"
    return session.get("role")


def require_role(*roles):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            role = current_role()
            if role is None:
                if request.path.startswith("/api/"):
                    return jsonify({"error": "auth"}), 401
                return redirect(url_for("login", next=request.path))
            if roles and role not in roles:
                if request.path.startswith("/api/"):
                    return jsonify({"error": "forbidden"}), 403
                return redirect(url_for("portal" if role == "player" else "attendance_page"))
            return fn(*a, **kw)
        return wrapper
    return deco


def _start_session(**values):
    session.clear()
    session.update(values)
    session.permanent = True


@app.route("/login", methods=["GET", "POST"])
def login():
    nxt = request.args.get("next") or ""
    if not re.match(r"/(?![/\\])[^\x00-\x20]*\Z", nxt):   # only pages of this app
        nxt = ""
    tab = "staff" if request.args.get("as") == "staff" or (nxt and not nxt.startswith("/portal")) else "player"
    error, username = None, ""
    if request.method == "POST":
        con = db.get_db()
        try:
            ip, lang = client_ip(), current_lang()
            if "pin" in request.form:
                tab, key = "staff", f"staff:{ip}"
                pin = db.norm_digits((request.form["pin"] or "").strip())
                st = db.get_settings()
                role = {str(st.get("coach_pin")): "coach", str(st.get("admin_pin")): "admin"}.get(pin)
                if db.login_blocked(con, key, 8):
                    error = translate(lang, "pt_locked")
                elif role:
                    db.login_ok(con, key)
                    _start_session(role=role)
                    return redirect((nxt or url_for("dashboard")) if role == "admin" else url_for("attendance_page"))
                else:
                    db.login_failed(con, key)
                    error = translate(lang, "wrong_pin")
            else:
                tab, username = "player", (request.form.get("username") or "").strip()[:60]
                name = db.norm_login(username)
                pw = db.norm_digits((request.form.get("password") or "").strip())[:200]
                key, ip_key = f"player:{name}:{ip}", f"players:{ip}"
                if db.login_blocked(con, key, 8) or db.login_blocked(con, ip_key, 200):
                    error = translate(lang, "pt_locked")
                else:
                    db.ensure_accounts(con)
                    p = con.execute("SELECT id, pw_hash, pw_stamp FROM players WHERE username=? "
                                    "AND status IN ('active','frozen')", (name,)).fetchone()
                    if p and (check_password_hash(p["pw_hash"], pw) if p["pw_hash"] else pw == db.DEFAULT_PASSWORD):
                        db.login_ok(con, key)
                        _start_session(role="player", player_id=p["id"],
                                       stamp=p["pw_stamp"] or db.set_password(con, p["id"], p["pw_hash"]))
                        return redirect(url_for("portal"))
                    db.login_failed(con, key, ip_key)
                    error = translate(lang, "pt_wrong")
        finally:
            con.close()
    return render_template("login.html", error=error, tab=tab, username=username, role=None)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login", **({"as": "staff"} if request.args.get("as") == "staff" else {})))


@app.before_request
def daily_backup_hook():
    db.start_request(reading=False)
    try:
        _daily_backup()
    finally:
        db.start_request(reading=request.method in ("GET", "HEAD") and not request.path.startswith("/static/"))


def _daily_backup():
    t = date.today().isoformat()
    if _last_backup_check["date"] != t:
        _last_backup_check["date"] = t
        db.backup_db()
        con = db.get_db()
        try:
            excel_io.weekly_auto_export(con, EXPORTS_DIR)
        finally:
            con.close()


def current_lang():
    lang = request.cookies.get("lang", "en")
    return lang if lang in ("en", "ar") else "en"


@app.route("/lang/<code>")
def set_lang(code):
    resp = redirect(request.referrer or url_for("home"))
    if code in ("en", "ar"):
        resp.set_cookie("lang", code, max_age=60 * 60 * 24 * 365)
    return resp


@app.context_processor
def inject_globals():
    lang = current_lang()
    return {
        "role": current_role(), "DAY_AR": DAY_AR, "lang": lang,
        "dir": "rtl" if lang == "ar" else "ltr",
        "t": lambda key, **kw: translate(lang, key, **kw),
        "wa_num": jordan_wa_number,
        "BUILD": BUILD, "ASSET_V": ASSET_V, "payers": payers, "session_form": session_form, "clock": clock, "today_iso": date.today().isoformat(),
        "logo_svg_uri": LOGO_SVG_URI,
    }


LOGO_SVG_URI = urllib.parse.quote(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="-10 -40 350 232">'
    '<path fill="#6EA3EE" d="M0 0H106C142 0 162 20 152 50L146 68H114L120 50C124 37 117 30 104 30H32V104H0Z"/>'
    '<path fill="#4A4B50" d="M0 128C0 124 3 122 7 122H110C127 122 137 116 145 102L203 5C205 2 208 0 212 0H238'
    'C242 0 245 2 247 5L330 152H296L225 26L177 110C160 140 140 152 108 152H7C3 152 0 150 0 146Z"/>'
    '<path fill="#4A4B50" d="M201 97H287L301 122H187Z"/></svg>')


# ---------------- helpers ----------------

def payers():
    """Players for the "Money received" form, with what each still owes."""
    con = db.get_db()
    rows = con.execute(
        "SELECT id, full_name, COALESCE((SELECT SUM(price) FROM subscriptions WHERE player_id=p.id),0) "
        "- COALESCE((SELECT SUM(amount) FROM payments WHERE player_id=p.id),0) AS owes "
        "FROM players p WHERE status IN ('active','frozen') ORDER BY full_name").fetchall()
    con.close()
    return rows


def _iso(v):
    """A clean YYYY-MM-DD string or None (guards date fields from the browser)."""
    try:
        return date.fromisoformat((v or "").strip()[:10]).isoformat()
    except (ValueError, AttributeError):
        return None


def _shift_month(d, delta):
    y = d.year + (d.month - 1 + delta) // 12
    m = (d.month - 1 + delta) % 12 + 1
    return date(y, m, 1)


def month_options(con=None, back=15, fwd=2):
    """Every recent month is selectable (not just months that already have data),
    plus any historical month that does have records."""
    base = date.today().replace(day=1)
    opts = {_shift_month(base, i).strftime("%Y-%m") for i in range(-back, fwd + 1)}
    if con is not None:
        for table in ("payments", "expenses"):
            try:
                for r in con.execute(f"SELECT DISTINCT substr(date,1,7) m FROM {table}").fetchall():
                    if r["m"]:
                        opts.add(r["m"])
            except Exception:
                pass
    return sorted(opts, reverse=True)


def jordan_wa_number(phone):
    """07XXXXXXXX -> 9627XXXXXXXX for wa.me links."""
    p = re.sub(r"\D", "", phone or "")
    if p.startswith("07") and len(p) == 10:
        return "962" + p[1:]
    if p.startswith("9627"):
        return p
    return p


def wa_link(phone, text):
    return f"https://wa.me/{jordan_wa_number(phone)}?text={urllib.parse.quote(text)}"


def render_template_msg(tpl, name, sessions_left=None, price=None):
    msg = tpl.replace("[الاسم]", name)
    if sessions_left is not None:
        msg = msg.replace("[X]", str(sessions_left))
    if price is not None:
        msg = msg.replace("[السعر]", str(price))
    return msg


def with_owed_wa(owed):
    """Attach a polite WhatsApp reminder link to every row of money_owed()."""
    for r in owed["rows"]:
        if r.get("phone"):
            msg = (f"مرحبا، ضايل على {r['name']} مبلغ {r['total']:g} دينار لأكاديمية Dream Academy. "
                   "بنقدّر تسديده بأقرب وقت، ويعطيكم العافية.")
            r["wa"] = wa_link(r["phone"], msg)
    return owed


def next_training_day(settings, from_date=None):
    """Today if it's a training day, else the next training day."""
    d = from_date or date.today()
    tdays = set(settings.get("training_days") or [])
    for i in range(8):
        cand = d + timedelta(days=i)
        if cand.strftime("%A") in tdays:
            return cand
    return d


def player_sub_info(con, player, settings=None):
    """Active-subscription summary dict for a player row."""
    settings = settings or db.get_settings()
    sub = db.get_active_subscription(con, player["id"], settings)
    if not sub:
        # is there a recent non-active sub? (for "needs renewal" context)
        last = con.execute(
            "SELECT * FROM subscriptions WHERE player_id=? ORDER BY start_date DESC LIMIT 1", (player["id"],)
        ).fetchone()
        return {"active": False, "around": False, "sub": dict(last) if last else None, "left": 0, "days_left": 0,
                "upcoming": False, "next_session": None, "needs_renewal": True}
    prog = db.sub_progress(con, sub, settings)
    upcoming = date.fromisoformat(sub["start_date"]) > date.today()
    return {"active": True, "around": bool(sub["flex"]) and len(prog["dates"]) < prog["total"],   # end date is a guess
            "sub": dict(sub), "left": prog["left"], "used": prog["used"],
            "days_left": prog["days_left"], "upcoming": upcoming,
            "next_session": next((d.isoformat() for d in prog["dates"] if d >= date.today()), None),
            "needs_renewal": not upcoming and (prog["left"] <= 2 or prog["days_left"] <= 5)}


# ---------------- pages ----------------

@app.route("/")
def home():
    role = current_role()
    if role is None:
        return redirect(url_for("login"))
    if role == "player":
        return redirect(url_for("portal"))
    if role == "coach":
        return redirect(url_for("attendance_page"))
    return redirect(url_for("dashboard"))


@app.route("/dashboard")
@require_role("admin")
def dashboard():
    con = db.get_db()
    st = db.get_settings()
    month = date.today().strftime("%Y-%m")
    today = date.today().isoformat()

    kpis = {
        "active_players": con.execute("SELECT COUNT(*) c FROM players WHERE status='active'").fetchone()["c"],
        "present_today": con.execute(
            "SELECT COUNT(*) c FROM attendance WHERE session_date=? AND status='present'", (today,)).fetchone()["c"],
        "attendance_rate": db.month_attendance_rate(con, month),
    }

    # renewal alerts
    alerts = []
    players = con.execute(
        "SELECT p.*, g.name_ar AS group_name FROM players p LEFT JOIN groups g ON g.id=p.group_id "
        "WHERE p.status='active' ORDER BY p.full_name").fetchall()
    for p in players:
        info = player_sub_info(con, p, st)
        if info["needs_renewal"]:
            left = info["left"] if info["active"] else 0
            msg = render_template_msg(st["template_renewal"], p["full_name"], left, st["monthly_price"])
            alerts.append({
                "player": dict(p), "left": left,
                "days_left": info["days_left"] if info["active"] else 0,
                "active": info["active"],
                "ended": info["sub"]["expiry_date"] if info["sub"] and not info["active"] else None,
                "total": (info["sub"] or {}).get("sessions_total") or st["sessions_per_month"],
                "wa": wa_link(p["guardian_phone"] or p["phone"], msg),
            })
    # ranked like a departures board: lapsed first, then fewest days left
    alerts.sort(key=lambda a: (a["active"], a["days_left"], a["left"]))

    # players a coach added, waiting for admin approval
    pending = con.execute(
        "SELECT p.id, p.full_name, p.guardian_phone, p.added_by, "
        + ("COALESCE(NULLIF(g.name_en,''), g.name_ar)" if current_lang() == "en" else "COALESCE(NULLIF(g.name_ar,''), g.name_en)")
        + " AS group_name FROM players p "
        "LEFT JOIN groups g ON g.id=p.group_id WHERE p.status='pending' ORDER BY p.id DESC").fetchall()

    # birthdays this month
    mm = date.today().strftime("%m")
    bdays = [dict(p) for p in players if p["birth_date"] and p["birth_date"][5:7] == mm]
    owed = with_owed_wa(db.money_owed(con, st))
    balance = db.cash_balance(con, st)
    projection = db.month_projection(con, st)
    frozen_count = con.execute("SELECT COUNT(*) c FROM players WHERE status='frozen'").fetchone()["c"]
    today_costs = db.session_costs_on(con, today)
    salaries_owed = db.salaries_unpaid(con)
    today_training = db.is_training_day(today, st)
    next_sessions = con.execute("SELECT * FROM sessions WHERE date>=? AND cancelled=0 AND time<>'' ORDER BY date, time LIMIT 2", (today,)).fetchall()
    con.close()
    return render_template("dashboard.html", next_sessions=next_sessions, day_word=day_word, kpis=kpis, alerts=alerts,
                           pending=pending, bdays=bdays,
                           owed=owed, balance=balance, projection=projection,
                           frozen_count=frozen_count, today_training=today_training,
                           today_costs=today_costs, salaries_owed=salaries_owed,
                           presets=st.get("cost_presets") or [],
                           weak_pins=str(st["admin_pin"]) == "0000" or str(st["coach_pin"]) == "1234",
                           today=today, month=month)


# ---------------- players ----------------

@app.route("/players")
@require_role("admin")
def players_page():
    con = db.get_db()
    q = (request.args.get("q") or "").strip()
    group_id = request.args.get("group") or ""
    gender = request.args.get("gender") or ""
    status = request.args.get("status") or ""
    renewal = request.args.get("renewal") == "1"

    sql = "SELECT p.*, g.name_ar AS group_name FROM players p LEFT JOIN groups g ON g.id=p.group_id WHERE 1=1"
    args = []
    if q:
        sql += " AND p.full_name LIKE ?"
        args.append(f"%{q}%")
    if group_id:
        sql += " AND p.group_id=?"
        args.append(group_id)
    if gender:
        sql += " AND p.gender=?"
        args.append(gender)
    if status:
        sql += " AND p.status=?"
        args.append(status)
    sql += " ORDER BY p.full_name"
    rows = con.execute(sql, args).fetchall()

    st = db.get_settings()
    owed = {r["id"]: r["total"] for r in db.money_owed(con, st)["rows"]}
    players = []
    for p in rows:
        info = player_sub_info(con, p, st)
        if renewal and not info["needs_renewal"]:
            continue
        players.append({"p": dict(p), "info": info, "owed": owed.get(p["id"], 0)})
    groups = con.execute("SELECT * FROM groups").fetchall()
    # counts for the group tabs / status filter (unfiltered, so tabs stay stable)
    group_counts = {r["group_id"]: r["c"] for r in con.execute(
        "SELECT group_id, COUNT(*) c FROM players WHERE status IN ('active','frozen','pending') GROUP BY group_id")}
    status_counts = {r["status"]: r["c"] for r in con.execute(
        "SELECT status, COUNT(*) c FROM players GROUP BY status")}
    con.close()
    return render_template("players.html", players=players, groups=groups,
                           group_counts=group_counts, status_counts=status_counts,
                           q=q, f_group=group_id, f_gender=gender, f_status=status, f_renewal=renewal)


@app.route("/players/new", methods=["GET", "POST"])
@app.route("/players/<int:pid>/edit", methods=["GET", "POST"])
@require_role("admin")
def player_form(pid=None):
    con = db.get_db()
    player = con.execute("SELECT * FROM players WHERE id=?", (pid,)).fetchone() if pid else None
    if pid and not player:
        con.close()
        abort(404)
    error = None
    if request.method == "POST":
        f = request.form
        gphone = (f.get("guardian_phone") or "").strip()
        if gphone and not re.fullmatch(r"07\d{8}", gphone):
            error = translate(current_lang(), "invalid_guardian")
        else:
            vals = (f.get("full_name", "").strip(), f.get("birth_date") or "", f.get("gender") or "M",
                    (f.get("phone") or "").strip(), (f.get("guardian_name") or "").strip(), gphone,
                    f.get("group_id") or None, f.get("join_date") or date.today().isoformat(),
                    (f.get("notes") or "").strip(), f.get("status") or "active",
                    1 if f.get("trial_used") else 0)
            if player:
                con.execute(
                    "UPDATE players SET full_name=?,birth_date=?,gender=?,phone=?,guardian_name=?,"
                    "guardian_phone=?,group_id=?,join_date=?,notes=?,status=?,trial_used=? WHERE id=?",
                    vals + (pid,))
                con.commit()
                con.close()
                return redirect(url_for("player_card", pid=pid))
            cur = con.execute(
                "INSERT INTO players (full_name,birth_date,gender,phone,guardian_name,guardian_phone,"
                "group_id,join_date,notes,status,trial_used) VALUES (?,?,?,?,?,?,?,?,?,?,?)", vals)
            con.commit()
            new_id = cur.lastrowid
            # a new player normally means they just paid, start their subscription
            if f.get("create_sub"):
                db.create_subscription(
                    con, new_id,
                    f.get("sub_start") or f.get("join_date") or date.today().isoformat(),
                    price=(f.get("sub_price") or None),
                    sessions_total=(f.get("sub_sessions") or None),
                    method=(f.get("sub_method") or "cash"),
                    amount=(f.get("sub_paid") if f.get("sub_paid") not in (None, "") else (f.get("sub_price") or None)),
                    pay_date=_iso(f.get("sub_pay_date")))
            con.close()
            return redirect(url_for("player_card", pid=new_id))
    groups = con.execute("SELECT * FROM groups").fetchall()
    st = db.get_settings()
    con.close()
    return render_template("player_form.html", player=player, groups=groups, error=error,
                           settings=st, today=date.today().isoformat())


@app.route("/api/suggest-group")
@require_role("admin")
def api_suggest_group():
    con = db.get_db()
    gid = db.suggest_group(con, request.args.get("birth_date", ""), request.args.get("gender", "M"))
    con.close()
    return jsonify({"group_id": gid})


@app.route("/players/<int:pid>")
@require_role("admin")
def player_card(pid):
    con = db.get_db()
    gcol = "COALESCE(NULLIF(g.name_en,''), g.name_ar)" if current_lang() == "en" else "COALESCE(NULLIF(g.name_ar,''), g.name_en)"
    db.ensure_accounts(con)
    p = con.execute(
        f"SELECT p.*, {gcol} AS group_name FROM players p LEFT JOIN groups g ON g.id=p.group_id WHERE p.id=?",
        (pid,)).fetchone()
    if not p:
        con.close()
        abort(404)
    st = db.get_settings()
    info = player_sub_info(con, p)
    subs = con.execute("SELECT * FROM subscriptions WHERE player_id=? ORDER BY start_date DESC", (pid,)).fetchall()
    pays = con.execute("SELECT * FROM payments WHERE player_id=? ORDER BY date DESC, id DESC", (pid,)).fetchall()
    att = con.execute(
        "SELECT * FROM attendance WHERE player_id=? ORDER BY session_date DESC LIMIT 30", (pid,)).fetchall()
    att_stats = db.attendance_rate(con, pid)
    subs = [db.with_live_dates(s, db.sub_progress(con, s, st)) if s["flex"] else s for s in subs]
    balance = db.player_balance(con, pid)
    freezes = con.execute("SELECT * FROM player_freezes WHERE player_id=? ORDER BY start_date DESC",
                          (pid,)).fetchall()
    trial_row = con.execute(
        "SELECT session_date FROM attendance WHERE player_id=? AND trial=1 ORDER BY session_date LIMIT 1",
        (pid,)).fetchone()
    trial_date = trial_row["session_date"] if trial_row else None
    msg = render_template_msg(st["template_renewal"], p["full_name"], info["left"], st["monthly_price"])
    wa = wa_link(p["guardian_phone"] or p["phone"], msg)
    # early-renewal option: day after previous expiry
    # renewal start suggestion: the day after the current package ends (early
    # renewal), else the day after the last package ended if it lapsed within
    # ~5 weeks (forgot to renew), else today
    prev_expiry = None
    suggested_start = date.today().isoformat()
    if info["sub"] and info["sub"].get("expiry_date"):
        nxt = (date.fromisoformat(info["sub"]["expiry_date"]) + timedelta(days=1)).isoformat()
        if info["sub"]["expiry_date"] >= date.today().isoformat():
            prev_expiry = nxt
            suggested_start = nxt
        elif (date.today() - date.fromisoformat(nxt)).days <= 35:
            suggested_start = nxt
    con.close()
    return render_template("player_card.html", p=p, info=info, subs=subs, pays=pays, att=att,
                           att_stats=att_stats, wa=wa, settings=st, prev_expiry=prev_expiry,
                           suggested_start=suggested_start, balance=balance, freezes=freezes,
                           trial_date=trial_date, today=date.today().isoformat(), login_wa=login_wa(p))


# ---------------- player logins (admin side) ----------------

def login_wa(p):
    """WhatsApp link that sends a player their portal login."""
    phone = p["guardian_phone"] or p["phone"]
    if not phone:
        return None
    msg = (f"مرحبا، هاد حساب {p['full_name']} بأكاديمية Dream Academy عشان تشوفوا الحصص الباقية:\n"
           f"{coach_access_url()}{url_for('portal')}\n"
           f"اسم المستخدم: {p['username']}\n")
    if not p["pw_hash"]:
        msg += f"كلمة السر: {db.DEFAULT_PASSWORD} (بتغيّروها أول مرة بتدخلوا)"
    return wa_link(phone, msg)


@app.route("/players/logins")
@require_role("admin")
def player_logins():
    con = db.get_db()
    db.ensure_accounts(con)
    rows = con.execute("SELECT id, full_name, username, pw_hash, phone, guardian_phone FROM players "
                       "WHERE status IN ('active','frozen') ORDER BY full_name").fetchall()
    con.close()
    return render_template("logins.html", rows=[{**dict(p), "wa": login_wa(p)} for p in rows],
                           url=coach_access_url() + url_for("portal"), error=request.args.get("error"))


@app.route("/players/<int:pid>/username", methods=["POST"])
@require_role("admin")
def player_username(pid):
    con = db.get_db()
    error = db.set_username(con, pid, request.form.get("username"))
    con.close()
    return redirect(url_for("player_logins", error=error))


@app.route("/players/<int:pid>/reset-login", methods=["POST"])
@require_role("admin")
def player_reset_login(pid):
    con = db.get_db()
    db.set_password(con, pid, None)
    con.close()
    return redirect(url_for("player_logins") if request.form.get("back") else url_for("player_card", pid=pid) + "#login")


# ---------------- player portal ----------------

def portal_page(fn):
    """Runs on every portal request: the player still exists, is allowed in, holds the
    current password, and has replaced the default one."""
    @wraps(fn)
    def wrapper():
        if session.get("role") != "player":
            return redirect(url_for("login"))
        con = db.get_db()
        try:
            # explicit columns: staff notes and the password never reach a portal page
            p = con.execute(
                "SELECT p.id, p.group_id, p.full_name, p.username, p.status, p.join_date, p.pw_stamp, p.pw_hash IS NULL AS must_change, "
                "g.name_en, g.name_ar, g.time_slot FROM players p LEFT JOIN groups g ON g.id=p.group_id "
                "WHERE p.id=? AND p.status IN ('active','frozen')", (session.get("player_id"),)).fetchone()
            if not p or not p["pw_stamp"] or p["pw_stamp"] != session.get("stamp"):
                session.clear()
                return redirect(url_for("login"))
            if p["must_change"] and fn.__name__ != "portal_password":
                return redirect(url_for("portal_password"))
            return fn(con, p)
        finally:
            con.close()
    return wrapper


def player_notices(con, p, info, balance, settings):
    """What the player should know now: [{key, tone, text}], most urgent first.
    The key changes when the news changes, so the page can mark it as new."""
    lang, today = current_lang(), date.today()
    out = []

    def add(kind, tone, on, **kw):
        out.append({"key": f"{kind}:{on}:{'-'.join(str(v) for v in kw.values())}", "tone": tone, "date": on,
                    "text": translate(lang, "pt_n_" + kind, **kw)})
    sub = info["sub"]
    if p["status"] == "frozen":
        add("frozen", "acc", "")
    elif not info["active"]:
        add("ended" if sub else "none", "bad", sub["expiry_date"] if sub else "")
    elif info["upcoming"]:
        add("starts", "acc", sub["start_date"])
    elif info["left"] <= 2:
        add("low" if info["left"] > 1 else ("last_one" if info["left"] else "last_day"), "warn", "" if info["around"] else sub["expiry_date"], n=info["left"])
    if balance > 0:
        add("owes", "warn", "", n=f"{balance:g}")
    for s in my_sessions(con, p, cancelled=1):
        add("cancelled", "warn", s["date"], when=clock(s["time"], lang))
    entries = db.schedule_entries(settings)
    for c in sorted(settings.get("closed_days") or [], key=lambda c: c["date"]):
        d = date.fromisoformat(c["date"])
        if -3 <= (d - today).days <= 21 and d.weekday() in db.weekdays_on(entries, d) and not settings.get("flex_from"):
            add("off", "acc", c["date"], note=f" ({c['note']})" if c.get("note") else "")
    pay = con.execute("SELECT date, amount FROM payments WHERE player_id=? AND date BETWEEN ? AND ? ORDER BY date DESC, id DESC LIMIT 1",
                      (p["id"], (today - timedelta(days=14)).isoformat(), today.isoformat())).fetchone()
    if pay:
        add("paid", "ok", pay["date"], n=f"{pay['amount']:g}")
    return out


@app.route("/portal")
@portal_page
def portal(con, p):
    st = db.get_settings()
    info = player_sub_info(con, p, st)
    if p["status"] == "frozen":
        info["next_session"] = None
    today = date.today().isoformat()
    announced = my_sessions(con, p) if p["status"] == "active" else []
    # until real sessions are switched on, the weekly calendar is all there is to show
    upcoming = [d.isoformat() for d in db.sub_progress(con, info["sub"], st)["dates"] if d.isoformat() >= today] \
        if info["active"] and p["status"] == "active" and not st.get("flex_from") and not announced else []
    if announced:
        info["next_session"] = announced[0]["date"]
    away = {r["session_id"] for r in con.execute("SELECT session_id FROM session_away WHERE player_id=?", (p["id"],))}
    # running out, and no next package bought yet
    renew = None
    if info["needs_renewal"] and p["status"] == "active" and st.get("academy_phone") and not con.execute(
            "SELECT 1 FROM subscriptions WHERE player_id=? AND start_date>?", (p["id"], (info["sub"] or {}).get("start_date") or "9999")).fetchone():
        renew = wa_link(st["academy_phone"], translate(current_lang(), "rn_msg", name=p["full_name"], n=info["left"]))
    balance = db.player_balance(con, p["id"])
    att = con.execute("SELECT session_date, status FROM attendance WHERE player_id=? ORDER BY session_date DESC LIMIT 12",
                      (p["id"],)).fetchall()
    pays = con.execute("SELECT date, amount, method, receipt_no FROM payments WHERE player_id=? ORDER BY date DESC, id DESC LIMIT 12",
                       (p["id"],)).fetchall()
    return render_template("portal.html", role="player", day_word=day_word, p=p, info=info, away=away, renew=renew, upcoming=upcoming, announced=announced, push_key=push.public_key(), balance=balance, att=att, pays=pays,
                           stats=db.attendance_rate(con, p["id"]), notices=player_notices(con, p, info, balance, st),
                           academy_wa=jordan_wa_number(st.get("academy_phone")), today=today)


@app.route("/portal/away", methods=["POST"])
@portal_page
def portal_away(con, p):
    """The player can't come to a session, or can after all."""
    sid = request.form.get("session", type=int)
    if p["status"] == "active" and sid in {s["id"] for s in my_sessions(con, p)}:
        if request.form.get("away") == "1":
            con.execute("INSERT OR IGNORE INTO session_away VALUES (?,?)", (sid, p["id"]))
        else:
            con.execute("DELETE FROM session_away WHERE session_id=? AND player_id=?", (sid, p["id"]))
        con.commit()
    return redirect(url_for("portal"))


def push_contact():
    """The site address push services ask for. No port: the library refuses one."""
    return "https://" + request.host.split(":")[0]


@app.route("/portal/push", methods=["POST"])
@portal_page
def portal_push(con, p):
    """Remember this phone so session notifications reach it."""
    d = request.get_json(silent=True) or {}
    keys = d.get("keys") if isinstance(d.get("keys"), dict) else {}
    end, key, auth = d.get("endpoint"), keys.get("p256dh"), keys.get("auth")
    if not (isinstance(end, str) and push.valid_endpoint(end) and isinstance(key, str) and len(key) < 200
            and isinstance(auth, str) and len(auth) < 60):
        return jsonify({"error": "bad"}), 400
    lang = current_lang()
    con.execute("INSERT INTO push_subs (player_id, endpoint, p256dh, auth, lang) VALUES (?,?,?,?,?) "
                "ON CONFLICT(player_id, endpoint) DO UPDATE SET p256dh=excluded.p256dh, auth=excluded.auth, lang=excluded.lang",
                (p["id"], end, key, auth, lang))
    # a player keeps their 5 newest phones
    con.execute("DELETE FROM push_subs WHERE player_id=? AND id NOT IN (SELECT id FROM push_subs WHERE player_id=? ORDER BY id DESC LIMIT 5)",
                (p["id"], p["id"]))
    con.commit()
    sent = None
    if d.get("hello"):
        sent = push.send({"endpoint": end, "p256dh": key, "auth": auth},
                         {"title": translate(lang, "ps_hello"), "body": translate(lang, "ps_hello_body"), "lang": lang, "tag": "hello"},
                         push_contact())
    return jsonify({"ok": True, "sent": sent})


@app.route("/sw.js")
def service_worker():
    r = send_file(os.path.join(BASE_DIR, "static", "sw.js"), mimetype="text/javascript")
    r.headers["Cache-Control"] = "no-cache"
    return r


@app.route("/portal/password", methods=["GET", "POST"])
@portal_page
def portal_password(con, p):
    error = None
    if request.method == "POST":
        new = db.norm_digits((request.form.get("new") or "").strip())
        if not p["must_change"]:
            cur = db.norm_digits((request.form.get("current") or "").strip())[:200]
            key = f"change:{p['id']}"
            row = con.execute("SELECT pw_hash FROM players WHERE id=?", (p["id"],)).fetchone()
            if db.login_blocked(con, key, 8):
                error = "pt_locked"
            elif not check_password_hash(row["pw_hash"], cur):
                db.login_failed(con, key)
                error = "pt_wrong_current"
        if not error and not 6 <= len(new) <= 200:
            error = "pt_too_short"
        elif not error and db.norm_login(new) == p["username"]:
            error = "pt_too_easy"
        if not error:
            session["stamp"] = db.set_password(con, p["id"], generate_password_hash(new))
            return redirect(url_for("portal"))
    return render_template("portal_password.html", role="player", p=p,
                           error=translate(current_lang(), error) if error else None)


@app.route("/api/players/<int:pid>/renew", methods=["POST"])
@require_role("admin")
def api_renew(pid):
    data = request.get_json(force=True)
    con = db.get_db()
    start = _iso(data.get("start_date")) or date.today().isoformat()
    sub_id, receipt = db.create_subscription(
        con, pid, start,
        price=data.get("price"), amount=data.get("amount"),
        sessions_total=data.get("sessions_total"),
        method=data.get("method", "cash"), note=data.get("note", ""),
        pay_date=_iso(data.get("pay_date")))
    sub = con.execute("SELECT expiry_date FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    con.close()
    return jsonify({"ok": True, "subscription_id": sub_id, "receipt_no": receipt,
                    "expiry": sub["expiry_date"] if sub else None})


@app.route("/api/players/<int:pid>/pay", methods=["POST"])
@require_role("admin")
def api_pay(pid):
    """Money received toward a player's outstanding balance."""
    data = request.get_json(force=True)
    try:
        amount = float(data.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0
    if amount <= 0:
        return jsonify({"error": "amount"}), 400
    con = db.get_db()
    receipt = db.add_payment(con, pid, amount, _iso(data.get("pay_date")),
                             data.get("method", "cash"), (data.get("note") or "").strip())
    bal = db.player_balance(con, pid)
    con.close()
    return jsonify({"ok": True, "receipt_no": receipt, "balance": bal})


@app.route("/api/sub-preview")
@require_role("admin")
def api_sub_preview():
    """Live preview for the renewal sheet: the dates a package would cover."""
    start = _iso(request.args.get("start")) or date.today().isoformat()
    n = max(1, min(200, request.args.get("sessions", type=int) or 12))
    dates = db.session_dates(start, n, db.get_settings())
    return jsonify({"start": start, "first": dates[0].isoformat() if dates else None,
                    "end": dates[-1].isoformat() if dates else None, "count": len(dates)})


@app.route("/api/players/<int:pid>/freeze", methods=["POST"])
@require_role("admin")
def api_freeze(pid):
    data = request.get_json(silent=True) or {}
    con = db.get_db()
    db.freeze_player(con, pid, _iso(data.get("date")))
    con.close()
    return jsonify({"ok": True})


@app.route("/api/players/<int:pid>/unfreeze", methods=["POST"])
@require_role("admin")
def api_unfreeze(pid):
    data = request.get_json(silent=True) or {}
    con = db.get_db()
    db.unfreeze_player(con, pid, _iso(data.get("date")))
    con.close()
    return jsonify({"ok": True})


@app.route("/api/players/<int:pid>/approve", methods=["POST"])
@require_role("admin")
def api_approve(pid):
    con = db.get_db()
    con.execute("UPDATE players SET status='active' WHERE id=? AND status='pending'", (pid,))
    con.commit()
    con.close()
    return jsonify({"ok": True})


@app.route("/api/players/<int:pid>/reject", methods=["POST"])
@require_role("admin")
def api_reject(pid):
    """Reject a pending player. Delete if they have no records yet, else mark 'left'."""
    con = db.get_db()
    p = con.execute("SELECT * FROM players WHERE id=?", (pid,)).fetchone()
    if p and p["status"] == "pending":
        has_att = con.execute("SELECT 1 FROM attendance WHERE player_id=? LIMIT 1", (pid,)).fetchone()
        has_pay = con.execute("SELECT 1 FROM payments WHERE player_id=? LIMIT 1", (pid,)).fetchone()
        if has_att or has_pay:
            con.execute("UPDATE players SET status='left' WHERE id=?", (pid,))
        else:
            con.execute("DELETE FROM players WHERE id=?", (pid,))
        con.commit()
    con.close()
    return jsonify({"ok": True})


@app.route("/players/<int:pid>/delete", methods=["POST"])
@require_role("admin")
def player_delete(pid):
    con = db.get_db()
    db.delete_player(con, pid)
    con.close()
    return redirect(url_for("players_page"))


@app.route("/subscriptions/<int:sid>/edit", methods=["POST"])
@require_role("admin")
def subscription_edit(sid):
    f = request.form
    con = db.get_db()
    sub = con.execute("SELECT player_id FROM subscriptions WHERE id=?", (sid,)).fetchone()
    if sub:
        db.update_subscription(
            con, sid,
            start_date=(f.get("start_date") or None),
            sessions_total=(f.get("sessions_total") or None),
            sessions_used=(f.get("sessions_used") or None),
            price=(f.get("price") or None),
            expiry_date=(f.get("expiry_date") or None),
            status=(f.get("status") or None))
    pid = sub["player_id"] if sub else None
    con.close()
    return redirect(url_for("player_card", pid=pid) if pid else url_for("players_page"))


@app.route("/payments/<int:pay_id>/edit", methods=["POST"])
@require_role("admin")
def payment_edit(pay_id):
    """Fix a payment recorded with the wrong amount / method / date."""
    f = request.form
    con = db.get_db()
    pay = con.execute("SELECT * FROM payments WHERE id=?", (pay_id,)).fetchone()
    if pay:
        amount = float(f.get("amount") or pay["amount"])
        method = (f.get("method") or pay["method"]).strip()
        pdate = (f.get("date") or pay["date"]).strip()
        note = (f.get("note") if f.get("note") is not None else pay["note"]).strip()
        con.execute("UPDATE payments SET amount=?, method=?, date=?, note=?, settled=? WHERE id=?",
                    (amount, method, pdate, note, db.settled_after_edit(pay["settled"], pdate), pay_id))
        con.commit()
    pid = pay["player_id"] if pay else None
    con.close()
    return redirect(request.form.get("back") or (url_for("player_card", pid=pid) if pid else url_for("payments_page")))


@app.route("/payments/<int:pay_id>/delete", methods=["POST"])
@require_role("admin")
def payment_delete(pay_id):
    con = db.get_db()
    pay = con.execute("SELECT player_id FROM payments WHERE id=?", (pay_id,)).fetchone()
    pid = pay["player_id"] if pay else None
    con.execute("DELETE FROM payments WHERE id=?", (pay_id,))
    con.commit()
    con.close()
    return redirect(request.form.get("back") or (url_for("player_card", pid=pid) if pid else url_for("payments_page")))


@app.route("/subscriptions/<int:sid>/delete", methods=["POST"])
@require_role("admin")
def subscription_delete(sid):
    con = db.get_db()
    sub = con.execute("SELECT player_id FROM subscriptions WHERE id=?", (sid,)).fetchone()
    pid = sub["player_id"] if sub else None
    db.delete_subscription(con, sid, drop_payments=bool(request.form.get("drop_payments")))
    con.close()
    return redirect(url_for("player_card", pid=pid) if pid else url_for("players_page"))


# ---------------- sessions: announced by the academy, a day before or the same day ----------------

COURT_RATES = (5, 8)    # JD per hour: one-tap choices in the New session form


def clock(hhmm, lang=None):
    """'18:30' -> '6:30 PM' / '6:30 م'."""
    if not re.fullmatch(r"\d\d:\d\d", hhmm or ""):
        return ""
    h = int(hhmm[:2])
    am, pm = ("ص", "م") if (lang or current_lang()) == "ar" else ("AM", "PM")
    return f"{h % 12 or 12}:{hhmm[3:]} {pm if h >= 12 else am}"


def day_word(iso, lang):
    """today / tomorrow / Wednesday 30/12."""
    d = date.fromisoformat(iso)
    away = (d - date.today()).days
    if away in (0, 1):
        return translate(lang, "ps_today" if away == 0 else "ps_tomorrow")
    return translate(lang, "day_" + db.WEEKDAY_NAMES[[db._WD[n] for n in db.WEEKDAY_NAMES].index(d.weekday())]) + f" {d.day}/{d.month}"


def my_sessions(con, p, cancelled=0):
    """A player's announced sessions still ahead (or the ones just called off)."""
    rows = con.execute("SELECT * FROM sessions WHERE date>=? AND cancelled=? AND (cancelled=0 OR date<=?) ORDER BY date, time",
                       (date.today().isoformat(), cancelled, (date.today() + timedelta(days=21)).isoformat())).fetchall()
    return [r for r in rows if not r["groups"] or p["group_id"] is None or p["group_id"] in db._ids(r["groups"])]


def session_form():
    """What the New session form starts with: groups, and last time's time, place and rent."""
    con = db.get_db()
    last = con.execute("SELECT s.time, s.place, s.groups, e.qty, e.unit_price FROM sessions s LEFT JOIN expenses e ON e.session_id=s.id "
                       "WHERE s.auto=0 ORDER BY s.id DESC LIMIT 1").fetchone()
    out = {"groups": con.execute("SELECT * FROM groups").fetchall(), "last": dict(last) if last else {}, "rates": COURT_RATES,
           "places": [r["place"] for r in con.execute(
               "SELECT place FROM sessions WHERE place<>'' GROUP BY place ORDER BY MAX(id) DESC LIMIT 8")],
           "double_rent": con.execute("SELECT 1 FROM expenses WHERE recurring=2 AND category='court_rent' "
                                      "AND (end_date IS NULL OR end_date>=?)", (date.today().isoformat(),)).fetchone()}
    con.close()
    return out


@app.route("/sessions")
@require_role("admin")
def sessions_page():
    con = db.get_db()
    st, today = db.get_settings(), date.today().isoformat()
    names = {g["id"]: (g["name_ar"] if current_lang() == "ar" else g["name_en"]) or g["name_ar"] or g["name_en"]
             for g in con.execute("SELECT * FROM groups")}
    here = {(r["d"], r["g"]): r["n"] for r in con.execute(
        "SELECT session_date d, group_id g, COUNT(*) n FROM attendance WHERE status='present' GROUP BY d, g")}
    away = {}
    for r in con.execute("SELECT a.session_id, p.full_name FROM session_away a JOIN players p ON p.id=a.player_id "
                         "WHERE p.status='active' ORDER BY p.full_name"):
        away.setdefault(r["session_id"], []).append(r["full_name"])
    rows = []
    for r in con.execute("SELECT s.*, e.amount rent, e.qty, e.unit_price FROM sessions s LEFT JOIN expenses e ON e.session_id=s.id "
                         "ORDER BY s.date DESC, s.time DESC LIMIT 80").fetchall():
        ids = db._ids(r["groups"])
        rows.append(dict(r, ids=ids, away=away.get(r["id"], []), names=[names[g] for g in ids if g in names],
                         present=sum(n for (d, g), n in here.items() if d == r["date"] and (not ids or g in ids))))
    phones = con.execute("SELECT COUNT(DISTINCT s.player_id) n FROM push_subs s JOIN players p ON p.id=s.player_id WHERE p.status='active'").fetchone()["n"]
    active = con.execute("SELECT COUNT(*) n FROM players WHERE status='active'").fetchone()["n"]
    con.close()
    return render_template("sessions.html", day_word=day_word, coming=[r for r in rows if r["date"] >= today and not r["cancelled"]][::-1],
                           past=[r for r in rows if r["date"] < today or r["cancelled"]][:40], real=st.get("flex_from"),
                           today=today, phones=phones, active=active, can_push=bool(push.public_key()))


@app.route("/sessions/save", methods=["POST"])
@require_role("admin")
def sessions_save():
    f, today = request.form, date.today()
    day = f.get("day")
    on = today.isoformat() if day == "today" else (today + timedelta(days=1)).isoformat() if day == "tomorrow" else _iso(f.get("date"))
    at = f.get("time") if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", f.get("time") or "") else ""
    if not on or not at or abs((date.fromisoformat(on) - today).days) > 90:
        return redirect(url_for("sessions_page", error=1))

    def num(key):
        try:
            v = float(db.norm_digits(f.get(key) or "0"))
            return v if 0 <= v <= 1000 else 0
        except ValueError:
            return 0
    price = num("rent_other") if f.get("rent") == "other" else num("rent")
    con = db.get_db()
    known = {r["id"] for r in con.execute("SELECT id FROM groups")}
    groups = [g for g in f.getlist("groups", type=int) if g in known]
    place, sid = (f.get("place") or "").strip()[:60], f.get("id", type=int)
    text = ",".join(str(g) for g in sorted(set(groups)))
    # a double tap must not make a second session
    twin = None if sid else con.execute("SELECT id FROM sessions WHERE date=? AND time=? AND groups=? AND place=? AND cancelled=0",
                                        (on, at, text, place)).fetchone()
    kind = "changed" if sid else "new"
    sid = twin["id"] if twin else db.save_real_session(con, sid, on, at, place, groups, price, num("hours"))
    con.close()
    tell = sid and not twin and f.get("tell") and on >= today.isoformat()
    return redirect(url_for("sessions_page", tell=f"{kind}:{sid}" if tell else None, saved=1))


@app.route("/sessions/<int:sid>/cancel", methods=["POST"])
@require_role("admin")
def sessions_cancel(sid):
    con = db.get_db()
    s = con.execute("SELECT date FROM sessions WHERE id=?", (sid,)).fetchone()
    db.cancel_real_session(con, sid)
    con.close()
    tell = s and s["date"] >= date.today().isoformat()
    return redirect(url_for("sessions_page", tell=f"cancelled:{sid}" if tell else None))


@app.route("/api/sessions/<int:sid>/notify", methods=["POST"])
@require_role("admin")
def sessions_notify(sid):
    """Send the notification for one session. Separate from saving, so a slow or blocked
    network can never lose the session itself."""
    kind = (request.get_json(silent=True) or {}).get("kind")
    con = db.get_db()
    s = con.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
    if not s or kind not in ("new", "changed", "cancelled", "remind") or s["date"] < date.today().isoformat() \
            or bool(s["cancelled"]) != (kind == "cancelled"):
        con.close()
        return jsonify({"error": "kind"}), 400
    ids, phones = db._ids(s["groups"]), {}
    for r in con.execute("SELECT ps.*, p.group_id FROM push_subs ps JOIN players p ON p.id=ps.player_id WHERE p.status='active'").fetchall():
        if not ids or r["group_id"] is None or r["group_id"] in ids:
            phones[r["endpoint"]] = dict(r)       # one phone shared by siblings gets it once
    con.close()

    def message(lang):
        day, at = day_word(s["date"], lang), clock(s["time"], lang)
        body = s["place"] or ""
        if kind == "cancelled":
            body = translate(lang, "ps_cancelled_body")
        return {"title": translate(lang, {"cancelled": "ps_cancelled", "changed": "ps_changed"}.get(kind, "ps_new"), day=day, at=at),
                "body": body, "lang": lang, "tag": f"session-{sid}"}
    text = {lang: message(lang) for lang in ("en", "ar")}
    contact = push_contact()
    with ThreadPoolExecutor(12) as pool:
        results = dict(zip(phones, pool.map(lambda r: push.send(r, text[r["lang"] if r["lang"] in text else "en"], contact), phones.values())))
    gone = [e for e, res in results.items() if res == "gone"]
    if gone:
        con = db.get_db()
        con.executemany("DELETE FROM push_subs WHERE endpoint=?", [(e,) for e in gone])
        con.commit()
        con.close()
    return jsonify({"ok": True, "sent": sum(r == "ok" for r in results.values()), "failed": sum(r == "failed" for r in results.values())})


@app.route("/sessions/switch", methods=["GET", "POST"])
@require_role("admin")
def sessions_switch():
    """Count packages by real sessions: see each player's old and new number, then confirm."""
    f = request.values
    con = db.get_db()
    try:
        if db.get_settings().get("flex_from"):
            return redirect(url_for("sessions_page"))
        found = db.switch_to_real(con)
        listed = [d["date"] for d in found["dates"]]
        held = set(f.getlist("held")) if f.get("set") else set(listed)
        skip = {d for d in listed if d not in held}
        reopen = set(f.getlist("reopen", type=int))
        if request.method == "POST":
            db.switch_to_real(con, skip, reopen, commit=True)
            return redirect(url_for("sessions_page", switched=1))
        rows = db.switch_to_real(con, skip) if skip else found
        return render_template("sessions_switch.html", players=rows["players"], dates=found["dates"], skip=skip, reopen=reopen)
    finally:
        con.close()


# ---------------- attendance ----------------

@app.route("/attendance")
@require_role("admin", "coach")
def attendance_page():
    con = db.get_db()
    st = db.get_settings()
    groups = con.execute("SELECT * FROM groups").fetchall()
    con.close()
    # always default to today (Jordan time); coach can step days with the arrows
    default_date = date.today().isoformat()
    schedule = [{"from": f.isoformat(), "days": [n for n in db.WEEKDAY_NAMES if db._WD[n] in w]}
                for f, w in db.schedule_entries(st)]
    closed = sorted(d.isoformat() for d in db.closed_dates(st))
    ff = st.get("flex_from")
    return render_template("attendance.html", groups=groups, default_date=default_date, flex_from=ff,
                           real=sorted({d.isoformat() for d, _ in st["_sessions"] if ff and d.isoformat() >= ff}),
                           today=default_date, schedule=schedule, closed=closed)


@app.route("/api/attendance")
@require_role("admin", "coach")
def api_attendance_list():
    gid = request.args.get("group", type=int)
    sdate = request.args.get("date") or date.today().isoformat()
    sdate = _iso(sdate) or date.today().isoformat()
    con = db.get_db()
    st = db.get_settings()
    players = con.execute(
        "SELECT * FROM players WHERE group_id=? AND status IN ('active','frozen','pending') ORDER BY full_name",
        (gid,)).fetchall()
    marks = {r["player_id"]: r for r in con.execute(
        "SELECT * FROM attendance WHERE session_date=? AND group_id=?", (sdate, gid)).fetchall()}
    away = {r["player_id"] for r in con.execute("SELECT a.player_id FROM session_away a JOIN sessions s ON s.id=a.session_id "
                                                "WHERE s.date=? AND s.cancelled=0", (sdate,))}
    out, frozen = [], []
    for p in players:
        m = marks.get(p["id"])
        # frozen players are off the sheet: they can't be marked or billed
        if p["status"] == "frozen" or db.frozen_on(con, p["id"], sdate):
            frozen.append({"id": p["id"], "name": p["full_name"]})
            continue
        info = player_sub_info(con, p, st)
        out.append({
            "id": p["id"], "name": p["full_name"],
            "status": m["status"] if m else "none",
            "left": info["left"], "paid": info["active"],
            "total": (info["sub"] or {}).get("sessions_total") or 0 if info["active"] else 0,
            "unpaid": bool(m and m["unpaid"]),
            "pending": p["status"] == "pending", "away": p["id"] in away,
        })
    con.close()
    return jsonify({"players": out, "frozen": frozen, "date": sdate,
                    "training": db.is_training_day(sdate, st)})


@app.route("/api/attendance/add-player", methods=["POST"])
@require_role("admin", "coach")
def api_attendance_add_player():
    data = request.get_json(force=True)
    name = (data.get("name") or "").strip()
    gid = data.get("group_id")
    if not name or not gid:
        return jsonify({"error": "missing"}), 400
    gphone = (data.get("guardian_phone") or "").strip()
    if gphone and not re.fullmatch(r"07\d{8}", gphone):
        return jsonify({"error": "bad_phone"}), 400
    con = db.get_db()
    grp = con.execute("SELECT * FROM groups WHERE id=?", (int(gid),)).fetchone()
    gender = grp["gender"] if grp and grp["gender"] in ("M", "F") else "M"
    # admins adding this way still create a pending row so it's reviewed like any other
    pid = db.add_pending_player(con, name, int(gid), guardian_phone=gphone,
                                gender=gender, added_by=current_role() or "coach")
    p = con.execute("SELECT * FROM players WHERE id=?", (pid,)).fetchone()
    info = player_sub_info(con, p)
    con.close()
    return jsonify({"ok": True, "player": {
        "id": pid, "name": name, "status": "none",
        "left": info["left"], "paid": info["active"], "frozen": False, "pending": True}})


@app.route("/api/attendance/mark", methods=["POST"])
@require_role("admin", "coach")
def api_attendance_mark():
    data = request.get_json(force=True)
    con = db.get_db()
    pl = con.execute("SELECT status FROM players WHERE id=?", (int(data["player_id"]),)).fetchone()
    if not pl or pl["status"] == "frozen":
        con.close()
        return jsonify({"error": "frozen"}), 409
    result = db.mark_attendance(
        con, int(data["player_id"]), data["date"], int(data["group_id"]),
        data["status"], marked_by=current_role() or "")
    # return fresh sessions-left for the badge
    p = con.execute("SELECT * FROM players WHERE id=?", (int(data["player_id"]),)).fetchone()
    info = player_sub_info(con, p)
    con.close()
    return jsonify({"ok": True, "status": result["status"], "unpaid": result["unpaid"],
                    "trial": result.get("trial", False), "left": info["left"], "paid": info["active"]})


@app.route("/api/attendance/mark-all-present", methods=["POST"])
@require_role("admin", "coach")
def api_attendance_mark_all():
    """One-tap: mark every not-yet-present player in the group present."""
    data = request.get_json(force=True)
    gid = int(data["group_id"])
    sdate = data["date"]
    con = db.get_db()
    players = [p for p in con.execute(
        "SELECT id FROM players WHERE group_id=? AND status IN ('active','pending')",
        (gid,)).fetchall() if not db.frozen_on(con, p["id"], sdate)]
    existing = {r["player_id"]: r["status"] for r in con.execute(
        "SELECT player_id, status FROM attendance WHERE session_date=? AND group_id=?",
        (sdate, gid)).fetchall()}
    for p in players:
        if existing.get(p["id"]) != "present":
            db.mark_attendance(con, p["id"], sdate, gid, "present", marked_by=current_role() or "")
    con.close()
    return jsonify({"ok": True})


@app.route("/api/attendance/cancel-day", methods=["POST"])
@require_role("admin")
def api_cancel_day():
    """Cancel a session (rain, holiday): marks removed, every package extends."""
    data = request.get_json(force=True)
    on = _iso(data.get("date"))
    if not on:
        return jsonify({"error": "date"}), 400
    con = db.get_db()
    tell = [r["id"] for r in con.execute("SELECT id FROM sessions WHERE date=? AND cancelled=0 AND date>=?", (on, date.today().isoformat()))]
    removed = db.cancel_session(con, on, data.get("note") or "")
    con.close()
    return jsonify({"ok": True, "removed": removed, "tell": tell})


@app.route("/api/attendance/summary")
@require_role("admin", "coach")
def api_attendance_summary():
    gid = request.args.get("group", type=int)
    sdate = request.args.get("date") or date.today().isoformat()
    con = db.get_db()
    g = con.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone()
    rows = con.execute(
        "SELECT p.full_name, a.status FROM attendance a JOIN players p ON p.id=a.player_id "
        "WHERE a.session_date=? AND a.group_id=? ORDER BY p.full_name", (sdate, gid)).fetchall()
    con.close()
    present = [r["full_name"] for r in rows if r["status"] == "present"]
    absent = [r["full_name"] for r in rows if r["status"] == "absent"]
    excused = [r["full_name"] for r in rows if r["status"] == "excused"]
    d = date.fromisoformat(sdate)
    day_ar = DAY_AR.get(d.strftime("%A"), "")
    lines = [f"Dream Academy, ملخص تمرين {g['name_ar']}",
             f"التاريخ: {day_ar} {d.strftime('%d/%m/%Y')}",
             f"الحضور ({len(present)}): " + ("، ".join(present) if present else "-")]
    if absent:
        lines.append(f"الغياب ({len(absent)}): " + "، ".join(absent))
    if excused:
        lines.append(f"معذورين ({len(excused)}): " + "، ".join(excused))
    lines.append("يعطيكم العافية.")
    return jsonify({"present": present, "absent": absent, "excused": excused, "text": "\n".join(lines)})


# ---------------- payments ----------------

@app.route("/payments")
@require_role("admin")
def payments_page():
    month = request.args.get("month") or date.today().strftime("%Y-%m")
    method = request.args.get("method") or ""
    con = db.get_db()
    sql = ("SELECT pm.*, p.full_name FROM payments pm JOIN players p ON p.id=pm.player_id "
           "WHERE pm.date LIKE ?")
    args = [month + "%"]
    if method:
        sql += " AND pm.method=?"
        args.append(method)
    sql += " ORDER BY pm.date DESC, pm.id DESC"
    rows = con.execute(sql, args).fetchall()
    # sponsorships, paid events and other money, so this total matches Finance > Received
    others = other_money(con, month, method)
    total = sum(r["amount"] for r in [*rows, *others] if r["settled"] < 2)
    skipped = db.uncounted_payments(con, month)
    months = month_options(con)
    if month not in months:
        months.insert(0, month)
    con.close()
    return render_template("payments.html", rows=rows, others=others, skipped=skipped, total=total, month=month,
                           months=months, method=method)


def other_money(con, month, method=""):
    """Money in that is not a player payment. Only 'income' rows know their method (kept in notes)."""
    return con.execute(
        "SELECT * FROM events WHERE amount>0 AND (settled<2 OR kind='income') AND substr(date,1,7)=? AND date<=? "
        "AND (?='' OR (kind='income' AND notes=?)) ORDER BY date DESC, id DESC",
        (month, date.today().isoformat(), method, method)).fetchall()


@app.route("/payments/count", methods=["POST"])
@require_role("admin")
def payments_count():
    """Count a month's payments that "Start from zero" left out."""
    month = request.form.get("month") or ""
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        return redirect(url_for("payments_page"))
    con = db.get_db()
    db.count_payments(con, month)
    con.close()
    return redirect(url_for("payments_page", month=month))


@app.route("/money/receive", methods=["POST"])
@require_role("admin")
def money_receive():
    """Money in: from a player (gets a receipt) or from anywhere else."""
    f = request.form
    today = date.today().isoformat()
    on = min(_iso(f.get("date")) or today, today)      # money already received is never in the future
    try:
        amount = round(float(f.get("amount") or 0), 2)
    except ValueError:
        amount = 0
    if not 0 < amount < 1_000_000:      # also refuses nan and inf
        return redirect(url_for("payments_page"))
    method = f.get("method") if f.get("method") in ("cash", "cliq", "other") else "cash"
    note = (f.get("note") or "").strip()[:120]
    con = db.get_db()
    if f.get("source") == "other":
        # ponytail: kept as an 'income' event, because every total already counts event money
        con.execute("INSERT INTO events (title, kind, date, amount, notes) VALUES (?,'income',?,?,?)",
                    (note or "دخل آخر · Other money", on, amount, method))
        con.commit()
    else:
        p = con.execute("SELECT id FROM players WHERE id=? AND status IN ('active','frozen')", (f.get("player_id"),)).fetchone()
        if p:
            db.add_payment(con, p["id"], amount, on, method, note)
    con.close()
    return redirect(url_for("payments_page", month=on[:7]))


@app.route("/money/<int:eid>/delete", methods=["POST"])
@require_role("admin")
def money_delete(eid):
    con = db.get_db()
    row = con.execute("SELECT date FROM events WHERE id=? AND kind='income'", (eid,)).fetchone()
    con.execute("DELETE FROM events WHERE id=? AND kind='income'", (eid,))
    con.commit()
    con.close()
    return redirect(url_for("payments_page", month=row["date"][:7] if row else None))


@app.route("/payments/export")
@require_role("admin")
def payments_export():
    month = request.args.get("month") or date.today().strftime("%Y-%m")
    method = request.args.get("method") or ""
    con = db.get_db()
    sql = ("SELECT pm.receipt_no, p.full_name, pm.amount, pm.date, pm.method, pm.note "
           "FROM payments pm JOIN players p ON p.id=pm.player_id WHERE pm.date LIKE ?")
    args = [month + "%"]
    if method:
        sql += " AND pm.method=?"
        args.append(method)
    rows = con.execute(sql + " ORDER BY pm.date", args).fetchall()
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    excel_io._sheet(wb, f"Payments {month}",
                    ["رقم الإيصال", "اللاعب", "المبلغ", "التاريخ", "الطريقة", "ملاحظة"],
                    [tuple(r) for r in rows] +
                    [("", e["title"], e["amount"], e["date"], e["notes"] if e["kind"] == "income" else "", "")
                     for e in other_money(con, month, method)])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    con.close()
    return send_file(buf, as_attachment=True, download_name=f"payments-{month}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/receipt/<int:payment_id>")
@require_role("admin")
def receipt(payment_id):
    con = db.get_db()
    pm = con.execute(
        "SELECT pm.*, p.full_name FROM payments pm JOIN players p ON p.id=pm.player_id WHERE pm.id=?",
        (payment_id,)).fetchone()
    sub = con.execute("SELECT * FROM subscriptions WHERE id=?", (pm["subscription_id"],)).fetchone() if pm and pm["subscription_id"] else None
    con.close()
    if not pm:
        abort(404)
    return render_template("receipt.html", pm=pm, sub=sub)


# ---------------- settings & groups ----------------

@app.route("/settings", methods=["GET", "POST"])
@require_role("admin")
def settings_page():
    st = db.get_settings()
    saved = False
    if request.method == "POST":
        f = request.form
        st["monthly_price"] = float(f.get("monthly_price") or 20)
        st["sessions_per_month"] = int(f.get("sessions_per_month") or 12)
        st["expiry_days"] = int(f.get("expiry_days") or 35)
        st["deduct_on_absence"] = bool(f.get("deduct_on_absence"))
        new_days = f.getlist("training_days")
        if new_days:
            # schedule changes apply from a date, so past sessions never move
            db.set_training_days(st, new_days, _iso(f.get("days_from")) or date.today().isoformat())
        try:
            # only when really edited: a settings tab left open must not undo a finance restart
            if f.get("opening_balance") != f.get("opening_was"):
                st["opening_balance"] = float(f.get("opening_balance") or 0)
        except ValueError:
            pass
        st["academy_phone"] = (f.get("academy_phone") or "").strip()
        st["coach_pin"] = (f.get("coach_pin") or "1234").strip()
        st["admin_pin"] = (f.get("admin_pin") or "0000").strip()
        st["template_renewal"] = f.get("template_renewal") or st["template_renewal"]
        st["template_absence"] = f.get("template_absence") or st["template_absence"]
        # bundles (parallel arrays; keep rows that have a name)
        b_en = f.getlist("bundle_name_en"); b_ar = f.getlist("bundle_name_ar")
        b_se = f.getlist("bundle_sessions"); b_pr = f.getlist("bundle_price")
        bundles = []
        for i in range(len(b_en)):
            name_en = (b_en[i] or "").strip()
            name_ar = (b_ar[i] if i < len(b_ar) else "").strip()
            if not name_en and not name_ar:
                continue
            try:
                bundles.append({"name_en": name_en or name_ar, "name_ar": name_ar or name_en,
                                "sessions": int(b_se[i] or 1), "price": float(b_pr[i] or 0)})
            except (ValueError, IndexError):
                continue
        if bundles:
            st["bundles"] = bundles
        # session cost presets (court / lights / water ...), priced per unit
        p_key = f.getlist("preset_key"); p_en = f.getlist("preset_name_en"); p_ar = f.getlist("preset_name_ar")
        p_pr = f.getlist("preset_price"); p_cat = f.getlist("preset_category")
        presets = []
        for i in range(len(p_en)):
            name_en = (p_en[i] or "").strip()
            name_ar = (p_ar[i] if i < len(p_ar) else "").strip()
            if not name_en and not name_ar:
                continue
            try:
                price = float(p_pr[i] or 0)
            except (ValueError, IndexError):
                continue
            key = (p_key[i] if i < len(p_key) else "") or re.sub(r"\W+", "_", (name_en or name_ar).lower()).strip("_") or f"p{i}"
            cat = (p_cat[i] if i < len(p_cat) else "") or "other"
            presets.append({"key": key, "name_en": name_en or name_ar, "name_ar": name_ar or name_en,
                            "price": price, "category": cat if cat in EXPENSE_CATEGORIES else "other"})
        if p_en:
            st["cost_presets"] = presets
        db.save_settings(st)
        saved = True
    con = db.get_db()
    groups = con.execute(
        "SELECT g.*, (SELECT COUNT(*) FROM players p WHERE p.group_id=g.id) AS player_count "
        "FROM groups g").fetchall()
    con.close()
    group_error = request.args.get("group_error", type=int)
    shown_url = coach_access_url()
    history = sorted(st.get("schedule_history") or [], key=lambda h: h["from"], reverse=True)
    closed = sorted(st.get("closed_days") or [], key=lambda c: c["date"], reverse=True)
    return render_template("settings.html", st=st, saved=saved, groups=groups,
                           all_days=list(DAY_AR.keys()), public_url=shown_url,
                           group_error=group_error, history=history, closed=closed,
                           today=date.today().isoformat(), categories=EXPENSE_CATEGORIES)


@app.route("/settings/closed-days", methods=["POST"])
@require_role("admin")
def closed_days_save():
    """Add or remove an academy day off (no session: subscriptions extend)."""
    st = db.get_settings()
    days = [c for c in (st.get("closed_days") or []) if isinstance(c, dict)]
    d = _iso(request.form.get("date"))
    if request.form.get("remove") and d:
        days = [c for c in days if c.get("date") != d]
    elif d:
        days = [c for c in days if c.get("date") != d]
        days.append({"date": d, "note": (request.form.get("note") or "").strip()[:60]})
    st["closed_days"] = days
    db.save_settings(st)
    # sessions moved: unpaid flags may change for everyone who trained that day
    con = db.get_db()
    for p in con.execute("SELECT DISTINCT player_id FROM attendance WHERE session_date=?", (d,)).fetchall():
        db.refresh_unpaid(con, p["player_id"], st)
    con.close()
    return redirect(url_for("settings_page") + "#schedule")


@app.route("/groups/save", methods=["POST"])
@require_role("admin")
def groups_save():
    f = request.form
    con = db.get_db()
    gid = f.get("id")
    vals = (f.get("name_ar", "").strip(), f.get("name_en", "").strip(),
            int(f.get("min_age") or 0), int(f.get("max_age") or 99),
            f.get("gender") or "mixed", f.get("schedule_days") or "Sun/Tue/Thu",
            f.get("time_slot") or "")
    if gid:
        con.execute("UPDATE groups SET name_ar=?,name_en=?,min_age=?,max_age=?,gender=?,schedule_days=?,time_slot=? WHERE id=?",
                    vals + (gid,))
    else:
        con.execute("INSERT INTO groups (name_ar,name_en,min_age,max_age,gender,schedule_days,time_slot) VALUES (?,?,?,?,?,?,?)", vals)
    con.commit()
    con.close()
    return redirect(f.get("back") or url_for("groups_page"))


@app.route("/groups/<int:gid>/delete", methods=["POST"])
@require_role("admin")
def groups_delete(gid):
    back = request.form.get("back") or url_for("groups_page")
    con = db.get_db()
    count = con.execute("SELECT COUNT(*) c FROM players WHERE group_id=?", (gid,)).fetchone()["c"]
    if count > 0:
        con.close()
        sep = "&" if "?" in back else "?"
        return redirect(f"{back}{sep}group_error={gid}")
    con.execute("DELETE FROM groups WHERE id=?", (gid,))
    con.commit()
    con.close()
    return redirect(back)


@app.route("/groups")
@require_role("admin")
def groups_page():
    con = db.get_db()
    groups = con.execute(
        "SELECT g.*, (SELECT COUNT(*) FROM players p WHERE p.group_id=g.id AND p.status IN ('active','frozen','pending')) AS player_count "
        "FROM groups g ORDER BY g.id").fetchall()
    con.close()
    group_error = request.args.get("group_error", type=int)
    return render_template("groups.html", groups=groups, group_error=group_error,
                           all_days=list(DAY_AR.keys()))


# ---------------- assistant (fake AI) ----------------

@app.route("/api/assistant/suggestions")
@require_role("admin", "coach")
def api_assistant_suggestions():
    return jsonify({"suggestions": ai.SUGGESTIONS.get(current_lang(), ai.SUGGESTIONS["en"])})


@app.route("/api/assistant", methods=["POST"])
@require_role("admin", "coach")
def api_assistant():
    q = (request.get_json(force=True).get("q") or "").strip()
    lang = current_lang()
    con = db.get_db()
    reply = ai.ask(con, q, lang)
    st = db.get_settings()
    # enrich rows with a ready WhatsApp link (renewal template)
    for row in reply.get("rows", []):
        phone = row.get("phone")
        if phone:
            msg = render_template_msg(st["template_renewal"], row["name"], row.get("left", ""), st["monthly_price"])
            row["wa"] = wa_link(phone, msg)
    con.close()
    return jsonify(reply)


# ---------------- analytics ----------------

@app.route("/analytics")
@require_role("admin")
def analytics_page():
    con = db.get_db()
    st = db.get_settings()
    today = date.today()
    month = today.strftime("%Y-%m")
    prev_month = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")

    total_players = con.execute("SELECT COUNT(*) c FROM players WHERE status IN ('active','frozen')").fetchone()["c"]
    active = con.execute("SELECT COUNT(*) c FROM players WHERE status='active'").fetchone()["c"]
    rate = db.month_attendance_rate(con, month)
    prev_rate = db.month_attendance_rate(con, prev_month)
    rev = con.execute(f"SELECT COALESCE(SUM(amount),0) s FROM {db.MONEY_IN} WHERE settled<2 AND date LIKE ?", (month + "%",)).fetchone()["s"]
    prev_rev = con.execute(f"SELECT COALESCE(SUM(amount),0) s FROM {db.MONEY_IN} WHERE settled<2 AND date LIKE ?", (prev_month + "%",)).fetchone()["s"]

    # charts
    att_rows = con.execute(
        "SELECT session_date, SUM(status='present') p, SUM(status='absent') a FROM attendance "
        "GROUP BY session_date ORDER BY session_date DESC LIMIT 12").fetchall()
    att_chart = [{"d": r["session_date"][5:], "v": (round(r["p"]*100/(r["p"]+r["a"])) if (r["p"]+r["a"]) else 0)}
                 for r in reversed(att_rows)]
    rev_rows = con.execute(
        f"SELECT substr(date,1,7) m, SUM(amount) s FROM {db.MONEY_IN} WHERE settled<2 GROUP BY m ORDER BY m DESC LIMIT 6").fetchall()
    rev_chart = [{"d": r["m"][2:], "v": r["s"]} for r in reversed(rev_rows)]
    grp_rows = con.execute(
        "SELECT COALESCE(g.name_ar, g.name_en) n, g.id gid FROM groups g").fetchall()
    grp_chart = []
    for g in grp_rows:
        gr = con.execute(
            "SELECT SUM(status='present') p, SUM(status='absent') a FROM attendance WHERE group_id=?",
            (g["gid"],)).fetchone()
        cnt = con.execute("SELECT COUNT(*) c FROM players WHERE group_id=? AND status='active'",
                          (g["gid"],)).fetchone()["c"]
        att = round(gr["p"]*100/(gr["p"]+gr["a"])) if (gr["p"] and (gr["p"]+gr["a"])) else 0
        grp_chart.append({"d": g["n"], "players": cnt, "rate": att})

    # new players per month (last 6)
    new_rows = con.execute(
        "SELECT substr(join_date,1,7) m, COUNT(*) c FROM players WHERE join_date!='' "
        "GROUP BY m ORDER BY m DESC LIMIT 6").fetchall()
    new_chart = [{"d": r["m"][2:], "v": r["c"]} for r in reversed(new_rows)]

    # at-risk: active players whose attendance rate < 50% (min 3 sessions)
    at_risk = []
    for p in con.execute("SELECT * FROM players WHERE status='active'").fetchall():
        s = db.attendance_rate(con, p["id"])
        if s["rate"] is not None and s["total"] >= 3 and s["rate"] < 50:
            at_risk.append({"id": p["id"], "name": p["full_name"], "rate": s["rate"]})
    at_risk.sort(key=lambda x: x["rate"])

    # best group by attendance
    ranked = [g for g in grp_chart if g["players"] > 0]
    best_group = max(ranked, key=lambda g: g["rate"]) if ranked else None

    # ----- auto-generated "AI" insights -----
    insights = []
    if rate is not None and prev_rate is not None:
        diff = rate - prev_rate
        if diff >= 3:
            insights.append({"tone": "ok", "text": ai_insight_att_up(current_lang(), diff, rate)})
        elif diff <= -3:
            insights.append({"tone": "bad", "text": ai_insight_att_down(current_lang(), abs(diff), rate)})
    if best_group:
        insights.append({"tone": "ok", "text": ai_insight_best_group(current_lang(), best_group)})
    if at_risk:
        insights.append({"tone": "warn", "text": ai_insight_at_risk(current_lang(), len(at_risk))})
    if prev_rev and rev:
        if rev >= prev_rev * 1.05:
            insights.append({"tone": "ok", "text": ai_insight_rev(current_lang(), "up", rev, prev_rev)})
        elif rev <= prev_rev * 0.95:
            insights.append({"tone": "warn", "text": ai_insight_rev(current_lang(), "down", rev, prev_rev)})
    if not insights:
        insights.append({"tone": "muted", "text": (
            "لسا ما في بيانات كافية لتحليل, سجّل حضور ودفعات أكثر." if current_lang() == "ar"
            else "Not enough data yet, log more attendance and payments.")})

    vals = db._session_values(con, st)
    fin = db.finance(con, month, st, vals)
    # revenue vs expenses vs profit across recent months (for a column chart)
    fin_months = []
    d0 = today.replace(day=1)
    for i in range(5, -1, -1):
        mm = _shift_month(d0, -i).strftime("%Y-%m")
        f = db.finance(con, mm, st, vals)
        fin_months.append({"d": mm[2:], "rev": f["revenue"], "earned": f["earned"],
                           "exp": f["expenses"], "profit": f["profit"]})
    con.close()
    return render_template("analytics.html",
                           kpi={"total": total_players, "active": active, "rate": rate or 0, "revenue": rev},
                           att_chart=att_chart, rev_chart=rev_chart, grp_chart=grp_chart,
                           new_chart=new_chart, at_risk=at_risk[:6], insights=insights,
                           best_group=best_group, fin=fin, fin_months=fin_months)


def ai_insight_att_up(lang, diff, rate):
    return (f"الحضور ارتفع {diff} نقطة عن الشهر الماضي ووصل {rate}٪, استمر بنفس الروتين." if lang == "ar"
            else f"Attendance is up {diff} points vs last month, now {rate}%. Keep the routine going.")


def ai_insight_att_down(lang, diff, rate):
    return (f"الحضور نزل {diff} نقطة لـ {rate}٪, فكّر تبعث تذكير للأهالي." if lang == "ar"
            else f"Attendance dropped {diff} points to {rate}%. Consider a reminder to parents.")


def ai_insight_best_group(lang, g):
    return (f"أعلى مجموعة حضوراً: {g['d']} بنسبة {g['rate']}٪." if lang == "ar"
            else f"Top group by attendance: {g['d']} at {g['rate']}%.")


def ai_insight_at_risk(lang, n):
    return (f"{n} لاعب حضورهم أقل من 50٪, معرّضين يتركوا، تابعهم." if lang == "ar"
            else f"{n} players are below 50% attendance, at risk of dropping out. Follow up.")


def ai_insight_rev(lang, dirn, rev, prev):
    if dirn == "up":
        return (f"الإيراد أعلى من الشهر الماضي ({rev:g} مقابل {prev:g} دينار)." if lang == "ar"
                else f"Revenue is higher than last month ({rev:g} vs {prev:g} JD).")
    return (f"الإيراد أقل من الشهر الماضي ({rev:g} مقابل {prev:g} دينار)." if lang == "ar"
            else f"Revenue is lower than last month ({rev:g} vs {prev:g} JD).")


# ---------------- finance: coaches, salaries, expenses, profit ----------------

# preset expense categories (label comes from i18n as exp_cat_<key>)
EXPENSE_CATEGORIES = ["court_rent", "water", "equipment", "transport", "utilities",
                      "maintenance", "referees", "marketing", "other"]

@app.route("/finance")
@require_role("admin")
def finance_page():
    month = request.args.get("month") or date.today().strftime("%Y-%m")
    con = db.get_db()
    st = db.get_settings()
    fin = db.finance(con, month, st)
    today = date.today().isoformat()
    is_current = month == date.today().strftime("%Y-%m")
    projection = db.month_projection(con, st) if is_current else None
    owed = with_owed_wa(db.money_owed(con, st))
    balance = db.cash_balance(con, st)
    weekly = db.weekly_cash(con, 8, st)
    fixed_monthly = db.month_salaries(con, month, st, raw=True) + db.month_expense_total(con, month, st, projected=True, raw=True)
    runway = round(balance / fixed_monthly, 1) if fixed_monthly > 0 and balance > 0 else None
    sessions_held = db.month_sessions(month, st)
    salaries_owed = db.salaries_unpaid(con)
    presets = st.get("cost_presets") or []
    today_costs = db.session_costs_on(con, today)
    coaches = []
    for c in con.execute("SELECT * FROM coaches ORDER BY active DESC, name").fetchall():
        present_today = con.execute(
            "SELECT 1 FROM coach_attendance WHERE coach_id=? AND session_date=?", (c["id"], today)).fetchone()
        coaches.append({**dict(c),
                        "sessions": db.coach_month_sessions(con, c["id"], month),
                        "cost": db.coach_month_cost(con, c, month),
                        "salary": db.salary_status(con, c, month),
                        "payouts": con.execute("SELECT * FROM salary_payouts WHERE coach_id=? AND month=? "
                                               "ORDER BY date", (c["id"], month)).fetchall(),
                        "present_today": bool(present_today)})
    expenses = db.month_expense_rows(con, month, st)
    expenses = sorted(expenses, key=lambda r: (r["kind"], r["date"]), reverse=True)
    breakdown = db.expenses_by_category(con, month, st)
    # last month's expenses, so recurring ones (court rent…) can be copied in one tap
    prev_month = _shift_month(date.fromisoformat(month + "-01"), -1).strftime("%Y-%m")
    prev_count = con.execute("SELECT COUNT(*) c FROM expenses WHERE date LIKE ? AND COALESCE(recurring,0)=0",
                             (prev_month + "%",)).fetchone()["c"]
    months = month_options(con)
    if month not in months:
        months.insert(0, month)
    con.close()
    return render_template("finance.html", fin=fin, coaches=coaches, expenses=expenses,
                           breakdown=breakdown, categories=EXPENSE_CATEGORIES,
                           prev_month=prev_month, prev_count=prev_count,
                           month=month, months=months, today=today, projection=projection,
                           owed=owed, balance=balance, weekly=weekly, runway=runway,
                           sessions_held=sessions_held, is_current=is_current,
                           salaries_owed=salaries_owed, presets=presets, today_costs=today_costs,
                           finance_reset=st.get("finance_reset"), can_restart=db.can_restart(st))


@app.route("/finance/restart", methods=["POST"])
@require_role("admin")
def finance_restart():
    """Count money from zero starting now. Nothing is deleted."""
    con = db.get_db()
    db.restart_finance(con)
    con.close()
    return redirect(url_for("finance_page"))


@app.route("/coaches/save", methods=["POST"])
@require_role("admin")
def coaches_save():
    f = request.form
    con = db.get_db()
    cid = f.get("id")
    vals = (f.get("name", "").strip(), (f.get("phone") or "").strip(),
            f.get("salary_type") or "monthly", float(f.get("salary_amount") or 0),
            1 if f.get("active") else 0)
    if cid:
        con.execute("UPDATE coaches SET name=?,phone=?,salary_type=?,salary_amount=?,active=? WHERE id=?",
                    vals + (cid,))
    else:
        con.execute("INSERT INTO coaches (name,phone,salary_type,salary_amount,active,join_date) "
                    "VALUES (?,?,?,?,?,?)", vals + (date.today().isoformat(),))
    con.commit()
    con.close()
    return redirect(url_for("finance_page"))


@app.route("/coaches/<int:cid>/delete", methods=["POST"])
@require_role("admin")
def coaches_delete(cid):
    con = db.get_db()
    has_att = con.execute("SELECT 1 FROM coach_attendance WHERE coach_id=? LIMIT 1", (cid,)).fetchone() or \
        con.execute("SELECT 1 FROM salary_payouts WHERE coach_id=? LIMIT 1", (cid,)).fetchone()
    if has_att:
        con.execute("UPDATE coaches SET active=0 WHERE id=?", (cid,))  # keep history
    else:
        con.execute("DELETE FROM coaches WHERE id=?", (cid,))
    con.commit()
    con.close()
    return redirect(url_for("finance_page"))


@app.route("/api/coaches")
@require_role("admin", "coach")
def api_coaches_day():
    """Active coaches and whether each worked on a date (attendance sheet strip)."""
    on = _iso(request.args.get("date")) or date.today().isoformat()
    con = db.get_db()
    rows = [{"id": c["id"], "name": c["name"], "present": bool(con.execute(
        "SELECT 1 FROM coach_attendance WHERE coach_id=? AND session_date=?", (c["id"], on)).fetchone())}
        for c in con.execute("SELECT * FROM coaches WHERE active=1 ORDER BY name").fetchall()]
    con.close()
    return jsonify({"date": on, "coaches": rows})


@app.route("/coaches/<int:cid>/pay", methods=["POST"])
@require_role("admin")
def coach_pay(cid):
    """Record a salary handed to a coach for a month (amount defaults to what's left)."""
    f = request.form
    month = (f.get("month") or date.today().strftime("%Y-%m"))[:7]
    con = db.get_db()
    c = con.execute("SELECT * FROM coaches WHERE id=?", (cid,)).fetchone()
    if c:
        try:
            amount = float(f.get("amount") or 0)
        except ValueError:
            amount = 0
        if amount <= 0:
            amount = db.salary_status(con, c, month)["left"]
        if amount > 0:
            con.execute("INSERT INTO salary_payouts (coach_id, month, amount, date, method) VALUES (?,?,?,?,?)",
                        (cid, month, amount, _iso(f.get("date")) or date.today().isoformat(),
                         f.get("method") or "cash"))
            con.commit()
    con.close()
    return redirect(url_for("finance_page", month=month) + "#coaches")


@app.route("/salary/<int:sid>/delete", methods=["POST"])
@require_role("admin")
def salary_delete(sid):
    con = db.get_db()
    row = con.execute("SELECT month FROM salary_payouts WHERE id=?", (sid,)).fetchone()
    con.execute("DELETE FROM salary_payouts WHERE id=?", (sid,))
    con.commit()
    con.close()
    return redirect(url_for("finance_page", month=row["month"] if row else None) + "#coaches")


@app.route("/expenses/session-log", methods=["POST"])
@require_role("admin")
def expenses_session_log():
    """Log one session's bookings and water with quantities."""
    f = request.form
    on = _iso(f.get("date")) or date.today().isoformat()
    st = db.get_settings()
    qty = {p["key"]: f.get("qty_" + p["key"]) for p in st.get("cost_presets") or []}
    con = db.get_db()
    db.log_session_costs(con, on, qty, st)
    con.close()
    return redirect(f.get("back") or url_for("finance_page", month=on[:7]))


@app.route("/coaches/<int:cid>/present", methods=["POST"])
@require_role("admin", "coach")
def coach_present(cid):
    """Toggle a coach's attendance for a date (default today)."""
    con = db.get_db()
    data = request.get_json(silent=True) or {}
    today = _iso(data.get("date") or request.form.get("date")) or date.today().isoformat()
    row = con.execute("SELECT id FROM coach_attendance WHERE coach_id=? AND session_date=?",
                      (cid, today)).fetchone()
    if row:
        con.execute("DELETE FROM coach_attendance WHERE id=?", (row["id"],))
        present = False
    else:
        con.execute("INSERT INTO coach_attendance (coach_id, session_date) VALUES (?,?)", (cid, today))
        present = True
    con.commit()
    con.close()
    return jsonify({"ok": True, "present": present})


@app.route("/expenses/save", methods=["POST"])
@require_role("admin")
def expenses_save():
    f = request.form
    con = db.get_db()
    con.execute("INSERT INTO expenses (date, category, amount, note, recurring) VALUES (?,?,?,?,?)",
                (_iso(f.get("date")) or date.today().isoformat(), (f.get("category") or "other").strip(),
                 float(f.get("amount") or 0), (f.get("note") or "").strip(), _exp_kind(f)))
    con.commit()
    con.close()
    return redirect(url_for("finance_page", month=(f.get("date") or "")[:7] or None))


@app.route("/expenses/<int:eid>/edit", methods=["POST"])
@require_role("admin")
def expenses_edit(eid):
    """Correct an expense (wrong amount, category, date or description)."""
    f = request.form
    con = db.get_db()
    e = con.execute("SELECT * FROM expenses WHERE id=?", (eid,)).fetchone()
    if e:
        new_date, kind = _iso(f.get("date")) or e["date"], _exp_kind(f)
        con.execute("UPDATE expenses SET date=?, category=?, amount=?, note=?, recurring=?, settled=? WHERE id=?",
                    (new_date,
                     (f.get("category") or e["category"] or "other").strip(),
                     float(f.get("amount") or e["amount"]),
                     (f.get("note") if f.get("note") is not None else e["note"]).strip(),
                     kind, db.settled_after_edit(e["settled"], new_date, kind), eid))
        con.commit()
    month = (f.get("date") or (e["date"] if e else ""))[:7]
    con.close()
    return redirect(url_for("finance_page", month=month or None))


def _exp_kind(f):
    """once / monthly / session -> expenses.recurring (0/1/2)."""
    return {"monthly": db.EXP_MONTHLY, "session": db.EXP_PER_SESSION}.get(
        f.get("kind") or ("monthly" if f.get("recurring") else ""), db.EXP_ONCE)


@app.route("/expenses/<int:eid>/stop", methods=["POST"])
@require_role("admin")
def expenses_stop(eid):
    """End a monthly / per-session expense from today (history stays intact)."""
    con = db.get_db()
    con.execute("UPDATE expenses SET end_date=? WHERE id=?",
                (_iso(request.form.get("date")) or date.today().isoformat(), eid))
    con.commit()
    con.close()
    return redirect(request.referrer or url_for("finance_page"))


@app.route("/expenses/<int:eid>/resume", methods=["POST"])
@require_role("admin")
def expenses_resume(eid):
    con = db.get_db()
    con.execute("UPDATE expenses SET end_date=NULL WHERE id=?", (eid,))
    con.commit()
    con.close()
    return redirect(request.referrer or url_for("finance_page"))


@app.route("/expenses/<int:eid>/delete", methods=["POST"])
@require_role("admin")
def expenses_delete(eid):
    con = db.get_db()
    con.execute("DELETE FROM expenses WHERE id=?", (eid,))
    con.commit()
    con.close()
    return redirect(request.referrer or url_for("finance_page"))


@app.route("/expenses/copy", methods=["POST"])
@require_role("admin")
def expenses_copy():
    """Copy last month's expenses into this month (court rent and other regulars)."""
    src = request.form.get("from_month")
    dst = request.form.get("to_month")
    if not src or not dst:
        return redirect(url_for("finance_page"))
    con = db.get_db()
    rows = con.execute("SELECT * FROM expenses WHERE date LIKE ? AND COALESCE(recurring,0)=0 AND session_id IS NULL",
                       (src + "%",)).fetchall()
    for r in rows:
        day = (r["date"] or "")[8:10] or "01"
        # clamp the day so e.g. the 31st doesn't fall outside a shorter month
        y, m = int(dst[:4]), int(dst[5:7])
        last_day = (_shift_month(date(y, m, 1), 1) - timedelta(days=1)).day
        new_date = f"{dst}-{min(int(day), last_day):02d}"
        con.execute("INSERT INTO expenses (date, category, amount, note) VALUES (?,?,?,?)",
                    (new_date, r["category"], r["amount"], r["note"]))
    con.commit()
    con.close()
    return redirect(url_for("finance_page", month=dst))


# ---------------- events (schools, outdoor, collabs, sponsorships) ----------------

EVENT_KINDS = ["school", "outdoor", "indoor", "tournament", "collab", "sponsorship", "other"]


@app.route("/events")
@require_role("admin", "coach")
def events_page():
    """Every coach sees the schedule; only the admin adds or edits."""
    con = db.get_db()
    today = date.today().isoformat()
    upcoming = con.execute("SELECT * FROM events WHERE date>=? AND kind IS NOT 'income' ORDER BY date, start_time", (today,)).fetchall()
    past = con.execute("SELECT * FROM events WHERE date<? AND kind IS NOT 'income' ORDER BY date DESC, start_time DESC LIMIT 20",
                       (today,)).fetchall()
    con.close()
    return render_template("events.html", upcoming=upcoming, past=past, kinds=EVENT_KINDS, today=today)


@app.route("/events/save", methods=["POST"])
@require_role("admin")
def events_save():
    f = request.form
    title = (f.get("title") or "").strip()
    on = _iso(f.get("date"))
    if title and on:
        try:
            amount = float(f.get("amount")) if (f.get("amount") or "").strip() else None
        except ValueError:
            amount = None
        kind = f.get("kind") if f.get("kind") in EVENT_KINDS else "other"
        vals = (title, kind, (f.get("partner") or "").strip(), (f.get("location") or "").strip(), on,
                (f.get("start_time") or "").strip()[:5], (f.get("end_time") or "").strip()[:5], amount,
                (f.get("notes") or "").strip())
        con = db.get_db()
        if f.get("id"):
            con.execute("UPDATE events SET title=?, kind=?, partner=?, location=?, date=?, start_time=?, "
                        "end_time=?, amount=?, notes=?, settled=CASE WHEN ?>? THEN 0 ELSE settled END WHERE id=?",
                        vals + (on, date.today().isoformat(), f.get("id")))   # postponed past a finance restart: counts again
        else:
            con.execute("INSERT INTO events (title, kind, partner, location, date, start_time, end_time, amount, notes) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", vals)
        con.commit()
        con.close()
    return redirect(url_for("events_page"))


@app.route("/events/<int:eid>/delete", methods=["POST"])
@require_role("admin")
def events_delete(eid):
    con = db.get_db()
    con.execute("DELETE FROM events WHERE id=?", (eid,))
    con.commit()
    con.close()
    return redirect(url_for("events_page"))


# ---------------- excel ----------------

@app.route("/export/all")
@require_role("admin")
def export_all():
    con = db.get_db()
    data = excel_io.export_all(con)
    con.close()
    return send_file(io.BytesIO(data), as_attachment=True,
                     download_name=f"dream-academy-{date.today().isoformat()}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/import/template")
@require_role("admin")
def import_template():
    return send_file(io.BytesIO(excel_io.players_template()), as_attachment=True,
                     download_name="players-template.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/import/players", methods=["POST"])
@require_role("admin")
def import_players():
    file = request.files.get("file")
    if not file:
        return redirect(url_for("players_page"))
    con = db.get_db()
    imported, skipped, errors = excel_io.import_players(con, file, db.suggest_group, filename=file.filename)
    con.close()
    msg = translate(current_lang(), "import_msg", i=imported, s=skipped)
    if errors:
        msg += " " + translate(current_lang(), "import_errors") + " | ".join(errors[:5])
    return render_template("import_result.html", msg=msg)


# ---------------- QR / connection info ----------------

@app.route("/qr")
@require_role("admin")
def qr_page():
    base = coach_access_url()
    url = base + url_for("login", **{"as": "staff"})
    import base64
    import qrcode
    import qrcode.image.svg
    # SVG needs no Pillow and stays sharp when printed for the gym wall
    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf)
    b64 = base64.b64encode(buf.getvalue()).decode()
    return render_template("qr.html", url=url, qr_b64=b64, tunnel=(base != f"http://{get_local_ip()}:8000"))


def coach_access_url():
    """The URL coaches should use to reach this app: the real public hostname
    when reached through one (e.g. PythonAnywhere), else the Cloudflare tunnel
    if running, else the laptop's LAN IP for same-WiFi access."""
    host = (request.host or "").split(":")[0]
    if host not in ("127.0.0.1", "localhost", "::1") and not host.startswith("192.168.") \
            and not host.startswith("10.") and host != get_local_ip():
        return request.url_root.rstrip("/")
    return PUBLIC_URL["url"] or f"http://{get_local_ip()}:8000"


def get_local_ip():
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


# ---------------- cloudflared tunnel ----------------

def start_tunnel():
    """Start a Cloudflare quick tunnel if cloudflared.exe exists next to app.py."""
    exe = os.path.join(BASE_DIR, "cloudflared.exe")
    if not os.path.exists(exe):
        print("[i] cloudflared.exe not found - public link disabled. "
              "Download it from https://github.com/cloudflare/cloudflared/releases and place it next to app.py")
        return
    def run():
        proc = subprocess.Popen(
            [exe, "tunnel", "--url", "http://127.0.0.1:8000", "--no-autoupdate"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        for line in proc.stdout:
            m = re.search(r"(https://[a-z0-9-]+\.trycloudflare\.com)", line)
            if m and not PUBLIC_URL["url"]:
                PUBLIC_URL["url"] = m.group(1)
                print("\n" + "=" * 60)
                print(f"  Public URL ready:\n  {PUBLIC_URL['url']}")
                print(f"  Open the QR page on the laptop: http://127.0.0.1:8000/qr")
                print("=" * 60 + "\n")
    threading.Thread(target=run, daemon=True).start()


# idempotent, also covers WSGI hosting where __main__ never runs
db.init_db()

if __name__ == "__main__":
    db.backup_db()
    print("\nDream Academy Manager")
    print(f"   On this laptop:   http://127.0.0.1:8000")
    print(f"   On same network:  http://{get_local_ip()}:8000")
    start_tunnel()
    app.run(host="0.0.0.0", port=8000, debug=False)
