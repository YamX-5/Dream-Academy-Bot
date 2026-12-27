# -*- coding: utf-8 -*-
"""Dream Academy Manager, SQLite layer: schema, seed data, helpers, backups."""
import copy
import json
import os
import secrets
import shutil
import sqlite3
import time
import unicodedata
from datetime import date, datetime, timedelta
from contextvars import ContextVar
from functools import lru_cache

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "academy.db")
BACKUP_DIR = os.path.join(BASE_DIR, "backups")

DEFAULT_SETTINGS = {
    "monthly_price": 20,
    "sessions_per_month": 12,
    "expiry_days": 35,
    "deduct_on_absence": False,
    "training_days": ["Sunday", "Tuesday", "Thursday"],
    "academy_phone": "",
    "coach_pin": "1234",
    "admin_pin": "0000",
    "template_renewal": "مرحبا، اشتراك [الاسم] بأكاديمية Dream Academy قرّب يخلص (ضل [X] حصص). للتجديد: [السعر] دينار بالشهر. يعطيكم العافية.",
    "template_absence": "مرحبا، لاحظنا غياب [الاسم] عن تمرين اليوم, إن شاء الله كل شي تمام؟",
    # subscription bundles the admin can pick at renewal
    "bundles": [
        {"name_en": "Monthly", "name_ar": "شهري", "sessions": 12, "price": 20},
        {"name_en": "8 sessions", "name_ar": "8 حصص", "sessions": 8, "price": 15},
        {"name_en": "Single", "name_ar": "حصة", "sessions": 1, "price": 3},
    ],
    # training-day schedule over time: [{"from": "YYYY-MM-DD", "days": [...]}].
    # Empty = training_days applies to all dates. Changing days "from a date"
    # appends an entry so past sessions keep their original schedule.
    "schedule_history": [],
    # whole-academy days off (Eid, court closed): [{"date": "YYYY-MM-DD", "note": ""}]
    "closed_days": [],
    # cash in the box before the app started tracking (for the running balance)
    "opening_balance": 0,
    # quick "log a session" costs: each is priced per booking / per unit and
    # entered with a quantity (3 groups = 3 court bookings)
    "cost_presets": [
        {"key": "court", "name_en": "Court booking", "name_ar": "حجز ملعب", "price": 5, "category": "court_rent"},
        {"key": "court_lights", "name_en": "Court + lights", "name_ar": "ملعب مع إنارة", "price": 10, "category": "court_rent"},
        {"key": "water", "name_en": "Water", "name_ar": "مي", "price": 1.5, "category": "water"},
        {"key": "water_cold", "name_en": "Water (cold day)", "name_ar": "مي (يوم بارد)", "price": 1, "category": "water"},
    ],
}

