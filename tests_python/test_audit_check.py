# -*- coding: utf-8 -*-

"""
Trying what each role may do to the audit tables. Fictional roles, and
scripted engines: SQLite has no privileges to refuse with.
"""

import json
import types

import pytest
import sqlalchemy as sa

from agent_app import cli
from agent_app.audit_check import FAIL, MARKER, NOTE, PASS, _attempt, check_audit_role, is_refusal, render

# As Snowflake words them: the code and the kind of error on the first line,
# the sentence that says which on the second.
REFUSED = (
    "003001 (42501): SQL access control error:\n"
    "Insufficient privileges to operate on table '{}'. Your primary role SHOP_RO must have INSERT granted."
)
NO_SUCH = (
    "002003 (02000): SQL compilation error:\n"
    "Schema 'SHOP.DATA' does not exist or not authorized. Your primary role SHOP_AUDIT_WRITER must have USAGE."
)


class Engine:
    """
    One role's session. ``errors`` maps a word in the statement to the message
    the warehouse answers it with; anything else is accepted.
    """

    def __init__(self, role, secondary="", errors=None):
        self.role, self.secondary, self.errors = role, secondary, errors or {}
        self.statements, self.rollbacks = [], 0

    def connect(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def rollback(self):
        self.rollbacks += 1

    def execute(self, statement, params=None):
        text = str(statement)
        self.statements.append((text, params))
        for word, message in self.errors.items():
            if word in text:
                raise RuntimeError(message)
        if "CURRENT_ROLE" in text:
            row = (self.role, json.dumps({"roles": self.secondary, "value": ""}))
            return types.SimpleNamespace(one=lambda: row)
        return types.SimpleNamespace(scalar=lambda: "2026-01-02 03:04:05")


def refusing_writes(role="SHOP_RO"):
    return Engine(role, errors={
        "INSERT INTO CITYPULSE_AUDIT.QUERY_LOG": REFUSED.format("QUERY_LOG"),
        "INSERT INTO CITYPULSE_AUDIT.FEEDBACK": REFUSED.format("FEEDBACK"),
    })


def writer(**kwargs):
    return Engine("SHOP_AUDIT_WRITER", **{"errors": {"FROM data.widget": NO_SUCH}, **kwargs})


def levels(report):
    return [line.level for line in report.lines]


def test_without_an_audit_role_the_query_role_writes_and_that_is_a_note():
    query = Engine("SHOP_RO")
    report = check_audit_role(query, None, "data.widget")
    assert report.ok
    assert levels(report) == [PASS, NOTE, NOTE, NOTE]
    assert "SHOP_RO writes QUERY_LOG itself" in render(report)


def test_before_the_revoke_the_query_role_can_still_write_and_that_fails():
    report = check_audit_role(Engine("SHOP_RO"), writer(), "data.widget")
    assert not report.ok
    text = render(report)
    assert "SHOP_RO can still INSERT into QUERY_LOG" in text and "SHOP_RO can still INSERT into FEEDBACK" in text
    assert "audit-revoke" in text and text.endswith("2 to fix.")


def test_after_the_revoke_everything_passes():
    report = check_audit_role(refusing_writes(), writer(), "data.widget")
    assert report.ok, render(report)
    assert levels(report) == [PASS, PASS, PASS, PASS, PASS, PASS, PASS, NOTE]
    text = render(report)
    assert "SHOP_RO is refused an INSERT into FEEDBACK" in text
    assert "SHOP_AUDIT_WRITER can INSERT into QUERY_LOG" in text
    assert "SHOP_AUDIT_WRITER is refused a SELECT on data.widget" in text
    assert "Newest QUERY_LOG row: 2026-01-02 03:04:05" in text


@pytest.mark.parametrize("which", ["query", "audit"])
def test_secondary_roles_on_either_connection_fail(which):
    query = refusing_writes()
    audit = writer()
    (query if which == "query" else audit).secondary = "SHOP_AUDIT_WRITER,SHOP_PLANT_NORTH"
    report = check_audit_role(query, audit, "data.widget")
    assert not report.ok
    assert "with secondary roles on (SHOP_AUDIT_WRITER,SHOP_PLANT_NORTH)" in render(report)


def test_a_writer_that_cannot_write_fails_with_the_warehouse_message():
    audit = writer(errors={"FROM data.widget": NO_SUCH, "CITYPULSE_AUDIT.FEEDBACK": REFUSED.format("FEEDBACK")})
    report = check_audit_role(refusing_writes(), audit, "data.widget")
    assert not report.ok
    # Both of its lines: the second is the one that says what was refused.
    assert (
        "SHOP_AUDIT_WRITER cannot INSERT into FEEDBACK: 003001 (42501): SQL access control error: "
        "Insufficient privileges to operate on table 'FEEDBACK'."
    ) in render(report)


def test_a_writer_that_can_read_the_data_fails():
    report = check_audit_role(refusing_writes(), Engine("SHOP_AUDIT_WRITER"), "data.widget")
    assert not report.ok
    assert "SHOP_AUDIT_WRITER can read data.widget" in render(report)


def test_an_insert_that_broke_for_another_reason_is_not_a_refusal():
    # A timeout must not read as "the role is refused": that would pass the
    # check on a role that still holds the privilege.
    query = Engine("SHOP_RO", errors={"INSERT INTO CITYPULSE_AUDIT": "Statement reached its timeout and was canceled."})
    report = check_audit_role(query, writer(), "data.widget")
    assert not report.ok
    assert "failed, and not for privileges: Statement reached its timeout" in render(report)
    assert is_refusal(REFUSED.format("QUERY_LOG")) and is_refusal(NO_SUCH)
    assert not is_refusal("Statement reached its timeout and was canceled.")


def test_refused_with_no_audit_role_means_nothing_writes_the_log():
    report = check_audit_role(refusing_writes(), None, "data.widget")
    assert not report.ok
    assert "nothing is writing it" in render(report)


def test_a_connection_that_cannot_be_asked_stops_there():
    query = Engine("SHOP_RO", errors={"CURRENT_ROLE": "JWT token is invalid."})
    report = check_audit_role(query, writer(), "data.widget")
    assert levels(report) == [FAIL]
    assert "could not be asked what it runs as: JWT token is invalid." in render(report)


def test_every_probe_is_rolled_back_and_marked():
    query, audit = refusing_writes(), writer()
    check_audit_role(query, audit, "data.widget")
    # Two inserts on the query connection; two and the read on the audit one.
    assert (query.rollbacks, audit.rollbacks) == (2, 3)
    inserts = [params for text, params in audit.statements if "INSERT" in text]
    assert [p["user_id"] for p in inserts] == [MARKER, MARKER]


def test_an_accepted_insert_leaves_no_row():
    from agent_app.audit_check import _probe_rows

    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool)
    with engine.begin() as conn:
        conn.exec_driver_sql("ATTACH DATABASE ':memory:' AS CITYPULSE_AUDIT")
        conn.exec_driver_sql(
            "CREATE TABLE CITYPULSE_AUDIT.QUERY_LOG (log_id, session_id, user_id, asked_at, "
            "nl_query, generated_sql, row_count, tool_name, status, latency_ms)"
        )
    statement, row = _probe_rows()["QUERY_LOG"]
    assert _attempt(engine, statement, row) is None
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM CITYPULSE_AUDIT.QUERY_LOG").scalar() == 0
    message = _attempt(engine, "SELECT 1 FROM missing_table")
    assert "no such table" in message and "missing_table" in message
    assert "[SQL:" not in message and "\n" not in message


