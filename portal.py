# -*- coding: utf-8 -*-
"""Player portal: the read-only page behind each player's private link.

Everything here comes from the same calendar math the office uses, so the page and
the player card can never disagree. No phone numbers, birth date, notes or anything
about other players is included."""
from datetime import date, timedelta

import database as db


def _package(con, sub, marks, st, next_start=None):
    """One package with every session date and what happened on it. When a newer package
    started before this one ran out, this one is shown up to the day before."""
    prog = db.sub_progress(con, sub, st)
    today = date.today()
    dates = [d for d in prog["dates"] if not (next_start and d >= next_start)]
    rows = []
    for d in dates:
        m = marks.get(d.isoformat())
        rows.append({"date": d.isoformat(), "today": d == today,
                     "state": m["status"] if m else ("next" if d >= today else "nomark")})
    end = date.fromisoformat(prog["expiry"])
    cut = bool(next_start and next_start <= end)
    if cut:
        end = max(date.fromisoformat(sub["start_date"]), next_start - timedelta(days=1))
    count = lambda s: sum(1 for r in rows if r["state"] == s)
    return {"id": sub["id"], "start": sub["start_date"], "end": end.isoformat(), "replaced": cut,
            "total": prog["total"], "used": prog["used"], "left": prog["left"], "days_left": prog["days_left"],
            "present": count("present"), "absent": count("absent"), "excused": count("excused"),
            "nomark": count("nomark"), "sessions": rows,
            "next": next((r["date"] for r in rows if r["date"] >= today.isoformat()), None)}


def view(con, player):
    """Everything the portal page shows for one player."""
    st = db.get_settings()
    pid, today = player["id"], date.today()
    active = db.get_active_subscription(con, pid, st)
    subs = con.execute("SELECT * FROM subscriptions WHERE player_id=? ORDER BY start_date, id", (pid,)).fetchall()
    marks = {r["session_date"]: r for r in con.execute(
        "SELECT session_date, status, COALESCE(trial,0) trial FROM attendance WHERE player_id=?", (pid,)).fetchall()}
    packs = []
    for i, s in enumerate(subs):
        nxt = date.fromisoformat(subs[i + 1]["start_date"]) if i + 1 < len(subs) else None
        packs.append(_package(con, s, marks, st, nxt))
    current = next((p for p in packs if active and p["id"] == active["id"]), None)
    upcoming = [p for p in packs if p["start"] > today.isoformat() and p is not current]
    past = [p for p in reversed(packs) if p is not current and p not in upcoming]
    inside = {r["date"] for p in packs for r in p["sessions"]}
    # trials and sessions attended without a package
    other = [{"date": d, "state": m["status"], "trial": bool(m["trial"])}
             for d, m in sorted(marks.items(), reverse=True) if d not in inside]
    pays = con.execute("SELECT date, amount, method, receipt_no FROM payments WHERE player_id=? "
                       "ORDER BY date DESC, id DESC", (pid,)).fetchall()
    waiting = bool(current and current["start"] > today.isoformat())
    # what the last paid-up day is, counting a renewal that is already booked
    last_end = max([p["end"] for p in packs if p["end"] >= today.isoformat()], default=None)
    return {
        "current": current, "waiting": waiting, "upcoming": upcoming, "past": past, "other": other,
        "payments": pays, "paid_total": round(sum(p["amount"] for p in pays), 2),
        "balance": db.player_balance(con, pid), "covered_until": last_end,
        "renew_soon": bool(current and not waiting and not upcoming
                           and (current["left"] <= 2 or current["days_left"] <= 5)),
        "freezes": con.execute("SELECT start_date, end_date FROM player_freezes WHERE player_id=? "
                               "ORDER BY start_date DESC", (pid,)).fetchall(),
    }
