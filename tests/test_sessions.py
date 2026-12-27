"""Real sessions, court rent and notifications on a throwaway DB: python tests/test_sessions.py"""
import os, sys, tempfile
from datetime import date, timedelta
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import database as db
tmp = tempfile.mkdtemp()
db.DB_PATH, db.BACKUP_DIR = os.path.join(tmp, "t.db"), os.path.join(tmp, "backups")   # never the real backups folder
db.init_db()
import app as appmod
import push
push.KEY_FILE = os.path.join(tmp, "vapid.pem")

T = date.today()
day = lambda n: (T + timedelta(days=n)).isoformat()
con = db.get_db()
st = db.get_settings(); st["training_days"] = list(db.WEEKDAY_NAMES); db.save_settings(st)   # calendar eats one a day
g1, g2 = [r["id"] for r in con.execute("SELECT id FROM groups LIMIT 2")]
def player(name, g, start=None, **kw):
    pid = con.execute("INSERT INTO players (full_name,status,group_id,trial_used) VALUES (?,'active',?,1)", (name, g)).lastrowid
    con.commit()
    if start is not None:
        db.create_subscription(con, pid, day(start), price=12, sessions_total=12, amount=12, **kw)
    return pid
used = lambda pid, i=-1: [db.sub_progress(con, s)["used"] for s in con.execute("SELECT * FROM subscriptions WHERE player_id=? ORDER BY start_date, id", (pid,))][i]
a, b = player("A", g1, -10), player("B", g2, -10)
old = player("Old", g1, -60)                      # finished long ago
short = player("Short", g1, -20)                  # the calendar ended it, really only a few held
for n in (-9, -6, -3):
    db.mark_attendance(con, a, day(n), g1, "present")
