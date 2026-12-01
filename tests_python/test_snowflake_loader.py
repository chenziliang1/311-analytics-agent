# -*- coding: utf-8 -*-

"""
The grants the loader issues around the audit tables, against a cursor that
records them: which role ends up able to write is decided here, and no test
account exists to ask.
"""

import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("pandas")
pytest.importorskip("snowflake.connector")

SNOWFLAKE_DIR = Path(__file__).resolve().parents[1] / "infra" / "snowflake"


def load_script(name):
    spec = importlib.util.spec_from_file_location(f"citypulse_{name}", SNOWFLAKE_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


load = load_script("load")


class Cursor:
    """
    Records every statement. ``writer_exists`` is whether the account has the
    role; ``login_exists``, whether it has a scoped warehouse's login role
    (scoped.py), which an account that is only the demo does not.
    """

    def __init__(
        self,
        writer_exists=True,
        error="Role 'CITYPULSE_AUDIT_WRITER' does not exist or not authorized.",
        login_exists=False,
        login_error="Role 'CITYPULSE_LOGIN' does not exist or not authorized.",
    ):
        self.writer_exists, self.error, self.statements = writer_exists, error, []
        self.login_exists, self.login_error = login_exists, login_error

    def execute(self, sql):
        from snowflake.connector.errors import ProgrammingError

        self.statements.append(" ".join(sql.split()))
        if not self.writer_exists and "TO ROLE CITYPULSE_AUDIT_WRITER" in sql:
            raise ProgrammingError(self.error)
        if not self.login_exists and sql.endswith("ROLE CITYPULSE_LOGIN"):
            raise ProgrammingError(self.login_error)
        return self

    def fetchall(self):
        return []

    def matching(self, *words):
        return [s for s in self.statements if all(w in s for w in words)]


def connection(cursor):
    import types

    return types.SimpleNamespace(cursor=lambda: cursor)


def test_the_writer_gets_two_inserts_and_nothing_to_read():
    cur = Cursor()
    assert load.grant_audit_writer(cur) is True
    assert cur.statements == [
        "GRANT USAGE ON DATABASE CITYPULSE_311 TO ROLE CITYPULSE_AUDIT_WRITER",
        "GRANT USAGE ON SCHEMA CITYPULSE_311.CITYPULSE_AUDIT TO ROLE CITYPULSE_AUDIT_WRITER",
        "GRANT INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG TO ROLE CITYPULSE_AUDIT_WRITER",
        "GRANT INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK TO ROLE CITYPULSE_AUDIT_WRITER",
    ]


def test_an_account_without_the_role_is_not_an_error_but_anything_else_is():
    from snowflake.connector.errors import ProgrammingError

    assert load.grant_audit_writer(Cursor(writer_exists=False)) is False
    with pytest.raises(ProgrammingError):
        load.grant_audit_writer(Cursor(writer_exists=False, error="Insufficient privileges to operate on database"))


def test_revoke_takes_both_inserts_from_the_query_role():
    cur = Cursor()
    load.step_audit_revoke(connection(cur))
    assert cur.matching("REVOKE", "CITYPULSE_RO") == [
        "REVOKE INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG FROM ROLE CITYPULSE_RO",
        "REVOKE INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK FROM ROLE CITYPULSE_RO",
    ]
    # No scoped login role in this account: tried once, and not an error.
    assert len(cur.matching("REVOKE", "CITYPULSE_LOGIN")) == 1
    # The writer holds its grants before anything is taken from the query role.
    first_revoke = cur.statements.index(cur.matching("REVOKE")[0])
    assert len(cur.matching("GRANT INSERT", "CITYPULSE_AUDIT_WRITER")) == 2
    assert all(cur.statements.index(s) < first_revoke for s in cur.matching("CITYPULSE_AUDIT_WRITER"))


def test_revoke_is_refused_while_nobody_else_could_write():
    cur = Cursor(writer_exists=False)
    with pytest.raises(SystemExit, match="Nothing was revoked"):
        load.step_audit_revoke(connection(cur))
    assert cur.matching("REVOKE") == []


def test_revoke_takes_them_from_a_scoped_warehouses_login_role_too(capsys):
    """The other role users' queries are opened as: left holding INSERT, the split would be the demo's alone."""
    cur = Cursor(login_exists=True)
    load.step_audit_revoke(connection(cur))
    assert cur.matching("REVOKE", "CITYPULSE_LOGIN") == [
        "REVOKE INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG FROM ROLE CITYPULSE_LOGIN",
        "REVOKE INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK FROM ROLE CITYPULSE_LOGIN",
    ]
    assert "CITYPULSE_RO and CITYPULSE_LOGIN no longer hold INSERT" in capsys.readouterr().out
    # Only the SELECT it reads the log with is left alone: nothing but INSERT is revoked.
    assert all(s.startswith("REVOKE INSERT ON TABLE") for s in cur.matching("REVOKE"))


def test_a_login_role_that_cannot_be_revoked_for_another_reason_is_an_error():
    from snowflake.connector.errors import ProgrammingError

    with pytest.raises(ProgrammingError):
        load.step_audit_revoke(connection(Cursor(login_error="Insufficient privileges to operate on table")))


def test_restore_is_the_two_grants_back():
    cur = Cursor()
    load.step_audit_restore(connection(cur))
    assert cur.matching("CITYPULSE_RO") == [
        "GRANT INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG TO ROLE CITYPULSE_RO",
        "GRANT INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK TO ROLE CITYPULSE_RO",
    ]
    assert len(cur.statements) == 3  # and one try at the login role this account does not have
    scoped = Cursor(login_exists=True)
    load.step_audit_restore(connection(scoped))
    assert scoped.matching("CITYPULSE_LOGIN") == [
        "GRANT INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG TO ROLE CITYPULSE_LOGIN",
        "GRANT INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK TO ROLE CITYPULSE_LOGIN",
    ]


class TestSecure:
    @staticmethod
    def secure(monkeypatch, writer_exists):
        cur = Cursor(writer_exists=writer_exists)
        # The policy half of the step asks the warehouse which tables to guard.
        monkeypatch.setattr(load, "tenant_tables", lambda cur: [], raising=False)
        load.step_secure(connection(cur))
        return cur

    def test_without_the_writer_role_the_query_role_writes_as_before(self, monkeypatch):
        cur = self.secure(monkeypatch, writer_exists=False)
        assert len(cur.matching("GRANT INSERT", "TO ROLE CITYPULSE_RO")) == 2
        assert len(cur.matching("GRANT SELECT ON TABLE", "CITYPULSE_AUDIT", "TO ROLE CITYPULSE_RO")) == 2

    def test_with_it_the_query_role_is_granted_no_insert_and_loses_none(self, monkeypatch):
        cur = self.secure(monkeypatch, writer_exists=True)
        assert cur.matching("INSERT", "TO ROLE CITYPULSE_RO") == []
        assert cur.matching("REVOKE") == []
        assert len(cur.matching("GRANT INSERT", "TO ROLE CITYPULSE_AUDIT_WRITER")) == 2
        # It still reads both: `agent-app feedback` drafts from them.
        assert len(cur.matching("GRANT SELECT ON TABLE", "CITYPULSE_AUDIT", "TO ROLE CITYPULSE_RO")) == 2

    def test_the_writer_is_never_given_a_read_or_a_place_in_the_policy(self, monkeypatch):
        cur = self.secure(monkeypatch, writer_exists=True)
        assert cur.matching("SELECT", "TO ROLE CITYPULSE_AUDIT_WRITER") == []
        assert cur.matching("ANALYTICS", "TO ROLE CITYPULSE_AUDIT_WRITER") == []
        policy = cur.matching("ROW ACCESS POLICY", "CURRENT_ROLE()")
        assert policy and all("CITYPULSE_AUDIT_WRITER" not in s for s in policy)


class TestBootstrap:
    """Both admin files render, with a key for the audit user and nothing left to fill in."""

    @pytest.fixture
    def rendered(self, tmp_path, monkeypatch):
        bootstrap = load_script("bootstrap")
        monkeypatch.setattr(bootstrap, "KEY_DIR", tmp_path / "keys")
        monkeypatch.setattr(bootstrap, "REPO", tmp_path)
        bootstrap.main()
        assert (tmp_path / "keys" / "audit_rsa_key.p8").stat().st_mode & 0o777 == 0o600
        return {p.name: p.read_text() for p in (tmp_path / "tmp").iterdir()}

    def test_nothing_is_left_to_fill_in(self, rendered):
        assert sorted(rendered) == ["snowflake_audit_writer.sql", "snowflake_bootstrap.sql"]
        assert all("{{" not in sql for sql in rendered.values())

    @pytest.mark.parametrize("name", ["snowflake_audit_writer.sql", "snowflake_bootstrap.sql"])
    def test_the_writer_is_a_user_of_its_own_and_secondary_roles_are_off(self, rendered, name):
        statements = [line for line in rendered[name].splitlines() if not line.lstrip().startswith("--")]
        sql = " ".join(" ".join(statements).split())
        assert "CREATE ROLE IF NOT EXISTS CITYPULSE_AUDIT_WRITER" in sql
        assert "GRANT ROLE CITYPULSE_AUDIT_WRITER TO USER CITYPULSE_AUDIT_SVC" in sql
        # The query user never holds the writer role: that is the split.
        assert "CITYPULSE_AUDIT_WRITER TO USER CITYPULSE_RO_SVC" not in sql
        # Once for each of the two users the agent connects as.
        assert sql.count("DEFAULT_SECONDARY_ROLES = ()") == 2
