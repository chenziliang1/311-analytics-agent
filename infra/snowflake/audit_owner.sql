-- The query log and feedback, given to SYSADMIN.
-- Run once in a Snowsight worksheet as ACCOUNTADMIN, after
-- `load.py --step secure` has created both tables.
--
-- A table's owner can UPDATE, DELETE, TRUNCATE, replace and drop it whatever
-- it was granted. The loader creates these two, so until this runs the key on
-- the operator's machine can rewrite who asked what and leave no trace. After
-- it, CITYPULSE_LOADER reads both and can change no row of either; the writer
-- keeps its INSERT (COPY CURRENT GRANTS).
--
-- Not a load.py step: a role cannot give a table to a role it does not hold,
-- and the loader has no MANAGE GRANTS on purpose.
--
-- What it does not cover: the loader still owns the schema and the database.
-- It can drop either whole, which is loud (every audit write fails, and the
-- first one trips an alarm), and it can swap another schema into the audit
-- schema's place, which is not. schema_owner.sql, run after this, takes both.

USE ROLE ACCOUNTADMIN;

-- The loader's read first, so that it is among the grants the tables keep.
GRANT SELECT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG TO ROLE CITYPULSE_LOADER;
GRANT SELECT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK TO ROLE CITYPULSE_LOADER;

GRANT OWNERSHIP ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG TO ROLE SYSADMIN COPY CURRENT GRANTS;
GRANT OWNERSHIP ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK TO ROLE SYSADMIN COPY CURRENT GRANTS;

-- What to read in the output, for each table: OWNERSHIP to SYSADMIN, INSERT
-- to CITYPULSE_AUDIT_WRITER, SELECT to CITYPULSE_LOADER, and no other row.
-- Then `agent-app check-audit-role` on the operator's machine: the loader is
-- refused an UPDATE and a DELETE on both.
SHOW GRANTS ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG;
SHOW GRANTS ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK;

-- From here on the grants on these two are SYSADMIN's to change: `load.py
-- --step secure` leaves them alone, and `--step audit-revoke` and
-- `--step audit-restore` print the statements to run instead.
--
-- The way back:
--   GRANT OWNERSHIP ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG TO ROLE CITYPULSE_LOADER COPY CURRENT GRANTS;
--   GRANT OWNERSHIP ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK TO ROLE CITYPULSE_LOADER COPY CURRENT GRANTS;