db.mark_attendance(con, b, day(-6), g2, "present")
assert used(a) == 11 and used(b) == 11
prev = (T.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
earned_before, copy_before = db.earned_between(con, *db.month_bounds(prev)), [tuple(r) for r in con.execute("SELECT * FROM subscriptions WHERE player_id=?", (old,))]

# before the switch, cancelling the day also takes back an announced session and its rent
x = db.save_real_session(con, None, day(-4), "18:00", "Court", [], 5, 1)
db.cancel_session(con, day(-4))
assert not con.execute("SELECT 1 FROM sessions WHERE cancelled=0").fetchone() and not con.execute("SELECT 1 FROM expenses WHERE session_id=?", (x,)).fetchone()
con.execute("DELETE FROM sessions"); con.commit(); st = db.get_settings(); st["closed_days"] = []; db.save_settings(st)
nog = player("NoGroup", None, -10)

# preview changes nothing, and matches what the switch does
look = db.switch_to_real(con)
assert {p["name"]: (p["old"], p["new"]) for p in look["players"]} == {"A": (11, 3), "B": (11, 1), "Short": (12, 3), "NoGroup": (11, 3)}, look
assert used(a) == 11 and not db.get_settings().get("flex_from") and not con.execute("SELECT 1 FROM sessions").fetchone()
assert [p["new"] for p in db.switch_to_real(con, skip={day(-3)})["players"]] == [2, 1, 2, 2]
sid_short = next(p["sub"] for p in look["players"] if p["name"] == "Short")
db.switch_to_real(con, reopen={sid_short}, commit=True)
assert (used(a), used(b), used(short)) == (3, 1, 3), (used(a), used(b), used(short))
assert db.switch_to_real(con, commit=True) is None, "second switch must do nothing"
assert os.listdir(db.BACKUP_DIR), "no safety copy"
assert copy_before == [tuple(r) for r in con.execute("SELECT * FROM subscriptions WHERE player_id=?", (old,))], "finished package moved"
assert db.earned_between(con, *db.month_bounds(prev)) == earned_before, "an earlier month moved"

# announced sessions: group only, once a day, tomorrow not used yet, rent in expenses
c = appmod.app.test_client()
def role(r, **kw):
    with c.session_transaction() as s:
        s.clear(); s["role"] = r; s.update(kw)
role("admin")
rent = lambda: [tuple(r) for r in con.execute("SELECT date, amount FROM expenses WHERE session_id IS NOT NULL ORDER BY id")]
form = dict(day="today", time="18:00", place="Court", groups=[g1], rent="5", hours="1.5", tell="1")
r = c.post("/sessions/save", data=form)
assert "tell=new" in r.headers["Location"], r.headers["Location"]
c.post("/sessions/save", data=form)                                     # double tap
assert con.execute("SELECT COUNT(*) n FROM sessions WHERE date=? AND cancelled=0", (day(0),)).fetchone()["n"] == 1
assert (used(a), used(b)) == (4, 1) and rent() == [(day(0), 7.5)], rent()
c.post("/sessions/save", data=dict(day="tomorrow", time="19:30", place="Hall", rent="other", rent_other="6", hours="2"))
assert used(a) == 4 and rent()[1] == (day(1), 12)
assert db.get_active_subscription(con, a)["sessions_used"] == 4
sid = con.execute("SELECT id FROM sessions WHERE date=? AND cancelled=0", (day(0),)).fetchone()["id"]
c.post("/sessions/save", data=dict(form, id=sid, rent="8", hours="1", groups=[g1, g2]))        # edit: rent replaced, B now included
assert rent()[0] == (day(0), 8) and used(b) == 2, (rent(), used(b))
db.mark_attendance(con, a, day(0), g1, "present")
assert "tell=cancelled" in c.post(f"/sessions/{sid}/cancel").headers["Location"]
assert (used(a), used(b)) == (3, 1) and len(rent()) == 1
assert not con.execute("SELECT 1 FROM attendance WHERE session_date=?", (day(0),)).fetchone()
for bad in (dict(form, time="99:00"), dict(form, time=""), dict(form, day="date", date="x"), dict(form, day="date", date="2001-01-01")):
    assert "error=1" in c.post("/sessions/save", data=bad).headers["Location"]

# marking a day nobody announced makes the session, unmarking takes it back; a future mis-tap does nothing
db.mark_attendance(con, a, day(0), g1, "present"); assert (used(a), used(b)) == (4, 1)
db.mark_attendance(con, a, day(0), g1, "none"); assert used(a) == 3
db.mark_attendance(con, a, day(5), g1, "present"); assert not db.is_training_day(day(5))
db.mark_attendance(con, a, day(5), g1, "none")

# moving group keeps the past; frozen days are not used
con.execute("UPDATE players SET group_id=? WHERE id=?", (g2, a)); con.commit(); assert used(a) == 3
con.execute("UPDATE players SET group_id=? WHERE id=?", (g1, a)); con.commit()

# two packages: each session comes off one, the oldest first, and the second starts right after
q = player("Q", g1, -9)
con.execute("UPDATE subscriptions SET sessions_total=4 WHERE player_id=?", (q,)); con.commit()
assert used(q) == 3
follows = date.fromisoformat(db.get_active_subscription(con, q)["expiry_date"]) + timedelta(days=1)   # what the app suggests
db.create_subscription(con, q, follows.isoformat(), price=12, sessions_total=12, amount=0)
db.save_real_session(con, None, day(0), "18:00", "", []); assert (used(q, 0), used(q, 1)) == (4, 0)
for n in (-1, -2):
    db.save_real_session(con, None, day(n), "18:00", "", [])
assert (used(q, 0), used(q, 1)) == (4, 2), (used(q, 0), used(q, 1))
assert db.get_active_subscription(con, q)["sessions_total"] == 12 and db.player_balance(con, q) == 12

# a renewal dated later on purpose waits for its date
w = player("Later", g1, -9)
con.execute("UPDATE subscriptions SET sessions_total=2 WHERE player_id=?", (w,)); con.commit()
con.execute("UPDATE subscriptions SET sessions_total=9 WHERE player_id=?", (w,)); con.commit()
db.create_subscription(con, w, day(60), price=12, sessions_total=12, amount=0)
con.execute("UPDATE subscriptions SET sessions_total=2 WHERE player_id=? AND sessions_total=9", (w,)); con.commit()
db.refresh_groups(con, set())
assert used(w, 1) == 0 and con.execute("SELECT MAX(start_date) d FROM subscriptions WHERE player_id=?", (w,)).fetchone()["d"] == day(60)

# one session far ahead does not hide the days still expected before it
far = db.save_real_session(con, None, day(20), "18:00", "", [])
assert len(db.sessions_between(day(1), day(20))) == 20
db.cancel_real_session(con, far)

# settings saved from an old tab keep every session
n = len(db.get_settings()["_sessions"]); s0 = db.get_settings()
db.save_real_session(con, None, day(2), "18:00", "", []); db.save_settings(s0)
assert len(db.get_settings()["_sessions"]) == n + 1

# notifications: only known push services, one per phone, dead ones forgotten, failures harmless
db.ensure_accounts(con)
con.execute("UPDATE players SET pw_hash='x', pw_stamp='s' WHERE id IN (?,?)", (a, b)); con.commit()
sub = lambda end: {"endpoint": end, "keys": {"p256dh": "k", "auth": "x"}}
fcm = "https://fcm.googleapis.com/fcm/send/"
for pid, end in ((a, fcm + "shared"), (b, fcm + "shared"), (a, fcm + "dead")):
    role("player", player_id=pid, stamp="s"); assert c.post("/portal/push", json=sub(end)).status_code == 200
for bad in (sub("https://evil.example/x"), sub("http://127.0.0.1/"), {"endpoint": fcm}, [], sub(5)):
    assert c.post("/portal/push", json=bad).status_code == 400, bad
page = c.get("/portal").data.decode(); assert "pushCard" in page and "Hall" in page
# "I can't come": own upcoming sessions only, undoable, cleared when the time changes
hall = con.execute("SELECT id FROM sessions WHERE place='Hall'").fetchone()["id"]
other = db.save_real_session(con, None, day(3), "18:00", "", [g2]); past = db.save_real_session(con, None, day(-12), "18:00", "", [])
who = lambda s: [r["player_id"] for r in con.execute("SELECT player_id FROM session_away WHERE session_id=?", (s,))]
for s in (hall, hall, other, past, 999, "x"):
    c.post("/portal/away", data={"session": s, "away": "1"})
assert who(hall) == [a] and not who(other) and not who(past), "answered for a session that is not theirs"
c.post("/portal/away", data={"session": hall, "away": "0"}); assert not who(hall)
c.post("/portal/away", data={"session": hall, "away": "1"})
db.save_real_session(con, hall, day(1), "19:30", "Hall", [], 6, 2); assert who(hall) == [a]
db.save_real_session(con, hall, day(1), "20:30", "Hall", [], 6, 2); assert not who(hall)
db.save_real_session(con, hall, day(1), "19:30", "Hall", [], 6, 2)
c.post("/portal/away", data={"session": hall, "away": "1"})
db.cancel_real_session(con, other); db.cancel_real_session(con, past)

# "I want to renew": only when nearly finished and nothing bought yet
st = db.get_settings(); st["academy_phone"] = "0790000000"; db.save_settings(st)
shown = lambda: "I want to renew" in c.get("/portal").data.decode()
assert not shown()
con.execute("UPDATE subscriptions SET sessions_total=5 WHERE player_id=?", (a,)); con.commit(); assert shown()
nxt = db.create_subscription(con, a, day(50), price=12, sessions_total=12, amount=0)[0]; assert not shown()
db.delete_subscription(con, nxt); con.execute("UPDATE subscriptions SET sessions_total=12 WHERE player_id=?", (a,)); con.commit()

# best streak and this month's rate
x = player("Streak", g1)
for n, s in enumerate(["present", "present", "present", "absent", "present", "excused", "present"]):
    con.execute("INSERT INTO attendance (player_id, session_date, group_id, status) VALUES (?,?,?,?)", (x, f"2020-01-{n + 1:02d}", g1, s))
r = db.attendance_rate(con, x); assert (r["best"], r["streak"], r["month"]) == (3, 2, None), r
con.execute("INSERT INTO attendance (player_id, session_date, group_id, status) VALUES (?,?,?,'absent')", (x, day(0), g1)); con.commit()
assert db.attendance_rate(con, x)["month"] == 0
db.delete_player(con, x)

assert c.get("/sessions").status_code == 302 and c.post("/api/sessions/1/notify", json={"kind": "new"}).status_code == 403
assert c.post("/sessions/save", data=form).status_code == 302 and c.get("/sessions/switch").status_code == 302
got = []
push.send = lambda s, m, who: got.append((s["endpoint"], m["title"])) or ("gone" if "dead" in s["endpoint"] else "ok")
role("admin")
tomorrow = con.execute("SELECT id FROM sessions WHERE date=? AND cancelled=0", (day(1),)).fetchone()["id"]
r = c.post(f"/api/sessions/{tomorrow}/notify", json={"kind": "new"}).get_json()
assert r == {"ok": True, "sent": 1, "failed": 0} and len(got) == 2 and got[0][1] == "Training tomorrow at 7:30 PM", (r, got)
assert not con.execute("SELECT 1 FROM push_subs WHERE endpoint LIKE '%dead'").fetchone()
assert c.post(f"/api/sessions/{tomorrow}/notify", json={"kind": "cancelled"}).status_code == 400
role("coach"); assert c.post("/sessions/save", data=form, headers={"Cf-Ray": "x"}).status_code in (302, 403)

role("admin")
assert "can&#39;t come" in c.get("/sessions").data.decode()
assert [p["name"] for p in c.get(f"/api/attendance?group={g1}&date={day(1)}").get_json()["players"] if p["away"]] == ["A"]
for u in ("/dashboard", "/sessions", "/sessions/switch", "/attendance", "/players", f"/players/{a}", "/finance", "/analytics", "/settings", "/sw.js"):
    assert c.get(u).status_code in (200, 302), u
c.post("/expenses/copy", data={"from_month": day(1)[:7], "to_month": "2031-01"})
assert not con.execute("SELECT 1 FROM expenses WHERE date LIKE '2031%'").fetchone(), "session rent copied"
db.delete_player(con, a); con.commit()
import excel_io; print("SESSIONS_OK")
