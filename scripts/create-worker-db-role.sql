-- scripts/create-worker-db-role.sql
--
-- Postgres role of the fleet's workers (fleet/jarvis_node.py): reads and updates the jobs, nothing
-- else (no API keys, profiles, feedback; no CREATE, ALTER or DROP). Its password goes in the hub's
-- .env as JARVIS_DB_WORKER_PASSWORD (worker-env then gives it to the servers). Run once, again to
-- change the password (idempotent):
--
--   P=$(openssl rand -hex 32); echo "JARVIS_DB_WORKER_PASSWORD=$P" >> .env
--   docker exec -i jarvis-db psql -U jarvis -d jarvis -v worker_password="$P" < scripts/create-worker-db-role.sql

SELECT 'CREATE ROLE jarvis_worker LOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'jarvis_worker') \gexec
ALTER ROLE jarvis_worker WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'worker_password';

SELECT format('GRANT CONNECT ON DATABASE %I TO jarvis_worker', current_database()) \gexec
GRANT USAGE ON SCHEMA public TO jarvis_worker;
REVOKE CREATE ON SCHEMA public FROM jarvis_worker;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM jarvis_worker;
GRANT SELECT, UPDATE ON TABLE jarvis_jobs TO jarvis_worker;