SEED_GROUPS = [
    ("أشبال", "Kids (U-10)", 5, 9, "mixed", "Sun/Tue/Thu", "4:00-5:30"),
    ("ناشئين", "Juniors (U-14)", 10, 13, "M", "Sun/Tue/Thu", "5:30-7:00"),
    ("شباب", "Youth (U-18)", 14, 17, "M", "Sun/Tue/Thu", "7:00-8:30"),
    ("رجال", "Men", 18, 99, "M", "Sun/Tue/Thu", "8:30-10:00"),
    ("سيدات", "Ladies", 14, 99, "F", "Sun/Tue/Thu", "3:00-4:00"),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name_ar TEXT NOT NULL,
    name_en TEXT NOT NULL,
    min_age INTEGER DEFAULT 0,
    max_age INTEGER DEFAULT 99,
    gender TEXT DEFAULT 'mixed',
    schedule_days TEXT DEFAULT 'Sun/Tue/Thu',
    time_slot TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS players (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name TEXT NOT NULL,
    birth_date TEXT,
    gender TEXT DEFAULT 'M',
    phone TEXT DEFAULT '',
    guardian_name TEXT DEFAULT '',
    guardian_phone TEXT DEFAULT '',
    group_id INTEGER REFERENCES groups(id),
    join_date TEXT,
    notes TEXT DEFAULT '',
    photo TEXT DEFAULT '',
    status TEXT DEFAULT 'active',          -- active / frozen / left
    trial_used INTEGER DEFAULT 0,
    frozen_at TEXT                          -- date freezing started (NULL if not frozen)
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL REFERENCES players(id),
    start_date TEXT NOT NULL,
    sessions_total INTEGER DEFAULT 12,
    sessions_used INTEGER DEFAULT 0,
    price REAL DEFAULT 20,
    expiry_date TEXT NOT NULL,
    status TEXT DEFAULT 'active'            -- active / expired / finished
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL REFERENCES players(id),
    subscription_id INTEGER REFERENCES subscriptions(id),
    amount REAL NOT NULL,
    date TEXT NOT NULL,
    method TEXT DEFAULT 'cash',             -- cash / cliq / other
    note TEXT DEFAULT '',
    receipt_no TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS attendance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL REFERENCES players(id),
    session_date TEXT NOT NULL,
    group_id INTEGER REFERENCES groups(id),
    status TEXT NOT NULL,                   -- present / absent / excused
    marked_by TEXT DEFAULT '',
    marked_at TEXT,
    deducted INTEGER DEFAULT 0,             -- did this row consume a session?
    unpaid INTEGER DEFAULT 0,               -- present with no active subscription
    UNIQUE(player_id, session_date)
);
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS coaches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    phone TEXT DEFAULT '',
    salary_type TEXT DEFAULT 'monthly',    -- monthly / session
    salary_amount REAL DEFAULT 0,
    active INTEGER DEFAULT 1,
    join_date TEXT
);
CREATE TABLE IF NOT EXISTS coach_attendance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    coach_id INTEGER NOT NULL REFERENCES coaches(id),
    session_date TEXT NOT NULL,
    UNIQUE(coach_id, session_date)
);
CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    category TEXT DEFAULT 'other',
    amount REAL NOT NULL,
    note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS salary_payouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    coach_id INTEGER NOT NULL REFERENCES coaches(id),
    month TEXT NOT NULL,                   -- YYYY-MM the salary is for
    amount REAL NOT NULL,
    date TEXT NOT NULL,                    -- day the money was handed over
    method TEXT DEFAULT 'cash'
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    kind TEXT DEFAULT 'other',             -- school / outdoor / indoor / tournament / collab / sponsorship / other
    partner TEXT DEFAULT '',               -- school, sponsor or collab partner name
    location TEXT DEFAULT '',
    date TEXT NOT NULL,
    start_time TEXT DEFAULT '',
    end_time TEXT DEFAULT '',
    amount REAL,                           -- sponsorship / fee in JD (optional)
    notes TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS player_freezes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL REFERENCES players(id),
    start_date TEXT NOT NULL,              -- first frozen day
    end_date TEXT                          -- first active day again (NULL = still frozen)
);
CREATE TABLE IF NOT EXISTS login_fails (
    key TEXT PRIMARY KEY,
    n INTEGER NOT NULL,
    last REAL NOT NULL
);
"""

# expenses.recurring values
EXP_ONCE, EXP_MONTHLY, EXP_PER_SESSION = 0, 1, 2


# The settings, while a page is only being read (GET), else None. A reading connection then
# takes the file lock once instead of once per query, which matters on a web host's network
# disk. The settings are loaded up front because a page must never open a second connection
# while it holds that lock: next to a waiting writer the two would block each other.
READING = ContextVar("reading", default=None)


def start_request(reading):
    READING.set(None)
    if reading:
        READING.set(get_settings())


def get_db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    if READING.get() is not None:
        con.execute("BEGIN")
    return con


def init_db():
    con = get_db()
    con.executescript(SCHEMA)
    _migrate(con)
    if con.execute("SELECT COUNT(*) c FROM groups").fetchone()["c"] == 0:
        con.executemany(
            "INSERT INTO groups (name_ar,name_en,min_age,max_age,gender,schedule_days,time_slot) VALUES (?,?,?,?,?,?,?)",
            SEED_GROUPS,
        )
    if con.execute("SELECT COUNT(*) c FROM settings").fetchone()["c"] == 0:
        con.execute("INSERT INTO settings (id, data) VALUES (1, ?)", (json.dumps(DEFAULT_SETTINGS),))
    # salary Due/Paid tracking starts the month this version first ran: earlier
    # months were settled outside the app and must not show up as owed
    row = con.execute("SELECT data FROM settings WHERE id=1").fetchone()
    data = json.loads(row["data"])
    if "salary_tracking_from" not in data:
        data["salary_tracking_from"] = date.today().strftime("%Y-%m")
        con.execute("UPDATE settings SET data=? WHERE id=1", (json.dumps(data, ensure_ascii=False),))
    ensure_accounts(con)
    con.commit()
    con.close()


def _migrate(con):
    """Add columns introduced after the first release, without touching existing data."""
    cols = {r["name"] for r in con.execute("PRAGMA table_info(players)").fetchall()}
    if "added_by" not in cols:
        con.execute("ALTER TABLE players ADD COLUMN added_by TEXT DEFAULT ''")
    acols = {r["name"] for r in con.execute("PRAGMA table_info(attendance)").fetchall()}
    if "trial" not in acols:
        con.execute("ALTER TABLE attendance ADD COLUMN trial INTEGER DEFAULT 0")
    scols = {r["name"] for r in con.execute("PRAGMA table_info(subscriptions)").fetchall()}
    if "paused_days" not in scols:
        con.execute("ALTER TABLE subscriptions ADD COLUMN paused_days INTEGER DEFAULT 0")
    try:
        ecols = {r["name"] for r in con.execute("PRAGMA table_info(expenses)").fetchall()}
        if ecols and "recurring" not in ecols:
            con.execute("ALTER TABLE expenses ADD COLUMN recurring INTEGER DEFAULT 0")
        if ecols and "end_date" not in ecols:
            con.execute("ALTER TABLE expenses ADD COLUMN end_date TEXT")
        if ecols and "qty" not in ecols:
            con.execute("ALTER TABLE expenses ADD COLUMN qty REAL DEFAULT 1")
            con.execute("ALTER TABLE expenses ADD COLUMN unit_price REAL")
    except Exception:
        pass
    # settled: 0 = counts now, 1 = before the finance restart (earlier month: still in
    # that month's history), 2 = before the restart, in the restart month (hidden)
    for table in ("payments", "expenses", "salary_payouts", "events"):
        if "settled" not in {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}:
            con.execute(f"ALTER TABLE {table} ADD COLUMN settled INTEGER NOT NULL DEFAULT 0")
    # player logins: pw_hash NULL = still on the default password
    for col in ("username", "pw_hash", "pw_stamp"):
        if col not in cols:
            con.execute(f"ALTER TABLE players ADD COLUMN {col} TEXT")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_players_username ON players(username)")
    # real sessions: what was actually announced or held. groups = "1,3", empty = everyone.
    # auto = made by an attendance mark, so it goes away with its last mark
    con.execute("""CREATE TABLE IF NOT EXISTS sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL, time TEXT DEFAULT '', place TEXT DEFAULT '',
        groups TEXT DEFAULT '', auto INTEGER DEFAULT 0, cancelled INTEGER DEFAULT 0)""")
    con.execute("""CREATE TABLE IF NOT EXISTS push_subs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, player_id INTEGER NOT NULL REFERENCES players(id), endpoint TEXT NOT NULL,
        p256dh TEXT NOT NULL, auth TEXT NOT NULL, lang TEXT DEFAULT 'en', UNIQUE(player_id, endpoint))""")
    # players who said they can't come to an announced session
    con.execute("CREATE TABLE IF NOT EXISTS session_away (session_id INTEGER, player_id INTEGER, PRIMARY KEY (session_id, player_id))")
    # the group a player was in until a date, so moving them never rewrites old sessions
    con.execute("""CREATE TABLE IF NOT EXISTS player_groups (
        player_id INTEGER NOT NULL, group_id INTEGER, until TEXT NOT NULL)""")
    con.execute("""CREATE TRIGGER IF NOT EXISTS trg_player_group AFTER UPDATE OF group_id ON players
        WHEN OLD.group_id IS NOT NEW.group_id BEGIN
        INSERT INTO player_groups VALUES (OLD.id, OLD.group_id, date('now','localtime')); END""")
    # flex: 0 = counted by the weekly calendar, 1 = by real sessions, 2 = the same, queued behind another package
    if "flex" not in {r["name"] for r in con.execute("PRAGMA table_info(subscriptions)")}:
        con.execute("ALTER TABLE subscriptions ADD COLUMN flex INTEGER NOT NULL DEFAULT 0")
    if "session_id" not in {r["name"] for r in con.execute("PRAGMA table_info(expenses)")}:
        con.execute("ALTER TABLE expenses ADD COLUMN session_id INTEGER")
    for table in ("subscriptions", "payments", "player_freezes"):
        con.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_player ON {table}(player_id)")
    # players frozen before freeze periods existed get an open freeze row
    for p in con.execute("SELECT id, frozen_at FROM players WHERE status='frozen' AND frozen_at IS NOT NULL").fetchall():
        has = con.execute("SELECT 1 FROM player_freezes WHERE player_id=? AND end_date IS NULL",
                          (p["id"],)).fetchone()
        if not has:
            con.execute("INSERT INTO player_freezes (player_id, start_date) VALUES (?,?)",
                        (p["id"], p["frozen_at"]))
    # a frozen player marked present must never count as an unpaid session
    con.execute(
        "UPDATE attendance SET unpaid=0 WHERE unpaid=1 AND EXISTS (SELECT 1 FROM player_freezes f "
        "WHERE f.player_id=attendance.player_id AND attendance.session_date >= f.start_date "
        "AND (f.end_date IS NULL OR attendance.session_date < f.end_date))")


def get_settings():
    """The saved settings, plus `_sessions`: every real session as (date, group ids)."""
    if READING.get() is not None:
        held = READING.get()
        return {**copy.deepcopy({k: v for k, v in held.items() if k != "_sessions"}), "_sessions": held["_sessions"]}
    con = get_db()
    row = con.execute("SELECT data FROM settings WHERE id=1").fetchone()
    real = load_sessions(con)
    con.close()
    data = dict(DEFAULT_SETTINGS)
    if row:
        data.update(json.loads(row["data"]))
    data["_sessions"] = real
    return data


def load_sessions(con):
    return tuple((_d(r["date"]), frozenset(int(g) for g in r["groups"].split(",") if g))
                 for r in con.execute("SELECT date, groups FROM sessions WHERE cancelled=0 ORDER BY date"))


def save_settings(data):
    data = {k: v for k, v in data.items() if not k.startswith("_")}
    con = get_db()
    con.execute("UPDATE settings SET data=? WHERE id=1", (json.dumps(data, ensure_ascii=False),))
    con.commit()
    con.close()


# ---------- business helpers ----------

def today_str():
    return date.today().isoformat()


_WD = {"Monday": 0, "Tuesday": 1, "Wednesday": 2, "Thursday": 3,
       "Friday": 4, "Saturday": 5, "Sunday": 6}
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_EPOCH = date(2000, 1, 1)


def _d(v):
    return v if isinstance(v, date) else date.fromisoformat(v)


# ----- training-day schedule (changes over time) -----

def schedule_entries(settings=None):
    """The schedule as [(from_date, {weekday ints})], oldest first. Each entry
    applies from its date until the next entry starts."""
    settings = settings or get_settings()
    out = []
    for e in settings.get("schedule_history") or []:
        try:
            out.append((_d(e["from"]), {_WD[x] for x in e.get("days", []) if x in _WD}))
        except (KeyError, ValueError, TypeError):
            continue
    out.sort(key=lambda x: x[0])
    if not out:
        out = [(_EPOCH, {_WD[x] for x in (settings.get("training_days") or []) if x in _WD})]
    return out


def weekdays_on(entries, d):
    cur = entries[0][1] if entries else set()
    for frm, wds in entries:
        if frm <= d:
            cur = wds
        else:
            break
    return cur


def closed_dates(settings=None):
    settings = settings or get_settings()
    out = set()
    for c in settings.get("closed_days") or []:
        try:
            out.add(_d(c["date"] if isinstance(c, dict) else c))
        except (KeyError, ValueError, TypeError):
            continue
    return out


def training_weekdays(settings=None):
    """Weekday ints (0=Mon) the academy trains on today."""
    return weekdays_on(schedule_entries(settings), date.today())


def days_on(settings, d):
    """Training-day names in force on date d."""
    wds = weekdays_on(schedule_entries(settings), _d(d))
    return [n for n in WEEKDAY_NAMES if _WD[n] in wds]


def set_training_days(settings, days, effective_from):
    """Change the training days from `effective_from` onward. Earlier dates keep
    the schedule they actually had, so past session counts never move."""
    days = [d for d in WEEKDAY_NAMES if d in set(days)]
    hist = list(settings.get("schedule_history") or [])
    if not hist:
        hist = [{"from": _EPOCH.isoformat(), "days": list(settings.get("training_days") or [])}]
    if days_on({**settings, "schedule_history": hist}, effective_from) != days:
        hist = [h for h in hist if h["from"] < effective_from]
        hist.append({"from": effective_from, "days": days})
    settings["schedule_history"] = hist
    settings["training_days"] = days_on(settings, date.today())
    return settings


def is_training_day(d, settings=None):
    settings = settings or get_settings()
    d = _d(d)
    if flex_from(settings) and d >= flex_from(settings):
        return any(x == d for x, _ in settings["_sessions"])
    return d.weekday() in weekdays_on(schedule_entries(settings), d) and d not in closed_dates(settings)


def scheduled_session_dates(start_iso, count, wds):
    """The next `count` dates on/after start_iso whose weekday is in wds (fixed schedule)."""
    if not wds or count <= 0:
        return []
    d = _d(start_iso)
    out = []
    for _ in range(count * 12 + 90):
        if d.weekday() in wds:
            out.append(d)
            if len(out) >= count:
                break
        d += timedelta(days=1)
    return out


def session_dates(start, count, settings=None, freezes=()):
    """The next `count` real sessions on/after `start`: training days per the
    schedule in force on each date, minus closed days and the player's freezes."""
    settings = settings or get_settings()
    return list(_session_dates(_d(start), count, tuple((d, frozenset(w)) for d, w in schedule_entries(settings)),
                               frozenset(closed_dates(settings)), tuple(freezes), date.today()))


@lru_cache(maxsize=8192)
def _session_dates(d, count, entries, closed, freezes, today):
    """Pure walk over the calendar. One page asks for the same package many times;
    `today` is in the key because an open freeze runs up to today."""
    if count <= 0 or not any(w for _, w in entries):
        return ()
    skip = _freeze_skipper(freezes)
    out = []
    for _ in range(3660):
        if d.weekday() in weekdays_on(entries, d) and d not in closed and not (skip and skip(d)):
            out.append(d)
            if len(out) >= count:
                break
        d += timedelta(days=1)
    return tuple(out)


def flex_from(settings):
    """First day counted by real sessions (start of the month it was switched on), or None."""
    v = settings.get("flex_from")
    return _d(v) if v else None


