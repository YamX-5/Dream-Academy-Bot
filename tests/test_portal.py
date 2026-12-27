"""Player portal + zero_money, on a throwaway DB:  python tests/test_portal.py"""
import os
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
import zero_money  # noqa: E402

appmod.EXPORTS_DIR = os.path.join(tmp, "exports")
T = date.today()
OUT = {"base_url": "https://dream.example"}          # an outside visitor, not the laptop
fails = []


def check(cond, msg):
    if not cond:
        fails.append(msg)
        print("FAIL:", msg)


con = db.get_db()


def player(name, **kw):
    c = {"full_name": name, "status": "active", "join_date": "2026-09-01", "group_id": 1, **kw}
    cur = con.execute(f"INSERT INTO players ({','.join(c)}) VALUES ({','.join('?' * len(c))})", tuple(c.values()))
    con.commit()
    return cur.lastrowid


iso = lambda n: (T + timedelta(days=n)).isoformat()
sami = player("Sami Test", phone="0791111111", guardian_phone="0792222222", notes="SECRETNOTE", birth_date="2012-03-04")
omar = player("Omar Other")
new = player("Nora New")
pend = player("Pending Kid", status="pending")
froz = player("Frozen Kid")
s_old, _ = db.create_subscription(con, sami, iso(-70), price=20, sessions_total=12)
s_cur, _ = db.create_subscription(con, sami, iso(-10), price=20, sessions_total=12, amount=15)
db.create_subscription(con, froz, iso(-10), price=20, sessions_total=12)
db.freeze_player(con, froz)
held = [d for d in db.sessions_between(iso(-10), iso(-1))]
db.mark_attendance(con, sami, held[0].isoformat(), 1, "present")
db.mark_attendance(con, sami, held[1].isoformat(), 1, "absent")

anon = appmod.app.test_client()
admin = appmod.app.test_client()                      # localhost = admin
key = lambda pid: db.portal_key(con, pid)
page = lambda pid, lang="en": anon.get(f"/p/{key(pid)}?lang={lang}", **OUT)

r = page(sami)
h = r.get_data(as_text=True)
check(r.status_code == 200 and "Sami Test" in h, "portal opens without login")
info = appmod.player_sub_info(con, con.execute("SELECT * FROM players WHERE id=?", (sami,)).fetchone())
check(f"<b>{info['left']}</b><span>sessions left" in h, "sessions left matches the office")
check('class="present"' in h and 'class="absent"' in h, "came and missed are listed")
check("Past packages" in h and "Still to pay: 5 JD" in h and "15 JD" in h, "history, balance, payments")
check(all(x not in h for x in ("SECRETNOTE", "0791111111", "0792222222", "2012-03-04", "Omar Other")), "nothing private leaks")
check(r.headers["X-Robots-Tag"].startswith("noindex") and "no-store" in r.headers["Cache-Control"], "not indexed or cached")
ar = page(sami, "ar").get_data(as_text=True)
check('dir="rtl"' in ar and "حصص ضايلة" in ar and "po_" not in ar and "po_" not in h, "Arabic page")
check('dir="rtl"' in anon.get(f"/p/{key(sami)}", **OUT).get_data(as_text=True), "Arabic by default")
check("No package yet" in page(new).get_data(as_text=True), "new player")
check("Frozen since" in page(froz).get_data(as_text=True), "frozen player")

# access
check(anon.get("/p/nope", **OUT).status_code == 404 and anon.get(f"/p/{sami}", **OUT).status_code == 404, "bad keys 404")
check(anon.get(f"/p/{key(pend)}", **OUT).status_code == 404, "pending player has no page")
for u in ("/portal-links", f"/players/{sami}", "/finance"):
    check(anon.get(u, **OUT).status_code == 302, f"{u} still needs login")
check(anon.post(f"/players/{sami}/portal/new", **OUT).status_code == 302, "new link needs login")
check(anon.post(f"/p/{key(sami)}", **OUT).status_code == 405, "portal is read only")
check(len({key(p) for p in (sami, omar, new)}) == 3 and len(key(sami)) >= 20, "random key each")

# a forged login made with the old public key must not work
from flask.sessions import SecureCookieSessionInterface  # noqa: E402
import flask  # noqa: E402
fake = flask.Flask("x")
fake.secret_key = "dream-academy-local-secret-key-2026"
forged = SecureCookieSessionInterface().get_signing_serializer(fake).dumps({"role": "admin"})
bad = appmod.app.test_client()
check(bad.get("/finance", headers={"Cookie": f"session={forged}"}, **OUT).status_code == 302, "forged login refused")

# admin side
card = admin.get(f"/players/{sami}").get_data(as_text=True)
check(f"/p/{key(sami)}" in card and "wa.me/962791111111" in card, "card has link, WhatsApp to the player's own number")
links = admin.get("/portal-links").get_data(as_text=True)
check("Sami Test" in links and "Frozen Kid" in links and "Pending Kid" not in links, "links page")
old = key(sami)
admin.post(f"/players/{sami}/portal/new")
check(key(sami) != old and anon.get(f"/p/{old}", **OUT).status_code == 404 and page(sami).status_code == 200, "new link kills the old")

# a booked renewal, then a same-day package on top of a running one
db.create_subscription(con, sami, iso(60), price=20, sessions_total=12, amount=0)
check("Already renewed" in page(sami).get_data(as_text=True), "booked renewal shows")

# zero everything
db.add_payment(con, omar, 50)
con.execute("INSERT INTO expenses (date, category, amount, recurring) VALUES (?,?,?,1)", (iso(-40), "rent", 100))
con.commit()
n = lambda t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
before = (n("players"), n("subscriptions"), n("attendance"))
check(zero_money.main() == 0, "zero_money runs")
f = db.finance(con)
check(not any((abs(db.cash_balance(con)), f["revenue"], f["earned"], f["expenses"], f["profit"], db.money_owed(con)["total"])), "all money zero")
check((n("players"), n("subscriptions"), n("attendance")) == before, "players, subscriptions, attendance kept")
check(any("pre-zero-money" in x for x in os.listdir(db.BACKUP_DIR)), "backup saved")
db.create_subscription(con, sami, T.isoformat(), price=20, sessions_total=12)
h = page(sami).get_data(as_text=True)
check("Replaced by a newer package" in h and "20 JD total" in h, "new package takes over, old one stays in history")
check(db.cash_balance(con) == 20 and db.player_balance(con, sami) == 0, "money counts again from the new package")
print("PORTAL_FAILS", len(fails))
sys.exit(1 if fails else 0)
