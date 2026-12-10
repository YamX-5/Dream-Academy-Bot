"""Fresh start (reset money + start new packages) on a throwaway DB:
    python tests/test_fresh_start.py
"""
import os
import re
import sqlite3
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import database as db

tmp = tempfile.mkdtemp()
db.DB_PATH = os.path.join(tmp, "t.db")
db.BACKUP_DIR = os.path.join(tmp, "backups")
db.init_db()
import app as appmod  # noqa: E402  (after DB_PATH so the app uses the throwaway DB)

TODAY = date.today()
ISO = lambda d: d.isoformat()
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


a = player("Ali")                # active, paid package that already ended
b = player("Basel")              # active, never had a package
c = player("Cali")               # frozen below
d = player("Dani", "left")
e = player("Eman", "pending")
f = player("Fares")              # active, package still running on Monday
db.freeze_player(con, c)

db.create_subscription(con, a, ISO(TODAY - timedelta(days=60)), price=20, sessions_total=12, amount=20)
db.create_subscription(con, c, ISO(TODAY - timedelta(days=50)), price=20, sessions_total=12, amount=20)
db.create_subscription(con, f, ISO(TODAY - timedelta(days=3)), price=20, sessions_total=12, amount=10)
con.execute("INSERT INTO expenses (date, category, amount, note, recurring) VALUES (?,?,?,?,0)",
            (ISO(TODAY), "other", 15, "balls"))
con.execute("INSERT INTO expenses (date, category, amount, note, recurring) VALUES (?,?,?,?,1)",
            ("2026-09-01", "court_rent", 100, "rent"))
con.execute("INSERT INTO coaches (name, salary_type, salary_amount, active, join_date) VALUES ('Coach','monthly',150,1,'2026-09-01')")
con.execute("INSERT INTO salary_payouts (coach_id, month, amount, date) VALUES (1,'2026-10',150,'2026-11-01')")
con.execute("INSERT INTO events (title, date, amount) VALUES ('School day', ?, 50)", (ISO(TODAY),))
con.execute("INSERT INTO events (title, date, amount) VALUES ('No money event', ?, NULL)", (ISO(TODAY),))
con.execute("INSERT INTO coach_attendance (coach_id, session_date) VALUES (1, ?)", (ISO(TODAY - timedelta(days=5)),))
con.commit()
db.mark_attendance(con, a, ISO(TODAY - timedelta(days=55)), None, "present", "t")
# Ali kept coming after his package ran out: an old debt that lives only in the attendance flags
OLD_DEBT = ISO(TODAY - timedelta(days=20))
check(db.mark_attendance(con, a, OLD_DEBT, None, "present", "t")["unpaid"] is True, "fixture: uncovered session is flagged unpaid")
check(db.unpaid_sessions(con) == 1 and db.money_owed(con)["unpaid_value"] == 1.67,
      f"fixture: the old session counts as owed before the reset: {db.money_owed(con)}")

MONDAY = db.next_monday()
check(MONDAY.weekday() == 0 and MONDAY >= TODAY and (MONDAY - TODAY).days < 7, "next_monday is a coming Monday")
check(db.next_monday(date(2026, 12, 10)) == date(2026, 12, 14), "Thursday 10 Dec -> Monday 14 Dec")
check(db.next_monday(date(2026, 12, 14)) == date(2026, 12, 14), "a Monday stays itself")


def snapshot():
    out = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
           for t in ("players", "subscriptions", "payments", "expenses", "salary_payouts",
                     "events", "attendance", "coach_attendance")}
    out["prices"] = con.execute("SELECT SUM(price) FROM subscriptions").fetchone()[0]
    out["settings"] = con.execute("SELECT data FROM settings").fetchone()[0]
    return out


# ---------- 1. a preview changes nothing and counts correctly ----------
before = snapshot()
rc = db.reset_money(con, dry_run=True)
pk = db.start_packages(con, ISO(MONDAY), 12, 20, dry_run=True)
check(snapshot() == before, "dry run must not change the database")
check(rc["payments"] == 3 and rc["payouts"] == 1, f"counts payments/payouts {rc}")
check(rc["expenses"] == 1, f"only the one-off expense counts while monthly costs are kept: {rc['expenses']}")
check(rc["events"] == 1 and rc["events_sum"] == 50, f"only events that carry money: {rc}")
check(rc["prices"] == 3, f"three started packages get price 0: {rc['prices']}")
check(rc["attendance"] == 0, "attendance untouched unless asked")
check(rc["unpaid"] == 1 and rc["unpaid_players"] == 1 and rc["unpaid_sum"] == 1.67,
      f"preview counts the old unpaid session it will forgive: {rc}")
