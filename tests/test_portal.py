"""Player logins and portal isolation on a throwaway DB: python tests/test_portal.py"""
import os, sys, tempfile
from datetime import date, timedelta
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import database as db
tmp = tempfile.mkdtemp()
db.DB_PATH, db.BACKUP_DIR = os.path.join(tmp, "t.db"), os.path.join(tmp, "backups")
db.init_db()
import app as appmod
import push
push.KEY_FILE = os.path.join(os.path.dirname(db.DB_PATH), "vapid.pem")

con = db.get_db()
add = "INSERT INTO players (full_name, status, notes, guardian_phone) VALUES (?,?,'SECRET-NOTE','0790000000')"
for name, status in (("Omar Ali", "active"), ("omar Zaid", "active"), ("أحمد سعيد", "active"), ("احمد خالد", "frozen"), ("Gone Kid", "left")):
    con.execute(add, (name, status))
con.commit()
db.create_subscription(con, 1, date.today().isoformat(), price=30, sessions_total=12, amount=20)
con.execute("UPDATE payments SET note='PAY-NOTE'"); con.commit()
db.ensure_accounts(con)
names = [r["username"] for r in con.execute("SELECT username FROM players ORDER BY id")]
assert names == ["omar", "omar2", "احمد", "احمد2", "gone"], names

WEB = {"base_url": "https://example.com"}      # not localhost: localhost is always admin
n = [0]
def client(ip=None):
    c = appmod.app.test_client(); n[0] += 1
    c.environ_base["REMOTE_ADDR"] = ip or f"10.0.0.{n[0]}"
    return c
def login(c, user, pw): return c.post("/login", data={"username": user, "password": pw}, **WEB)

# default password works in any spelling, then a new one is forced
c = client()
assert login(c, " OMAR ", "١٢٣٤").location.endswith("/portal")
for path in ("/portal", "/"):
    assert "/portal" in c.get(path, **WEB).location
assert c.get("/portal", **WEB).location.endswith("/portal/password")
for bad in ("1234", "omar"):
    assert c.post("/portal/password", data={"new": bad}, **WEB).status_code == 200
assert c.post("/portal/password", data={"new": "hoops77"}, **WEB).status_code == 302
page = c.get("/portal", **WEB)
html = page.get_data(as_text=True)
assert page.status_code == 200 and "Omar" in html
for leak in ("SECRET-NOTE", "PAY-NOTE", "Zaid", "scrypt", "/api/assistant", "0790000000"):
    assert leak not in html, leak

# a player reaches nothing but the portal, on every route of the app
allowed = {"/portal", "/portal/password", "/portal/push", "/portal/away", "/sw.js", "/login", "/logout", "/lang/<code>"}
for r in appmod.app.url_map.iter_rules():
    if r.rule in allowed or r.endpoint == "static" or r.rule.startswith("/lang"):
        continue
    url = r.build({a: 2 for a in r.arguments})[1] if r.arguments else r.rule
    for m in r.methods & {"GET", "POST"}:
        res = c.open(url, method=m, **WEB)
        ok = res.status_code in (401, 403, 404) or (res.status_code == 302 and "/portal" in res.location)
        assert ok, (m, r.rule, res.status_code, res.location)

# even on the academy laptop a player session is only a player
assert login(client("127.0.0.1"), "omar", "1234").status_code == 200, "old default still accepted"
lap = appmod.app.test_client()
lap.post("/login", data={"username": "omar", "password": "hoops77"})
assert "/portal" in lap.get("/finance").location

# reset signs the player out everywhere and brings 1234 back
admin = client()
assert admin.post("/login", data={"pin": "0000"}, **WEB).status_code == 302
assert admin.post("/players/1/reset-login", **WEB).status_code == 302
assert c.get("/portal", **WEB).location.endswith("/login")
assert login(client(), "omar", "hoops77").status_code == 200
assert login(client(), "omar", "1234").status_code == 302

# frozen may enter, left may not, unknown says the same thing as a wrong password
assert login(client(), "أحمد2", "1234").status_code == 302
assert login(client(), "gone", "1234").status_code == 200
# a player who leaves loses access at once
z = client(); login(z, "omar2", "1234"); z.post("/portal/password", data={"new": "hoops88"}, **WEB)
assert z.get("/portal", **WEB).status_code == 200
con.execute("UPDATE players SET status='left' WHERE id=2"); con.commit()
assert z.get("/portal", **WEB).location.endswith("/login")

# guessing gets locked per device, and does not lock anyone else
g = client()
for _ in range(8): login(g, "omar", "nope")
assert login(g, "omar", "1234").status_code == 200, "not locked"
assert login(client(), "omar", "1234").status_code == 302, "locked everyone"
s = client()
for _ in range(8): s.post("/login", data={"pin": "9"}, **WEB)
assert s.post("/login", data={"pin": "0000"}, **WEB).status_code == 200

# the return address after login stays on this site
for evil in ("//evil.com", "https://evil.com", "/\\evil.com", "/%09/evil.com"):
    assert "evil" not in client().post("/login?next=" + evil, data={"pin": "0000"}, **WEB).location
for lang in ("en", "ar"):
    admin.get("/lang/" + lang, **WEB)
    for path in ("/players/logins", "/players/1", "/players", "/dashboard", "/settings", "/qr", "/finance", "/groups", "/events", "/attendance", "/analytics", "/payments", "/players/new", "/receipt/1"):
        assert admin.get(path, **WEB).status_code == 200, path
assert client().get("/portal", **WEB).location.endswith("/login")
# the admin can rename a login; two players never share one
adm = client(); adm.environ_base["REMOTE_ADDR"] = "127.0.0.1"
assert "error=taken" in adm.post("/players/1/username", data={"username": " OMAR2 "}).location
assert "error=empty" in adm.post("/players/1/username", data={"username": " . "}).location
adm.post("/players/1/username", data={"username": "عمر"})
con.close(); con = db.get_db()
assert con.execute("SELECT username FROM players WHERE id=1").fetchone()[0] == "عمر"
for path in ("/players/2/username", "/money/receive", "/payments/count", "/money/1/delete"):
    r = client().post(path, data={"username": "hack", "amount": "5", "source": "other", "month": "2026-12"}, **WEB)
    assert r.status_code in (302, 401, 403) and "/login" in (r.location or "/login"), (path, r.status_code)
assert con.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
print("PORTAL_OK")
