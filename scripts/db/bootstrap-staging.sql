-- scripts/db/bootstrap-staging.sql
--
-- Revised 2026-11-30 — closes the 1 Critical + 5 High + 3 Medium
-- findings from the dual EGM + security-auditor audit of 2026-11-30
-- (see Project Book Ch.8 entry "bootstrap-staging.sql dual EGM + security
-- audit"). Target platform: **stock RDS PostgreSQL 16** (NOT Aurora).
-- Requires **psql 15+** on the operator workstation (for \getenv, which
-- reads the praj_app password from the shell env without -v argv or
-- ~/.psql_history exposure).
--
-- OPERATOR PRE-STEP (Windows PowerShell):
--   # 1. Generate the plaintext (never written to disk, never in argv).
--   $buf = New-Object byte[] 32
--   [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($buf)
--   $env:PRAJ_APP_PLAINTEXT = [Convert]::ToBase64String($buf).TrimEnd('=').Replace('+','-').Replace('/','_')
--
--   # 2. Compute the SCRAM-SHA-256 verifier for BOTH roles client-side.
--   #    PLAINTEXT NEVER flows to RDS — only the one-way hash does.
--   $env:PRAJ_APP_PW = & scripts/db/compute-scram-password.ps1 -PasswordFromEnv
--
--   # 2b. Generate a SECOND random plaintext for praj_migrator (the role
--   #     the MigrateFunction Lambda uses — NOT the production master).
--   $buf2 = New-Object byte[] 32
--   [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($buf2)
--   $env:PRAJ_MIGRATOR_PLAINTEXT = [Convert]::ToBase64String($buf2).TrimEnd('=').Replace('+','-').Replace('/','_')
--   $env:PRAJ_MIGRATOR_PW = & scripts/db/compute-scram-password.ps1 -PasswordFromEnv -EnvVarName PRAJ_MIGRATOR_PLAINTEXT
--
--   # 3. Master password for the psql connection itself.
--   $env:PGPASSWORD  = (aws secretsmanager get-secret-value --secret-id <MasterSecretArn> `
--                       --query SecretString --output text | ConvertFrom-Json).password
--
-- INVOCATION:
--   psql "host=<rds-instance>.XXXXX.us-east-1.rds.amazonaws.com port=5432 \
--         dbname=postgres user=<master> sslmode=require" \
--        -v ON_ERROR_STOP=1 \
--        -v target_endpoint=<rds-instance>.XXXXX.us-east-1.rds.amazonaws.com \
--        -v target_db=praj_staging \
--        [-v allow_rotate=1] \
--        -f scripts/db/bootstrap-staging.sql
--
--   Rotation of praj_app's password requires -v allow_rotate=1. A
--   routine re-run (no flag) is a safe no-op on the password field --
--   prevents cold-start Lambda auth failures caused by an out-of-order
--   rotate-before-Secrets-Manager-update.
--
-- POST-STEP:
--   # Update Secrets Manager praj_app secret with $env:PRAJ_APP_PLAINTEXT
--   # (the Lambda consumes plaintext; PG stores the hash). Only AFTER
--   # the update, if this is a password rotation, re-run bootstrap with
--   # -v allow_rotate=1 to commit the new hash to pg_authid.
--
-- SECURITY INVARIANT (S1, 2026-11-30): $PRAJ_APP_PW MUST be the
-- pre-hashed SCRAM verifier produced by compute-scram-password.ps1.
-- The script's format gate below refuses plaintext input to prevent
-- plaintext ever entering the ALTER/CREATE ROLE statement.
--
-- POST-STEP (shell cleanup):
--   Remove-Item env:PRAJ_APP_PW
--   Remove-Item env:PRAJ_APP_PLAINTEXT    # scrub AFTER Secrets Manager update
--   Remove-Item env:PGPASSWORD
--
-- Runtime trust model (G2, 2026-11-30): the Lambda connects to RDS as
-- the master credential in ExistingDbSecretArn. Inside every tenant-
-- scoped transaction, praj/data/db.py::session_scope runs:
--     SELECT set_config('praj.tenant_id', <tid>, true);
--     SET LOCAL ROLE praj_app;
-- so the effective role is praj_app (NOBYPASSRLS, CRUD-only on schema
-- public). RLS is enforced by praj_app + the policies in migration
-- 0001 — not just by FORCE ROW LEVEL SECURITY on the owner. Master is
-- used only by Alembic (CREATE on schema public + CREATE EXTENSION).

\set ON_ERROR_STOP on
-- R3 (2026-11-30): keep QUIET OFF so the inet_server_addr() NOTICE at
-- line ~124 is actually visible to the operator — that NOTICE is the
-- only way to spot a target_endpoint vs. actual-host mismatch without
-- a DNS resolver inside Postgres.

-- N1 (2026-11-30): SET log_statement is a superuser-only GUC on PG 16.
-- A non-superuser rds_superuser member cannot SET it; the statement
-- either raises permission_denied (would abort under ON_ERROR_STOP) or
-- is silently no-op (plaintext CREATE/ALTER ROLE still lands in CloudWatch
-- if the parameter group forces log_statement=all). Wrap in a DO block
-- that tries + warns, so routine re-runs don't abort and the operator
-- sees a loud WARNING if the session-level downgrade fails.
--
-- For strict secrets-never-in-logs compliance, the operator should
-- supply a PRE-HASHED SCRAM-SHA-256 string in $PRAJ_APP_PW (see
-- scripts/db/compute-scram-password.ps1, planned). Postgres accepts
-- both plaintext and pre-hashed in PASSWORD; with pre-hashed, the hash
-- lands in logs instead of plaintext — hash is not a password
-- equivalent (one-way, salted).
DO $$
BEGIN
    BEGIN
        EXECUTE 'SET log_statement = ''none''';
        EXECUTE 'SET pg_stat_statements.track = ''none''';
    EXCEPTION
        WHEN insufficient_privilege THEN
            RAISE WARNING E'Could not SET log_statement=none (requires superuser; not reachable as rds_superuser).\n'
                          'If the RDS parameter group forces log_statement=all, the CREATE/ALTER ROLE\n'
                          'statements below will land plaintext in CloudWatch unless $PRAJ_APP_PW is a\n'
                          'pre-hashed SCRAM-SHA-256 string (see scripts/db/compute-scram-password.ps1).';
        WHEN others THEN
            RAISE WARNING 'Unexpected error silencing log_statement: % (%)', SQLERRM, SQLSTATE;
    END;
END
$$;

-- N2 (2026-11-30): refuse if the connection is not TLS. sslmode=require
-- in the operator header is documentation; this is the runtime guard.
-- Prevents a silent downgrade from carrying the plaintext password on
-- the wire during CREATE/ALTER ROLE.
DO $$
DECLARE
    tls_on boolean;
BEGIN
    SELECT COALESCE(ssl, false) INTO tls_on
      FROM pg_stat_ssl WHERE pid = pg_backend_pid();
    IF NOT tls_on THEN
        RAISE EXCEPTION
          E'refusing: connection is not TLS.\n'
          'Reconnect with sslmode=require in the libpq connection string.\n'
          'RDS PG 16 supports TLS by default; a non-TLS session is either\n'
          'a local socket (impossible on RDS) or the operator forgot the\n'
          'sslmode parameter.';
    END IF;
END
$$;

-- Normalise the optional allow_rotate meta-variable. Default = 0.
\if :{?allow_rotate}
\else
    \set allow_rotate 0
\endif

-- ---------- 0. Safety guards ------------------------------------------

-- Require -v target_endpoint and -v target_db up front.
\if :{?target_endpoint}
\else
    \echo 'ERROR: pass -v target_endpoint=<rds-endpoint> to bootstrap-staging.sql'
    \quit
\endif
\if :{?target_db}
\else
    \echo 'ERROR: pass -v target_db=<praj_staging|praj_dev|praj> to bootstrap-staging.sql'
    \quit
\endif

-- G1: refuse unless the connecting role has the privileges Alembic
-- needs (CREATE on schema public + CREATE EXTENSION). Accept:
--   - Postgres superuser (rolsuper), or
--   - a direct/inherited member of rds_superuser.
DO $$
DECLARE
    is_super  boolean;
    is_rds_su boolean;
BEGIN
    SELECT rolsuper INTO is_super FROM pg_roles WHERE rolname = current_user;
    -- M-3 validation fix (2026-11-30): on non-RDS PostgreSQL the role
    -- 'rds_superuser' may not exist and pg_has_role(...,'rds_superuser',...)
    -- raises instead of returning false. Guard with an EXISTS probe so
    -- isolated-PG validation + non-RDS dev clusters pass through when
    -- current_user already has rolsuper=true.
    is_rds_su := EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rds_superuser')
                 AND pg_has_role(current_user, 'rds_superuser', 'MEMBER');
    IF NOT (is_super OR is_rds_su) THEN
        RAISE EXCEPTION
          E'Bootstrap must run as RDS master or a role granted rds_superuser.\n'
          '  current_user         = %\n'
          '  rolsuper             = %\n'
          '  rds_superuser member = %\n'
          'Fix: connect with the master credentials (from Secrets Manager),\n'
          'or ask a DBA to run GRANT rds_superuser TO <your-role>.',
          current_user, is_super, is_rds_su;
    END IF;
END
$$;

-- M-3 (2026-11-30): pass every psql variable a DO $$ block reads through
-- a session GUC so substitution happens in a regular SELECT context
-- (not inside PL/pgSQL). This avoids any parser edge case where :'var'
-- inside $$...$$ interacts with values containing SQL metacharacters
-- (SCRAM hashes contain '$'). The GUCs live in the 'praj.*' namespace;
-- they are session-scoped and cleared on \connect, so we re-set them
-- after \connect :target_db below.
SELECT
    set_config('praj.target_endpoint', :'target_endpoint', false) AS s1,
    set_config('praj.target_db',       :'target_db',       false) AS s2,
    set_config('praj.allow_rotate',    :'allow_rotate',    false) AS s3
\gset

-- G3 + G4: prod-endpoint regex + session-level TCP check. Regex updated
-- for stock RDS instance hostnames (no `.cluster-` segment) and common
-- prod/live/prd/writer substrings. The previously dead curdb='postgres'
-- guard has been replaced by the explicit inet_server_addr() NOTICE so
-- the operator can visually verify the server tuple matches target_endpoint.
DO $$
DECLARE
    ep           text := current_setting('praj.target_endpoint');
    tdb          text := current_setting('praj.target_db');
    actual_host  inet;
    actual_port  int;
BEGIN
    -- S2 (2026-11-30): the endpoint regex is now a WARNING, not an
    -- EXCEPTION. Rationale: the target cluster is SHARED between the
    -- production logical database and the staging/dev logical
    -- databases, so its hostname LEGITIMATELY contains production
    -- markers. The authoritative production-DATABASE protection is the
    -- target_db allow-list below (prajai is NOT in the allow-list) +
    -- the post-\connect current_database() check in section 3. The
    -- warning here is retained so an operator reading the bootstrap
    -- log can visually confirm they intended the shared cluster.
    IF ep ~* '(prajai[-_]postgres[-_]prod|prajai[-_]pg[-_]prod|prajai[-_]prod|prajai[-_]live|prajai[-_]production|[-_]prod[-_.]|prod[-_]rw|prod[.-]writer|[-_]prd[-.]|production\.)' THEN
        RAISE WARNING 'target_endpoint % looks production-shaped. Proceeding because target_db=% is in the staging/dev allow-list. The production logical database (prajai) is protected by the target_db gate + the post-\connect current_database() check.', ep, tdb;
    END IF;
    -- G10: allow-list includes the CFN default ExistingDbName='praj'.
    IF tdb NOT IN ('praj_staging', 'praj_dev', 'praj') THEN
        RAISE EXCEPTION 'refusing: target_db must be one of {praj_staging, praj_dev, praj} (got %)', tdb;
    END IF;
    actual_host := inet_server_addr();
    actual_port := inet_server_port();
    IF actual_host IS NULL THEN
        RAISE EXCEPTION 'refusing: no TCP server address; this script must run against RDS (not a local socket)';
    END IF;
    RAISE NOTICE 'Bootstrap session is on % : % (operator-supplied target_endpoint = %)',
                 actual_host, actual_port, ep;
END
$$;

-- R6 + G5 (2026-11-30): probe whether praj_app already exists before
-- demanding the password env var. First-time run OR -v allow_rotate=1
-- re-run requires $PRAJ_APP_PW; routine idempotent re-run (no rotate
-- intended) does not. Avoids forcing operators to re-export the env
-- var for schema-only re-runs.
SELECT CASE
         WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'praj_app')
         THEN 't' ELSE 'f'
       END AS praj_app_exists
\gset
\if :{?praj_app_exists}
\else
    \echo 'ERROR: role-existence probe returned no row (unexpected)'
    \quit
\endif
\set need_password 'f'
\if :praj_app_exists
    -- role exists; need password ONLY if operator asserted allow_rotate
    \if :allow_rotate
        \set need_password 't'
    \endif
\else
    -- role does not exist; always need password for CREATE ROLE
    \set need_password 't'
\endif
\if :need_password
    -- G5 + S1 (2026-11-30): pull the PRE-HASHED SCRAM-SHA-256 verifier
    -- from the operator shell env WITHOUT CLI/history exposure.
    \getenv praj_app_password PRAJ_APP_PW
    \if :{?praj_app_password}
    \else
        \echo 'ERROR: PRAJ_APP_PW environment variable is unset.'
        \echo '       First run OR -v allow_rotate=1 re-run requires a'
        \echo '       PRE-HASHED SCRAM-SHA-256 verifier exported to'
        \echo '       PRAJ_APP_PW. Generate with:'
        \echo '         $env:PRAJ_APP_PW = & scripts/db/compute-scram-password.ps1 -PasswordFromEnv'
        \quit
    \endif
    -- M-3: SCRAM shape validation at top-level psql scope. The regex
    -- is server-evaluated against the substituted literal in a plain
    -- SELECT; the result (boolean) is captured via \gset and tested
    -- via \if. This removes the regex from any DO $$ ... $$ context
    -- and eliminates the :'var' substitution boundary issue entirely.
    SELECT
        (:'praj_app_password' ~ '^SCRAM-SHA-256\$[0-9]+:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+$') AS praj_app_pw_ok
    \gset
    \if :praj_app_pw_ok
    \else
        \echo 'ERROR: PRAJ_APP_PW must be a PRE-HASHED SCRAM-SHA-256 verifier.'
        \echo '       Expected shape: SCRAM-SHA-256$<iter>:<b64-salt>$<b64-storedkey>:<b64-serverkey>'
        \echo '       Generate with: scripts/db/compute-scram-password.ps1 -PasswordFromEnv'
        \quit
    \endif
    -- Stage the hash into a session GUC so the CREATE/ALTER ROLE DO
    -- block below reads it via current_setting(), not :'var'.
    SELECT set_config('praj.app_password', :'praj_app_password', false) AS _
    \gset
\else
    \set praj_app_password ''
    SELECT set_config('praj.app_password', '', false) AS _
    \gset
\endif

-- M-1 (2026-11-30): mirror the praj_app password-handling block for the
-- new praj_migrator role. praj_migrator is the restricted role the
-- MigrateFunction Lambda uses for Alembic migrations — NOT production
-- master. It has CREATE on schema public (needed for op.create_table)
-- but no SUPERUSER/BYPASSRLS/CREATEDB/CREATEROLE/REPLICATION. See
-- infra/cloudformation/main.yaml MigrateFunctionRole for the paired
-- IAM scoping (Lambda role reads ONLY the migrator secret).
SELECT CASE
         WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'praj_migrator')
         THEN 't' ELSE 'f'
       END AS praj_migrator_exists
\gset
\set need_migrator_password 'f'
\if :praj_migrator_exists
    \if :allow_rotate
        \set need_migrator_password 't'
    \endif
\else
    \set need_migrator_password 't'
\endif
\if :need_migrator_password
    \getenv praj_migrator_password PRAJ_MIGRATOR_PW
    \if :{?praj_migrator_password}
    \else
        \echo 'ERROR: PRAJ_MIGRATOR_PW environment variable is unset.'
        \echo '       First run OR -v allow_rotate=1 re-run requires a'
        \echo '       PRE-HASHED SCRAM-SHA-256 verifier exported to'
        \echo '       PRAJ_MIGRATOR_PW. Generate with:'
        \echo '         $env:PRAJ_MIGRATOR_PW = & scripts/db/compute-scram-password.ps1 -PasswordFromEnv -EnvVarName PRAJ_MIGRATOR_PLAINTEXT'
        \quit
    \endif
    -- M-3: SCRAM shape validation at top-level psql scope (same pattern
    -- as the praj_app branch above).
    SELECT
        (:'praj_migrator_password' ~ '^SCRAM-SHA-256\$[0-9]+:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+$') AS praj_migrator_pw_ok
    \gset
    \if :praj_migrator_pw_ok
    \else
        \echo 'ERROR: PRAJ_MIGRATOR_PW must be a PRE-HASHED SCRAM-SHA-256 verifier.'
        \echo '       Generate with: scripts/db/compute-scram-password.ps1 -PasswordFromEnv -EnvVarName PRAJ_MIGRATOR_PLAINTEXT'
        \quit
    \endif
    SELECT set_config('praj.migrator_password', :'praj_migrator_password', false) AS _
    \gset
\else
    \set praj_migrator_password ''
    SELECT set_config('praj.migrator_password', '', false) AS _
    \gset
\endif

-- ---------- 1. Logical database (idempotent, G7) ----------------------
SELECT format('CREATE DATABASE %I TEMPLATE template0 ENCODING ''UTF8'' LC_COLLATE ''C'' LC_CTYPE ''C''', :'target_db')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'target_db')
\gexec

-- N5 (2026-11-30): verify the DB exists AND has the expected collation
-- + encoding. A stale partial-create from a prior aborted run (very
-- rare on RDS but possible) could leave a mismatched DB with the right
-- name but wrong collation; this check catches it.
DO $$
DECLARE
    tdb          text := current_setting('praj.target_db');
    datcollate_v text;
    datctype_v   text;
    encoding_v   int;
BEGIN
    SELECT datcollate, datctype, encoding
      INTO datcollate_v, datctype_v, encoding_v
      FROM pg_database WHERE datname = tdb;
    IF datcollate_v IS NULL THEN
        RAISE EXCEPTION 'CREATE DATABASE did not materialise % (disk full? template1 locked?)', tdb;
    END IF;
    IF datcollate_v <> 'C' OR datctype_v <> 'C'
       OR encoding_v <> pg_char_to_encoding('UTF8') THEN
        RAISE EXCEPTION
          E'Existing % has wrong collation/encoding.\n'
          '  expected: C / C / UTF8\n'
          '  actual  : % / % / %\n'
          'A prior partial-create left a mismatched DB. DROP it manually and re-run.',
          tdb, datcollate_v, datctype_v, pg_encoding_to_char(encoding_v);
    END IF;
END
$$;

-- ---------- 2. Role (idempotent; rotation is opt-in, G6) --------------
DO $$
DECLARE
    role_exists boolean;
    allow_val   text    := current_setting('praj.allow_rotate');
    pw          text    := current_setting('praj.app_password');
    rotate      boolean := allow_val IN ('1', 'true', 'yes', 'TRUE', 'YES');
BEGIN
    SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'praj_app') INTO role_exists;
    IF NOT role_exists THEN
        EXECUTE format('CREATE ROLE praj_app WITH
                            LOGIN
                            NOSUPERUSER
                            NOCREATEDB
                            NOCREATEROLE
                            NOINHERIT
                            NOREPLICATION
                            NOBYPASSRLS
                            PASSWORD %L',
                       pw);
        RAISE NOTICE 'praj_app role created';
    ELSIF rotate THEN
        EXECUTE format('ALTER ROLE praj_app WITH PASSWORD %L', pw);
        RAISE NOTICE 'praj_app password rotated (operator asserted allow_rotate=1)';
    ELSE
        RAISE NOTICE 'praj_app already exists; skipping password rotation (pass -v allow_rotate=1 to rotate)';
    END IF;
END
$$;

-- M-1 (2026-11-30): mirror block for praj_migrator. The MigrateFunction
-- Lambda uses this role for Alembic migrations. Same attribute profile
-- as praj_app -- NOBYPASSRLS, NOSUPERUSER, no CREATEDB/CREATEROLE,
-- NOINHERIT (membership is for SET ROLE only), NOREPLICATION. The
-- CRITICAL difference is granted below after \connect: praj_migrator
-- gets CREATE on schema public so Alembic's op.create_table works;
-- praj_app does not get CREATE.
DO $$
DECLARE
    role_exists boolean;
    allow_val   text    := current_setting('praj.allow_rotate');
    pw          text    := current_setting('praj.migrator_password');
    rotate      boolean := allow_val IN ('1', 'true', 'yes', 'TRUE', 'YES');
BEGIN
    SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'praj_migrator') INTO role_exists;
    IF NOT role_exists THEN
        EXECUTE format('CREATE ROLE praj_migrator WITH
                            LOGIN
                            NOSUPERUSER
                            NOCREATEDB
                            NOCREATEROLE
                            NOINHERIT
                            NOREPLICATION
                            NOBYPASSRLS
                            PASSWORD %L',
                       pw);
        RAISE NOTICE 'praj_migrator role created';
    ELSIF rotate THEN
        EXECUTE format('ALTER ROLE praj_migrator WITH PASSWORD %L', pw);
        RAISE NOTICE 'praj_migrator password rotated (operator asserted allow_rotate=1)';
    ELSE
        RAISE NOTICE 'praj_migrator already exists; skipping password rotation';
    END IF;
END
$$;

-- ---------- 3. Switch to target DB + schema privileges ---------------
\connect :target_db

-- M-3: \connect started a NEW session; re-stage the target_db GUC here
-- so post-\connect DO blocks can read current_setting('praj.target_db').
-- target_endpoint is no longer needed after this point (bootstrap is DB-
-- local from here on) but we re-stage it too for completeness.
SELECT
    set_config('praj.target_endpoint', :'target_endpoint', false) AS s1,
    set_config('praj.target_db',       :'target_db',       false) AS s2
\gset

-- Post-\connect assertion.
DO $$
DECLARE
    tdb text := current_setting('praj.target_db');
BEGIN
    IF current_database() <> tdb THEN
        RAISE EXCEPTION 'refusing: \connect did not reach % (actually on %)', tdb, current_database();
    END IF;
END
$$;

-- S2 (2026-11-30): belt-and-suspenders production-DATABASE guard. If
-- current_database() somehow resolved to a production-shaped name
-- (e.g. operator typo'd the target_db psql variable through a layer
-- that expanded to a different name, or someone renamed a staging DB
-- to `prajai` out of band), refuse here before any grant lands.
-- Together with the target_db allow-list in section 0, this is the
-- authoritative production-database protection; the cluster-endpoint
-- warning above is advisory only.
DO $$
DECLARE
    curdb text := current_database();
BEGIN
    IF curdb ~* '^(prajai|prajai_prod|production.*|prod)$' OR curdb ~* '[-_]prod($|[-_])' THEN
        RAISE EXCEPTION
          E'refusing: current_database() = % matches a production pattern.\n'
          'The script will not CREATE EXTENSION, GRANT, or ALTER against\n'
          'a production-named database. If this is actually a staging\n'
          'database that was mis-named prod, rename it first.',
          curdb;
    END IF;
END
$$;

-- M1: pre-check pgvector availability before CREATE EXTENSION so a
-- narrowed rds.allowed_extensions produces an actionable error.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') THEN
        RAISE EXCEPTION
          E'pgvector not available in this cluster.\n'
          'Fix: in the RDS console, edit the DB parameter group so\n'
          'rds.allowed_extensions includes "vector" (comma-separated),\n'
          'then reboot the instance.';
    END IF;
END
$$;

CREATE EXTENSION IF NOT EXISTS vector;

-- N4+R5 (2026-11-30): per-DB search_path. MUST run AFTER \connect so
-- we're on the target DB when the catalog write happens — the previous
-- "ALTER ROLE ... IN DATABASE" form worked but could race on a
-- replica-fronted session where the catalog hadn't propagated.
ALTER ROLE praj_app IN DATABASE :"target_db" SET search_path = public;

-- Schema-level grants. USAGE lets praj_app see objects; CREATE is
-- withheld (Alembic runs under master; app role cannot create tables).
DO $$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO praj_app', current_database());
END
$$;

GRANT USAGE ON SCHEMA public TO praj_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO praj_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO praj_app;

-- M-1 (2026-11-30): praj_migrator needs CREATE on schema public so
-- Alembic's op.create_table works. CONNECT on this DB only. The
-- migrator's CREATE grant is RESTRICTED to target_db -- master
-- separately ensures it has no privileges on the prajai production DB.
DO $$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO praj_migrator', current_database());
END
$$;
GRANT USAGE, CREATE ON SCHEMA public TO praj_migrator;
-- praj_migrator also needs SELECT/INSERT/UPDATE/DELETE on tables it
-- creates (otherwise Alembic can't backfill data in a migration).
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO praj_migrator;
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO praj_migrator;

-- Future-table defaults. CRITICAL: ALTER DEFAULT PRIVILEGES is
-- per-granting-role. Tables Alembic creates while connected as
-- praj_migrator must auto-grant CRUD to praj_app -- else the first
-- runtime request after a migration fails with "permission denied".
-- We therefore set BOTH:
--   (a) master's defaults (for master-run migrations and the initial
--       0001 migration if an operator ever reverts to master-run);
--   (b) praj_migrator's defaults (for the normal MigrateFunction path).
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO praj_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO praj_app;
ALTER DEFAULT PRIVILEGES FOR ROLE praj_migrator IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO praj_app;
ALTER DEFAULT PRIVILEGES FOR ROLE praj_migrator IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO praj_app;

-- G2 defence-in-depth: verify master (current_user) can SET ROLE to
-- praj_app. Runtime's SET LOCAL ROLE depends on this membership at
-- connection time; on RDS it's automatic for rds_superuser members,
-- but a paranoid DBA could revoke it — explicitly ensure it here.
DO $$
BEGIN
    IF NOT pg_has_role(current_user, 'praj_app', 'MEMBER') THEN
        EXECUTE format('GRANT praj_app TO %I', current_user);
        -- N3 (2026-11-30): clarify the semantics. praj_app is NOINHERIT,
        -- so this GRANT enables SET ROLE praj_app (which the runtime
        -- db.py::session_scope uses) but master does NOT passively
        -- inherit praj_app privileges — the two role sets stay distinct.
        RAISE NOTICE 'granted praj_app membership to % (SET ROLE enabled; NOINHERIT — master does not inherit praj_app privileges passively)', current_user;
    END IF;
END
$$;

-- ---------- 4. Self-check (fails loudly if invariants are broken) -----
DO $$
DECLARE
    r           record;
    rolename    text;
BEGIN
    FOREACH rolename IN ARRAY ARRAY['praj_app', 'praj_migrator']
    LOOP
        SELECT rolbypassrls, rolsuper, rolcreaterole, rolcreatedb, rolinherit, rolreplication
          INTO r
          FROM pg_roles WHERE rolname = rolename;
        IF r.rolbypassrls   THEN RAISE EXCEPTION '% has BYPASSRLS',   rolename; END IF;
        IF r.rolsuper       THEN RAISE EXCEPTION '% is SUPERUSER',    rolename; END IF;
        IF r.rolcreaterole  THEN RAISE EXCEPTION '% has CREATEROLE',  rolename; END IF;
        IF r.rolcreatedb    THEN RAISE EXCEPTION '% has CREATEDB',    rolename; END IF;
        IF r.rolinherit     THEN RAISE EXCEPTION '% has INHERIT (expected NOINHERIT)', rolename; END IF;
        IF r.rolreplication THEN RAISE EXCEPTION '% has REPLICATION', rolename; END IF;
        RAISE NOTICE '% attributes verified: NOBYPASSRLS/NOSUPERUSER/NOCREATEROLE/NOCREATEDB/NOINHERIT/NOREPLICATION', rolename;
    END LOOP;
END
$$;

\unset praj_app_password
\unset praj_migrator_password

\echo 'bootstrap-staging.sql: OK. target DB + praj_app + praj_migrator roles ready.'
\echo 'Next:'
\echo '  FIRST-TIME CREATE path:'
\echo '    1) UPDATE Secrets Manager praj_app secret with $env:PRAJ_APP_PLAINTEXT.'
\echo '       (This is the praj_app plaintext — runtime Lambda reads it;'
\echo '        pg_authid already has the hash from this script.)'
\echo '    2) deploy.ps1 -Action apply (invokes Alembic via the migrate Lambda).'
\echo '    3) Verify runtime SET LOCAL ROLE praj_app via'
\echo '       tests/integration/test_rls_postgres.py.'
\echo ''
\echo '  ROTATION path (if this run used -v allow_rotate=1):'
\echo '    R1 (2026-11-30): Secrets Manager MUST have been updated with'
\echo '    the new $env:PRAJ_APP_PLAINTEXT BEFORE this script was invoked'
\echo '    with -v allow_rotate=1. If you forgot, cold-start Lambdas with'
\echo '    the old plaintext will auth-fail until SM is updated. Verify'
\echo '    consistency NOW by invoking the migrate Lambda via'
\echo '    deploy.ps1 -RunPostgresMigration and watching for auth errors.'