check(pk["created"] == 3, f"Ali, Basel, Fares get a package: {pk}")
check(pk["frozen"] == 1 and pk["frozen_names"] == ["Cali"], f"frozen skipped: {pk}")
check(pk["left"] == 1 and pk["pending"] == 1 and pk["already"] == 0, f"left/pending skipped: {pk}")
check(pk["running"] == 1, f"Fares' old package is still running that day: {pk['running']}")
check(pk["sessions"] == 12 and pk["price"] == 20.0, "12 sessions for 20 JD")
first = date.fromisoformat(pk["first"])
check(first >= MONDAY and first.strftime("%A") in ("Sunday", "Tuesday", "Thursday"),
      f"first session falls on a training day on/after Monday: {pk['first']}")
check(len(db.session_dates(ISO(MONDAY), 12)) == 12 and pk["last"] == ISO(db.session_dates(ISO(MONDAY), 12)[-1]),
      "last session date matches the calendar")

# ---------- 2. the real run: backup, reset, packages ----------
bk = db.backup_db(tag="pre-fresh-start")
check(bk and os.path.exists(bk) and "pre-fresh-start" in os.path.basename(bk), f"tagged backup exists: {bk}")
chk = sqlite3.connect(bk)
check(chk.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 3, "backup holds the old payments")
chk.close()
# a second safety copy in the same second must never replace the first
bk_again = db.backup_db(tag="pre-fresh-start")
check(bk_again != bk and os.path.exists(bk) and os.path.exists(bk_again), f"same-second backups get their own file: {bk_again}")
max_receipt = max(int(r[0].split("-")[-1]) for r in
                  con.execute("SELECT receipt_no FROM payments").fetchall())

res = db.reset_money(con, keep_recurring=True, clear_attendance=False, cash_now=35.5)
check(res["payments"] == 3, "reset reports what it removed")
check(con.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0, "payments gone")
check(con.execute("SELECT COUNT(*) FROM salary_payouts").fetchone()[0] == 0, "pay-outs gone")
rows = con.execute("SELECT recurring FROM expenses").fetchall()
check(len(rows) == 1 and rows[0][0] == 1, "one-off expense gone, monthly rent kept")
check(con.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2, "events themselves stay")
check(con.execute("SELECT COUNT(*) FROM events WHERE amount IS NOT NULL").fetchone()[0] == 0, "event money cleared")
check(con.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0] == 3, "packages stay (dates and sessions)")
check(con.execute("SELECT SUM(price) FROM subscriptions").fetchone()[0] == 0, "old package prices are 0")
check(con.execute("SELECT COUNT(*) FROM players").fetchone()[0] == 6, "players stay")
check(con.execute("SELECT COUNT(*) FROM attendance").fetchone()[0] == 2, "attendance kept by default")
check(res["unpaid"] == 1, "reset reports the unpaid session it forgave")
check(db.unpaid_sessions(con) == 0 and con.execute("SELECT COUNT(*) FROM attendance WHERE session_date=?", (OLD_DEBT,)).fetchone()[0] == 1,
      "the old session is forgiven but the attendance mark itself stays")
check(con.execute("SELECT COUNT(*) FROM coach_attendance").fetchone()[0] == 1, "coach attendance kept by default")
st = db.get_settings()
check(st["salary_tracking_from"] == TODAY.strftime("%Y-%m"), "salary tracking restarts this month")
check(db.cash_balance(con, st) == 35.5, f"cash in the box reads what was typed: {db.cash_balance(con, st)}")
check(st["opening_balance"] == 35.5, f"Opening cash in Settings shows exactly what was typed: {st['opening_balance']}")
st_edit = dict(st, opening_balance=45.5)   # the admin edits Opening cash later: the box moves by exactly that
check(db.cash_balance(con, st_edit) == 45.5, "editing Opening cash moves the box one for one")
check(db.money_owed(con)["total"] == 0, f"nobody owes anything after the reset: {db.money_owed(con)['total']}")
check(db.salaries_unpaid(con, settings=st)["total"] <= 150, "no old months of salary shown as owed")

pk2 = db.start_packages(con, ISO(MONDAY), 12, 20)
check(pk2["created"] == 3, f"packages created: {pk2}")
subs = con.execute("SELECT * FROM subscriptions WHERE start_date=?", (ISO(MONDAY),)).fetchall()
check(len(subs) == 3 and {s["player_id"] for s in subs} == {a, b, f}, "only unfrozen, active players")
check(all(s["sessions_total"] == 12 and s["price"] == 20 for s in subs), "12 sessions at 20 JD")
check(con.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0, "new packages are unpaid (no payment rows)")
check(db.player_balance(con, a) == 20 and db.player_balance(con, b) == 20, "each owes 20 JD")
check(db.player_balance(con, c) == 0, "frozen player owes nothing")
check(db.money_owed(con)["balances"] == 60, f"owed total 60: {db.money_owed(con)['balances']}")
check(db.unpaid_sessions(con) == 0 and db.money_owed(con)["total"] == 60,
      f"forgiven sessions stay forgiven after the flags are rebuilt: {db.money_owed(con)}")
