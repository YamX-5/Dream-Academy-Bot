"""Fresh start through the web layer, on a throwaway DB:
    python tests/test_fresh_start_web.py
"""
import glob
import os
import re
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import database as db

tmp = tempfile.mkdtemp()
db.DB_PATH = os.path.join(tmp, "t.db")
db.BACKUP_DIR = os.path.join(tmp, "backups")
db.init_db()
import app as appmod  # noqa: E402

appmod.EXPORTS_DIR = os.path.join(tmp, "exports")
TODAY = date.today()
MONDAY = db.next_monday().isoformat()
fails = []


def check(cond, msg):
    if not cond:
        fails.append(msg)
        print("FAIL:", msg)


con = db.get_db()


def player(name, status="active"):
    cur = con.execute("INSERT INTO players (full_name, status, join_date) VALUES (?,?,?)",
                      (name, status, "2026-09-01"))
    con.commit()
    return cur.lastrowid


a, b, c_, d_ = player("Ali"), player("Basel"), player("Cali"), player("Dani", "left")
db.freeze_player(con, c_)
db.create_subscription(con, a, (TODAY - timedelta(days=40)).isoformat(), price=20, sessions_total=12, amount=20)
db.create_subscription(con, b, (TODAY - timedelta(days=30)).isoformat(), price=20, sessions_total=12, amount=15)
con.execute("INSERT INTO expenses (date, category, amount, note, recurring) VALUES (?,?,?,?,0)",
            (TODAY.isoformat(), "other", 9, "balls"))
con.execute("INSERT INTO expenses (date, category, amount, note, recurring) VALUES ('2026-09-01','court_rent',100,'rent',1)")
con.commit()


def counts():
    return tuple(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                 for t in ("payments", "subscriptions", "expenses", "salary_payouts"))


def backups():
    return glob.glob(os.path.join(db.BACKUP_DIR, "*pre-fresh-start*"))


admin = appmod.app.test_client()                       # the laptop itself counts as admin
with admin.session_transaction() as s:
    s["role"] = "admin"
H = {"Cf-Ray": "x"}                                    # makes the request look remote
remote = appmod.app.test_client()
coach = appmod.app.test_client()
with coach.session_transaction() as s:
    s["role"] = "coach"

# ---------- the Settings page ----------
page = admin.get("/settings")
html = page.get_data(as_text=True)
check(page.status_code == 200, "settings page renders")
check('id="fresh"' in html and 'id="freshForm"' in html, "Fresh start card is on the page")
check(f'value="{MONDAY}"' in html, "start date defaults to the coming Monday")
check(re.search(r'name="sessions"[^>]*value="12"', html) and re.search(r'name="price"[^>]*value="20"', html),
      "12 sessions and 20 JD are pre-filled from settings")
EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿⭐⭕✅❌]")
card = html[html.index('id="fresh"'):]
check(not EMOJI.search(card), "no emoji in the card or its script")
check("{{" not in card and "{%" not in card, "no unrendered template tags")
admin.set_cookie("lang", "ar")
html_ar = admin.get("/settings").get_data(as_text=True)
check("بداية جديدة" in html_ar and 'dir="rtl"' in html_ar, "Arabic page renders with the Arabic title")
check("fs_title" not in html_ar and "fs_hint" not in html_ar, "no untranslated keys in Arabic")
admin.set_cookie("lang", "en")
html_en = admin.get("/settings").get_data(as_text=True)
check(not re.search(r"\bfs_[a-z_]+\b", re.sub(r"fs[A-Z]\w*|'fs_[a-z_]+'", "", html_en.split('id="fresh"')[1].split("<script>")[0])),
      "no untranslated keys in English")

# ---------- who may call it ----------
body = {"do_reset": True, "do_packages": True, "preview": True}
check(remote.post("/api/fresh-start", json=body, headers=H).status_code == 401, "logged-out visitor is refused")
check(coach.post("/api/fresh-start", json=body, headers=H).status_code == 403, "coach is refused")
before = counts()
check(coach.post("/api/fresh-start", json=dict(body, preview=False, confirm="RESET"), headers=H).status_code == 403,
      "coach cannot run it either")
check(counts() == before and not backups(), "refused calls changed nothing")

# ---------- bad input is rejected with a clear code ----------
def err(payload, code, label):
    r = admin.post("/api/fresh-start", json=payload)
    check(r.status_code == 400 and (r.get_json() or {}).get("error") == code, f"{label}: {r.status_code} {r.get_json()}")


check(admin.post("/api/fresh-start", data="x=1").status_code == 400, "form post (not JSON) is refused")
err({"preview": True}, "nothing", "no step picked")
err(dict(body, start_date="not-a-date"), "date", "bad date")
err(dict(body, start_date="2099-01-01"), "date", "date far away")
err(dict(body, sessions=0), "sessions", "0 sessions")
err(dict(body, sessions=201), "sessions", "201 sessions")
err(dict(body, sessions="abc"), "sessions", "text sessions")
err(dict(body, price=-1), "price", "negative price")
err(dict(body, cash_now="abc"), "cash", "text cash")
r = admin.post("/api/fresh-start", data='{"do_packages": true, "price": NaN}', content_type="application/json")
check(r.status_code == 400 and r.get_json()["error"] == "price", "NaN price refused")
r = admin.post("/api/fresh-start", data='{"do_reset": true, "cash_now": Infinity}', content_type="application/json")
check(r.status_code == 400 and r.get_json()["error"] == "cash", "Infinity cash refused")
check(counts() == before and not backups(), "bad input changed nothing and took no backup")

