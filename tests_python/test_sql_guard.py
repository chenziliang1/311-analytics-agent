# -*- coding: utf-8 -*-

"""
The guard against a fictional widget shop, never this dataset's tables.
"""

import pytest

from agent_app.sql_guard import _ALLOWED_FUNCTIONS, _BLOCKED_FUNCTIONS, guard_select, unlisted_functions

TABLES = {"widget", "owner", "part"}
SENSITIVE = {"owner.full_name", "owner.email"}


def guard(sql, max_rows=5000):
    return guard_select(sql, TABLES, SENSITIVE, max_rows=max_rows)


@pytest.mark.parametrize(
    "sql, reason",
    [
        ("SELECT 1; DROP TABLE widget", "exactly one statement"),
        ("UPDATE widget SET id = 1", "only SELECT"),
        ("WITH x AS (DELETE FROM widget RETURNING *) SELECT * FROM x", "write"),
        ("SELECT id FROM widget FOR UPDATE", "write"),
        ("SELECT id INTO copied FROM widget", "write"),
        ("SELECT pg_sleep(10)", "pg_sleep"),
        ("SELECT * FROM public.widget", "without a schema"),
        ("SELECT * FROM secrets", "unknown table 'secrets'"),
        ("SELECT * FROM owner", "personal data"),
        ("SELECT x FROM (SELECT full_name AS x FROM owner) s", "personal data"),
        ("SELECT o.email FROM owner o", "every selected column"),
        ("SELEC id FRM widget", "could not be parsed"),
        ("SELECT SYSTEM$WAIT(10)", "system$wait"),
        # A scoped session must not be able to talk itself back onto the
        # cross-tenant role.
        ("USE ROLE CITYPULSE_RO", "only SELECT"),
        ("USE SECONDARY ROLES ALL", "could not be parsed"),
        ("SELECT GET_DDL('table', 'widget')", "get_ddl"),
        ("SELECT * FROM TABLE(RESULT_SCAN(LAST_QUERY_ID()))", "not allowed"),
    ],
)
def test_blocked(sql, reason):
    result = guard(sql)
    assert result.blocked
    assert reason in result.blocked_reason


@pytest.mark.parametrize(
    "sql, repairable",
    [
        ("SELECT * FROM secrets", True),
        ("SELECT * FROM public.widget", True),
        ("SELEC id FRM widget", True),
        ("DELETE FROM widget", False),
        ("SELECT * FROM owner", False),
    ],
)
def test_only_mistakes_are_repairable(sql, repairable):
    assert guard(sql).repairable is repairable


@pytest.mark.parametrize(
    "sql",
    [
        # Statements sqlglot has no tree for come back as a Command, which is
        # not a SELECT whatever it would have done.
        "CALL drop_everything()",
        "EXPLAIN SELECT id FROM widget",
        "SHOW TABLES",
        "VACUUM widget",
        "EXECUTE IMMEDIATE 'DROP TABLE widget'",
        "LOCK TABLE widget",
        # And the ones it does parse.
        "DROP TABLE widget",
        "TRUNCATE TABLE widget",
        "CREATE TABLE copied AS SELECT * FROM widget",
        "ALTER TABLE widget ADD COLUMN c INT",
        "INSERT INTO widget SELECT * FROM widget",
        "MERGE INTO widget USING part ON widget.id = part.id WHEN MATCHED THEN DELETE",
        "COPY widget TO '/tmp/widget.csv'",
        "GRANT SELECT ON widget TO PUBLIC",
        "SET search_path TO other",
        "BEGIN",
        "COMMIT",
    ],
)
def test_anything_but_a_select_is_refused_and_not_retried(sql):
    result = guard(sql)
    assert result.blocked
    assert "only SELECT" in result.blocked_reason
    assert not result.repairable


@pytest.mark.parametrize("name", sorted(_BLOCKED_FUNCTIONS))
@pytest.mark.parametrize(
    "template",
    [
        "SELECT {f}()",
        "SELECT id FROM widget WHERE {f}() IS NULL",
        "WITH x AS (SELECT {f}() AS v) SELECT v FROM x",
    ],
)
def test_every_blocked_function_is_refused_wherever_it_appears(name, template):
    result = guard(template.format(f=name))
    assert result.blocked
    assert f"function {name} is not allowed" in result.blocked_reason
    assert not result.repairable


