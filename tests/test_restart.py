"""Finance restart on a throwaway DB: python tests/test_restart.py"""
import os, sys, tempfile
from datetime import date, timedelta
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import database as db
tmp = tempfile.mkdtemp()
db.DB_PATH, db.BACKUP_DIR = os.path.join(tmp, "t.db"), os.path.join(tmp, "backups")
db.init_db()
import app as appmod

today = date.today()
month, iso = today.isoformat()[:7], today.isoformat()
prev = (today.replace(day=1) - timedelta(days=1)).isoformat()
later = db.month_bounds(month)[1].isoformat()
st = db.get_settings()
st.update(opening_balance=300, training_days=["Saturday", "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday"])
db.save_settings(st)
con = db.get_db()
con.execute("INSERT INTO players (full_name, status) VALUES ('Omar Ali','active')")
con.execute("INSERT INTO coaches (name, salary_type, salary_amount, active, join_date) VALUES ('Monthly','monthly',100,1,?)", (prev,))
con.commit()
pid, cid = 1, con.execute("SELECT id FROM coaches").fetchone()["id"]
db.create_subscription(con, pid, prev, price=30, sessions_total=12, amount=20)       # still owes 10
pay = "INSERT INTO payments (player_id,amount,date,method,note,receipt_no) VALUES (1,?,?,'cash','',?)"
con.execute(pay, (15, prev, "A")); con.execute(pay, (25, iso, "B"))
exp = "INSERT INTO expenses (date,category,amount,note,recurring) VALUES (?,'other',?,'',?)"
for row in ((prev, 7, 0), (iso, 9, 0), (later, 11, 0), (prev, 40, 1), (prev, 2, 2)):
    con.execute(exp, row)
con.execute("INSERT INTO events (title,date,amount) VALUES ('Cup',?,50)", (iso,))
con.execute("INSERT INTO events (title,date) VALUES ('No amount yet',?)", (iso,))
con.execute("INSERT INTO salary_payouts (coach_id,month,amount,date,method) VALUES (?,?,30,?,'cash')", (cid, month, iso))
con.commit()

c = appmod.app.test_client()
def fin(m=month): return db.finance(con, m)
def keep(): return (db.player_balance(con, pid), db.player_balance(con, pid) and db.money_owed(con)["total"],
                    tuple(con.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in
                          ("players", "subscriptions", "payments", "expenses", "events", "salary_payouts")))
before, prev_fin = keep(), fin(prev[:7])
assert fin()["revenue"] > 0 and db.cash_balance(con) != 0

assert c.post("/finance/restart").status_code == 302
con.close(); con = db.get_db()
f = fin()
assert db.cash_balance(con) == 0, db.cash_balance(con)
assert (f["revenue"], f["earned"], f["expenses"], f["profit"]) == (0, 0, 0, 0), f
assert keep() == before, "history changed"
p = fin(prev[:7])
assert (p["revenue"], p["expenses"]) == (prev_fin["revenue"], prev_fin["expenses"]), "last month changed"
assert len(os.listdir(db.BACKUP_DIR)) >= 1

# money after the restart counts, once, in both the month and the box
con.execute(pay, (20, iso, "C")); con.execute(exp, (iso, 5, 0)); con.commit()
assert fin()["revenue"] == 20 and fin()["expenses"] == 5 and db.cash_balance(con) == 15
coach = con.execute("SELECT * FROM coaches").fetchone()
s = db.salary_status(con, coach, month)
assert s["left"] == 70, dict(s)                                    # 100 due, 30 handed over before
con.execute("INSERT INTO salary_payouts (coach_id,month,amount,date,method) VALUES (?,?,70,?,'cash')", (cid, month, iso)); con.commit()
assert db.salary_status(con, coach, month)["left"] == 0
assert fin()["salaries"] == 70 and db.cash_balance(con) == -55

# an old sponsorship amount filled in later counts; a settled row stays settled when edited
con.execute("UPDATE events SET amount=10 WHERE title='No amount yet'"); con.commit()
assert db.cash_balance(con) == -45
old = con.execute("SELECT id FROM payments WHERE receipt_no='B'").fetchone()["id"]
c.post(f"/payments/{old}/edit", data={"amount": "26", "method": "cash", "date": iso, "note": ""})
assert fin()["revenue"] == 30 and db.cash_balance(con) == -45, fin()
# a settings tab opened before the restart must not bring the old opening balance back
c.post("/settings", data={"opening_balance": "300", "opening_was": "300"})
assert db.get_settings()["opening_balance"] == 0
# next month costs are normal again
nxt = (db.month_bounds(month)[1] + timedelta(days=1)).isoformat()[:7]
assert db.month_salaries(con, nxt) == 100
# a monthly cost added now with an old start date is charged from the restart month only
box = db.cash_balance(con)
con.execute(exp, ("2020-01-01", 3, 1)); con.commit()
assert db.cash_balance(con) == box - 3, (box, db.cash_balance(con))
# court money logged before the restart still shows as logged today
con.execute("INSERT INTO expenses (date,category,amount,note,settled) VALUES (?,'court_rent',5,'Court',2)", (iso,)); con.commit()
assert len(db.session_costs_on(con, iso)) == 1
# a sponsored event postponed past today counts when it happens
ev = con.execute("SELECT id FROM events WHERE title='Cup'").fetchone()["id"]
c.post("/events/save", data={"id": ev, "title": "Cup", "date": (today + timedelta(days=40)).isoformat(), "amount": "50", "kind": "other"})
assert con.execute("SELECT settled FROM events WHERE id=?", (ev,)).fetchone()[0] == 0
# restarting again in a later month would rewrite this month's history, so it is refused
s2 = db.get_settings(); s2["finance_reset"] = prev; db.save_settings(s2)
rows = con.execute("SELECT SUM(settled) FROM payments").fetchone()[0]
c.post("/finance/restart")
assert con.execute("SELECT SUM(settled) FROM payments").fetchone()[0] == rows and db.get_settings()["finance_reset"] == prev
assert "restartSheet" not in c.get("/finance").get_data(as_text=True)
for page in ("/finance", "/dashboard", "/analytics", "/payments", f"/finance?month={prev[:7]}"):
    assert c.get(page).status_code == 200, page
print("RESTART_OK")