class TestCommand:
    """The exit code is what a person or a task reads."""

    @staticmethod
    def configure(monkeypatch, query, audit=None, warehouse="snowflake"):
        config = types.SimpleNamespace(
            warehouse=warehouse, snowflake_schema="DATA",
            snowflake_audit_role="SHOP_AUDIT_WRITER" if audit else None,
        )
        monkeypatch.setattr("agent_app.one.api.one.config", config, raising=False)
        monkeypatch.setattr("agent_app.one.api.one.engine", query, raising=False)
        monkeypatch.setattr("agent_app.one.api.one.audit_engine", audit, raising=False)

    def test_split_and_revoked_exits_zero(self, monkeypatch, capsys):
        self.configure(monkeypatch, refusing_writes(), writer(errors={"service_requests": NO_SUCH}))
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_audit_role()
        assert exc.value.code == 0
        assert "The audit writes are as configured." in capsys.readouterr().out

    def test_not_yet_revoked_exits_one(self, monkeypatch):
        self.configure(monkeypatch, Engine("SHOP_RO"), writer(errors={"service_requests": NO_SUCH}))
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_audit_role()
        assert exc.value.code == 1

    def test_postgres_has_no_audit_tables_to_check(self, monkeypatch, capsys):
        query = Engine("SHOP_RO")
        self.configure(monkeypatch, query, warehouse="postgres")
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_audit_role()
        assert exc.value.code == 0 and query.statements == []
        assert "nothing to check" in capsys.readouterr().out
