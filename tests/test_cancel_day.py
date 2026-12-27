"""Cancel-a-session check on a throwaway DB: python tests/test_cancel_day.py"""
import os, sys, tempfile
from datetime import date, timedelta
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import database as db
tmp = tempfile.mkdtemp()
db.DB_PATH, db.BACKUP_DIR = os.path.join(tmp, "t.db"), os.path.join(tmp, "backups")   # never the real backups folder
db.init_db()
import app as appmod

st = db.get_settings()
st["training_days"] = ["Saturday", "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
db.save_settings(st)
con = db.get_db()
con.execute("INSERT INTO players (full_name, status) VALUES ('Kid','active')")
con.commit()
pid = con.execute("SELECT id FROM players").fetchone()["id"]
start = (date.today() - timedelta(days=3)).isoformat()
db.create_subscription(con, pid, start, price=20, sessions_total=12, amount=20)
sub = con.execute("SELECT * FROM subscriptions").fetchone()
before = db.sub_progress(con, sub)
yday = (date.today() - timedelta(days=1)).isoformat()
db.mark_attendance(con, pid, yday, None, "present", "admin")

c = appmod.app.test_client()
with c.session_transaction() as s:
    s["role"] = "admin"
r = c.post("/api/attendance/cancel-day", json={"date": yday, "note": "Rain"}).get_json()
assert r["ok"] and r["removed"] == 1, r
after = db.sub_progress(con, sub)
assert yday not in [d.isoformat() for d in after["dates"]], "cancelled day still a session"
assert after["expiry"] > before["expiry"], "package did not extend"
assert any(d.get("note") == "Rain" for d in db.get_settings()["closed_days"])
assert c.get("/attendance").status_code == 200
with c.session_transaction() as s:
    s["role"] = "coach"
assert c.post("/api/attendance/cancel-day", json={"date": yday}, headers={"Cf-Ray": "x"}).status_code == 403
print("CANCEL_DAY_OK", before["expiry"], "->", after["expiry"])
