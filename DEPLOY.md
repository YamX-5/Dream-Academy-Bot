# Hosting Dream Academy Manager online (no laptop needed)

GitHub only stores the code — it cannot run a Python server. The free host that fits
this app is **PythonAnywhere**: Flask runs 24/7, the SQLite file persists, and the
URL never changes. Total setup is about 15 minutes, once.

## Part 1 — Push the code to GitHub (one time)

1. Go to https://github.com/new
   - Repository name: `dream-academy-manager`
   - Visibility: **Private**
   - Do NOT add a README or .gitignore (the project already has them)
2. On the laptop, in `D:\Dream Academy Bot`, run:

```
git remote add origin https://github.com/<YOUR_USERNAME>/dream-academy-manager.git
git push -u origin master
```

Git will open a browser window to sign in the first time.

## Part 2 — Deploy on PythonAnywhere (one time)

1. Create a free account at https://www.pythonanywhere.com (choose the **Beginner** plan).
2. Open a **Bash console** (Consoles tab) and run:

```
git clone https://github.com/<YOUR_USERNAME>/dream-academy-manager.git
cd dream-academy-manager
pip3 install --user -r requirements.txt
```

(For a private repo, GitHub will ask for your username and a Personal Access Token
as the password — create one at https://github.com/settings/tokens with `repo` scope.)

3. Go to the **Web** tab → **Add a new web app** → **Manual configuration** → **Python 3.10**.
4. In the web app settings:
   - **Source code**: `/home/<PA_USERNAME>/dream-academy-manager`
   - **Working directory**: `/home/<PA_USERNAME>/dream-academy-manager`
   - **WSGI configuration file**: click it and replace the whole content with:

```python
import sys
sys.path.insert(0, "/home/<PA_USERNAME>/dream-academy-manager")
from app import app as application
```

5. Click the green **Reload** button.
6. Your app is now live at `https://<PA_USERNAME>.pythonanywhere.com` — permanent URL,
   works from any phone, laptop can stay off.

## Part 3 — After deploying

- Open the site, log in with the **admin PIN** (`0000` by default) and change both PINs
  immediately in Settings.
- There is no "localhost admin" online — you always log in with the admin PIN.
- The QR page still works: open `/qr` while logged in as admin and send the QR
  to coaches once. The URL never changes, so this is one time only.
- Daily DB backups still run automatically into `backups/` on the server.
  Download a copy occasionally: Files tab → `dream-academy-manager/backups/`.
- **Free-tier note:** PythonAnywhere free apps must be renewed every 3 months —
  they email you a "Run until" button; one click keeps it alive.

## Updating the app later

On the laptop:
```
git add -A
git commit -m "describe the change"
git push
```

On PythonAnywhere (Bash console):
```
cd dream-academy-manager && git pull
```
Then hit **Reload** on the Web tab.

## Local mode still works

`start.bat` keeps working exactly as before (localhost admin without PIN +
Cloudflare tunnel). Use it as a fallback or for testing. Note that local and
online are **two separate databases** — pick one as the real one. If you move
to PythonAnywhere, do it before entering real data, or upload your local
`academy.db` once via the Files tab.

## Part 4 — Fresh start (reset money, start new packages)

Settings, scroll to the bottom, **Fresh start**. Admin only.

- **Reset money** removes every payment, coach pay-out, one-off expense and event income,
  and stops sessions attended before today without a package counting as owed.
  Players, groups, coaches, attendance and the dates of every package stay. Packages that
  already started are set to 0 JD so nobody shows a debt for them. Monthly costs (rent)
  stay unless you tick "Also remove monthly costs". The cash figure restarts from the
  number you type, and coach salaries are tracked again from the current month.
- **Start new packages** gives every *active* player a new package (default 12 sessions,
  20 JD, starting the coming Monday), unpaid until a payment is recorded. Frozen, left and
  pending players are skipped. Running it twice does not create duplicates.
- **Preview** shows exactly what will change. The run button only unlocks after a preview
  and, when money is reset, after typing `RESET`.
- A backup is saved first as `backups/academy-<date>-<time>-pre-fresh-start.db`. Daily
  backups are pruned after 30 days; these one-off backups are never deleted automatically.
- Receipt numbers carry on after the last one issued, so a number is never used twice.

**To undo:** PythonAnywhere, Files tab, open your Dream Academy folder (the *Source code*
path on the Web tab) and then `backups/`. Download the `pre-fresh-start` file for safety,
then copy it over `academy.db` (keep a copy of the current `academy.db` first) and press
**Reload** on the Web tab.

**After pulling an update:** Bash console, type `ls` to see your folders, `cd` into the
Dream Academy one (copy its name exactly, capitals count; it is the *Source code* path on
the Web tab) and run `git pull`, then **Reload** on the Web tab. If `git pull` says "not a
git repository", the app was uploaded as files rather than cloned. The sidebar footer shows
the build date, so you can check the new version is live.

## Part 5 - Player portal and zeroing the money

- Every player has a private, view-only page: sessions left, last session, each session date
  with came / missed, past packages and payments. **Players, Portal links** lists them all with
  Copy and WhatsApp; the same buttons are on each player's card. "Make a new link" there stops
  the old one. Whoever has a link can open that one player's page, nothing else.
- `python3 zero_money.py` (Bash console, in the app folder) sets every money figure to zero
  after saving `backups/academy-<date>-<time>-pre-zero-money.db`. Players, packages and
  attendance stay.
- Logins are signed with `secret.key`, made automatically next to `app.py`. Never commit or
  share it. Deleting it only signs everyone out.
