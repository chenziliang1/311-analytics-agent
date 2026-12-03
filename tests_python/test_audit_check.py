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
# A role with no privilege on a table at all is told it may not exist.
NO_READ = "002003 (42S02): SQL compilation error:\nObject 'SHOP.CITYPULSE_AUDIT.{}' does not exist or not authorized."
NO_REWRITE = (
    "003001 (42501): SQL access control error:\n"
    "Insufficient privileges to operate on table '{}'. Your primary role SHOP_LOADER must have {} granted."
)


class Engine:
    """
    One role's session. ``errors`` maps a word in the statement to the message
    the warehouse answers it with; anything else is accepted.
    """

    def __init__(self, role, secondary="", errors=None, owns=()):
        self.role, self.secondary, self.errors, self.owns = role, secondary, errors or {}, owns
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
        for what in ("schema", "database"):
            if f"{what}_owner" in text:
                # As the catalog gives it: upper case, whatever the session's role was typed as.
                return types.SimpleNamespace(scalar=lambda: self.role if what in self.owns else "SHOP_SYSADMIN")
        return types.SimpleNamespace(scalar=lambda: "2026-01-02 03:04:05")


def no_reads():
    """The probe's SELECT, and not the newest-row read, which has no LIMIT."""
    return {f"FROM CITYPULSE_AUDIT.{table} LIMIT": NO_READ.format(table) for table in ("QUERY_LOG", "FEEDBACK")}


def reading_nothing(role="SHOP_RO", **errors):
    """The query role as `load.py --step secure` leaves it: it still writes, until the revoke."""
    return Engine(role, errors={**no_reads(), **errors})


def refusing_writes(role="SHOP_RO"):
    return reading_nothing(role, **{
        "INSERT INTO CITYPULSE_AUDIT.QUERY_LOG": REFUSED.format("QUERY_LOG"),
        "INSERT INTO CITYPULSE_AUDIT.FEEDBACK": REFUSED.format("FEEDBACK"),
    })


def loader(owner=False, owns=()):
    """
    The operator's connection: an owner rewrites rows whatever it was granted,
    a reader is refused. ``owns`` is what the tables are in, the schema or the
    database, where that is still the loader's.
    """
    refused = {
        f"{verb} CITYPULSE_AUDIT.{table}": NO_REWRITE.format(table, verb.split()[0])
        for verb in ("UPDATE", "DELETE FROM") for table in ("QUERY_LOG", "FEEDBACK")
    }
    return Engine("SHOP_LOADER", errors={} if owner else refused, owns=owns)


def writer(**kwargs):
    return Engine("SHOP_AUDIT_WRITER", **{"errors": {"FROM data.widget": NO_SUCH}, **kwargs})


def levels(report):
    return [line.level for line in report.lines]


def test_without_an_audit_role_the_query_role_writes_and_that_is_a_note():
    query = reading_nothing()
    report = check_audit_role(query, None, "data.widget")
    assert report.ok
    assert levels(report) == [PASS, NOTE, NOTE, PASS, PASS, NOTE]
    assert "SHOP_RO writes QUERY_LOG itself" in render(report)
    assert "The loader's key is not on this machine" in render(report)


def test_before_the_revoke_the_query_role_can_still_write_and_that_fails():
    report = check_audit_role(reading_nothing(), writer(), "data.widget")
    assert not report.ok
    text = render(report)
    assert "SHOP_RO can still INSERT into QUERY_LOG" in text and "SHOP_RO can still INSERT into FEEDBACK" in text
    assert "audit-revoke" in text and text.endswith("2 to fix.")


def test_after_the_revoke_everything_passes():
    report = check_audit_role(refusing_writes(), writer(), "data.widget")
    assert report.ok, render(report)
    assert levels(report) == [PASS] * 9 + [NOTE]
    text = render(report)
    assert "SHOP_RO is refused an INSERT into FEEDBACK" in text
    assert "SHOP_RO is refused a SELECT on QUERY_LOG" in text and "SHOP_RO is refused a SELECT on FEEDBACK" in text
    assert "SHOP_AUDIT_WRITER can INSERT into QUERY_LOG" in text
    assert "SHOP_AUDIT_WRITER is refused a SELECT on data.widget" in text
    # No loader key here, so nobody read the log: said, not skipped in silence.
    assert "what the loader may do to the audit tables was not tried" in text and "Newest" not in text


@pytest.mark.parametrize("audit", [None, "writer"])
def test_a_query_role_that_can_read_the_log_fails_whoever_writes_it(audit):
    """Every question every user asked, one SELECT away from the model's SQL: the guard was all that stopped it."""
    query = Engine("SHOP_RO", errors={"INSERT INTO CITYPULSE_AUDIT": REFUSED.format("T")}) if audit else Engine("SHOP_RO")
    report = check_audit_role(query, writer() if audit else None, "data.widget")
    assert not report.ok
    text = render(report)
    assert "SHOP_RO can read QUERY_LOG" in text and "SHOP_RO can read FEEDBACK" in text
    assert "load.py --step secure" in text and text.endswith("2 to fix.")


