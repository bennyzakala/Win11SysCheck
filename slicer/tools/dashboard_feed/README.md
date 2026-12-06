# UniSlicer Go -> your dashboard (read only)

`feed.py` streams the lab's printer cards (what UniSlicer already publishes for UniSlicer Go) from Firebase
and serves them on your server as `GET /printers` (JSON) and `GET /events` (server-sent events). It cannot
send anything to a printer.

## One-time setup (Firebase console, project unislicer-8cf3e)

1. **Rules**: publish `slicer/remote_web/database.rules.json` (Realtime Database > Rules, paste, Publish -
   or `firebase deploy --only database` from `slicer/remote_web`). It adds read access for linked dashboard
   accounts to `agents/*/info`, `agents/*/printers` and the owner's computer list - nothing else.
2. **Dashboard account**: Authentication > Sign-in method > enable Email/Password; Users > Add user
   (e.g. `dashboard@<your lab domain>` with a long random password). Copy its **User UID**.
3. **Link it to the owner**: Realtime Database > Data > add `dashboards/<dashboard UID>` = `<owner UID>`
   (the owner UID is the key under `users/` of the Google account that uses UniSlicer Go).

## Run on the server

```
export DASH_EMAIL=dashboard@...  DASH_PASSWORD=...          # from your secret store, not from a file in git
export DASH_API_KEY=<apiKey from slicer/remote_web/config.js>
export DASH_DB_URL=https://unislicer-8cf3e-default-rtdb.europe-west1.firebasedatabase.app
export DASH_LISTEN=127.0.0.1:8787   DASH_TOKEN=<optional bearer token for your dashboard>
python3 feed.py
```

Data arrives as UniSlicer publishes it: on every change, checked every 30 s on the lab computer.

## Windows server (the lab's)

1. Python 3 (`python --version`; if missing: `winget install Python.Python.3.12`, tick "Add to PATH").
2. Put `feed.py` and `run_feed.bat` in `C:\UniSlicerFeed`.
3. Once, in a Command Prompt: `setx DASH_PASSWORD "<the dashboard account's password>"` (stored in Windows for
   this user, never in a file), then open a new window. The account name, API key and database are defaults.
4. Double-click `run_feed.bat` and open http://127.0.0.1:8787/printers. To start it with Windows: Task
   Scheduler > Create Task > trigger "At log on" (or "At startup" with the same user) > action `run_feed.bat`.
