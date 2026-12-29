# Database fixes: done and planned

Status of the database hardening work: what was wrong, why it mattered, and how it is (or will be) fixed.

| Fix | Topic | Status |
|-----|-------|--------|
| 1 | Only admins can delete, with audit trail and pre-delete backup | Done (`fa7d7d2`) |
| 2 | No secrets in service files, restricted origins, service ordering | Code done, Pi tests pending |
| 3 | Separate database accounts | Done locally, Pi setup pending |
| 4 | Scheduled backups | Code done, manual tests pending |
| 5 | Restore script | Planned |
| 6 | Retention | Planned |
| 7 | Migrations | Planned |
| 8 | Single delete implementation | Done (part of Fix 1) |
| 9 | Wait for PostgreSQL at boot | Code done (part of Fix 2) |
| 10 | Close sessions cleanly on service restart (status and summary) | Planned (found in T04) |
| 11 | Session graphs cut off after ~100 seconds (`LIMIT 2000`) | Planned (found in T04) |

---

## Done

### Fix 1: Only admins can delete, with audit trail and pre-delete backup

**Problem.** Any logged-in user, technicians included, could delete one session, a batch of sessions, or all sessions with one request. Nothing recorded who did it, no backup was taken first, and "delete all" needed no confirmation. The delete SQL also existed twice (the cockpit's `src/database.py` and the web backend), so the two copies could drift apart.

**Why it mattered.** One mistaken or malicious click could wipe every recorded session with no way to recover the data or find out who did it.

**Solution.**
- Delete-all, batch delete and single delete require the ADMIN role. Technicians get `403`.
- New `deletion_audit` table (`db/schema.sql`): who, when, which action, which session ids, how many sessions and telemetry rows, and which backup. The audit row is written **in the same transaction** as the delete, so neither can exist without the other.
- Delete-all and batch delete run `pg_dump` first and log it in `backup_log`. If the backup fails (including an unusable backup folder), the delete is refused with `503`.
- Delete-all needs `{"confirm": "DELETE ALL SESSIONS"}` in the request body. Without the field the request is refused (`422`), and with the wrong text it gets `400`.
- All delete logic lives in one place, `DatabaseManager.delete_sessions_audited` in `src/database.py`, which both the cockpit and the backend use. Locks (`LOCK TABLE` for delete-all, `SELECT ... FOR UPDATE` for the others) stop a session from changing while it is counted and deleted.

**Tested.** Technician gets 403 with no rows removed. Admin without confirmation is refused. Admin with confirmation deletes everything and leaves a backup row and an audit row. A failed backup returns 503 and deletes nothing. There are automated tests for each case in `figma-gui/tests/test_api.py`.

### Fix 8: Single delete implementation

Done as part of Fix 1. `grep -rn "DELETE FROM" src figma-gui/backend` finds delete queries only in `src/database.py`.

---

## Code done, testing pending

### Fix 2: No secrets in service files, restricted origins, service ordering

**Problem.**
1. The database URL, password included, was committed in `services/voltesse-dash.service` and `services/voltesse-technician.service`.
2. `voltesse-technician.service` set `VOLTESSE_DB_URL` and `VOLTESSE_ORIGINS=*`, which the backend never reads (it reads `DATABASE_URL` and `ALLOWED_ORIGINS` from `figma-gui/.env`). The lines did nothing except leak the password and look like the access setting.
3. If `ALLOWED_ORIGINS` contained `*`, the backend silently turned off its Origin check, one of its defences against cross-site request forgery (another website making requests with a logged-in user's cookie).
4. At boot the cockpit could start before PostgreSQL was ready. Its first connection then failed and the start of a session wasn't logged.

**Why it mattered.** Anyone with a copy of the repo could connect straight to the database and get around every check in the app (roles, audit, backups). A single `*` could switch off a security layer without any warning.

**Solution.**
- `voltesse-dash.service` loads the URL with `EnvironmentFile=-/etc/voltesse/dash.env`. The file lives outside git and is readable only by root (`chmod 600`). systemd reads it as root before starting the cockpit as `admin`. The leading `-` lets the driver display start even if the file is missing; logging is then off and the error shows in `journalctl`.
- `services/voltesse-dash.env.example` is the committed template, with a `CHANGE_ME` placeholder. `services/README.md` has the install steps.
- The unused lines are removed from `voltesse-technician.service`, with a comment pointing to `figma-gui/.env`.
- `figma-gui/backend/config.py` refuses to start if `ALLOWED_ORIGINS` contains `*`, and the matching exception is gone from the middleware in `app.py`. A test covers this.
- `voltesse-dash.service` has `Wants=` and `After=postgresql.service`, so PostgreSQL is started first. This also covers Fix 9.

**Still to do.**
- Pi tests: restart both services and confirm they connect; confirm the cockpit starts after PostgreSQL (`systemctl list-dependencies voltesse-dash`, `journalctl -u voltesse-dash`); confirm the old password is refused.
- Change the database password on the Pi, done by hand and never committed. The old password is still in git history, so changing it is what makes those copies useless. Whether to also clean the history is still open.
- Decide whether to keep `voltesse-technician.service`. It and `voltesse-figma-gui.service` both start the same backend on port 8501, so enabling both makes one fail.

### Fix 3: Separate database accounts

**Problem.** The cockpit, the web backend and the migrations all used the same database account, `voltesse`, which owns every table. A bug or a stolen password in either app could `TRUNCATE` or `DROP` everything. The backend's delete-all also used `TRUNCATE` itself.

**Why it mattered.** The app checks from Fix 1 (admin role, audit, backup first) only hold if the database refuses what the apps should never do. With one owner account, nothing in the database stopped it.

**Solution.**
- `db/roles.sql` creates two login accounts, without passwords (they are set by hand with `\password`, never in a file):
  - `voltesse_writer` (cockpit): read, add and update sessions and telemetry. No `DELETE`.
  - `voltesse_api` (backend): reads everything (`pg_dump` backups need that) and can write only the tables and columns the API uses. It owns nothing, so it can't `DROP` or `ALTER`, and it has no `TRUNCATE`.
  - `voltesse` stays the admin: it owns the tables and is used only for `schema.sql`, `roles.sql` and `manage.py` commands (`DATABASE_URL=<admin url> python -m backend.manage migrate`).
- The script removes and re-grants everything each run, so rerunning it is safe. It must be rerun after every schema change, because new tables get no grants until then (Fix 7 can make `migrate` do it).
- `prune_old_sessions()` is `SECURITY DEFINER`: it runs as the owner, so the cockpit can still apply retention without `DELETE`. Its `search_path` is fixed to the schema it was created in.
- Delete-all uses `DELETE FROM vehicle_session` (telemetry goes by `ON DELETE CASCADE`) instead of `TRUNCATE`. It is slower on large tables, which is acceptable for a rare admin action.
- The cockpit still runs `schema.sql` at startup. As the writer that is refused, so it checks the tables exist and carries on logging (before, it would have turned logging off).
- `services/voltesse-dash.env.example` and `figma-gui/.env.example` use the new accounts.

**Tested (automated).** `test_separate_db_accounts` in `tests/test_voltesse.py`: both accounts are refused `TRUNCATE` and `DROP`, the writer is refused `DELETE`, the cockpit as the writer logs and prunes, and the API account runs delete-all.

**Limit.** The writer can call `prune_old_sessions(1, 0)` and remove every finished session except the newest. The function refuses less than 1; raising that floor to the PR-4 minimum belongs to Fix 6.

**Tested (manual, local Docker, `voltesse_test`).** `voltesse_api` was refused `TRUNCATE` and `DROP TABLE`. `voltesse_writer` could add a session and a reading but was refused `DELETE`. The cockpit as `voltesse_writer` logged a full session (379 readings). The web portal as `voltesse_api` handled login, sessions, diagnostics, settings, a backup (`SUCCESS`) and an admin delete (`DELETE_ONE`, with its audit row).

**Passwords with special characters.** A `$` in a password gets changed by the shell inside a double-quoted URL, and `@ : / ? # %` must be URL-encoded. Locally it is simplest to leave the password out of the URL and give it through `PGPASSWORD` (`read -rs "PGPASSWORD?password: "; export PGPASSWORD`), which libpq uses when the URL has none.

**Still to do.** The same setup on the Pi: run `roles.sql`, set both passwords, and switch `/etc/voltesse/dash.env` and `figma-gui/.env` to the new accounts (`services/README.md`).

### Fix 4: Scheduled backups

**Problem.** Backups only happened by hand, in two different ways. `db/scripts/backup.sh` ran `pg_dump` inside the Docker container, wrote plain SQL to `db/backups/` and logged nothing. The API ran `pg_dump` itself, wrote `.dump` files to `figma-gui/backups/` and logged them in `backup_log`. Nothing ran every 5 days (PR-5), old backups were never removed, and the backup size was recorded nowhere.

**Why it mattered.** Without a schedule, the newest backup is as old as the last time someone remembered. The script's plain-SQL files can't be read by `restore.sh` (Fix 5), and backups that aren't logged can't be found or checked.

**Solution.**
- `db/scripts/backup.sh` is now the only backup code. It logs a `backup_log` row (`STARTED`), runs `pg_dump --format=custom` directly (no Docker), then marks the row `SUCCESS` with the file name and size, or `FAILED` (and deletes the partial file). Files and folder are owner-only.
- Afterwards it keeps the newest `BACKUP_KEEP` files (default 10, about 50 days) and deletes the rest. Their `backup_log` rows stay as history.
- It takes the connection only from the standard `PG*` variables, never arguments, so the password never shows in the process list.
- The API calls the same script (same `BACKUP_DIR`, same logging). It still creates the row first and holds the lock that stops two API backups at once, so a failure is logged even if the script can't start. Fix 1's pre-delete backups go through it too.
- `services/voltesse-backup.timer` runs `voltesse-backup.service` on days 1, 6, 11, 16, 21 and 26 at 03:00, logged as `SCHEDULED`. `Persistent=true` makes up for a missed run as soon as the Pi is on again. Around the end of the month the gap is 3 to 6 days instead of 5. Settings live in `/etc/voltesse/backup.env` (`services/voltesse-backup.env.example`), using the `voltesse_api` account.
- New `backup_log.file_size_bytes` column. `schema.sql` adds it to existing databases (`ADD COLUMN IF NOT EXISTS`) until Fix 7.
- `migrate_to_pi.sh` keeps its one-off plain-SQL copy, now written inline.

**Limit.** Only API backups take the lock. A timer run at the same moment as an API backup makes two dumps, which is harmless.

**Tested (automated).** In `figma-gui/tests/test_api.py`: an API backup runs the script with no password in its arguments and leaves a `MANUAL`, `SUCCESS` row whose size matches an owner-only file; the script run as the timer logs `SCHEDULED` rows, keeps only the newest `BACKUP_KEEP` files, and logs `FAILED` without leaving a file when `pg_dump` fails.

**Tested (manual).** Not yet. Committed before the manual tests; anyone on the team can run them with the steps below. Write the result here (date, who, pass or fail and what was seen), and move Fix 4 to **Done** when all four pass.

#### Manual tests for Fix 4

Steps 1, 2 and 4 run on any computer with the local Docker database. Step 3 needs the Pi (systemd). All commands start in the repository root.

**Before you start (local).**
1. Start the database: `docker compose up -d`. The container is `voltesse-db`, listening on `127.0.0.1:5432`.
2. Choose the database to test on. Use a test database, not real data; below it is `voltesse_test`. If yours is named differently, change `voltesse_test` everywhere in these steps.
3. Bring it up to date as the admin account (the container trusts its own socket, so no password is asked):
   ```bash
   docker exec -i voltesse-db psql -U voltesse -d voltesse_test -v ON_ERROR_STOP=1 < db/schema.sql
   docker exec -i voltesse-db psql -U voltesse -d voltesse_test -v ON_ERROR_STOP=1 < db/roles.sql
   ```
   `schema.sql` adds the new `file_size_bytes` column; `roles.sql` (Fix 3) creates `voltesse_api` and its grants.
4. If `voltesse_api` has no password yet, set one by hand: `docker exec -it voltesse-db psql -U voltesse -d voltesse_test -c '\password voltesse_api'`. Never write it in a file or commit it.
5. `pg_dump` and `psql` must be on your PATH (`pg_dump --version`). The script runs them directly, not through Docker. On a Mac: `brew install libpq` and follow its PATH note.
6. Backups go to `figma-gui/backups/`. Step 4 deletes older files there, so copy any you want to keep elsewhere first.
7. In the terminal you will use, give the connection once. The password is typed, not shown, and kept out of the command line (this also avoids problems with `$` and other special characters):
   ```bash
   read -rs "PGPASSWORD?voltesse_api password: "; echo; export PGPASSWORD   # zsh; in bash: read -rsp "voltesse_api password: " PGPASSWORD; echo; export PGPASSWORD
   export PGHOST=127.0.0.1 PGPORT=5432 PGDATABASE=voltesse_test PGUSER=voltesse_api
   ```

A query used in several steps, to see the newest log rows:
```bash
docker exec voltesse-db psql -U voltesse -d voltesse_test -c "SELECT backup_id, backup_type, backup_status, file_reference, file_size_bytes, initiated_by FROM backup_log ORDER BY backup_id DESC LIMIT 3;"
```

**Step 1: a backup run by hand is saved and logged.**
```bash
db/scripts/backup.sh
ls -l figma-gui/backups
```
Then run the query above.

Pass:
- The script prints `Backup <id> saved: ... (<n> bytes)`, then the id on its own line, with no error.
- `figma-gui/backups/` has a new file `voltesse_<id>_<date>T<time>Z.dump` with permissions `-rw-------` (only the owner can read it).
- The newest row has that `<id>`, `MANUAL`, `SUCCESS`, the same file name, and a `file_size_bytes` equal to the size `ls -l` shows. `initiated_by` is empty, because no web user started it.

Then run it the way the timer does:
```bash
db/scripts/backup.sh SCHEDULED
```
Pass: a new file, and the newest row says `SCHEDULED`, `SUCCESS`, with a size.

Optional failure check: `PGDATABASE=no_such_db db/scripts/backup.sh` must fail (non-zero exit, error message) and must not create a file. No row is written, because the database could not be reached.

**Step 2: a backup from the web portal uses the same script.**
1. In `figma-gui/.env`, set `DATABASE_URL=postgresql://voltesse_api@127.0.0.1:5432/voltesse_test` (no password in the URL) and `TELEMETRY_MODE=DATABASE`.
2. In the terminal from step 7 (so `PGPASSWORD` is set), start the backend:
   ```bash
   cd figma-gui && python -m uvicorn backend.app:create_app --factory --host 127.0.0.1 --port 8000
   ```
3. In a second terminal, start the web page: `npm run dev --prefix figma-gui/web`, and open `http://127.0.0.1:5173` (port 8000 is the API only).
4. Log in as an admin, open **Backups** and make a backup.

Pass:
- The page shows the backup as successful.
- A new `.dump` file is in `figma-gui/backups/` with `-rw-------`.
- The newest row says `MANUAL`, `SUCCESS`, with the file name and size, and `initiated_by` is the id of the admin who logged in. That column is the only difference from step 1.

Stop the backend and the web page (Ctrl+C) when done.

**Step 3: the timer (Pi only).**
1. First do the Fix 3 setup on the Pi (`roles.sql`, `\password voltesse_api`).
2. Then follow the backup part of `services/README.md`:
   - create `/etc/voltesse/backup.env` from `services/voltesse-backup.env.example`, with the real password, readable only by root (`chmod 600`);
   - copy `voltesse-backup.service` and `voltesse-backup.timer` to `/etc/systemd/system/`;
   - run `sudo systemctl daemon-reload` and `sudo systemctl enable --now voltesse-backup.timer`.
3. Then:
   ```bash
   systemd-analyze verify /etc/systemd/system/voltesse-backup.service /etc/systemd/system/voltesse-backup.timer
   systemd-analyze calendar '*-*-01,06,11,16,21,26 03:00:00'
   systemctl list-timers voltesse-backup.timer
   sudo systemctl start voltesse-backup.service
   systemctl status voltesse-backup.service --no-pager
   journalctl -u voltesse-backup.service -n 20 --no-pager
   sudo -u postgres psql -d voltesse_dash -c "SELECT backup_id, backup_type, backup_status, file_reference, file_size_bytes FROM backup_log ORDER BY backup_id DESC LIMIT 1;"
   ls -l /home/admin/voltesse-dash/figma-gui/backups
   ```

Pass:
- `verify` prints nothing.
- `calendar` and `list-timers` show the next run on day 1, 6, 11, 16, 21 or 26 at 03:00.
- The service ends as `inactive (dead)` with `status=0/SUCCESS`.
- The journal shows `Backup <id> saved`.
- The row says `SCHEDULED`, `SUCCESS`, with a size, and the file is in the folder, owned by `admin`, with `-rw-------`.

Optional: check that a missed run is made up. Power the Pi off over a scheduled time; after boot, `list-timers` shows it ran shortly after start-up.

**Step 4: old backups are removed beyond the limit.** This deletes older `.dump` files in `figma-gui/backups/`.
```bash
ls -1 figma-gui/backups/voltesse_*.dump | wc -l      # how many there are now (needs 3 or more; run step 1 again if not)
BACKUP_KEEP=3 db/scripts/backup.sh
ls -lt figma-gui/backups
```
Then run the query with `LIMIT 10` instead of `LIMIT 3`.

Pass:
- The script prints one `Removed old backup ...` line for each file beyond 3.
- `ls` shows exactly 3 `.dump` files, the newest ones (the new backup is first).
- The rows of the removed backups are still in `backup_log`, as history.
- Other files in the folder, if any, are not touched.

**Still to do.** Run these manual tests (steps 1, 2 and 4 locally, step 3 on the Pi) and record the result above.

### Fix 9: Wait for PostgreSQL at boot

Done as part of Fix 2 (service ordering). Still to be checked on the Pi.

---

## Planned

### Fix 5: Restore script

**Problem.** There are backups but no tested way to restore them.

**Plan.** `db/scripts/restore.sh` restores a backup into a chosen database. By default it refuses to overwrite the live database, and it fails cleanly on a corrupted or empty file.

**Pass when.** Row counts after restoring into a test database match the original, and unsafe restores are refused.

### Fix 6: Retention

**Problem.** `prune_old_sessions` only runs at cockpit startup, and the limits aren't approved yet (PR-4 allows "15 days or 15-20 sessions").

**Plan.** Set the values once the team approves PR-4. Optionally run pruning on a schedule. Active sessions are never deleted.

**Pass when.** Only the newest N sessions remain, the active one is kept, and the telemetry of pruned sessions is gone.

### Fix 7: Migrations

**Problem.** The schema is split between `db/schema.sql` and `figma-gui/backend/schema.sql` and changed with in-place `DROP`/`ADD` patches. There's no record of which version a database is on.

**Plan.** One folder of numbered migrations, a `schema_version` table, and a single `migrate` command used by both the cockpit and the backend.

**Pass when.** An empty database reaches the full schema with one command, and running it again changes nothing.

### Fix 10: Close sessions cleanly on service restart (status and summary)

Found during test T04 (Historical data): after restarting the service, no session shows as `COMPLETED` and none has a summary.

**Problem.** A session is only marked `COMPLETED` by `DatabaseManager.end_session()` (`src/database.py`). That is called from `shutdown()` in `main.py`, which is connected to Qt's `aboutToQuit` and only runs when the app exits normally. `systemctl restart` (and a reboot) sends SIGTERM. The cockpit has no SIGTERM handler, so Python's default kills it immediately and `shutdown()` never runs. Ctrl+C does the same, because `main.py` sets SIGINT to the default action too. The session stays `ACTIVE`, and the next `start_session()` marks it `INTERRUPTED` (end time = its last reading), the same as after a crash. In kiosk mode (`cage`, `Restart=always`) there's no normal way to quit, so in practice every session ends `INTERRUPTED`. Even on a clean exit, `shutdown()` stores `avg_speed=0.0` and `energy_kwh=0.0` as fixed values instead of calculating them.

**Why it matters.** Planned restarts look like crashes, and sessions have no summary (end battery %, max/average speed, distance, energy). Readings themselves are safe: they are written every 1 second or 25 readings, so a kill loses at most about the last second, which is within PR-6. The summary can be recalculated from the stored readings (`get_trip_summary()`). Related SRS: FR-6, PR-6.

**Plan.**
- Handle SIGTERM (and SIGINT) by asking Qt to quit, so `shutdown()` runs, the last batch is flushed and the session is marked `COMPLETED`. systemd waits up to 90 seconds by default before forcing a stop.
- Calculate the summary from the stored readings instead of passing fixed zeros.
- When `start_session()` marks a leftover session `INTERRUPTED`, fill in its summary from its readings too. A power cut can never run shutdown code, so this recovery path stays.

**Pass when.** `systemctl restart voltesse-dash` leaves the session `COMPLETED` with real summary values. Killing the process with `kill -9`, as a stand-in for a power cut, leaves it `INTERRUPTED` with a summary after the next start, and no readings before the last second are lost.

### Fix 11: Session graphs cut off after ~100 seconds (`LIMIT 2000`)

Found during test T04 (Historical data): the temperature and battery graphs only show the start of longer sessions.

**Problem.** The diagnostics endpoint (`/api/sessions/{id}/diagnostics` in `figma-gui/backend/app.py`) loads each chart with `... ORDER BY {x} LIMIT 2000`, which keeps the first 2,000 rows and drops the rest. Two of the five charts read views with one row per reading: `v_temperature_over_time` and `v_battery_over_distance`. The cockpit logs 20 readings per second (50 ms), so 2,000 rows is about 100 seconds. Anything after about 1 min 40 s isn't drawn. For the battery chart, the cut is by distance. The other three charts (efficiency by speed, power by temperature, power by RPM) are grouped into ranges, return only a few rows, and are not affected.

**Why it matters.** No data is lost; the database has every reading. But the graphs silently show only the start of the session and hide the most recent part, which is what PR-7 asks the analysis view to include ("at least the last 15 seconds of active telemetry"). Related SRS: PR-7, FR-10.

**Plan.** Keep a cap on the number of points, since an hour is about 72,000 readings per chart, too many to send and draw, but downsample instead of truncating. Group readings into time (or distance) slices sized so the whole session fits in about 2,000 points, and average each slice. Short sessions keep full detail; long sessions are shown end to end with less detail.

**Pass when.** For a session longer than 100 seconds, including one of 30+ minutes, both graphs cover the whole session, from start to end time or distance, with at most about 2,000 points each, and the last 15 seconds are visible.

### Smaller fixes

- **Live page shows "Database unavailable" when the cockpit isn't streaming** (found during the Fix 3 tests). With no live stream, `/api/live` falls back to the newest readings in the database, which the page shows as STANDBY with the last packet time. Commit `ab79253` added `round(value, n)` on floating-point columns in that query, which PostgreSQL rejects, so the fallback always failed. It also turned a missing temperature into `0` (and estimated inverter and battery temperatures from the motor). Fix: cast to `numeric` before rounding, and send and show no value (`—`) for any temperature the reading doesn't have. Covered by `test_database_mode_empty_current_stale_and_null`, which had been failing since `ab79253`. Done: manually tested locally (STANDBY banner with last packet time, `—` for missing temperatures). Left for the frontend owner to decide: when the newest reading comes from a simulated session, the page shows the SIMULATION banner instead of STANDBY even if the data is old, and the CRITICAL THERMAL warning also shows for an old reading.
- **Driver name goes to the wrong session.** With no session id given, the backend updates the session with the highest id instead of the active one. Fix: update the active session.
- **Expired logins and throttle rows are never cleaned.** They pile up until someone logs in. Fix: clean them up periodically.
- **Missing tests.** Add tests for backup, restore and delete permissions.
- **Extra telemetry columns not in the SRS.** A documentation task: list them in the SDD or remove them from the schema.
