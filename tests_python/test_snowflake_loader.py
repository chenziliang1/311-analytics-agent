# -*- coding: utf-8 -*-

"""
The grants the loader issues around the audit tables, against a cursor that
records them: which role ends up able to write, and to read, is decided here,
and no test account exists to ask.
"""

import importlib.util
import re
import sqlite3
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
    (scoped.py), which an account that is only the demo does not. ``owners``
    is who owns each audit table, for the ones audit_owner.sql has moved.
    """

    def __init__(
        self,
        writer_exists=True,
        error="Role 'CITYPULSE_AUDIT_WRITER' does not exist or not authorized.",
        login_exists=False,
        login_error="Role 'CITYPULSE_LOGIN' does not exist or not authorized.",
        owners=None,
    ):
        self.writer_exists, self.error, self.statements = writer_exists, error, []
        self.login_exists, self.login_error = login_exists, login_error
        self.owners = {"QUERY_LOG": "CITYPULSE_LOADER", "FEEDBACK": "CITYPULSE_LOADER", **(owners or {})}

    def execute(self, sql):
        from snowflake.connector.errors import ProgrammingError

        self.statements.append(" ".join(sql.split()))
        if not self.writer_exists and "TO ROLE CITYPULSE_AUDIT_WRITER" in sql:
            raise ProgrammingError(self.error)
        if not self.login_exists and sql.endswith("ROLE CITYPULSE_LOGIN"):
            raise ProgrammingError(self.login_error)
        return self

    def fetchall(self):
        return list(self.owners.items()) if "table_owner" in self.statements[-1] else []

    def matching(self, *words):
        return [s for s in self.statements if all(w in s for w in words)]

    def on_audit_tables(self):
        """Every GRANT and REVOKE on the query log or the feedback table."""
        return [s for s in self.statements if re.match(r"(GRANT|REVOKE) \w+ ON TABLE \S+\.(QUERY_LOG|FEEDBACK) ", s)]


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
    # Nothing but INSERT is revoked here: the reads are step secure's to take.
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
    # And who owns the tables, asked first, and one try at the login role this account does not have.
    assert len(cur.statements) == 4 and "table_owner" in cur.statements[0]
    scoped = Cursor(login_exists=True)
    load.step_audit_restore(connection(scoped))
    assert scoped.matching("CITYPULSE_LOGIN") == [
        "GRANT INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG TO ROLE CITYPULSE_LOGIN",
        "GRANT INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK TO ROLE CITYPULSE_LOGIN",
    ]


MOVED = {"QUERY_LOG": "SYSADMIN", "FEEDBACK": "SYSADMIN"}


class TestOnceTheTablesAreSomeoneElses:
    """
    After audit_owner.sql the grants are the owner's. A GRANT from the loader
    is refused; a REVOKE says it succeeded and takes nothing away, which is
    the one that matters: the step would report a revoke that never happened.
    """

    def test_revoke_runs_nothing_and_hands_over_the_statements(self):
        cur = Cursor(owners=MOVED, login_exists=True)
        with pytest.raises(SystemExit) as exc:
            load.step_audit_revoke(connection(cur))
        said = str(exc.value)
        assert "QUERY_LOG and FEEDBACK no longer belong to CITYPULSE_LOADER" in said and "Nothing was changed" in said
        assert "REVOKE INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK FROM ROLE CITYPULSE_RO;" in said
        assert "REVOKE INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG FROM ROLE CITYPULSE_LOGIN;" in said
        # The question, and nothing after it: not even the writer's grants.
        assert len(cur.statements) == 1 and cur.on_audit_tables() == []

    def test_restore_runs_nothing_and_hands_over_the_statements(self):
        cur = Cursor(owners=MOVED)
        with pytest.raises(SystemExit) as exc:
            load.step_audit_restore(connection(cur))
        assert "GRANT INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG TO ROLE CITYPULSE_RO;" in str(exc.value)
        assert len(cur.statements) == 1

    def test_one_table_moved_is_enough_to_stop(self):
        cur = Cursor(owners={"FEEDBACK": "SYSADMIN"})
        with pytest.raises(SystemExit, match="FEEDBACK no longer belongs to CITYPULSE_LOADER"):
            load.step_audit_revoke(connection(cur))
        assert cur.on_audit_tables() == []

    def test_a_table_not_created_yet_counts_as_the_loaders(self):
        cur = Cursor()
        cur.owners = {}
        assert load.loader_owned(cur) == ["QUERY_LOG", "FEEDBACK"]


class TestSecure:
    @staticmethod
    def secure(monkeypatch, writer_exists, **kwargs):
        cur = Cursor(writer_exists=writer_exists, **kwargs)
        # The policy half of the step asks the warehouse which tables to guard.
        monkeypatch.setattr(load, "tenant_tables", lambda cur: [], raising=False)
        load.step_secure(connection(cur))
        return cur

    def test_without_the_writer_role_the_query_role_writes_as_before(self, monkeypatch):
        cur = self.secure(monkeypatch, writer_exists=False)
        assert len(cur.matching("GRANT INSERT", "TO ROLE CITYPULSE_RO")) == 2
        assert cur.matching("GRANT SELECT ON TABLE", "CITYPULSE_AUDIT", "TO ROLE CITYPULSE_RO") == []

    def test_with_it_the_query_role_is_granted_no_insert_and_loses_none(self, monkeypatch):
        cur = self.secure(monkeypatch, writer_exists=True)
        assert cur.matching("INSERT", "TO ROLE CITYPULSE_RO") == []
        assert cur.matching("REVOKE INSERT") == []
        assert len(cur.matching("GRANT INSERT", "TO ROLE CITYPULSE_AUDIT_WRITER")) == 2

    def test_nobody_a_users_sql_runs_as_reads_the_audit_tables(self, monkeypatch):
        """Every question every user asked is in the log: only the guard stood between the model's SQL and it."""
        cur = self.secure(monkeypatch, writer_exists=True, login_exists=True)
        assert cur.matching("GRANT SELECT ON TABLE", "CITYPULSE_AUDIT") == [
            "GRANT SELECT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG TO ROLE CITYPULSE_LOADER",
            "GRANT SELECT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK TO ROLE CITYPULSE_LOADER",
        ]
        assert sorted(cur.matching("REVOKE")) == sorted(
            f"REVOKE SELECT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.{table} FROM ROLE {role}"
            for table in ("QUERY_LOG", "FEEDBACK") for role in ("CITYPULSE_RO", "CITYPULSE_LOGIN")
        )

    def test_an_account_without_the_login_role_is_not_an_error(self, monkeypatch):
        cur = self.secure(monkeypatch, writer_exists=True)
        assert len(cur.matching("REVOKE SELECT", "FROM ROLE CITYPULSE_RO")) == 2
        assert len(cur.matching("REVOKE SELECT", "FROM ROLE CITYPULSE_LOGIN")) == 1

    def test_the_query_log_is_created_once_and_kept(self, monkeypatch):
        cur = self.secure(monkeypatch, writer_exists=True)
        (created,) = cur.matching("CITYPULSE_AUDIT.QUERY_LOG (")
        assert created.startswith("CREATE TABLE IF NOT EXISTS CITYPULSE_AUDIT.QUERY_LOG (")
        assert "nl_query" in created and "generated_sql" in created and "query_role VARCHAR" in created
        assert cur.matching("CREATE OR REPLACE TABLE") == []
        # Before anything is granted on it.
        assert cur.statements.index(created) < cur.statements.index(cur.on_audit_tables()[0])

    def test_tables_another_role_owns_are_left_alone(self, monkeypatch, capsys):
        cur = self.secure(monkeypatch, writer_exists=True, login_exists=True, owners=MOVED)
        assert cur.on_audit_tables() == []
        assert "QUERY_LOG and FEEDBACK: owned by another role" in capsys.readouterr().out
        # The rest of the step still runs: the policy is rewritten.
        assert cur.matching("ROW ACCESS POLICY", "CURRENT_ROLE()")

    def test_with_one_moved_only_the_other_is_touched(self, monkeypatch):
        cur = self.secure(monkeypatch, writer_exists=False, owners={"QUERY_LOG": "SYSADMIN"})
        assert cur.on_audit_tables() and all(".FEEDBACK " in s for s in cur.on_audit_tables())

    def test_the_writer_is_never_given_a_read_or_a_place_in_the_policy(self, monkeypatch):
        cur = self.secure(monkeypatch, writer_exists=True)
        assert cur.matching("SELECT", "TO ROLE CITYPULSE_AUDIT_WRITER") == []
        assert cur.matching("ANALYTICS", "TO ROLE CITYPULSE_AUDIT_WRITER") == []
        policy = cur.matching("ROW ACCESS POLICY", "CURRENT_ROLE()")
        assert policy and all("CITYPULSE_AUDIT_WRITER" not in s for s in policy)