def sessions_between(d1, d2, settings=None):
    """Every training session date in [d1, d2] (inclusive). Once real sessions are on,
    those count; days not announced yet are guessed from the usual weekdays."""
    settings = settings or get_settings()
    ff = flex_from(settings)
    if ff and _d(d2) >= ff:
        d1, d2 = _d(d1), _d(d2)
        before = sessions_between(d1, ff - timedelta(days=1), {**settings, "flex_from": None}) if d1 < ff else []
        real = {d for d, _ in settings["_sessions"] if max(d1, ff) <= d <= d2}
        guess = sessions_between(max(d1, date.today() + timedelta(days=1)), d2, {**settings, "flex_from": None})
        return before + sorted(real.union(guess))
    entries = schedule_entries(settings)
    closed = closed_dates(settings)
    d, end, out = _d(d1), _d(d2), []
    while d <= end:
        if d.weekday() in weekdays_on(entries, d) and d not in closed:
            out.append(d)
        d += timedelta(days=1)
    return out


# ----- freezes -----

def freeze_ranges(con, player_id):
    """[(start, end_exclusive_or_None)] for a player, oldest first."""
    rows = con.execute("SELECT start_date, end_date FROM player_freezes WHERE player_id=? ORDER BY start_date",
                       (player_id,)).fetchall()
    return [(_d(r["start_date"]), _d(r["end_date"]) if r["end_date"] else None) for r in rows]


def _freeze_skipper(ranges):
    """skip(d) for session math. An open freeze covers its start up to today;
    future sessions are projected as if the player returns tomorrow."""
    if not ranges:
        return None
    today = date.today()

    def skip(d):
        for s, e in ranges:
            if d >= s and (d < e if e else d <= max(today, s)):
                return True
        return False
    return skip


def frozen_on(con, player_id, d):
    sk = _freeze_skipper(freeze_ranges(con, player_id))
    return bool(sk and sk(_d(d)))


# ----- subscriptions -----

def sub_progress(con, sub, settings=None, freezes=None):
    """Calendar-based progress for a subscription.

    Sessions are the next `sessions_total` training days from start_date, using
    the schedule in force on each date and skipping closed days and the player's
    freeze periods. A session is consumed when its date passes, attended or not.
    Returns {total, used, left, expiry, days_left, active, dates}.
    """
    settings = settings or get_settings()
    if sub["flex"]:
        return flex_progress(con, sub["player_id"], settings, freezes)[sub["id"]]
    total = int(sub["sessions_total"] or 0)
    # legacy: freezes before player_freezes existed shifted the calendar by N days
    paused = int(sub["paused_days"]) if ("paused_days" in sub.keys() and sub["paused_days"]) else 0
    today = date.today()
    sched = session_dates(sub["start_date"], total, settings,
                          freeze_ranges(con, sub["player_id"]) if freezes is None else freezes)
    if sched:
        expiry_iso = (sched[-1] + timedelta(days=paused)).isoformat()
        cutoff = today - timedelta(days=paused)
        used = max(0, min(total, sum(1 for s in sched if s <= cutoff)))
    else:
        used = max(0, min(total, int(sub["sessions_used"] or 0)))
        expiry_iso = sub["expiry_date"]
    left = total - used
    exp = _d(expiry_iso)
    return {"total": total, "used": used, "left": left, "expiry": expiry_iso,
            "days_left": (exp - today).days, "active": today <= exp,
            "dates": sched, "start": sub["start_date"]}


def player_session_dates(con, player_id, settings):
    """Real session dates for the group the player was in on each date.
    With no group set, every session counts, as the weekly calendar did."""
    p = con.execute("SELECT group_id FROM players WHERE id=?", (player_id,)).fetchone()
    old = con.execute("SELECT group_id, until FROM player_groups WHERE player_id=? ORDER BY until, rowid", (player_id,)).fetchall()

    def group_on(d):
        return next((r["group_id"] for r in old if d.isoformat() < r["until"]), p["group_id"] if p else None)
    return sorted({d for d, groups in settings["_sessions"] if not groups or group_on(d) is None or group_on(d) in groups})


def flex_progress(con, player_id, settings, freezes=None):
    """{subscription id: progress} for packages counted by real sessions. Each session
    date uses up one package only, the oldest unfinished first. `dates` holds announced
    sessions only; while a package is not full its expiry is a guess from the usual days."""
    freezes = freeze_ranges(con, player_id) if freezes is None else freezes
    skip, today, day = _freeze_skipper(freezes), date.today(), timedelta(days=1)
    pool = [d for d in player_session_dates(con, player_id, settings) if not (skip and skip(d))]
    out, prev = {}, None
    for s in con.execute("SELECT * FROM subscriptions WHERE player_id=? AND flex>0 ORDER BY start_date, id",
                         (player_id,)).fetchall():
        total, start = int(s["sessions_total"] or 0), _d(s["start_date"])
        if s["flex"] == 2 and prev and len(prev["dates"]) >= prev["total"]:   # queued: starts when the one before is used up
            start = min(start, _d(prev["expiry"]) + day)
        dates = [d for d in pool if d >= start][:total]
        pool = [d for d in pool if d not in dates]
        used, missing = sum(1 for d in dates if d <= today), total - len(dates)
        last = dates[-1] if dates else start
        if missing > 0:
            base = max([today, last, start - day] + ([_d(prev["expiry"])] if prev and s["flex"] == 2 else []))
            guess = session_dates(base + day, missing, {**settings, "flex_from": None}, freezes)
            last = guess[-1] if guess else base + timedelta(days=int(settings.get("expiry_days", 35)))
        prev = out[s["id"]] = {
            "total": total, "used": used, "left": total - used, "expiry": last.isoformat(), "days_left": (last - today).days,
            "active": used < total or last >= today, "dates": dates, "start": start.isoformat()}
    return out


def get_active_subscription(con, player_id, settings=None):
    """Return the player's active subscription (most recent), keeping the stored
    sessions_used / expiry_date / status in sync with the calendar. Else None."""
    settings = settings or get_settings()
    subs = con.execute(
        "SELECT * FROM subscriptions WHERE player_id=? ORDER BY start_date DESC, id DESC",
        (player_id,)).fetchall()
    today = date.today()
    freezes = freeze_ranges(con, player_id) if subs else []
    flex = flex_progress(con, player_id, settings, freezes) if any(s["flex"] for s in subs) else {}
    progs = [(s, flex.get(s["id"]) or sub_progress(con, s, settings, freezes)) for s in subs]
    live = [s for s, p in progs if p["active"]]
    # the package running today wins; otherwise the next one waiting to start
    current = [s for s, p in progs if p["active"] and _d(p["start"]) <= today]
    current = [s for s in current if s["flex"]][-1:] or current     # real sessions use up the oldest package first
    found = current[0]["id"] if current else (live[-1]["id"] if live else None)
    changes = []
    for s, prog in progs:
        if s["id"] == found:
            new_status = "active"
        elif prog["active"]:
            new_status = "active" if _d(prog["start"]) > today or s["flex"] else "finished"
        else:
            new_status = "finished" if prog["used"] >= prog["total"] else "expired"
        # a guessed end date moves every day, so on its own it is not worth a write
        if (s["sessions_used"] != prog["used"] or s["status"] != new_status or s["start_date"] != prog["start"]
                or (s["expiry_date"] != prog["expiry"] and not s["flex"])):
            changes.append((prog["used"], prog["expiry"], new_status, prog["start"], s["id"]))
    if changes:
        con.commit()        # let go of the read lock first, so the write can wait its turn
        con.executemany("UPDATE subscriptions SET sessions_used=?, expiry_date=?, status=?, start_date=? WHERE id=?", changes)
        con.commit()
        if READING.get() is not None:
            con.execute("BEGIN")
    if not found:
        return None
    return with_live_dates(con.execute("SELECT * FROM subscriptions WHERE id=?", (found,)).fetchone(),
                           next(p for s, p in progs if s["id"] == found))


def with_live_dates(sub, prog):
    """A subscription row as a dict showing today's figures instead of the stored ones."""
    return dict(sub, sessions_used=prog["used"], expiry_date=prog["expiry"], start_date=prog["start"])


def covered_on(con, player_id, d, settings=None):
    """True if a subscription period (start .. live expiry) covers date d."""
    settings = settings or get_settings()
    d = _d(d)
    for s in con.execute("SELECT * FROM subscriptions WHERE player_id=?", (player_id,)).fetchall():
        prog = sub_progress(con, s, settings)
        if _d(prog["start"]) <= d <= _d(prog["expiry"]):
            return True
    return False


def refresh_unpaid(con, player_id, settings=None):
    """Recompute the unpaid flag on every 'present' mark of a player: unpaid means
    no subscription covered that date, it wasn't the free trial and the player
    wasn't frozen. A late (backdated) renewal therefore clears old flags."""
    settings = settings or get_settings()
    subs = con.execute("SELECT * FROM subscriptions WHERE player_id=?", (player_id,)).fetchall()
    periods = [(_d(p["start"]), _d(p["expiry"])) for p in (sub_progress(con, s, settings) for s in subs)]
    skip = _freeze_skipper(freeze_ranges(con, player_id))
    for a in con.execute("SELECT id, session_date, status, unpaid, COALESCE(trial,0) trial "
                         "FROM attendance WHERE player_id=?", (player_id,)).fetchall():
        d = _d(a["session_date"])
        covered = any(s <= d <= e for s, e in periods)
        want = 1 if (a["status"] == "present" and not a["trial"] and not covered
                     and not (skip and skip(d))) else 0
        if want != a["unpaid"]:
            con.execute("UPDATE attendance SET unpaid=? WHERE id=?", (want, a["id"]))
    con.commit()


