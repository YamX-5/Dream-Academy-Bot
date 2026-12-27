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
# "Count them": the month's left-out payments join the month and the box, once
n, left_out = db.uncounted_payments(con, month); assert n and left_out
older = con.execute("SELECT COUNT(*) FROM payments WHERE settled=1").fetchone()[0]
rev, box = fin()["revenue"], db.cash_balance(con)
c.post("/payments/count", data={"month": ""})
assert db.uncounted_payments(con, month)[0] == n, "a missing month must change nothing"
for _ in range(2):
    c.post("/payments/count", data={"month": month})
    assert (fin()["revenue"], db.cash_balance(con)) == (rev + left_out, box + left_out)
assert older and con.execute("SELECT COUNT(*) FROM payments WHERE settled=1").fetchone()[0] == older
# money received: from a player it is a receipt, from elsewhere it counts but is not an event
rev, box = fin()["revenue"], db.cash_balance(con)
c.post("/money/receive", data={"source": "player", "player_id": pid, "amount": "20", "date": iso, "method": "cliq"})
c.post("/money/receive", data={"source": "other", "note": "Shirts", "amount": "12.5", "date": iso})
for bad in ("nan", "inf", "-5", "", "x"):
    c.post("/money/receive", data={"source": "other", "note": "Bad", "amount": bad, "date": iso})
assert (fin()["revenue"], db.cash_balance(con)) == (rev + 32.5, box + 32.5)
import assistant, excel_io, io
from openpyxl import load_workbook
rows = lambda data: [r for ws in load_workbook(io.BytesIO(data)) for r in ws.iter_rows(values_only=True)]
want = fin()["revenue"]
assert any(r[1] == want for r in rows(excel_io.export_all(con)) if "Revenue" in str(r[0]))
assert f"{want:g} JD" in str(assistant.ask(con, "revenue this month", "en"))
assert any("Shirts" in r for r in rows(c.get(f"/payments/export?month={month}&method=cash").data))
assert "Shirts" in c.get("/payments?method=cash").get_data(as_text=True) and "Shirts" not in c.get("/payments?method=cliq").get_data(as_text=True)
# a later restart hides other money too, and it can be counted again
con.execute("UPDATE events SET settled=2 WHERE title='Shirts'"); con.commit()
assert db.uncounted_payments(con, month) == (1, 12.5) and "Shirts" in c.get("/payments").get_data(as_text=True)
c.post("/payments/count", data={"month": month}); assert fin()["revenue"] == want
# money already received cannot be dated in the future
c.post("/money/receive", data={"source": "other", "note": "Later", "amount": "1", "date": (today + timedelta(days=2)).isoformat()})
late = con.execute("SELECT id, date FROM events WHERE title='Later'").fetchone(); assert late["date"] == iso
c.post(f"/money/{late['id']}/delete")
assert "Shirts" in c.get("/payments").get_data(as_text=True) and "Shirts" not in c.get("/events").get_data(as_text=True)
shirts = con.execute("SELECT id FROM events WHERE title='Shirts'").fetchone()["id"]
c.post(f"/money/{ev}/delete"); c.post(f"/money/{shirts}/delete")
assert con.execute("SELECT 1 FROM events WHERE id=?", (ev,)).fetchone(), "only other money is deleted here"
assert fin()["revenue"] == rev + 20
# restarting again in a later month would rewrite this month's history, so it is refused
s2 = db.get_settings(); s2["finance_reset"] = prev; db.save_settings(s2)
rows = con.execute("SELECT SUM(settled) FROM payments").fetchone()[0]
c.post("/finance/restart")
assert con.execute("SELECT SUM(settled) FROM payments").fetchone()[0] == rows and db.get_settings()["finance_reset"] == prev
assert "restartSheet" not in c.get("/finance").get_data(as_text=True)
for page in ("/finance", "/dashboard", "/analytics", "/payments", f"/finance?month={prev[:7]}"):
    assert c.get(page).status_code == 200, page
print("RESTART_OK")