@pytest.mark.parametrize(
    "call, name",
    [
        # None of these is on the blocked list, and each used to run.
        ("CURRENT_SCHEMA", "current_schema"),
        ("CURRENT_ROLE()", "current_role"),
        ("VERSION()", "version"),
        ("CURRENT_SETTING('search_path')", "current_setting"),
        ("NEXTVAL('widget_id_seq')", "nextval"),
        ("PG_ADVISORY_LOCK(1)", "pg_advisory_lock"),
        ("QUERY_TO_XML('SELECT 1', true, true, '')", "query_to_xml"),
        ("AI_COMPLETE('some-model', 'hello')", "ai_complete"),
        ("SNOWFLAKE.CORTEX.COMPLETE('some-model', 'hello')", "complete"),
        ("a_function_someone_defined(id)", "a_function_someone_defined"),
        ("RANDOM()", "random"),
    ],
)
@pytest.mark.parametrize(
    "template",
    [
        "SELECT {f} FROM widget",
        "SELECT id FROM widget WHERE {f} IS NULL",
        "WITH x AS (SELECT {f} AS v FROM widget) SELECT v FROM x",
        "SELECT COUNT(*) FROM widget GROUP BY {f} ORDER BY 1",
    ],
)
def test_a_function_not_on_the_list_is_refused_and_named_as_written(call, name, template):
    result = guard(template.format(f=call))
    assert result.blocked
    assert f"function {name} is not one this tool runs" in result.blocked_reason
    # Unlike a blocked function: reaching for an unlisted one is a slip the
    # writer may correct once, with the name in front of it.
    assert result.repairable


def test_a_blocked_function_stays_a_boundary_beside_an_unlisted_one():
    result = guard("SELECT VERSION(), pg_sleep(1) FROM widget")
    assert "function pg_sleep is not allowed" in result.blocked_reason
    assert not result.repairable


def test_no_function_is_on_both_lists():
    assert not _ALLOWED_FUNCTIONS & _BLOCKED_FUNCTIONS


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT o.id, COUNT(*) AS n, COUNT(DISTINCT w.id), ROUND(AVG(w.id)::numeric, 2) "
        "FROM widget w JOIN owner o ON o.id = w.owner_id "
        "WHERE w.id > 0 AND (w.id < 9 OR NOT w.id = 5) GROUP BY o.id HAVING COUNT(*) > 1",
        "SELECT SUM(CASE WHEN id > 1 THEN 1 ELSE 0 END)::float / NULLIF(COUNT(*), 0), "
        "COUNT(*) FILTER (WHERE id > 1), COALESCE(MAX(id), 0), MIN(id) FROM widget",
        "SELECT DATE_TRUNC('month', built_at) AS m, TO_CHAR(built_at, 'YYYY-MM'), "
        "EXTRACT(DOW FROM built_at), EXTRACT(EPOCH FROM (shipped_at - built_at)) / 86400.0, "
        "built_at + INTERVAL '30 days', built_at::date FROM widget WHERE built_at >= CURRENT_DATE - 90",
        "SELECT id, ROW_NUMBER() OVER (ORDER BY id), RANK() OVER (PARTITION BY owner_id ORDER BY id), "
        "LAG(id) OVER (ORDER BY id), LEAD(id) OVER (ORDER BY id), "
        "SUM(id) OVER (ORDER BY id ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) FROM widget",
        "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY id), STDDEV(id), "
        "BOOL_OR(id > 1), STRING_AGG(id::text, ',') FROM widget",
        "SELECT LOWER(TRIM(name)), UPPER(name), LENGTH(name), SUBSTRING(name FROM 1 FOR 3), "
        "name || '-' || id, REPLACE(name, 'a', 'b'), SPLIT_PART(name, '-', 1) FROM widget "
        "WHERE name ILIKE 'w%' AND id IN (1, 2) AND id BETWEEN 1 AND 9",
        "SELECT GREATEST(id, 1), LEAST(id, 9), ABS(id), CEIL(id / 2.0), FLOOR(id / 2.0), "
        "POWER(id, 2), SQRT(id), LN(id), id % 2 FROM widget",
        "SELECT owner_id, COUNT(*) FROM widget GROUP BY ROLLUP (owner_id)",
        "SELECT id FROM widget w WHERE EXISTS (SELECT 1 FROM part p WHERE p.widget_id = w.id)",
        "SELECT id FROM widget WHERE id = ANY(ARRAY[1, 2])",
    ],
)
def test_what_an_analytics_query_is_made_of_is_on_the_list(sql):
    assert unlisted_functions(sql) == []
    assert not guard(sql).blocked


