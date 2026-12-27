"""Set every money figure to zero. Run once from the app folder:  python3 zero_money.py

Saves a backup first and stops if that fails. Removes payments, coach pay-outs, all
costs (rent too) and event income, and sets the cash box to 0. Players, packages,
attendance, groups and coaches stay. Existing packages are set to 0 JD so nobody owes."""
import sys

import database as db


def main():
    backup = db.backup_db(tag="pre-zero-money")
    if not backup:
        print("Backup failed. Nothing was changed.")
        return 1
    db.init_db()
    con = db.get_db()
    count = lambda t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    r = db.reset_money(con, keep_recurring=False, cash_now=0)
    # packages booked to start later still carry a price; nothing may show as owed
    con.execute("UPDATE subscriptions SET price=0")
    con.commit()
    f = db.finance(con)
    print("Backup:", backup)
    print(f"Removed: {r['payments']} payments ({r['payments_sum']:g} JD), {r['expenses']} costs, {r['payouts']} coach payouts")
    print(f"Kept: {count('players')} players, {count('subscriptions')} subscriptions, {count('attendance')} attendance marks")
    print(f"NOW: cash {abs(db.cash_balance(con)):g} | received {f['revenue']:g} | earned {f['earned']:g} | "
          f"costs {f['expenses']:g} | profit {f['profit']:g} | owed {db.money_owed(con)['total']:g}")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
