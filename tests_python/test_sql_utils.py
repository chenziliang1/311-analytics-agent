# -*- coding: utf-8 -*-

"""
SQL execution tests.

Everything runs against in-memory SQLite. That is not a compromise: the module
is dialect-agnostic by design, and SQLite is the one dialect where the read-only
guarantee is *hardest* to hold (see :func:`~agent_app.sql_utils.new_sqlite_engine`),
so it is the honest place to test it.

Table names come from a made-up ``widget`` domain on purpose: a test written
against this dataset's real table names would silently become a lie the next
time the dataset is swapped.
"""

import sqlalchemy as sa

from agent_app.sql_utils import (
    new_sqlite_engine,
    format_result,
    ensure_valid_select_query,
    execute_sql_query,
    fetch_rows,
    role_statements,
)

import pytest


class TestFailure:
    """What a failed query is in a log anyone may read: what failed and the database's code."""

    def test_it_is_the_kind_and_the_code_and_never_the_sentence(self):
        from agent_app.sql_utils import QueryRows

        said = "090073 (22000): Warehouse 'SHOP_WH' cannot be resumed because resource monitor 'SHOP_CAP' has exceeded its quota."
        assert QueryRows([], [], False, error=said, unavailable=True, code="090073").failure == "warehouse unavailable, 090073"
        assert QueryRows([], [], False, error="cancelled", timed_out=True, code="000630").failure == "timed out, 000630"
        assert QueryRows([], [], False, error="no route to host", transient=True).failure == "connection failed"
        assert QueryRows([], [], False, error="Role 'SHOP_ADMIN' does not exist", code="002043").failure == "query failed, 002043"
        assert QueryRows(["n"], [[1]], False).failure is None

    def test_the_code_is_the_databases_own(self):
        from agent_app.sql_utils import _code

        class Orig:
            def __init__(self, **said):
                self.__dict__.update(said)

        assert _code("snowflake", Orig(errno=90073)) == "090073"
        assert _code("snowflake", Orig(errno=606)) == "000606"
        assert _code("postgresql", Orig(pgcode="57014", errno=90073)) == "57014"
        # Nothing that is not a code: a driver's own message there is the sentence again.
        assert _code("snowflake", Orig(errno=None)) is None
        assert _code("snowflake", None) is None
        assert _code("postgresql", Orig(pgcode="relation widget does not exist")) is None

    def test_a_query_sqlite_refuses_has_no_code(self, engine):
        result = fetch_rows(engine, "SELECT nope FROM widget", 10)
        assert "nope" in result.error and result.failure == "query failed"


class TestRunAsRole:
    def test_snowflake_switches_and_restores(self):
        assert role_statements("snowflake", "SHOP_PLANT_NORTH", "SHOP_RO") == (
            ["USE ROLE SHOP_PLANT_NORTH"], ["USE ROLE SHOP_RO"]
        )

    def test_snowflake_without_a_role_to_restore_has_nothing_to_run_after(self):
        """The connection is discarded instead (fetch_rows)."""
        assert role_statements("snowflake", "SHOP_PLANT_NORTH", None) == (["USE ROLE SHOP_PLANT_NORTH"], [])

    def test_postgres_scopes_the_transaction(self):
        assert role_statements("postgresql", "shop_plant_north", "shop_ro") == (["SET LOCAL ROLE shop_plant_north"], [])

    def test_a_warehouse_without_roles_cannot_run_scoped(self):
        with pytest.raises(ValueError, match="no roles"):
            role_statements("sqlite", "SHOP_PLANT_NORTH", None)

    @pytest.mark.parametrize("role", ["A B", "SHOP_RO; DROP TABLE widget", ""])
    def test_a_role_that_is_not_an_identifier_is_refused(self, role):
        with pytest.raises(ValueError):
            role_statements("snowflake", role, "SHOP_RO")

    def test_fetch_rows_fails_closed_where_it_cannot_switch(self, engine):
        """SQLite has no roles: a scoped query must not run unscoped."""
        result = fetch_rows(engine, "SELECT COUNT(*) FROM widget", 10, role="SHOP_PLANT_NORTH")
        assert result.rows == [] and "no roles" in result.error
        assert fetch_rows(engine, "SELECT COUNT(*) FROM widget", 10).rows == [[2]]

    def test_a_snowflake_connection_that_cannot_be_restored_is_discarded(self, monkeypatch):
        """Pooled on a tenant's role, it would scope the next query wrongly."""
        from agent_app import sql_utils

        class FakeConn:
            def __init__(self):
                self.ran, self.invalidated = [], False

            def exec_driver_sql(self, statement):
                self.ran.append(statement)
                if statement.startswith("USE ROLE SHOP_RO"):
                    raise RuntimeError("session gone")

            def invalidate(self):
                self.invalidated = True

        conn = FakeConn()
        sql_utils._restore_role(conn, ["USE ROLE SHOP_RO"])
        assert conn.invalidated
        conn = FakeConn()
        sql_utils._restore_role(conn, [])
        assert conn.invalidated
        conn = FakeConn()
        sql_utils._restore_role(conn, ["USE ROLE SHOP_OTHER"])
        assert conn.ran == ["USE ROLE SHOP_OTHER"] and not conn.invalidated