def test_unlisted_functions_names_each_once_in_order():
    sql = "SELECT VERSION(), RANDOM(), COUNT(*) FROM widget WHERE RANDOM() < 0.5 AND pg_sleep(1) IS NULL"
    assert unlisted_functions(sql) == ["version", "random", "pg_sleep"]


def test_root_personal_data_column_is_removed_with_a_warning():
    result = guard(
        "SELECT w.id, o.full_name, COUNT(*) AS n "
        "FROM widget w JOIN owner o ON o.id = w.owner_id GROUP BY w.id, o.full_name"
    )
    assert not result.blocked
    select_list = result.sql.split("FROM")[0]
    assert "full_name" not in select_list
    assert "o.full_name" in result.warnings[0]
    assert result.tables == {"widget", "owner"}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM owner WHERE email IS NOT NULL",
        "SELECT COUNT(*) FROM owner WHERE NOT email IS NULL",
        "SELECT COUNT(*) FROM owner o WHERE o.email IS NULL",
    ],
)
def test_personal_data_null_checks_are_allowed(sql):
    """Counting residents who have an email reads the column but returns none of it."""
    assert not guard(sql).blocked


@pytest.mark.parametrize(
    "sql",
    [
        # Is this resident in here, and what did they report?
        "SELECT w.id FROM widget w JOIN owner o ON o.id = w.owner_id WHERE o.email = 'a@b.com'",
        # A phone number, one prefix at a time.
        "SELECT COUNT(*) FROM owner WHERE full_name LIKE 'Ann%'",
        "SELECT id FROM owner ORDER BY email LIMIT 1",
        "SELECT owner_id FROM owner GROUP BY owner_id HAVING MAX(email) > 'm'",
        "SELECT w.id FROM widget w JOIN owner o ON o.email = w.contact",
        "SELECT id FROM widget WHERE owner_id IN (SELECT id FROM owner WHERE email LIKE '%@corp.com')",
    ],
)
def test_personal_data_cannot_be_compared_sorted_or_joined_on(sql):
    result = guard(sql)
    assert result.blocked
    assert "IS NULL or IS NOT NULL" in result.blocked_reason
    assert not result.repairable


REDACTED = {"part.notes"}


def guard_redacted(sql):
    return guard_select(sql, TABLES, SENSITIVE, redacted_columns=REDACTED)