def next_receipt_no(con):
    year = date.today().year
    prefix = f"DA-{year}-"
    row = con.execute(
        "SELECT receipt_no FROM payments WHERE receipt_no LIKE ? ORDER BY id DESC LIMIT 1", (prefix + "%",)
    ).fetchone()
    n = int(row["receipt_no"].split("-")[-1]) + 1 if row else 1
    return f"{prefix}{n:04d}"


def subscription_expiry(start_date, sessions_total, settings=None):
    """The date the subscription ends = the Nth session from the start date.
    Falls back to start + expiry_days if no training days are configured."""
    settings = settings or get_settings()
    sched = session_dates(start_date, int(sessions_total), settings)
    if sched:
        return sched[-1].isoformat()
    return (_d(start_date) + timedelta(days=int(settings.get("expiry_days", 35)))).isoformat()


def create_subscription(con, player_id, start_date, price=None, sessions_total=None,
                        method="cash", note="", amount=None, pay_date=None):
    """New subscription + payment in one flow. `price` is what the package costs,
    `amount` what was actually handed over now (less = balance owed; 0 = nothing
    paid yet, no payment row). Returns (sub_id, receipt_no or None)."""
    st = get_settings()
    price = float(price if price not in (None, "") else st["monthly_price"])
    sessions_total = int(sessions_total if sessions_total not in (None, "") else st["sessions_per_month"])
    amount = float(amount if amount not in (None, "") else price)
    expiry = subscription_expiry(start_date, sessions_total, st)
    flex = 0
    if flex_from(st):
        # queued only when it follows straight on: a start chosen for later stays there
        ends = [_d(p["expiry"]) for p in flex_progress(con, player_id, st).values() if p["used"] < p["total"]]
        flex = 2 if ends and _d(start_date) <= max(ends) + timedelta(days=1) else 1
    con.execute(
        "UPDATE subscriptions SET status='finished' WHERE player_id=? AND status='active'", (player_id,)
    )
    cur = con.execute(
        "INSERT INTO subscriptions (player_id,start_date,sessions_total,sessions_used,price,expiry_date,status,paused_days,flex) "
        "VALUES (?,?,?,0,?,?,'active',0,?)",
        (player_id, start_date, sessions_total, price, expiry, flex),
    )
    sub_id = cur.lastrowid
    receipt = None
    if amount > 0:
        receipt = next_receipt_no(con)
        con.execute(
            "INSERT INTO payments (player_id,subscription_id,amount,date,method,note,receipt_no) VALUES (?,?,?,?,?,?,?)",
            (player_id, sub_id, amount, pay_date or today_str(), method, note, receipt),
        )
    con.commit()
    get_active_subscription(con, player_id, st)
    refresh_unpaid(con, player_id, st)
    return sub_id, receipt


def add_payment(con, player_id, amount, pay_date=None, method="cash", note="", sub_id=None):
    """Record money received against a player's balance (attached to their
    latest subscription unless one is given). Returns the receipt number."""
    if sub_id is None:
        row = con.execute("SELECT id FROM subscriptions WHERE player_id=? ORDER BY start_date DESC, id DESC LIMIT 1",
                          (player_id,)).fetchone()
        sub_id = row["id"] if row else None
    receipt = next_receipt_no(con)
    con.execute(
        "INSERT INTO payments (player_id,subscription_id,amount,date,method,note,receipt_no) VALUES (?,?,?,?,?,?,?)",
        (player_id, sub_id, float(amount), pay_date or today_str(), method, note, receipt))
    con.commit()
    return receipt


def player_balance(con, player_id):
    """What the player still owes: package prices minus money received (>0 = owes)."""
    owed = con.execute("SELECT COALESCE(SUM(price),0) s FROM subscriptions WHERE player_id=?",
                       (player_id,)).fetchone()["s"]
    paid = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE player_id=?",
                       (player_id,)).fetchone()["s"]
    return round(owed - paid, 2)


def update_subscription(con, sub_id, start_date=None, sessions_total=None, sessions_used=None,
                        price=None, expiry_date=None, status=None):
    """Edit a subscription (fix a wrong one). Expiry is always derived from the
    calendar, so only start/total/price matter."""
    sub = con.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    if not sub:
        return
    st = get_settings()
    start_date = start_date or sub["start_date"]
    sessions_total = int(sessions_total if sessions_total is not None else sub["sessions_total"])
    price = float(price if price is not None else sub["price"])
    expiry = expiry_date or subscription_expiry(start_date, sessions_total, st)
    con.execute(
        "UPDATE subscriptions SET start_date=?, sessions_total=?, price=?, expiry_date=? WHERE id=?",
        (start_date, sessions_total, price, expiry, sub_id))
    con.commit()
    get_active_subscription(con, sub["player_id"], st)
    refresh_unpaid(con, sub["player_id"], st)


