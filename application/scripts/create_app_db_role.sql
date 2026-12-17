-- Least-privilege database account for the WaterBot app
-- (CCPA §7123(c)(3) access control; Unit 42 ARTEX "least privilege for workload roles").
--
-- What the app needs, and nothing more:
--   messages    read, add new rows, update only the rating columns (reaction, user_comment)
--   rag_chunks  read only (documents are loaded by the ingestion scripts with the owner account)
-- It cannot delete or rewrite messages, change documents, create tables, or create users.
--
-- How to use (once, as the database owner, e.g. in Railway's database query console):
--   1. Make a long random password on your own machine:
--        python -c "import secrets; print(secrets.token_urlsafe(32))"
--   2. Put it in place of CHANGE_ME below. Do not save the edited file or commit it.
--   3. Run the whole script. It stops without changing anything if the password was not set.
--   4. Point the app's DATABASE_URL at the new user (same host and database, user waterbot_app).
-- Safe to re-run: it sets the password again and re-applies the same grants.

BEGIN;

DO $$
DECLARE
    pw text := 'CHANGE_ME';
BEGIN
    IF pw = 'CHANGE_ME' OR length(pw) < 24 THEN
        RAISE EXCEPTION 'Set a long random password (24+ characters) in place of CHANGE_ME first.';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'waterbot_app') THEN
        EXECUTE format('CREATE ROLE waterbot_app LOGIN PASSWORD %L', pw);
    ELSE
        EXECUTE format('ALTER ROLE waterbot_app LOGIN PASSWORD %L', pw);
    END IF;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO waterbot_app', current_database());
    EXECUTE format('GRANT USAGE ON SEQUENCE %s TO waterbot_app',
                   pg_get_serial_sequence('public.messages', 'id'));
END $$;

ALTER ROLE waterbot_app NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 50;

GRANT USAGE ON SCHEMA public TO waterbot_app;
REVOKE CREATE ON SCHEMA public FROM waterbot_app;

REVOKE ALL ON public.messages FROM waterbot_app;
GRANT SELECT, INSERT ON public.messages TO waterbot_app;
GRANT UPDATE (reaction, user_comment) ON public.messages TO waterbot_app;

REVOKE ALL ON public.rag_chunks FROM waterbot_app;
GRANT SELECT ON public.rag_chunks TO waterbot_app;

COMMIT;
