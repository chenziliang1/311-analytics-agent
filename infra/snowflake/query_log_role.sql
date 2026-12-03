-- The query log's column for the role each query ran as.
-- Run once in a Snowsight worksheet as ACCOUNTADMIN, before the code that
-- writes the column is deployed or evaluated: its INSERT names query_role,
-- and against a table without it every audit row fails (and the first one
-- trips the AuditWriteFailed alarm).
--
-- Not a load.py step: after audit_owner.sql the table is SYSADMIN's, and the
-- loader can change neither its rows nor its columns. A table created from
-- ddl.sql from here on has the column already.
--
-- The column is nullable and the INSERT that is live names its columns, so
-- the code deployed before this keeps writing, with NULL here. In rows
-- written after it, NULL is a query that ran as the connection's own role
-- (TENANT_SCOPE off).

USE ROLE ACCOUNTADMIN;

ALTER TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG ADD COLUMN IF NOT EXISTS query_role VARCHAR;

-- What to read in the output: query_role, VARCHAR, nullable, as the last row.
DESCRIBE TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG;
