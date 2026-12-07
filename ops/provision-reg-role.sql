-- provision-reg-role.sql — idempotent provisioning of the cjena_reg role.
--
-- Canonical source: cjena-hr register-path-report.md §9. The §9 block lived
-- only in that report; this file makes the registration-path grants
-- executable (issue #100 P1). Without GRANT USAGE ON SEQUENCE users_id_seq,
-- INSERT INTO users (name, api_key) fails with 42501 (insufficient
-- privilege) because the SERIAL id column needs the sequence, even though
-- the table-level INSERT grant is present.
--
-- Idempotent: safe to re-run. CREATE ROLE is guarded by an existence check;
-- GRANT statements are naturally idempotent. No password is embedded here —
-- set it out-of-band (ALTER ROLE ... PASSWORD '<secret>') at first creation;
-- re-runs leave the existing password untouched.
--
-- Run as superuser against the target database:
--   sudo -u postgres psql -d cjena -f ops/provision-reg-role.sql
-- (The CONNECT grant targets database 'cjena' literally; when provisioning
-- against a differently named scratch DB, grant CONNECT on that DB too —
-- see tests/test_codex_fixes.py for the scratch-DB variant.)

-- Role level: login only, no superuser/createdb/createrole/bypassrls.
DO $do$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cjena_reg') THEN
    CREATE ROLE cjena_reg LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
    RAISE NOTICE 'role cjena_reg created (set its password out-of-band)';
  ELSE
    RAISE NOTICE 'role cjena_reg already exists: leaving login/password untouched';
  END IF;
END
$do$;

-- Database level: connect only.
GRANT CONNECT ON DATABASE cjena TO cjena_reg;

-- Schema public: usage only (no CREATE/DDL).
GRANT USAGE ON SCHEMA public TO cjena_reg;

-- Table users: INSERT + SELECT only (the registration feature's whole
-- write surface; UPDATE/DELETE/TRUNCATE stay denied — see #66).
GRANT INSERT, SELECT ON TABLE public.users TO cjena_reg;

-- Sequence users_id_seq: USAGE — REQUIRED for INSERT INTO users (name,
-- api_key) because id is SERIAL. This is the grant whose absence is the
-- P1 finding: the report §9 had it, but no executable file did.
GRANT USAGE ON SEQUENCE public.users_id_seq TO cjena_reg;