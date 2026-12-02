-- The audit schema and the database, given to SYSADMIN.
-- Run once in a Snowsight worksheet as ACCOUNTADMIN, after audit_owner.sql.
--
-- audit_owner.sql left the loader able to change no row of the query log or
-- of feedback. It still owned what they are in, and a schema's owner needs
-- no privilege on a table to drop the schema, rename it, or swap another
-- schema into its place (ALTER SCHEMA ... SWAP WITH): a log of its own
-- making, under the same name, where the real one was. A database's owner
-- can drop the database. After this, CITYPULSE_LOADER can do none of that to
-- CITYPULSE_AUDIT, and every other role holds what it held (COPY CURRENT
-- GRANTS: without it the agent's USAGE on both would go with the old owner,
-- and every question would fail).
--
-- Not a load.py step, for the reason audit_owner.sql is not one: a role
-- cannot give what it owns to a role it does not hold, and the loader has no
-- MANAGE GRANTS on purpose.
--
-- What it does not cover. The loader goes on owning RAW, STAGING and
-- ANALYTICS, which it rebuilds, and in the audit schema the three tables it
-- maintains: TENANT_ROLE_ACCESS, USER_ROLE_ACCESS and SWITCHES. And an
-- account administrator can undo any of this: a log nobody in the account
-- can alter is a copy kept outside it.

USE ROLE ACCOUNTADMIN;

-- What the loader still needs, first, so that it is among the grants the
-- two keep. load.py creates each schema IF NOT EXISTS, which asks for CREATE
-- SCHEMA on the database even where the schema is there, and the same of its
-- tables; and it grants the other roles their USAGE on both, which only an
-- owner or a role holding the privilege WITH GRANT OPTION may.
GRANT USAGE ON DATABASE CITYPULSE_311 TO ROLE CITYPULSE_LOADER WITH GRANT OPTION;
GRANT CREATE SCHEMA ON DATABASE CITYPULSE_311 TO ROLE CITYPULSE_LOADER;
GRANT USAGE ON SCHEMA CITYPULSE_311.CITYPULSE_AUDIT TO ROLE CITYPULSE_LOADER WITH GRANT OPTION;
GRANT CREATE TABLE ON SCHEMA CITYPULSE_311.CITYPULSE_AUDIT TO ROLE CITYPULSE_LOADER;

GRANT OWNERSHIP ON SCHEMA CITYPULSE_311.CITYPULSE_AUDIT TO ROLE SYSADMIN COPY CURRENT GRANTS;
GRANT OWNERSHIP ON DATABASE CITYPULSE_311 TO ROLE SYSADMIN COPY CURRENT GRANTS;

-- What to read in the output. On the schema: OWNERSHIP to SYSADMIN; USAGE and
-- CREATE TABLE to CITYPULSE_LOADER, the USAGE with grant_option true; USAGE
-- to each role that held it before. On the database: OWNERSHIP to SYSADMIN;
-- USAGE and CREATE SCHEMA to CITYPULSE_LOADER, the USAGE with grant_option
-- true; USAGE to each role that held it before. Then `agent-app
-- check-audit-role` on the operator's machine: neither is the loader's.
SHOW GRANTS ON SCHEMA CITYPULSE_311.CITYPULSE_AUDIT;
SHOW GRANTS ON DATABASE CITYPULSE_311;

-- The way back:
--   GRANT OWNERSHIP ON SCHEMA CITYPULSE_311.CITYPULSE_AUDIT TO ROLE CITYPULSE_LOADER COPY CURRENT GRANTS;
--   GRANT OWNERSHIP ON DATABASE CITYPULSE_311 TO ROLE CITYPULSE_LOADER COPY CURRENT GRANTS;
