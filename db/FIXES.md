# Database fixes: done and planned

Status of the database hardening work: what was wrong, why it mattered, and how it is (or will be) fixed.

| Fix | Topic | Status |
|-----|-------|--------|
| 1 | Only admins can delete, with audit trail and pre-delete backup | Done (`fa7d7d2`) |
| 2 | No secrets in service files, restricted origins, service ordering | Code done, Pi tests pending |
| 3 | Separate database accounts | Planned |
| 4 | Scheduled backups | Planned |
| 5 | Restore script | Planned |
| 6 | Retention | Planned |
| 7 | Migrations | Planned |
| 8 | Single delete implementation | Done (part of Fix 1) |
| 9 | Wait for PostgreSQL at boot | Code done (part of Fix 2) |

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

### Fix 9: Wait for PostgreSQL at boot

Done as part of Fix 2 (service ordering). Still to be checked on the Pi.

---

## Planned

### Fix 3: Separate database accounts

**Problem.** The cockpit, the web backend and the migrations all use the same database account, which owns every table. Any of them can run `TRUNCATE` or `DROP TABLE`.

**Plan.** Three accounts: a **writer** for the cockpit (insert telemetry, can't delete sessions), an **API** account for the backend (no `TRUNCATE` or `DROP`, doesn't own the tables), and an **admin** used only for migrations.

**Pass when.** Destructive commands are refused for the app accounts, and both apps still work.

### Fix 4: Scheduled backups

**Problem.** Backups only happen by hand. The script and the API back up in different ways and to different places, and not every backup gets a `backup_log` row.

**Plan.** One `db/scripts/backup.sh` that uses `pg_dump` directly (no Docker), writes to one configured folder and always logs to `backup_log`. The API calls the same script. A systemd timer runs it every 5 days, and backups beyond a set number are removed.

**Pass when.** Manual, API and scheduled backups all land in one folder and are logged.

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

### Smaller fixes

- **Driver name goes to the wrong session.** With no session id given, the backend updates the session with the highest id instead of the active one. Fix: update the active session.
- **Expired logins and throttle rows are never cleaned.** They pile up until someone logs in. Fix: clean them up periodically.
- **Missing tests.** Add tests for backup, restore and delete permissions.
- **Extra telemetry columns not in the SRS.** A documentation task: list them in the SDD or remove them from the schema.