class TestReload:
    """`--step model` replaces every table it creates, and the query log is not one of them."""

    def test_the_model_step_leaves_the_audit_schema_alone(self):
        cur = Cursor()
        load.step_model(connection(cur), sqlite3.connect(":memory:"))
        replaced = cur.matching("CREATE OR REPLACE TABLE")
        assert len(replaced) > 5 and all(s.startswith("CREATE OR REPLACE TABLE ANALYTICS.") for s in replaced)
        assert cur.matching("CITYPULSE_AUDIT") == []

    def test_the_log_the_secure_step_creates_is_the_one_in_the_ddl(self):
        ddl = (SNOWFLAKE_DIR / "ddl.sql").read_text(encoding="utf-8")
        assert load.query_log_ddl().replace(" IF NOT EXISTS", "", 1) in ddl
        assert load.query_log_ddl().startswith("CREATE TABLE IF NOT EXISTS CITYPULSE_AUDIT.QUERY_LOG (")


class TestAuditOwner:
    """The admin's SQL that takes the two tables from the loader: static, run once in a worksheet."""

    @pytest.fixture
    def statements(self):
        sql = (SNOWFLAKE_DIR / "audit_owner.sql").read_text(encoding="utf-8")
        assert "{{" not in sql
        return [" ".join(s.split()) for s in re.sub(r"--[^\n]*", "", sql).split(";") if s.strip()]

    def test_both_tables_go_to_sysadmin_and_keep_their_grants(self, statements):
        for table in load.AUDIT_TABLES:
            name = f"{load.DATABASE}.CITYPULSE_AUDIT.{table}"
            assert f"GRANT OWNERSHIP ON TABLE {name} TO ROLE SYSADMIN COPY CURRENT GRANTS" in statements
            # Without COPY CURRENT GRANTS the writer's INSERT would go with the old owner.
            read = f"GRANT SELECT ON TABLE {name} TO ROLE {load.LOADER}"
            assert statements.index(read) < statements.index(
                f"GRANT OWNERSHIP ON TABLE {name} TO ROLE SYSADMIN COPY CURRENT GRANTS"
            )

    def test_it_grants_nothing_else(self, statements):
        grants = [s for s in statements if s.startswith("GRANT")]
        assert len(grants) == 4
        # Nothing a user's SQL runs as, and nothing to write with.
        assert not any(re.search(r"CITYPULSE_(RO|LOGIN|ANALYST|TENANT)|INSERT|UPDATE|DELETE|ALL ", s) for s in grants)