class TestRedactedColumns:
    """Free text is searched, measured and counted, never returned."""

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT COUNT(*) FROM part WHERE LOWER(notes) LIKE '%crack%'",
            "SELECT SUM(CASE WHEN LOWER(p.notes) LIKE '%crack%' THEN 1 ELSE 0 END) AS cracked FROM part p",
            "WITH f AS (SELECT id, CASE WHEN notes LIKE '%crack%' THEN 1 ELSE 0 END AS flag FROM part) SELECT SUM(flag) FROM f",
            "SELECT AVG(LENGTH(notes)) FROM part",
            "SELECT COUNT(DISTINCT notes) FROM part",
            "SELECT id FROM part ORDER BY notes",
            "SELECT id FROM part WHERE notes = 'x'",
        ],
    )
    def test_searching_measuring_and_counting_are_allowed(self, sql):
        result = guard_redacted(sql)
        assert not result.blocked and result.warnings == []

    def test_the_value_itself_is_dropped_from_the_result_with_a_warning(self):
        result = guard_redacted("SELECT id, notes, LOWER(notes) AS n2 FROM part")
        assert not result.blocked
        assert "notes" not in result.sql.split("FROM")[0]
        assert "free text" in result.warnings[0]

    def test_a_function_that_returns_the_text_is_a_leak(self):
        result = guard_redacted("SELECT MAX(notes) FROM part")
        assert result.blocked and "every selected column" in result.blocked_reason

    def test_inside_a_subquery_it_is_refused(self):
        result = guard_redacted("SELECT n FROM (SELECT SUBSTR(notes, 1, 40) AS n FROM part) s")
        assert result.blocked and "free text" in result.blocked_reason

    def test_star_over_a_table_with_free_text_is_refused(self):
        assert guard_redacted("SELECT * FROM part").blocked
        assert not guard_redacted("SELECT * FROM widget").blocked


def test_star_over_tables_without_personal_data_is_allowed():
    assert not guard("SELECT * FROM widget").blocked


def test_cte_names_are_not_tables():
    result = guard("WITH recent AS (SELECT id FROM widget) SELECT COUNT(*) FROM recent")
    assert not result.blocked
    assert result.tables == {"widget"}


def test_row_cap_added_when_missing_or_too_large():
    assert "LIMIT 5001" in guard("SELECT id FROM widget").sql
    assert "LIMIT 5001" in guard("SELECT id FROM widget LIMIT 99999").sql


def test_small_limit_is_kept():
    assert "LIMIT 10" in guard("SELECT id FROM widget LIMIT 10").sql


class TestSnowflakeTranspile:
    """Each rewrite is pinned by the PostgreSQL-vs-Snowflake diff that needed it."""

    @staticmethod
    def to_snowflake(sql):
        result = guard_select(sql, TABLES, SENSITIVE, dialect="postgres", target_dialect="snowflake")
        assert not result.blocked
        return result.sql.replace("\n", " ")

    def test_numeric_cast_keeps_its_decimals(self):
        """Unscaled DECIMAL is NUMBER(38,0) on Snowflake: 0.682 became 1."""
        sql = self.to_snowflake("SELECT ROUND((1.0 * id / 3)::numeric, 3) AS r FROM widget")
        assert "DECIMAL(38, 12)" in sql

    def test_timestamp_difference_against_an_interval(self):
        sql = self.to_snowflake("SELECT id FROM widget WHERE shipped_at - built_at <= INTERVAL '30 days'")
        assert "DATEDIFF(second, built_at, shipped_at) <= 2592000" in sql
        sql = self.to_snowflake("SELECT id FROM widget WHERE INTERVAL '24 hours' > (shipped_at - built_at)")
        assert "86400 > DATEDIFF(second, built_at, shipped_at)" in sql

    def test_extract_epoch(self):
        sql = self.to_snowflake("SELECT AVG(EXTRACT(EPOCH FROM (shipped_at - built_at)) / 86400.0) FROM widget")
        assert "DATEDIFF(second, built_at, shipped_at)" in sql
        sql = self.to_snowflake("SELECT EXTRACT(EPOCH FROM built_at) FROM widget")
        assert "DATE_PART(EPOCH_SECOND, built_at)" in sql

    def test_timestamp_plus_interval_is_left_alone(self):
        """Snowflake adds an interval to a timestamp fine; no rewrite needed."""
        assert "+ INTERVAL '60 DAYS'" in self.to_snowflake("SELECT built_at + INTERVAL '60 days' FROM widget")

    def test_same_dialect_is_untouched(self):
        result = guard_select("SELECT ROUND(id::numeric, 3) FROM widget", TABLES, SENSITIVE)
        assert "DECIMAL(38, 12)" not in result.sql


def test_set_operation_is_a_select():
    result = guard("SELECT id FROM widget -- note\nUNION SELECT id FROM part")
    assert not result.blocked
    assert "note" not in result.sql
    assert "LIMIT 5001" in result.sql