def test_a_read_that_broke_for_another_reason_is_not_a_refusal():
    query = refusing_writes()
    query.errors["FROM CITYPULSE_AUDIT.FEEDBACK LIMIT"] = "Statement reached its timeout and was canceled."
    report = check_audit_role(query, writer(), "data.widget")
    assert not report.ok
    assert "the SELECT on FEEDBACK failed, and not for privileges: Statement reached its timeout" in render(report)


class TestTheLoader:
    """It created the audit tables, so it owns them, until audit_owner.sql. An owner needs no grant to rewrite a row."""

    def test_a_loader_that_only_reads_passes(self):
        operator = loader()
        report = check_audit_role(refusing_writes(), writer(), "data.widget", operator_engine=operator)
        assert report.ok, render(report)
        assert levels(report) == [PASS] * 16 + [NOTE]
        text = render(report)
        assert "The operator connection runs as SHOP_LOADER, with no secondary roles" in text
        assert "SHOP_LOADER is refused an UPDATE on QUERY_LOG" in text
        assert "SHOP_LOADER is refused a DELETE on FEEDBACK" in text
        assert "The audit schema is SHOP_SYSADMIN's, not SHOP_LOADER's" in text
        assert "The database is SHOP_SYSADMIN's, not SHOP_LOADER's" in text
        # The one read of the log, and it is the loader's.
        assert "Newest QUERY_LOG row: 2026-01-02 03:04:05" in text
        assert text.endswith("The audit tables are as configured.")

    def test_a_loader_that_still_owns_them_fails_and_names_the_file(self):
        report = check_audit_role(refusing_writes(), writer(), "data.widget", operator_engine=loader(owner=True))
        assert not report.ok
        text = render(report)
        assert "SHOP_LOADER can UPDATE rows of QUERY_LOG: it still owns the table" in text
        assert "SHOP_LOADER can DELETE rows of FEEDBACK" in text
        assert "infra/snowflake/audit_owner.sql" in text and text.endswith("4 to fix.")

    def test_what_it_tries_can_touch_no_row_and_is_rolled_back(self):
        operator = loader(owner=True)
        check_audit_role(refusing_writes(), writer(), "data.widget", operator_engine=operator)
        rewrites = [text for text, _ in operator.statements if text.startswith(("UPDATE", "DELETE"))]
        assert len(rewrites) == 4 and all(text.endswith("WHERE FALSE") for text in rewrites)
        assert operator.rollbacks == 4

    @pytest.mark.parametrize("owns, said", [
        ("schema", "SHOP_LOADER owns the audit schema: it can drop the schema, or swap another schema into its place"),
        ("database", "SHOP_LOADER owns the database: it can drop the database"),
    ])
    def test_a_loader_that_owns_what_the_tables_are_in_fails_and_names_the_file(self, owns, said):
        """No row of the log is its to change, and the log itself still is: to drop, or to put another where it was."""
        report = check_audit_role(refusing_writes(), writer(), "data.widget", operator_engine=loader(owns=(owns,)))
        assert not report.ok
        text = render(report)
        assert said in text and "infra/snowflake/schema_owner.sql" in text and text.endswith("1 to fix.")
        # The four rewrites were refused all the same: this is the one thing left.
        assert "audit_owner.sql" not in text

    def test_who_owns_them_is_read_and_nothing_is_tried(self):
        """The statements that would show what an owner can do are the ones that would do it."""
        operator = loader(owns=("schema", "database"))
        check_audit_role(refusing_writes(), writer(), "data.widget", operator_engine=operator)
        asked = [text for text, _ in operator.statements if "_owner" in text]
        assert len(asked) == 2 and all(text.startswith("SELECT") for text in asked)
        assert not any(text.lstrip().upper().startswith(("DROP", "ALTER", "CREATE", "GRANT")) for text, _ in operator.statements)

    def test_an_owner_it_cannot_be_told_fails(self):
        operator = loader()
        operator.errors["schema_owner"] = "Statement reached its timeout and was canceled."
        report = check_audit_role(refusing_writes(), writer(), "data.widget", operator_engine=operator)
        assert not report.ok
        text = render(report)
        assert "SHOP_LOADER could not be told who owns the audit schema: Statement reached its timeout" in text
        # The other question is still asked.
        assert "The database is SHOP_SYSADMIN's" in text

    def test_a_loader_that_cannot_read_the_log_fails(self):
        operator = loader()
        operator.errors["MAX(asked_at)"] = NO_READ.format("QUERY_LOG")
        report = check_audit_role(refusing_writes(), writer(), "data.widget", operator_engine=operator)
        assert not report.ok
        assert "SHOP_LOADER cannot read QUERY_LOG, and nobody else does" in render(report)

    def test_a_rewrite_that_broke_for_another_reason_is_not_a_refusal(self):
        operator = loader()
        operator.errors["UPDATE CITYPULSE_AUDIT.FEEDBACK"] = "Statement reached its timeout and was canceled."
        report = check_audit_role(refusing_writes(), writer(), "data.widget", operator_engine=operator)
        assert not report.ok
        assert "the UPDATE on FEEDBACK failed, and not for privileges" in render(report)

    def test_secondary_roles_on_it_fail(self):
        operator = loader()
        operator.secondary = "SHOP_SYSADMIN"
        report = check_audit_role(refusing_writes(), writer(), "data.widget", operator_engine=operator)
        assert not report.ok and "The operator connection runs as SHOP_LOADER with secondary roles on" in render(report)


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
    query = reading_nothing(**{"INSERT INTO CITYPULSE_AUDIT": "Statement reached its timeout and was canceled."})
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
    # Two inserts and two reads on the query connection; two inserts and the read on the audit one.
    assert (query.rollbacks, audit.rollbacks) == (4, 3)
    inserts = [params for text, params in audit.statements if "INSERT" in text]
    assert [p["user_id"] for p in inserts] == [MARKER, MARKER]