def delete_subscription(con, sub_id, drop_payments=True):
    """Delete a subscription (e.g. added by mistake). Optionally remove its payments
    so revenue isn't inflated by the false entry."""
    sub = con.execute("SELECT player_id FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    if drop_payments:
        con.execute("DELETE FROM payments WHERE subscription_id=?", (sub_id,))
    else:
        con.execute("UPDATE payments SET subscription_id=NULL WHERE subscription_id=?", (sub_id,))
    con.execute("DELETE FROM subscriptions WHERE id=?", (sub_id,))
    con.commit()
    if sub:
        refresh_unpaid(con, sub["player_id"])


def delete_player(con, player_id):
    """Permanently remove a player and everything linked to them."""
    con.execute("DELETE FROM attendance WHERE player_id=?", (player_id,))
    con.execute("DELETE FROM payments WHERE player_id=?", (player_id,))
    con.execute("DELETE FROM subscriptions WHERE player_id=?", (player_id,))
    for table in ("player_freezes", "player_groups", "push_subs", "session_away"):
        con.execute(f"DELETE FROM {table} WHERE player_id=?", (player_id,))
    con.execute("DELETE FROM players WHERE id=?", (player_id,))
    con.commit()


def mark_attendance(con, player_id, session_date, group_id, status, marked_by=""):
    """Set/update attendance. Sessions are consumed by the calendar, not by
    attendance; this only records the mark and flags trial / unpaid."""
    if status not in (None, "none"):
        ensure_session(con, session_date, group_id)
    st = get_settings()
    existing = con.execute(
        "SELECT * FROM attendance WHERE player_id=? AND session_date=?", (player_id, session_date)
    ).fetchone()

    # give the free trial back if an existing trial mark is being cleared/changed
    if existing and ("trial" in existing.keys()) and existing["trial"]:
        con.execute("UPDATE players SET trial_used=0 WHERE id=?", (player_id,))

    if status is None or status == "none":
        if existing:
            con.execute("DELETE FROM attendance WHERE id=?", (existing["id"],))
        con.commit()
        drop_empty_session(con, session_date)
        return {"status": "none", "unpaid": False, "trial": False}

    unpaid = 0
    trial = 0
    player = con.execute("SELECT status, trial_used FROM players WHERE id=?", (player_id,)).fetchone()
    frozen = (player and player["status"] == "frozen") or frozen_on(con, player_id, session_date)
    if status == "present" and not frozen and not covered_on(con, player_id, session_date, st):
        # free trial once for a brand-new player (no subscription ever),
        # otherwise the session is unpaid until a subscription covers it
        ever_subbed = con.execute(
            "SELECT 1 FROM subscriptions WHERE player_id=? LIMIT 1", (player_id,)).fetchone()
        if player and not player["trial_used"] and not ever_subbed:
            con.execute("UPDATE players SET trial_used=1 WHERE id=?", (player_id,))
            trial = 1
        else:
            unpaid = 1

    now = datetime.now().isoformat(timespec="seconds")
    if existing:
        con.execute(
            "UPDATE attendance SET status=?, group_id=?, marked_by=?, marked_at=?, deducted=0, unpaid=?, trial=? WHERE id=?",
            (status, group_id, marked_by, now, unpaid, trial, existing["id"]),
        )
    else:
        con.execute(
            "INSERT INTO attendance (player_id,session_date,group_id,status,marked_by,marked_at,deducted,unpaid,trial) "
            "VALUES (?,?,?,?,?,?,0,?,?)",
            (player_id, session_date, group_id, status, marked_by, now, unpaid, trial),
        )
    con.commit()
    return {"status": status, "unpaid": bool(unpaid), "trial": bool(trial)}


def freeze_player(con, player_id, on=None):
    """Freeze from date `on` (default today; may be backdated). The session
    calendar stops for the whole freeze, so no sessions are lost."""
    on = min(_d(on or today_str()), date.today()).isoformat()
    if not con.execute("SELECT 1 FROM player_freezes WHERE player_id=? AND end_date IS NULL",
                       (player_id,)).fetchone():
        con.execute("INSERT INTO player_freezes (player_id, start_date) VALUES (?,?)", (player_id, on))
    con.execute("UPDATE players SET status='frozen', frozen_at=? WHERE id=?", (on, player_id))
    con.commit()
    refresh_unpaid(con, player_id)


def unfreeze_player(con, player_id, on=None):
    """Back to active from date `on` (default today; may be backdated)."""
    on = min(_d(on or today_str()), date.today())
    row = con.execute("SELECT * FROM player_freezes WHERE player_id=? AND end_date IS NULL",
                      (player_id,)).fetchone()
    if row:
        if on <= _d(row["start_date"]):
            con.execute("DELETE FROM player_freezes WHERE id=?", (row["id"],))  # cancelled same day
        else:
            con.execute("UPDATE player_freezes SET end_date=? WHERE id=?", (on.isoformat(), row["id"]))
    con.execute("UPDATE players SET status='active', frozen_at=NULL WHERE id=?", (player_id,))
    con.commit()
    refresh_unpaid(con, player_id)


def cancel_session(con, on, note="", settings=None):
    """Cancel a training day: it becomes a day off (every package moves forward
    one session) and any attendance already marked that day is removed.
    Returns the number of attendance marks deleted."""
    settings = settings or get_settings()
    held = con.execute("SELECT id FROM sessions WHERE date=? AND cancelled=0", (on,)).fetchall()
    gone = sum(cancel_real_session(con, r["id"]) for r in held)
    if flex_from(settings) and _d(on) >= flex_from(settings):
        return gone
    days = [c for c in (settings.get("closed_days") or []) if isinstance(c, dict) and c.get("date") != on]
    days.append({"date": on, "note": (note or "").strip()[:60]})
    settings["closed_days"] = days
    save_settings(settings)
    rows = con.execute("SELECT id, player_id, COALESCE(trial,0) trial FROM attendance WHERE session_date=?",
                       (on,)).fetchall()
    for r in rows:
        if r["trial"]:
            con.execute("UPDATE players SET trial_used=0 WHERE id=?", (r["player_id"],))
    con.execute("DELETE FROM attendance WHERE session_date=?", (on,))
    con.commit()
    settings = get_settings()
    for p in {r["player_id"] for r in rows}:
        refresh_unpaid(con, p, settings)
    return len(rows)


# ----- real sessions (announced, or created by marking attendance) -----

def _ids(text):
    return [int(g) for g in (text or "").split(",") if g]


def refresh_groups(con, groups, settings=None):
    """Sessions changed: recheck packages and unpaid flags of everyone they concern."""
    settings = settings or get_settings()
    # group moves are rare, so everyone who ever changed group is rechecked too
    for p in con.execute("SELECT id, group_id FROM players WHERE status IN ('active','frozen')").fetchall():
        if not groups or p["group_id"] is None or p["group_id"] in groups or con.execute(
                "SELECT 1 FROM player_groups WHERE player_id=?", (p["id"],)).fetchone():
            get_active_subscription(con, p["id"], settings)
            refresh_unpaid(con, p["id"], settings)


def ensure_session(con, on, group_id):
    """Marking attendance on a day nobody announced means a session was held."""
    st = get_settings()
    if not flex_from(st) or not group_id or not flex_from(st).isoformat() <= on <= today_str():
        return
    if any(d == _d(on) and (not g or int(group_id) in g) for d, g in st["_sessions"]):
        return
    row = con.execute("SELECT * FROM sessions WHERE date=? AND auto=1 AND cancelled=0", (on,)).fetchone()
    if row:
        con.execute("UPDATE sessions SET groups=? WHERE id=?", (f"{row['groups']},{int(group_id)}", row["id"]))
    else:
        con.execute("INSERT INTO sessions (date, groups, auto) VALUES (?,?,1)", (on, str(int(group_id))))
    con.commit()
    refresh_groups(con, {int(group_id)})


def drop_empty_session(con, on):
    """Undo ensure_session once its marks are gone, so a mis-tap costs nobody a session."""
    row = con.execute("SELECT * FROM sessions WHERE date=? AND auto=1 AND cancelled=0", (on,)).fetchone()
    if not row or not flex_from(get_settings()):
        return
    marked = {r["group_id"] for r in con.execute("SELECT DISTINCT group_id FROM attendance WHERE session_date=?", (on,))}
    keep = [g for g in _ids(row["groups"]) if g in marked]
    if keep == _ids(row["groups"]):
        return
    if keep:
        con.execute("UPDATE sessions SET groups=? WHERE id=?", (",".join(map(str, keep)), row["id"]))
    else:
        con.execute("DELETE FROM sessions WHERE id=?", (row["id"],))
    con.commit()
    refresh_groups(con, set(_ids(row["groups"])) - set(keep))


def save_real_session(con, sid, on, time_, place, groups, price=0, hours=0):
    """Add (sid None) or change a session, with its court rent. Returns its id."""
    text, old = ",".join(str(g) for g in sorted(set(groups))), None
    if sid:
        old = con.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        if not old:
            return None
        if (old["date"], old["time"]) != (on, time_):       # a new time needs a new answer
            con.execute("DELETE FROM session_away WHERE session_id=?", (sid,))
        con.execute("UPDATE sessions SET date=?, time=?, place=?, groups=?, auto=0, cancelled=0 WHERE id=?",
                    (on, time_, place, text, sid))
    else:
        sid = con.execute("INSERT INTO sessions (date, time, place, groups) VALUES (?,?,?,?)",
                          (on, time_, place, text)).lastrowid
    # it takes over what attendance marks had already created for the same groups
    for r in con.execute("SELECT * FROM sessions WHERE date=? AND auto=1 AND id<>?", (on, sid)).fetchall():
        rest = [g for g in _ids(r["groups"]) if groups and g not in groups]
        if rest:
            con.execute("UPDATE sessions SET groups=? WHERE id=?", (",".join(map(str, rest)), r["id"]))
        else:
            con.execute("DELETE FROM sessions WHERE id=?", (r["id"],))
    amount = round(price * hours, 2)
    rent = con.execute("SELECT id FROM expenses WHERE session_id=?", (sid,)).fetchone()
    if amount <= 0:
        con.execute("DELETE FROM expenses WHERE session_id=?", (sid,))
    elif rent:
        con.execute("UPDATE expenses SET date=?, amount=?, qty=?, unit_price=?, note=? WHERE id=?",
                    (on, amount, hours, price, place or "Court", rent["id"]))
    else:
        con.execute("INSERT INTO expenses (date, category, amount, note, recurring, qty, unit_price, session_id) "
                    "VALUES (?,'court_rent',?,?,0,?,?,?)", (on, amount, place or "Court", hours, price, sid))
    con.commit()
    if flex_from(get_settings()):
        everyone = not groups or (old and not old["groups"])
        refresh_groups(con, set() if everyone else set(groups) | set(_ids(old["groups"]) if old else []))
    return sid


def cancel_real_session(con, sid):
    """The session did not happen: nobody loses one, the rent and that day's marks go.
    The row stays (cancelled) so players can be told. Returns the marks removed."""
    s = con.execute("SELECT * FROM sessions WHERE id=? AND cancelled=0", (sid,)).fetchone()
    if not s:
        return 0
    con.execute("DELETE FROM expenses WHERE session_id=?", (sid,))
    con.execute("UPDATE sessions SET cancelled=1 WHERE id=?", (sid,))
    con.commit()
    st, removed, groups = get_settings(), 0, set(_ids(s["groups"]))
    if not flex_from(st):
        return 0
    others = [g for d, g in st["_sessions"] if d == _d(s["date"])]      # another session that same day
    for r in con.execute("SELECT id, player_id, group_id, COALESCE(trial,0) trial FROM attendance WHERE session_date=?",
                         (s["date"],)).fetchall():
        if (groups and r["group_id"] not in groups) or any(not g or r["group_id"] in g for g in others):
            continue
        if r["trial"]:
            con.execute("UPDATE players SET trial_used=0 WHERE id=?", (r["player_id"],))
        con.execute("DELETE FROM attendance WHERE id=?", (r["id"],))
        removed += 1
    con.commit()
    refresh_groups(con, groups, st)
    return removed


def switch_to_real(con, skip=(), reopen=(), commit=False):
    """Count packages by real sessions from now on. Past sessions come from attendance:
    a day counts for a group when somebody in it was marked. Finished packages and earlier
    months stay as they are; a package the calendar ended early is brought back only when
    listed in `reopen`. commit=False works out the same result and undoes it (preview)."""
    st, today = get_settings(), date.today()
    if flex_from(st):
        return None
    con.commit()
    if commit:
        _safety_copy("before-real-sessions")
    con.execute("BEGIN IMMEDIATE")
    try:
        picked = []
        for p in con.execute("SELECT id, full_name FROM players WHERE status IN ('active','frozen') ORDER BY full_name").fetchall():
            subs = con.execute("SELECT * FROM subscriptions WHERE player_id=? ORDER BY start_date, id", (p["id"],)).fetchall()
            progs = [(s, sub_progress(con, s, st)) for s in subs]
            live = [(s, g) for s, g in progs if g["active"]]
            ended = not live
            if ended:
                live = [(s, g) for s, g in progs[-1:] if g["days_left"] >= -45]
            for i, (s, g) in enumerate(live):
                con.execute("UPDATE subscriptions SET flex=? WHERE id=?", (2 if i and _d(s["start_date"]) <= _d(live[i - 1][1]["expiry"]) + timedelta(days=1) else 1, s["id"]))
                picked.append((p, s, g, ended))
        first = min([s["start_date"] for _, s, _, _ in picked], default=today.isoformat())
        held = {}
        for r in con.execute("SELECT session_date d, group_id g, SUM(status='present') here FROM attendance WHERE status IN "
                             "('present','absent') AND group_id IS NOT NULL AND session_date<=? GROUP BY d, g ORDER BY d",
                             (today.isoformat(),)).fetchall():
            held.setdefault(r["d"], []).append((r["g"], r["here"]))
        known = load_sessions(con)
        for d, groups in held.items():
            new = [str(g) for g, _ in groups if not any(x == _d(d) and (not gs or g in gs) for x, gs in known)]
            if new and d not in skip:
                con.execute("INSERT INTO sessions (date, groups, auto) VALUES (?,?,1)", (d, ",".join(new)))
        st.update(flex_from=today.replace(day=1).isoformat(), _sessions=load_sessions(con))
        rows = []
        for p, s, old, ended in picked:
            new = flex_progress(con, p["id"], st)[s["id"]]
            if ended and new["left"] <= 0:
                con.execute("UPDATE subscriptions SET flex=0 WHERE id=?", (s["id"],))
                continue
            rows.append({"sub": s["id"], "name": p["full_name"], "total": new["total"], "old": old["used"],
                         "new": new["used"], "ended": ended})
            if ended and s["id"] not in reopen:
                con.execute("UPDATE subscriptions SET flex=0 WHERE id=?", (s["id"],))
        out = {"players": rows, "dates": [{"date": d, "present": sum(n for _, n in g)} for d, g in held.items() if d >= first]}
        if not commit:
            con.rollback()
            return out
        data = json.loads(con.execute("SELECT data FROM settings WHERE id=1").fetchone()["data"])
        data["flex_from"] = st["flex_from"]
        con.execute("UPDATE settings SET data=? WHERE id=1", (json.dumps(data, ensure_ascii=False),))
        con.commit()
    except Exception:
        con.rollback()
        raise
    refresh_groups(con, set())
    return out


def suggest_group(con, birth_date, gender):
    """Suggest group id from age + gender."""
    if not birth_date:
        return None
    try:
        bd = date.fromisoformat(birth_date)
    except ValueError:
        return None
    age = (date.today() - bd).days // 365
    rows = con.execute("SELECT * FROM groups").fetchall()
    best = None
    for g in rows:
        if g["min_age"] <= age <= g["max_age"] and (g["gender"] == "mixed" or g["gender"] == gender):
            # prefer gender-specific match over mixed
            if best is None or (best["gender"] == "mixed" and g["gender"] != "mixed"):
                best = g
    return best["id"] if best else None


def attendance_rate(con, player_id):
    """Present / (present + absent) over a player's whole history. Excused is ignored.
    Returns {rate, present, absent, excused, total, streak, best, month}; best = longest
    run ever, month = this month's rate."""
    rows = con.execute(
        "SELECT status, session_date FROM attendance WHERE player_id=? ORDER BY session_date DESC",
        (player_id,)).fetchall()
    present = sum(1 for r in rows if r["status"] == "present")
    absent = sum(1 for r in rows if r["status"] == "absent")
    excused = sum(1 for r in rows if r["status"] == "excused")
    counted = present + absent
    rate = round(present * 100 / counted) if counted else None
    # current streak: consecutive most-recent presents (excused doesn't break it)
    streak = 0
    for r in rows:
        if r["status"] == "present":
            streak += 1
        elif r["status"] == "excused":
            continue
        else:
            break
    best = run = 0
    for r in rows:
        run = run + 1 if r["status"] == "present" else run if r["status"] == "excused" else 0
        best = max(best, run)
    now = [r["status"] for r in rows if r["session_date"][:7] == today_str()[:7] and r["status"] in ("present", "absent")]
    return {"best": best, "month": round(now.count("present") * 100 / len(now)) if now else None,
            "rate": rate, "present": present, "absent": absent, "excused": excused,
            "total": present + absent + excused, "streak": streak}


def month_attendance_rate(con, month=None):
    """Overall present/(present+absent) for a YYYY-MM month (default current)."""
    month = month or date.today().strftime("%Y-%m")
    row = con.execute(
        "SELECT SUM(status='present') p, SUM(status='absent') a FROM attendance "
        "WHERE session_date LIKE ?", (month + "%",)).fetchone()
    p, a = (row["p"] or 0), (row["a"] or 0)
    return round(p * 100 / (p + a)) if (p + a) else None


# ---------- coaches & finance ----------

def month_bounds(month):
    first = date(int(month[:4]), int(month[5:7]), 1)
    nxt = date(first.year + (first.month // 12), first.month % 12 + 1, 1)
    return first, nxt - timedelta(days=1)


def month_sessions(month=None, settings=None, upto_today=True):
    """Training sessions in a month (by default only those already held)."""
    month = month or date.today().strftime("%Y-%m")
    first, last = month_bounds(month)
    if upto_today:
        last = min(last, date.today())
    return len(sessions_between(first, last, settings)) if last >= first else 0


def coach_month_sessions(con, coach_id, month=None):
    month = month or date.today().strftime("%Y-%m")
    return con.execute(
        "SELECT COUNT(*) c FROM coach_attendance WHERE coach_id=? AND session_date LIKE ?",
        (coach_id, month + "%")).fetchone()["c"]


# ----- finance restart: count money from a chosen day without deleting anything -----

def reset_day(settings=None):
    """The day finance was last restarted from zero, or None."""
    v = (settings or get_settings()).get("finance_reset")
    return _d(v) if v else None


def can_restart(settings=None):
    """Only within one month: a single restart date is remembered, so restarting again
    in a later month would rewrite the history of the first one."""
    r = reset_day(settings)
    return not r or r.isoformat()[:7] == today_str()[:7]


def restart_finance(con):
    """This month's figures and the cash box start again at 0. Every record stays:
    players, packages, balances, receipts and earlier months are untouched."""
    if not can_restart():
        return
    con.commit()
    _safety_copy("before-restart")
    month = today_str()[:7]
    end = month_bounds(month)[1].isoformat()
    flag = "CASE WHEN substr(date,1,7)=? THEN 2 ELSE 1 END"
    con.execute(f"UPDATE payments SET settled={flag} WHERE settled=0 AND date<=?", (month, end))
    con.execute("UPDATE salary_payouts SET settled=1 WHERE settled=0 AND date<=?", (end,))
    con.execute(f"UPDATE expenses SET settled={flag} WHERE settled=0 AND date<=? AND COALESCE(recurring,0)=0 "
                "AND (session_id IS NULL OR date<=?)", (month, end, today_str()))
    con.execute("UPDATE expenses SET settled=1 WHERE settled=0 AND recurring>0 AND date<=?", (end,))
    con.execute(f"UPDATE events SET settled={flag} WHERE settled=0 AND amount>0 AND date<=?", (month, today_str()))
    data = json.loads(con.execute("SELECT data FROM settings WHERE id=1").fetchone()["data"])
    data.update(finance_reset=today_str(), opening_balance=0)
    con.execute("UPDATE settings SET data=? WHERE id=1", (json.dumps(data, ensure_ascii=False),))
    con.commit()


def uncounted_payments(con, month):
    """(how many, JD) of a month's payments that the restart left out of the totals."""
    r = con.execute("SELECT COUNT(*) n, COALESCE(SUM(amount),0) s FROM (SELECT date, amount, settled FROM payments "
                    "UNION ALL SELECT date, amount, settled FROM events WHERE kind='income') "
                    "WHERE settled=2 AND substr(date,1,7)=?", (month,)).fetchone()
    return r["n"], round(r["s"], 2)


def count_payments(con, month):
    """Put those payments back into the month and the cash box."""
    con.commit()
    _safety_copy("before-count")
    con.execute("UPDATE payments SET settled=0 WHERE settled=2 AND substr(date,1,7)=?", (month,))
    con.execute("UPDATE events SET settled=0 WHERE settled=2 AND kind='income' AND substr(date,1,7)=?", (month,))
    con.commit()


def _safety_copy(tag):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    shutil.copy2(DB_PATH, os.path.join(BACKUP_DIR, f"{tag}-{datetime.now():%Y-%m-%d-%H%M%S}.db"))


def settled_after_edit(old, new_date, recurring=0, settings=None):
    """Keep a pre-restart row pre-restart when its date or kind is edited."""
    r = reset_day(settings)
    if not old or not r:
        return old or 0
    return 2 if not recurring and new_date[:7] == r.isoformat()[:7] else 1


def coach_month_cost(con, coach, month=None):
    """What an active coach costs this month: monthly = fixed; session = sessions x rate.
    Nothing is charged for months before the coach joined."""
    month = month or date.today().strftime("%Y-%m")
    if not coach["active"]:
        return 0
    if coach["join_date"] and month < coach["join_date"][:7]:
        return 0
    if coach["salary_type"] == "session":
        return coach_month_sessions(con, coach["id"], month) * (coach["salary_amount"] or 0)
    return coach["salary_amount"] or 0


def _has_recurring(con):
    try:
        return "recurring" in {r["name"] for r in con.execute("PRAGMA table_info(expenses)").fetchall()}
    except Exception:
        return False


def month_expense_rows(con, month=None, settings=None, projected=False, raw=False):
    """Effective expenses for a month, as dicts with an attributed `amount`:
    - one-off: dated in the month
    - monthly: every month from its start until it is stopped (end_date)
    - per session (court rent, water): unit price x sessions held in the month
      from its start date (projected=True counts the whole month's schedule).
    Each row also carries `unit`, `kind` and `sessions`. In the month finance was
    restarted, older costs count 0 (raw=True ignores the restart)."""
    month = month or date.today().strftime("%Y-%m")
    if not _has_recurring(con):
        return [dict(r, unit=r["amount"], kind=EXP_ONCE, sessions=0)
                for r in con.execute("SELECT * FROM expenses WHERE date LIKE ?", (month + "%",)).fetchall()]
    settings = settings or get_settings()
    first, last = month_bounds(month)
    reset = None if raw else reset_day(settings)
    in_reset = bool(reset and month == reset.isoformat()[:7])
    out = []
    for r in con.execute("SELECT * FROM expenses ORDER BY date").fetchall():
        kind = int(r["recurring"] or 0)
        start = r["date"] or ""
        end = r["end_date"] if "end_date" in r.keys() else None
        row = dict(r, unit=r["amount"], kind=kind, sessions=0)
        if kind == EXP_ONCE:
            if start.startswith(month) and (raw or r["settled"] < 2):
                out.append(row)
        elif kind == EXP_MONTHLY:
            if start[:7] <= month and (not end or end[:7] >= month):
                if in_reset and r["settled"]:
                    row["amount"] = 0
                out.append(row)
        elif kind == EXP_PER_SESSION:
            if start[:7] > month or (end and end[:7] < month):
                continue
            lo = max(first, _d(start))
            if in_reset and r["settled"]:
                lo = max(lo, reset + timedelta(days=1))
            hi = last if projected else min(last, date.today())
            if end:
                hi = min(hi, _d(end))
            n = len(sessions_between(lo, hi, settings)) if hi >= lo else 0
            row.update(amount=round((r["amount"] or 0) * n, 2), sessions=n)
            out.append(row)
    return out


def month_expense_total(con, month=None, settings=None, projected=False, raw=False):
    return round(sum((r["amount"] or 0) for r in month_expense_rows(con, month, settings, projected, raw)), 2)


def expenses_by_category(con, month=None, settings=None):
    """Where the money went this month: [{category, total, share}] biggest first."""
    agg = {}
    for r in month_expense_rows(con, month, settings):
        cat = r["category"] or "other"
        agg[cat] = agg.get(cat, 0) + (r["amount"] or 0)
    total = sum(agg.values())
    out = [{"category": c, "total": round(v, 2), "share": round(v * 100 / total) if total else 0}
           for c, v in agg.items() if v]
    return sorted(out, key=lambda x: x["total"], reverse=True)


def month_salaries(con, month, settings=None, raw=False):
    """Salary cost of a month. In the month finance was restarted, only salaries
    actually handed over since the restart count."""
    reset = None if raw else reset_day(settings)
    if reset and month == reset.isoformat()[:7]:
        return con.execute("SELECT COALESCE(SUM(amount),0) s FROM salary_payouts WHERE month=? AND settled=0",
                           (month,)).fetchone()["s"]
    return sum(coach_month_cost(con, c, month) for c in con.execute("SELECT * FROM coaches WHERE active=1").fetchall())


def salary_paid(con, coach_id, month):
    return round(con.execute("SELECT COALESCE(SUM(amount),0) s FROM salary_payouts WHERE coach_id=? AND month=?",
                             (coach_id, month)).fetchone()["s"], 2)


def salary_status(con, coach, month):
    """{due, paid, left, state} for one coach and month. state: paid / partial /
    due / none (nothing earned, e.g. a per-session coach who didn't work)."""
    due = round(coach_month_cost(con, coach, month), 2)
    paid = salary_paid(con, coach["id"], month)
    reset = reset_day()
    if reset and month == reset.isoformat()[:7]:
        before = con.execute("SELECT COALESCE(SUM(amount),0) s FROM salary_payouts WHERE coach_id=? AND month=? AND settled>0",
                             (coach["id"], month)).fetchone()["s"]
        due, paid = round(max(due - before, 0), 2), round(paid - before, 2)
    left = round(max(due - paid, 0), 2)
    state = "none" if due <= 0 and paid <= 0 else ("paid" if left <= 0 else ("partial" if paid > 0 else "due"))
    return {"due": due, "paid": paid, "left": left, "state": state}


def salaries_unpaid(con, upto_month=None, settings=None):
    """Salary still owed to coaches for every tracked month up to upto_month."""
    upto_month = upto_month or date.today().strftime("%Y-%m")
    settings = settings or get_settings()
    tracked = settings.get("salary_tracking_from") or upto_month
    total, rows = 0.0, []
    for c in con.execute("SELECT * FROM coaches WHERE active=1").fetchall():
        start = max((c["join_date"] or upto_month)[:7], tracked)
        for m in _months_from(min(start, upto_month), upto_month):
            st = salary_status(con, c, m)
            if st["left"] > 0:
                total += st["left"]
                rows.append({"coach_id": c["id"], "name": c["name"], "month": m, "left": st["left"]})
    return {"total": round(total, 2), "rows": rows}


def log_session_costs(con, on, quantities, settings=None, note=""):
    """Record one session's costs from presets: {preset_key: qty}. Each line is
    stored as an expense with qty x unit price. Returns the total logged."""
    settings = settings or get_settings()
    presets = {p["key"]: p for p in settings.get("cost_presets") or []}
    total = 0.0
    for key, qty in quantities.items():
        p = presets.get(key)
        try:
            qty = float(qty or 0)
        except (TypeError, ValueError):
            qty = 0
        if not p or qty <= 0:
            continue
        price = float(p.get("price") or 0)
        amount = round(qty * price, 2)
        con.execute("INSERT INTO expenses (date, category, amount, note, recurring, qty, unit_price) "
                    "VALUES (?,?,?,?,0,?,?)",
                    (on, p.get("category") or "other", amount,
                     (note or p.get("name_en") or key).strip(), qty, price))
        total += amount
    con.commit()
    return round(total, 2)


def session_costs_on(con, on):
    """Expense lines logged for a session date (court, water...)."""
    return con.execute("SELECT * FROM expenses WHERE date=? AND COALESCE(recurring,0)=0 "
                       "AND category IN ('court_rent','water') ORDER BY id", (on,)).fetchall()


def _session_values(con, settings):
    """Every subscription's session dates with the value of one session
    (price / sessions). This is how money is *earned*, as opposed to received."""
    out = []
    for s in con.execute("SELECT * FROM subscriptions").fetchall():
        total = int(s["sessions_total"] or 0)
        if total <= 0:
            continue
        dates = sub_progress(con, s, settings)["dates"]
        if s["flex"]:       # months before the switch keep what they earned by the calendar
            ff = flex_from(settings)
            before = [d for d in session_dates(s["start_date"], total, settings, freeze_ranges(con, s["player_id"])) if d < ff]
            dates = (before + [d for d in dates if d >= ff])[:total]
        out.append(((s["price"] or 0) / total, dates))
    return out


def earned_between(con, d1, d2, settings=None, _values=None):
    """Revenue earned by sessions that took place in [d1, d2] (not after today)."""
    settings = settings or get_settings()
    values = _values if _values is not None else _session_values(con, settings)
    d1, d2 = _d(d1), min(_d(d2), date.today())
    reset = reset_day(settings)
    skip0 = reset.replace(day=1) if reset else None   # restart month counts from the day after the restart
    return round(sum(v * sum(1 for x in dates if d1 <= x <= d2 and not (reset and skip0 <= x <= reset))
                     for v, dates in values), 2)


def unpaid_sessions(con):
    """Present marks not covered by any subscription (excludes trials and frozen)."""
    return con.execute("SELECT COUNT(*) c FROM attendance a JOIN players p ON p.id=a.player_id "
                       "WHERE a.unpaid=1 AND p.status!='left'").fetchone()["c"]


def money_owed(con, settings=None):
    """Money owed to the academy: outstanding package balances + unpaid sessions
    valued at the standard per-session price. Returns dict with per-player rows."""
    settings = settings or get_settings()
    per_session = float(settings.get("monthly_price") or 0) / max(1, int(settings.get("sessions_per_month") or 12))
    rows = []
    for p in con.execute("SELECT id, full_name, guardian_phone, phone FROM players WHERE status!='left'").fetchall():
        bal = player_balance(con, p["id"])
        unpaid = con.execute("SELECT COUNT(*) c FROM attendance WHERE player_id=? AND unpaid=1",
                             (p["id"],)).fetchone()["c"]
        if bal > 0 or unpaid:
            rows.append({"id": p["id"], "name": p["full_name"], "phone": p["guardian_phone"] or p["phone"],
                         "balance": max(bal, 0), "unpaid": unpaid,
                         "total": round(max(bal, 0) + unpaid * per_session, 2)})
    rows.sort(key=lambda r: r["total"], reverse=True)
    return {"rows": rows, "balances": round(sum(r["balance"] for r in rows), 2),
            "unpaid_value": round(sum(r["unpaid"] for r in rows) * per_session, 2),
            "total": round(sum(r["total"] for r in rows), 2), "per_session": round(per_session, 2)}


def finance(con, month=None, settings=None, _values=None):
    """Money picture for a month.
    revenue  = cash actually received (payments dated in the month)
    earned   = value of sessions delivered in the month (smooths lumpy payments)
    expenses = coach salaries + other expenses (per-session ones as held so far)
    profit   = revenue - expenses (cash view); earned_profit = earned - expenses."""
    month = month or date.today().strftime("%Y-%m")
    settings = settings or get_settings()
    first, last = month_bounds(month)
    revenue = con.execute(
        "SELECT COALESCE(SUM(amount),0) s FROM payments WHERE settled<2 AND date LIKE ?", (month + "%",)).fetchone()["s"]
    sponsor = event_income(con, month + "%", today_str())
    revenue += sponsor
    salaries = month_salaries(con, month, settings)
    other = month_expense_total(con, month, settings)
    expenses = round(salaries + other, 2)
    profit = round(revenue - expenses, 2)
    earned = earned_between(con, first, last, settings, _values)
    margin = round(profit * 100 / revenue) if revenue else None
    return {"revenue": round(revenue, 2), "sponsor": sponsor, "earned": earned, "salaries": round(salaries, 2), "other": other,
            "expenses": expenses, "profit": profit, "earned_profit": round(earned - expenses, 2),
            "margin": margin}


# every dinar that came in: player payments, sponsorships, paid events and other money
MONEY_IN = ("(SELECT date, amount, settled FROM payments UNION ALL SELECT date, amount, settled FROM events "
            "WHERE amount>0 AND date<=date('now','localtime'))")


def event_income(con, date_like, upto, max_settled=1):
    """Sponsorship / event money with a date matching date_like, up to `upto`."""
    return round(con.execute("SELECT COALESCE(SUM(amount),0) s FROM events WHERE amount>0 AND date LIKE ? AND date<=? "
                             "AND settled<=?", (date_like, upto, max_settled)).fetchone()["s"], 2)


def _months_from(first_month, last_month):
    out, d = [], date.fromisoformat(first_month + "-01")
    end = date.fromisoformat(last_month + "-01")
    while d <= end:
        out.append(d.strftime("%Y-%m"))
        d = (d + timedelta(days=32)).replace(day=1)
    return out


def cash_balance(con, settings=None):
    """Cash the academy should be holding right now: opening balance + every
    payment received - every expense to date - salaries actually paid out."""
    settings = settings or get_settings()
    today, this_month = today_str(), today_str()[:7]
    reset = reset_day(settings)

    def total(sql):
        return con.execute("SELECT COALESCE(SUM(amount),0) s FROM " + sql, (today,)).fetchone()["s"]

    # settled=0: only money since the last restart (everything, if never restarted)
    cash = float(settings.get("opening_balance") or 0) + total("payments WHERE settled=0 AND date<=?") \
        + event_income(con, "%", today, max_settled=0) \
        - total("salary_payouts WHERE settled=0 AND date<=?") \
        - total("expenses WHERE settled=0 AND COALESCE(recurring,0)=0 AND date<=?")
    # monthly / per-session costs, month by month
    first = con.execute("SELECT MIN(date) m FROM expenses WHERE recurring>0").fetchone()["m"]
    for m in _months_from(first[:7], this_month) if first and first[:7] <= this_month else []:
        cash -= sum(r["amount"] or 0 for r in month_expense_rows(con, m, settings) if r["kind"] != EXP_ONCE
                    and (not reset or m >= reset.isoformat()[:7]))
    if not reset:   # months settled before payouts were tracked
        tracked = settings.get("salary_tracking_from") or this_month
        starts = [v[:7] for v in (con.execute(q).fetchone()["m"] for q in (
            "SELECT MIN(date) m FROM payments", "SELECT MIN(date) m FROM expenses",
            "SELECT MIN(join_date) m FROM coaches WHERE active=1")) if v]
        cash -= sum(month_salaries(con, m, settings) for m in
                    (_months_from(min(starts), this_month) if starts else []) if m < tracked)
    return round(cash, 2)


def month_projection(con, settings=None):
    """Where this month should land: cash received so far + renewals falling due
    before month end, minus the full month's costs (per-session costs for every
    scheduled session). Lets you see a slow week coming."""
    settings = settings or get_settings()
    today = date.today()
    month = today.strftime("%Y-%m")
    first, last = month_bounds(month)
    received = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE settled<2 AND date LIKE ?",
                           (month + "%",)).fetchone()["s"] + event_income(con, month + "%", today_str())
    due = []
    for p in con.execute("SELECT id, full_name FROM players WHERE status='active'").fetchall():
        sub = get_active_subscription(con, p["id"], settings)
        if sub and today <= _d(sub["expiry_date"]) <= last:
            due.append({"id": p["id"], "name": p["full_name"], "date": sub["expiry_date"], "amount": sub["price"],
                        "used": sub["sessions_used"], "total": sub["sessions_total"]})
    # sponsorships / paid events still ahead this month
    for e in con.execute("SELECT id, title, date, amount FROM events WHERE amount>0 AND date LIKE ? AND date>?",
                         (month + "%", today_str())).fetchall():
        due.append({"id": None, "name": e["title"], "date": e["date"], "amount": e["amount"], "used": 0, "total": 0})
    expected_in = round(sum(d["amount"] or 0 for d in due), 2)
    costs = month_salaries(con, month, settings) + month_expense_total(con, month, settings, projected=True)
    reset = reset_day(settings)
    if reset and month == reset.isoformat()[:7]:   # salaries of this month still to be handed over
        costs += sum(salary_status(con, c, month)["left"] for c in con.execute("SELECT * FROM coaches WHERE active=1").fetchall())
    costs = round(costs, 2)
    due.sort(key=lambda d: d["date"])
    return {"received": round(received, 2), "expected_in": expected_in, "costs": costs,
            "landing": round(received + expected_in - costs, 2), "due": due}


def weekly_cash(con, weeks=8, settings=None):
    """Last N weeks (Sat-Fri, Jordan work week): cash received vs revenue earned
    by sessions held. Cash jumps around; earned stays steady."""
    settings = settings or get_settings()
    values = _session_values(con, settings)
    today = date.today()
    start = today - timedelta(days=(today.weekday() - 5) % 7)   # last Saturday
    out = []
    for i in range(weeks - 1, -1, -1):
        w0 = start - timedelta(days=7 * i)
        w1 = w0 + timedelta(days=6)
        cash = con.execute("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE settled<2 AND date BETWEEN ? AND ?",
                           (w0.isoformat(), w1.isoformat())).fetchone()["s"]
        out.append({"d": w0.strftime("%d/%m"), "cash": round(cash, 2),
                    "earned": earned_between(con, w0, w1, settings, values)})
    return out


def add_pending_player(con, full_name, group_id, guardian_phone="", gender="M",
                       birth_date="", added_by="coach"):
    """Quick add from the court: minimal fields, status=pending for admin review."""
    cur = con.execute(
        "INSERT INTO players (full_name,birth_date,gender,phone,guardian_name,guardian_phone,"
        "group_id,join_date,notes,status,trial_used,added_by) "
        "VALUES (?,?,?,?,'',?,?,?,'','pending',0,?)",
        (full_name.strip(), birth_date, gender, "", guardian_phone.strip(),
         group_id, today_str(), added_by),
    )
    con.commit()
    return cur.lastrowid


# ---------- player logins ----------

DEFAULT_PASSWORD = "1234"
_ARABIC = str.maketrans("أإآٱىة", "اااايه")


def norm_login(text):
    """Forgiving form of a name or username: any case, any Arabic spelling, any digits."""
    out = "".join(c for c in unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", text or "").translate(_ARABIC))
                  if c.isalnum() and c != "ـ")
    return "".join(str(unicodedata.digit(c, c)) for c in out.casefold())


def norm_digits(text):
    """Arabic-keyboard digits typed in a password -> 0-9."""
    return "".join(str(unicodedata.digit(c, c)) for c in text)


def ensure_accounts(con):
    """Give every player without a login one: first name, then name2, name3..."""
    rows = con.execute("SELECT id, full_name FROM players WHERE username IS NULL ORDER BY id").fetchall()
    if not rows:
        return
    con.commit()        # let go of the read lock before writing
    taken = {r["username"] for r in con.execute("SELECT username FROM players WHERE username IS NOT NULL")}
    for p in rows:
        parts = (p["full_name"] or "").split()
        # "Abd Alrahman" / "عبد الرحمن" is one first name written as two words
        first = "".join(parts[:2]) if parts and norm_login(parts[0]) in ("abd", "عبد") else (parts[0] if parts else "")
        base = norm_login(first) or "player"
        name, n = base, 2
        while name in taken:
            name, n = f"{base}{n}", n + 1
        taken.add(name)
        con.execute("UPDATE players SET username=? WHERE id=?", (name, p["id"]))
    con.commit()


def set_username(con, player_id, text):
    """Change a login name. Returns None when saved, else 'empty' or 'taken'."""
    name = norm_login(text)[:30]
    if not name:
        return "empty"
    if con.execute("SELECT 1 FROM players WHERE username=? AND id<>?", (name, player_id)).fetchone():
        return "taken"
    con.execute("UPDATE players SET username=? WHERE id=?", (name, player_id))
    con.commit()
    return None


def set_password(con, player_id, pw_hash):
    """New password (None = back to the default). The new stamp signs out every device."""
    stamp = secrets.token_hex(8)
    con.execute("UPDATE players SET pw_hash=?, pw_stamp=? WHERE id=?", (pw_hash, stamp, player_id))
    con.commit()
    return stamp


LOCK_SECONDS = 600


def login_blocked(con, key, limit):
    r = con.execute("SELECT n, last FROM login_fails WHERE key=?", (key,)).fetchone()
    return bool(r and r["n"] >= limit and time.time() - r["last"] < LOCK_SECONDS)


def login_failed(con, *keys):
    now = time.time()
    con.execute("DELETE FROM login_fails WHERE last<?", (now - LOCK_SECONDS,))
    for k in keys:
        con.execute("INSERT INTO login_fails (key,n,last) VALUES (?,1,?) "
                    "ON CONFLICT(key) DO UPDATE SET n=n+1, last=excluded.last", (k, now))
    con.commit()


def login_ok(con, key):
    con.execute("DELETE FROM login_fails WHERE key=?", (key,))
    con.commit()


# ---------- backups ----------

def backup_db(force=False):
    """Copy academy.db to backups/academy-YYYY-MM-DD.db; keep last 30."""
    if not os.path.exists(DB_PATH):
        return None
    os.makedirs(BACKUP_DIR, exist_ok=True)
    target = os.path.join(BACKUP_DIR, f"academy-{today_str()}.db")
    if force or not os.path.exists(target):
        shutil.copy2(DB_PATH, target)
    files = sorted(f for f in os.listdir(BACKUP_DIR) if f.startswith("academy-") and f.endswith(".db"))
    for old in files[:-30]:
        os.remove(os.path.join(BACKUP_DIR, old))
    return target
