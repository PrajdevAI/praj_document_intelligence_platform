-- scripts/db/teardown-staging.sql
\set ON_ERROR_STOP on
--
-- Destroy the non-prod staging database and the praj_app role. This is for
-- NON-PROD ONLY. Running this against a production cluster is destructive
-- and operator-guarded: deploy.ps1 -Action destroy-logical-db prints this
-- content and refuses to execute it; the operator runs it manually.
--
--     psql "host=<cluster-endpoint> port=5432 dbname=postgres user=<master>" \
--          -v "ON_ERROR_STOP=1" \
--          -v target_endpoint='<cluster-endpoint>' \
--          -v target_db='praj_staging' \
--          -f scripts/db/teardown-staging.sql
--
-- Pre-requisite: no sessions on the target DB. Terminate them first if needed.

-- ---------- 0. Safety guards (refuse on prod or master DB name) ----------
\if :{?target_endpoint}
\else
    \echo 'ERROR: pass -v target_endpoint=<cluster-endpoint> to teardown-staging.sql'
    \quit
\endif
\if :{?target_db}
\else
    \echo 'ERROR: pass -v target_db=<praj_staging|praj_dev> to teardown-staging.sql'
    \quit
\endif

DO $$
DECLARE
    ep  text := :'target_endpoint';
    tdb text := :'target_db';
BEGIN
    IF ep ~* '(prajai-postgres-prod|-prod[-.]|prod\.|production)' THEN
        RAISE EXCEPTION 'refusing: target_endpoint % looks like a production cluster', ep;
    END IF;
    IF tdb NOT IN ('praj_staging', 'praj_dev') THEN
        RAISE EXCEPTION 'refusing: target_db must be praj_staging or praj_dev (got %)', tdb;
    END IF;
    IF tdb IN ('postgres', 'rdsadmin', 'template0', 'template1') THEN
        RAISE EXCEPTION 'refusing: target_db % is a system DB', tdb;
    END IF;
END
$$;

-- Terminate active connections to the target DB (master only can do this).
SELECT pg_terminate_backend(pid)
FROM pg_stat_activity
WHERE datname = :'target_db' AND pid <> pg_backend_pid();

DO $$
BEGIN
    EXECUTE format('REVOKE ALL PRIVILEGES ON DATABASE %I FROM praj_app', :'target_db');
END
$$;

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

-- Revoke object privileges before dropping the role.
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM praj_app;
REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM praj_app;
REVOKE USAGE ON SCHEMA public FROM praj_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM praj_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE USAGE, SELECT ON SEQUENCES FROM praj_app;

-- Switch back to postgres so we can drop the DB.
\c postgres

DO $$
BEGIN
    EXECUTE format('DROP DATABASE IF EXISTS %I', :'target_db');
END
$$;
DROP ROLE IF EXISTS praj_app;

\echo 'teardown-staging.sql: OK. target DB + praj_app removed.'