class TestSchemaOwner:
    """The admin's SQL that takes the audit schema and the database from the loader: static, run once."""

    SCHEMA = f"SCHEMA {load.DATABASE}.CITYPULSE_AUDIT"
    DATABASE = f"DATABASE {load.DATABASE}"

    @pytest.fixture
    def statements(self):
        sql = (SNOWFLAKE_DIR / "schema_owner.sql").read_text(encoding="utf-8")
        assert "{{" not in sql
        return [" ".join(s.split()) for s in re.sub(r"--[^\n]*", "", sql).split(";") if s.strip()]

    def test_both_go_to_sysadmin_and_keep_their_grants(self, statements):
        """Without COPY CURRENT GRANTS the agent's USAGE on both would go with the old owner."""
        given = [s for s in statements if s.startswith("GRANT OWNERSHIP")]
        assert given == [f"GRANT OWNERSHIP ON {on} TO ROLE SYSADMIN COPY CURRENT GRANTS" for on in (self.SCHEMA, self.DATABASE)]

    def test_the_loader_is_first_granted_what_the_steps_ask_for(self, statements):
        """
        What load.py and scoped.py run against the two once neither is the
        loader's: a GRANT of USAGE on each to another role, CREATE SCHEMA IF
        NOT EXISTS, CREATE TABLE IF NOT EXISTS in the audit schema.
        """
        kept = [
            f"GRANT USAGE ON {self.DATABASE} TO ROLE {load.LOADER} WITH GRANT OPTION",
            f"GRANT CREATE SCHEMA ON {self.DATABASE} TO ROLE {load.LOADER}",
            f"GRANT USAGE ON {self.SCHEMA} TO ROLE {load.LOADER} WITH GRANT OPTION",
            f"GRANT CREATE TABLE ON {self.SCHEMA} TO ROLE {load.LOADER}",
        ]
        first = min(i for i, s in enumerate(statements) if s.startswith("GRANT OWNERSHIP"))
        assert [s for s in statements[:first] if s.startswith("GRANT")] == kept

    def test_it_grants_nothing_else(self, statements):
        grants = [s for s in statements if s.startswith("GRANT")]
        assert len(grants) == 6
        # Nothing a user's SQL runs as, nothing on a table, and no way for the loader to take either back.
        assert not any(re.search(r"CITYPULSE_(RO|LOGIN|ANALYST|TENANT|AUDIT_WRITER)|ON TABLE|MANAGE|ALL ", s) for s in grants)
        assert not any("MANAGED ACCESS" in s for s in statements)

    def test_every_statement_the_steps_run_on_the_two_is_one_of_those_kinds(self):
        """A new kind of statement on the database or the audit schema needs a grant in the file first."""
        source = "".join((SNOWFLAKE_DIR / name).read_text(encoding="utf-8") for name in ("load.py", "scoped.py"))
        on_either = set(re.findall(r'"((?:GRANT|REVOKE|CREATE|ALTER|DROP)[A-Z ]*? (?:ON )?(?:DATABASE|SCHEMA)) ', source))
        # ON ALL TABLES IN SCHEMA is a grant on tables, and those are ANALYTICS's, which stays the loader's.
        on_either = {kind for kind in on_either if " IN SCHEMA" not in kind}
        assert on_either == {"CREATE SCHEMA", "GRANT USAGE ON DATABASE", "GRANT USAGE ON SCHEMA"}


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