# the floor is the day of the reset: older uncovered sessions never count, today's do
r_old = db.mark_attendance(con, a, ISO(TODAY - timedelta(days=2)), None, "present", "t")
r_new = db.mark_attendance(con, a, ISO(TODAY), None, "present", "t")
check(r_old["unpaid"] is False, "a session before the reset day is not flagged")
check(r_new["unpaid"] is True, "a session on the reset day without a package is flagged (nothing hidden from today on)")
db.refresh_unpaid(con, a)
check([r[0] for r in con.execute("SELECT unpaid FROM attendance WHERE player_id=? AND session_date IN (?,?) ORDER BY session_date",
                                 (a, ISO(TODAY - timedelta(days=2)), ISO(TODAY))).fetchall()] == [0, 1],
      "rebuilding the flags keeps both decisions")
for d_ in (ISO(TODAY - timedelta(days=2)), ISO(TODAY)):
    db.mark_attendance(con, a, d_, None, "none", "t")
fin = db.finance(con)
check(fin["revenue"] == 0, f"nothing received yet: {fin['revenue']}")

# ---------- 3. running it again is harmless ----------
pk3 = db.start_packages(con, ISO(MONDAY), 12, 20)
check(pk3["created"] == 0 and pk3["already"] == 3, f"second run creates nothing: {pk3}")
check(con.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0] == 6, "no duplicate packages")

# ---------- 4. receipts never reuse an old number ----------
rcpt = db.add_payment(con, a, 20)
check(int(rcpt.split("-")[-1]) == max_receipt + 1, f"receipt carries on after #{max_receipt}: {rcpt}")
check(db.cash_balance(con) == 55.5, f"a new payment adds to the box: {db.cash_balance(con)}")
check(db.player_balance(con, a) == 0, "paying clears the balance")

# ---------- 5. the other switches ----------
res2 = db.reset_money(con, keep_recurring=False, clear_attendance=True, cash_now=0)
check(res2["attendance"] == 2 and res2["coach_attendance"] == 1 and res2["unpaid"] == 0, f"attendance counted: {res2}")
check(con.execute("SELECT COUNT(*) FROM attendance").fetchone()[0] == 0, "attendance cleared on request")
check(con.execute("SELECT COUNT(*) FROM coach_attendance").fetchone()[0] == 0, "coach attendance cleared on request")
check(con.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 0, "monthly costs removed when asked")
check(db.cash_balance(con) == 0, f"cash re-based to 0: {db.cash_balance(con)}")
check(db.get_settings()["opening_balance"] == 0, "Opening cash reads 0 when 0 was typed")
# an expense recorded late, dated in an earlier month, still takes money out of the box
con.execute("INSERT INTO expenses (date, category, amount, note, recurring) VALUES (?,?,?,?,0)",
            ("2026-10-05", "other", 12, "late receipt"))
con.commit()
check(db.cash_balance(con) == -12, f"a back-dated expense still counts: {db.cash_balance(con)}")
con.execute("DELETE FROM expenses WHERE note='late receipt'")
con.commit()
check(con.execute("SELECT COUNT(*) FROM subscriptions WHERE start_date=? AND price=20", (ISO(MONDAY),)).fetchone()[0] == 3
      if MONDAY > TODAY else True, "packages that have not started keep their price")

# ---------- 6. backups: daily ones are pruned, tagged ones never ----------
os.makedirs(db.BACKUP_DIR, exist_ok=True)
# 40 daily copies that all sort AFTER the tagged one, so under a careless prune rule
# the tagged backup would be among the oldest and get deleted
for i in range(40):
    day = date(2027, 1, 1) + timedelta(days=i)
    open(os.path.join(db.BACKUP_DIR, f"academy-{day.isoformat()}.db"), "w").close()
db.backup_db(force=True)
names = os.listdir(db.BACKUP_DIR)
daily = [n for n in names if re.match(r"^academy-\d{4}-\d{2}-\d{2}\.db$", n)]
check(len(daily) == 30, f"only the last 30 daily backups are kept: {len(daily)}")
check(any("pre-fresh-start" in n for n in names), "the pre-reset backup survives pruning")

con.close()
print("FRESH_START_DB_FAILS", len(fails))
sys.exit(1 if fails else 0)
