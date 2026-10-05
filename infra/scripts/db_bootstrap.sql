-- One-time (and re-runnable) database bootstrap, run as the RDS master user by the `ops` ECS task
-- (infra/README.md step 4). Passwords come from the task's environment, never from this file.
--
--   * extensions the migrations need but a non-superuser cannot create (finding F11)
--   * shikshag_migrator: owns the schema, used only by the `migrate` task (alembic)
--   * shikshag_app: DML only, used by the api and the workers

\set ON_ERROR_STOP on
\getenv app_pw APP_DB_PASSWORD
\getenv mig_pw MIGRATOR_DB_PASSWORD

CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS btree_gist;
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'shikshag_migrator') THEN
    CREATE ROLE shikshag_migrator LOGIN;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'shikshag_app') THEN
    CREATE ROLE shikshag_app LOGIN;
  END IF;
END
$$;

ALTER ROLE shikshag_migrator WITH PASSWORD :'mig_pw';
ALTER ROLE shikshag_app WITH PASSWORD :'app_pw';

-- The master must be a member of a role to hand it ownership.
GRANT shikshag_migrator TO CURRENT_USER;

ALTER DATABASE shikshag OWNER TO shikshag_migrator;
ALTER SCHEMA public OWNER TO shikshag_migrator;
REVOKE ALL ON DATABASE shikshag FROM PUBLIC;
GRANT CONNECT ON DATABASE shikshag TO shikshag_app, shikshag_migrator;
GRANT USAGE ON SCHEMA public TO shikshag_app;

-- Tables the migrator creates later are usable by the app role automatically.
ALTER DEFAULT PRIVILEGES FOR ROLE shikshag_migrator IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO shikshag_app;
ALTER DEFAULT PRIVILEGES FOR ROLE shikshag_migrator IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO shikshag_app;
ALTER DEFAULT PRIVILEGES FOR ROLE shikshag_migrator IN SCHEMA public
  GRANT EXECUTE ON FUNCTIONS TO shikshag_app;

-- Statement and idle timeouts are also set per connection by the app; this is the backstop.
ALTER ROLE shikshag_app SET idle_in_transaction_session_timeout = '60s';

SELECT rolname, rolcanlogin FROM pg_roles WHERE rolname LIKE 'shikshag_%' ORDER BY 1;
SELECT extname, extversion FROM pg_extension ORDER BY 1;
