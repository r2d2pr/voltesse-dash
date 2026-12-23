-- =====================================================================
-- Voltesse Dash - database accounts (Fix 3)
--
--   voltesse         admin: owns the tables. Used only for schema changes
--                    (schema.sql, manage.py migrate) and admin commands.
--   voltesse_writer  cockpit (main.py): reads and adds sessions and telemetry.
--                    Cannot delete; retention goes through prune_old_sessions().
--   voltesse_api     web backend: what the API needs. Owns nothing, so it cannot
--                    DROP or ALTER; no TRUNCATE anywhere.
--
-- Run as the admin account (or a superuser) after schema.sql, once per database,
-- and again after every schema change (new tables get no grants until then):
--   psql -U voltesse -d voltesse_dash -f db/roles.sql
-- It creates the login roles without passwords. Set them by hand, never in a file:
--   psql -U voltesse -d voltesse_dash -c '\password voltesse_writer'
--   psql -U voltesse -d voltesse_dash -c '\password voltesse_api'
-- Like schema.sql it uses no schema prefixes, so it follows the search_path.
-- Safe to run more than once: it removes the old grants and sets them again.
-- =====================================================================

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'voltesse_writer') THEN
        CREATE ROLE voltesse_writer LOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'voltesse_api') THEN
        CREATE ROLE voltesse_api LOGIN;
    END IF;
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO voltesse_writer, voltesse_api', current_schema());
    -- Start from nothing, so a grant removed from this file is removed from the database.
    EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA %I FROM voltesse_writer, voltesse_api', current_schema());
    EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA %I FROM voltesse_writer, voltesse_api', current_schema());
    -- pg_dump (API backups) has to read every table, view and sequence.
    EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO voltesse_api', current_schema());
    EXECUTE format('GRANT SELECT ON ALL SEQUENCES IN SCHEMA %I TO voltesse_api', current_schema());
END
$$;

-- Only the admin can create objects (already the default from PostgreSQL 15).
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

-- Cockpit
GRANT SELECT, INSERT, UPDATE ON vehicle_session TO voltesse_writer;
GRANT SELECT, INSERT         ON telemetry_log   TO voltesse_writer;
-- Runs as the admin (SECURITY DEFINER), so the writer can prune without DELETE.
REVOKE EXECUTE ON FUNCTION prune_old_sessions(INT, INT) FROM PUBLIC;
GRANT  EXECUTE ON FUNCTION prune_old_sessions(INT, INT) TO voltesse_writer;

-- Web backend (figma-gui/backend/app.py)
GRANT UPDATE (driver_identifier), DELETE      ON vehicle_session        TO voltesse_api;
-- DELETE is needed for LOCK TABLE in delete-all; the rows go by ON DELETE CASCADE.
GRANT DELETE                                  ON telemetry_log          TO voltesse_api;
GRANT UPDATE (last_login_at, password_hash)   ON technician_user        TO voltesse_api;
GRANT INSERT                                  ON deletion_audit         TO voltesse_api;
GRANT INSERT, UPDATE                          ON backup_log             TO voltesse_api;
GRANT INSERT, DELETE                          ON web_auth_session       TO voltesse_api;
GRANT INSERT, UPDATE, DELETE                  ON web_login_throttle     TO voltesse_api;
GRANT INSERT, UPDATE                          ON technician_preferences TO voltesse_api;