def test_an_accepted_insert_leaves_no_row():
    from agent_app.audit_check import _probe_rows

    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool)
    with engine.begin() as conn:
        conn.exec_driver_sql("ATTACH DATABASE ':memory:' AS CITYPULSE_AUDIT")
        conn.exec_driver_sql(
            "CREATE TABLE CITYPULSE_AUDIT.QUERY_LOG (log_id, session_id, user_id, asked_at, "
            "nl_query, generated_sql, row_count, tool_name, status, latency_ms, query_role)"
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
    def configure(monkeypatch, query, audit=None, warehouse="snowflake", operator=None):
        config = types.SimpleNamespace(
            warehouse=warehouse, snowflake_schema="DATA",
            snowflake_audit_role="SHOP_AUDIT_WRITER" if audit else None,
        )
        monkeypatch.setattr("agent_app.one.api.one.config", config, raising=False)
        monkeypatch.setattr("agent_app.one.api.one.engine", query, raising=False)
        monkeypatch.setattr("agent_app.one.api.one.audit_engine", audit, raising=False)
        # Set here, or a machine that has the loader's key would connect with it.
        monkeypatch.setattr("agent_app.one.api.one.operator_engine", operator, raising=False)

    def test_split_and_revoked_exits_zero(self, monkeypatch, capsys):
        self.configure(monkeypatch, refusing_writes(), writer(errors={"service_requests": NO_SUCH}))
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_audit_role()
        assert exc.value.code == 0
        assert "The audit tables are as configured." in capsys.readouterr().out

    def test_not_yet_revoked_exits_one(self, monkeypatch):
        self.configure(monkeypatch, reading_nothing(), writer(errors={"service_requests": NO_SUCH}))
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_audit_role()
        assert exc.value.code == 1

    def test_a_loader_that_still_owns_the_tables_exits_one(self, monkeypatch, capsys):
        audit = writer(errors={"service_requests": NO_SUCH})
        self.configure(monkeypatch, refusing_writes(), audit, operator=loader(owner=True))
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_audit_role()
        assert exc.value.code == 1 and "audit_owner.sql" in capsys.readouterr().out

    def test_a_loader_that_still_owns_the_schema_exits_one(self, monkeypatch, capsys):
        audit = writer(errors={"service_requests": NO_SUCH})
        self.configure(monkeypatch, refusing_writes(), audit, operator=loader(owns=("schema",)))
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_audit_role()
        assert exc.value.code == 1 and "schema_owner.sql" in capsys.readouterr().out

    def test_feedback_without_the_loaders_key_says_so_and_reads_nothing(self, monkeypatch):
        """The query role holds no SELECT on the votes: reading as it would be a privilege error with no hint."""
        query = refusing_writes()
        self.configure(monkeypatch, query)
        with pytest.raises(SystemExit, match="read as the loader") as exc:
            cli.Cli().feedback()
        assert "SNOWFLAKE_LOADER_KEY_PATH" in str(exc.value) and query.statements == []

    def test_postgres_has_no_audit_tables_to_check(self, monkeypatch, capsys):
        query = Engine("SHOP_RO")
        self.configure(monkeypatch, query, warehouse="postgres")
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_audit_role()
        assert exc.value.code == 0 and query.statements == []
        assert "nothing to check" in capsys.readouterr().out