@pytest.fixture
def engine() -> sa.Engine:
    """A seeded in-memory database, opened the way the app opens SQLite."""
    eng = new_sqlite_engine(":memory:")
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE widget (id INTEGER PRIMARY KEY, sku TEXT, price REAL)"
        )
        conn.exec_driver_sql(
            "INSERT INTO widget VALUES (1, 'w-001', 9.5), (2, 'w-002', 12.25)"
        )
    return eng


class TestEnsureValidSelectQuery:
    def test_select_and_with_are_accepted(self):
        ensure_valid_select_query("SELECT 1")
        ensure_valid_select_query("  select 1  ")
        ensure_valid_select_query("WITH t AS (SELECT 1) SELECT * FROM t")

    def test_a_write_is_rejected(self):
        with pytest.raises(ValueError, match="read-only"):
            ensure_valid_select_query("UPDATE widget SET sku = 'x'")

    def test_no_keyword_denylist(self):
        """A legal SELECT that merely mentions a write keyword must pass."""
        ensure_valid_select_query("SELECT * FROM widget WHERE sku = 'do not delete'")

    def test_selectfoo_is_not_select(self):
        """The \\b anchor is what stops a prefix match from slipping through."""
        with pytest.raises(ValueError):
            ensure_valid_select_query("SELECTX 1")


class TestFormatResult:
    def test_empty_result(self, engine):
        with engine.connect() as conn:
            result = conn.execute(sa.text("SELECT * FROM widget WHERE id = 99"))
            assert format_result(result) == "No result"

    def test_markdown_table_with_header(self, engine):
        with engine.connect() as conn:
            result = conn.execute(sa.text("SELECT id, sku FROM widget ORDER BY id"))
            text = format_result(result)
        lines = text.splitlines()
        assert lines[0].startswith("|") and "id" in lines[0] and "sku" in lines[0]
        assert "w-001" in text and "w-002" in text

    def test_floats_are_fixed_width(self, engine):
        """floatfmt keeps a column of money from turning into ragged repr noise."""
        with engine.connect() as conn:
            result = conn.execute(sa.text("SELECT price FROM widget ORDER BY id"))
            text = format_result(result)
        assert "9.5000" in text and "12.2500" in text


class TestExecuteSqlQuery:
    def test_select_returns_a_markdown_table(self, engine):
        text = execute_sql_query(engine, "SELECT sku FROM widget ORDER BY id")
        assert "w-001" in text and "|" in text

    def test_empty_result(self, engine):
        assert execute_sql_query(engine, "SELECT 1 WHERE 0") == "No result"

    def test_cte_is_allowed(self, engine):
        text = execute_sql_query(
            engine, "WITH t AS (SELECT sku FROM widget) SELECT * FROM t"
        )
        assert "w-001" in text

    def test_a_write_comes_back_as_text_not_an_exception(self, engine):
        """The caller is an LLM: a sentence it can act on beats a traceback."""
        text = execute_sql_query(engine, "DELETE FROM widget")
        assert text.startswith("Error: ")
        assert "read-only" in text

    def test_broken_sql_comes_back_as_text(self, engine):
        text = execute_sql_query(engine, "SELECT * FROM no_such_table")
        assert text.startswith("Error executing query: ")
        assert "no_such_table" in text

    def test_error_message_omits_the_docs_url(self, engine):
        """``_message()`` instead of ``str(e)``: no SQL, no params, no URL."""
        text = execute_sql_query(engine, "SELECT * FROM no_such_table")
        assert "sqlalche.me" not in text
        assert "[SQL:" not in text

    def test_a_write_smuggled_behind_a_cte_is_rolled_back(self, engine):
        """
        The guarantee this module exists for.

        SQLite accepts ``WITH ... DELETE``, so this passes the string check and
        really executes. It must still leave the table untouched, because the
        transaction is never committed.
        """
        text = execute_sql_query(
            engine, "WITH t AS (SELECT 1) DELETE FROM widget WHERE id = 1"
        )
        assert not text.startswith("Error: ")

        with engine.connect() as conn:
            remaining = conn.execute(sa.text("SELECT COUNT(*) FROM widget")).scalar()
        assert remaining == 2


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.sql_utils",
        preview=False,
    )