# ---------- a preview writes nothing ----------
snap = (counts(), db.get_settings())
r = admin.post("/api/fresh-start", json=dict(body, start_date=MONDAY, sessions=12, price=20, cash_now=5))
j = r.get_json()
check(r.status_code == 200 and j["ok"] and j["preview"], f"preview works: {j}")
check(j["reset"]["payments"] == 2 and j["reset"]["expenses"] == 1, f"preview counts the money: {j['reset']}")
check(j["reset"]["unpaid"] == 0 and j["reset"]["unpaid_sum"] == 0, "preview reports forgiven unpaid sessions (none here)")
check(j["packages"]["created"] == 2 and j["packages"]["frozen_names"] == ["Cali"], f"preview counts players: {j['packages']}")
check(j["packages"]["start_day"] == "Monday" and j["packages"]["first_day"] in ("Sunday", "Tuesday", "Thursday"),
      "weekday names come with the dates")
check((counts(), db.get_settings()) == snap and not backups(), "preview changed nothing and took no backup")

# ---------- the real run needs the word ----------
real = dict(body, preview=False, start_date=MONDAY, sessions=12, price=20, cash_now=35.5)
for word in ("", "yes", "reset now", None):
    r = admin.post("/api/fresh-start", json=dict(real, confirm=word))
    check(r.status_code == 400 and r.get_json()["error"] == "confirm", f"word {word!r} does not confirm")
check(counts() == before and not backups(), "no word, no changes, no backup")

# ---------- a backup failure stops everything ----------
real_backup = db.backup_db
db.backup_db = lambda *a, **k: (_ for _ in ()).throw(OSError("disk full"))
r = admin.post("/api/fresh-start", json=dict(real, confirm="RESET"))
check(r.status_code == 500 and r.get_json()["error"] == "backup", f"backup failure reported: {r.get_json()}")
check(counts() == before, "no safety net means no changes")
db.backup_db = lambda *a, **k: None
r = admin.post("/api/fresh-start", json=dict(real, confirm="RESET"))
check(r.status_code == 500 and r.get_json()["error"] == "backup" and counts() == before, "no backup file means no changes")
db.backup_db = real_backup

# ---------- the real run ----------
r = admin.post("/api/fresh-start", json=dict(real, confirm="reset"))      # any case
j = r.get_json()
check(r.status_code == 200 and j["ok"] and not j["preview"], f"run works: {j}")
check(j["backup"] and "pre-fresh-start" in j["backup"] and len(backups()) == 1, "a backup was taken first")
check(j["cash"] == 35.5 and j["opening_balance"] == 35.5, f"box reads what was typed: {j['cash']} / {j['opening_balance']}")
check(j["packages"]["created"] == 2, "two packages created (Ali, Basel)")
n_pay, n_sub, n_exp, n_out = counts()
check(n_pay == 0 and n_sub == 4 and n_exp == 1, f"money gone, packages added: {counts()}")
check(db.money_owed(con)["balances"] == 40, f"each active player owes 20: {db.money_owed(con)['balances']}")

# the page now shows the typed number in Opening cash, so a later Save cannot undo the reset
html = admin.get("/settings").get_data(as_text=True)
check(re.search(r'name="opening_balance"[^>]*value="35.5"', html), "Opening cash shows exactly what was typed")
form = {"monthly_price": "20", "sessions_per_month": "12", "expiry_days": "35", "opening_balance": "35.5",
        "coach_pin": "1234", "admin_pin": "0000", "academy_phone": "", "training_days": ["Sunday", "Tuesday", "Thursday"]}
admin.post("/settings", data=form)
st = db.get_settings()
check(db.cash_balance(con, st) == 35.5, f"saving Settings afterwards keeps the box: {db.cash_balance(con, st)}")
check(st.get("receipt_floor") and st.get("cash_adjust") is not None, "hidden reset settings survive a Settings save")

# ---------- running the same thing again changes nothing more ----------
r = admin.post("/api/fresh-start", json=dict(real, do_reset=False, confirm="")).get_json()
check(r["ok"] and r["packages"]["created"] == 0 and r["packages"]["already"] == 2, f"packages-only twice is harmless: {r['packages']}")
check(counts()[1] == 4, "no duplicate packages")

# ---------- packages only: no word needed; reset only: word needed ----------
dd = (TODAY + timedelta(days=21)).isoformat()
r = admin.post("/api/fresh-start", json={"do_packages": True, "start_date": dd, "sessions": 8, "price": 15})
check(r.status_code == 200 and r.get_json()["packages"]["created"] == 2, "packages-only runs without the word")
r = admin.post("/api/fresh-start", json={"do_reset": True, "preview": False})
check(r.status_code == 400 and r.get_json()["error"] == "confirm", "reset-only still needs the word")
r = admin.post("/api/fresh-start", json={"do_reset": True, "confirm": "تصفير", "cash_now": 0, "clear_attendance": True,
                                          "drop_recurring": True})
check(r.status_code == 200 and r.get_json()["packages"] is None and counts()[2] == 0, "Arabic word confirms; monthly costs dropped")

# ---------- a failure half-way tells you where the backup is ----------
real_start = db.start_packages
db.start_packages = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
r = admin.post("/api/fresh-start", json=dict(real, confirm="RESET"))
j = r.get_json()
check(r.status_code == 500 and j["error"] == "failed" and j["backup"] and os.path.exists(os.path.join(db.BACKUP_DIR, j["backup"])),
      f"failure names the backup that holds the old data: {j}")
db.start_packages = real_start

con.close()
print("FRESH_START_WEB_FAILS", len(fails))
sys.exit(1 if fails else 0)
