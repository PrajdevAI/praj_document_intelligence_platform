-- scripts/db/bootstrap-staging.sql
\set ON_ERROR_STOP on
--
-- NOTE: Alembic migrations are intentionally run as the RDS master user
-- (not as `praj_app`). The `praj_app` role withholds CREATE on schema
-- public (defense in depth) so a compromised app role cannot create
-- tables; the one secret referenced by `ExistingDbSecretArn` therefore
-- carries master credentials used by `update-function-code` migrate
-- invocations. This is the intended trust model, not a bug.
--
-- Run ONCE against the existing RDS cluster as a master user to prepare the
-- isolated staging database + least-privilege role for Praj Document
-- Intelligence. This file is deliberately NOT executed by any script in this
-- repo (project deny-list forbids psql from the Claude session); the operator
-- runs it manually on their workstation against the cluster writer endpoint:
--
--     psql "host=<cluster-endpoint> port=5432 dbname=postgres user=<master>" \
--          -v "ON_ERROR_STOP=1" \
--          -v target_endpoint='<cluster-endpoint>' \
--          -v target_db='praj_staging' \
--          -v praj_app_password="$(aws secretsmanager get-secret-value \
--              --secret-id <ExistingDbSecretArn> \
--              --query SecretString --output text | jq -r .password)" \
--          -f scripts/db/bootstrap-staging.sql
--
-- Idempotency: every object is created with IF NOT EXISTS or is a no-op on
-- second run. Safe to re-run.
--
-- The role is least-privilege: LOGIN only, CRUD on schema public, NO
-- SUPERUSER, NO CREATEDB, NO CREATEROLE, NO BYPASSRLS, NO REPLICATION.
-- The non-prod `praj_staging` DB lives on the same cluster as prod but on a
-- separate logical database with a separate role; blast radius is the
-- shared cluster capacity and the master credential — see RUNBOOK.md
-- "Alt path: BYO-RDS with deploy.ps1" for the risks.

-- ---------- 0. Safety guards (refuse on prod or master DB) ----------
-- Operator MUST pass both :target_endpoint and :target_db. We reject the
-- script when the endpoint looks prod OR when the current DB is the master
-- (`postgres`) with a non-staging/dev target name — that combination is the
-- "operator misread the endpoint" case the teardown script worst-cases.
\if :{?target_endpoint}
\else
    \echo 'ERROR: pass -v target_endpoint=<cluster-endpoint> to bootstrap-staging.sql'
    \quit
\endif
\if :{?target_db}
\else
    \echo 'ERROR: pass -v target_db=<praj_staging|praj_dev> to bootstrap-staging.sql'
    \quit
\endif

DO $$
DECLARE
    ep   text := :'target_endpoint';
    tdb  text := :'target_db';
    curdb text := current_database();
BEGIN
    IF ep ~* '(prajai-postgres-prod|-prod[-.]|prod\.|production)' THEN
        RAISE EXCEPTION 'refusing: target_endpoint % looks like a production cluster', ep;
    END IF;
    IF tdb NOT IN ('praj_staging', 'praj_dev') THEN
        RAISE EXCEPTION 'refusing: target_db must be praj_staging or praj_dev (got %)', tdb;
    END IF;
    -- Guard against misreading the endpoint: if we are currently connected
    -- to the master DB (`postgres`) on an RDS host AND target_db is not a
    -- known non-prod name, abort. target_db was already validated above;
    -- this check documents the invariant for a reader.
    IF curdb = 'postgres' AND ep ~ '\.rds\.amazonaws\.com$' AND tdb NOT IN ('praj_staging', 'praj_dev') THEN
        RAISE EXCEPTION 'refusing: on RDS master DB with unrecognised target %', tdb;
    END IF;
END
$$;

-- ---------- 1. Logical database ----------
-- CREATE DATABASE is non-transactional and cannot use IF NOT EXISTS portably.
-- Use a DO block that checks pg_database.
SELECT format('CREATE DATABASE %I TEMPLATE template0 ENCODING ''UTF8'' LC_COLLATE ''C'' LC_CTYPE ''C''', :'target_db')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'target_db')
\gexec

-- ---------- 2. Role ----------
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'praj_app') THEN
        CREATE ROLE praj_app WITH
            LOGIN
            NOSUPERUSER
            NOCREATEDB
            NOCREATEROLE
            NOINHERIT
            NOREPLICATION
            NOBYPASSRLS
            PASSWORD :'praj_app_password';
    ELSE
        -- Rotate the password on every re-run (operator passes the new value).
        ALTER ROLE praj_app WITH PASSWORD :'praj_app_password';
    END IF;
END
$$;

ALTER ROLE praj_app SET search_path = public;

-- ---------- 3. Switch to the target DB and set up schema privileges ----
-- \connect :target_db re-establishes the session on the right DB. If \c
-- silently fails (role lacks CONNECT), the follow-up assert aborts before
-- any GRANT lands on the wrong DB.
\connect :target_db

DO $$
DECLARE
    curdb text := current_database();
BEGIN
    IF curdb <> :'target_db' THEN
        RAISE EXCEPTION 'refusing: \connect did not reach % (actually on %)', :'target_db', curdb;
    END IF;
END
$$;

-- pgvector is required by the engines layer; the extension is installed into
-- public and only needs to exist once per DB.
CREATE EXTENSION IF NOT EXISTS vector;

-- GRANT CONNECT uses the resolved current_database() name via an EXECUTE
-- because GRANT does not accept a psql variable in the DATABASE position.
DO $$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO praj_app', current_database());
END
$$;

-- Schema-level: USAGE lets the role see objects; CREATE is intentionally
-- withheld so Alembic migrations must be run as the master user, not the
-- app role (defence in depth against a compromised app writing new tables).
GRANT USAGE ON SCHEMA public TO praj_app;

-- Object-level: CRUD only.
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO praj_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO praj_app;

-- Future-table default: Alembic running as master will create tables that
-- praj_app can touch on the first connection; this avoids a re-run of
-- GRANT after every migration.
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO praj_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO praj_app;

-- ---------- 4. Self-check (fails the script if invariants are broken) ---------
-- These SELECTs do not alter state but will raise if the expected rows are
-- missing. Run `psql -v ON_ERROR_STOP=1` for strict-mode behaviour.
DO $$
DECLARE
    bypassrls boolean;
    superuser boolean;
BEGIN
    SELECT rolbypassrls, rolsuper INTO bypassrls, superuser
    FROM pg_roles WHERE rolname = 'praj_app';
    IF bypassrls THEN
        RAISE EXCEPTION 'praj_app has BYPASSRLS — refusing to proceed';
    END IF;
    IF superuser THEN
        RAISE EXCEPTION 'praj_app is SUPERUSER — refusing to proceed';
    END IF;
END
$$;

\echo 'bootstrap-staging.sql: OK. target DB + praj_app role ready.'
\echo 'Next: run Alembic head via deploy.ps1 -Action apply (Lambda-in-stack by default).'
