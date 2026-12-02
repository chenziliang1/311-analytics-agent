# -*- coding: utf-8 -*-

"""
The scoped warehouse's setup (infra/snowflake/scoped.py and its admin SQL),
without a warehouse: what the files say, the statements the grant step sends
to a recording cursor, and what the verify step concludes from scripted
answers on the two users' connections. That the warehouse then behaves as granted is `scoped.py verify`'s
to show, on Snowflake.
"""

import importlib.util
import re
import sys
from pathlib import Path

import pytest

SNOWFLAKE = Path(__file__).resolve().parents[1] / "infra" / "snowflake"


def policy_roles() -> set[str]:
    (listed,) = re.findall(r"CURRENT_ROLE\(\) IN \(([^)]*)\)", (SNOWFLAKE / "load.py").read_text(encoding="utf-8"))
    return {role.strip().strip("'") for role in listed.split(",")}


def test_the_policy_lets_the_analysts_role_through_and_not_the_login_role():
    """The whole design in one line of the loader: a role added to that list sees every tenant."""
    roles = policy_roles()
    assert "CITYPULSE_ANALYST" in roles and "CITYPULSE_LOGIN" not in roles
    script = (SNOWFLAKE / "scoped.py").read_text(encoding="utf-8")
    assert "LOGIN_ROLE = load.LOGIN_ROLE" in script and 'ANALYST_ROLE = "CITYPULSE_ANALYST"' in script
    assert 'LOGIN_ROLE = "CITYPULSE_LOGIN"' in (SNOWFLAKE / "load.py").read_text(encoding="utf-8")


def admin_statements() -> list[str]:
    sql = (SNOWFLAKE / "scoped.sql.template").read_text(encoding="utf-8")
    return [" ".join(s.split()) for s in re.sub(r"--[^\n]*", "", sql).split(";") if s.strip()]


def granted_to(user: str) -> set[str]:
    return {m.group(1) for s in admin_statements() if (m := re.fullmatch(rf"GRANT ROLE (\w+) TO USER {user}", s))}


def test_the_admin_sql_gives_the_scoped_user_no_way_to_every_tenant():
    statements = admin_statements()
    # Not the analysts' role, and not the demo's CITYPULSE_RO: nothing this user can
    # switch to sees more than one tenant.
    assert granted_to("CITYPULSE_SCOPED_SVC") == {"CITYPULSE_LOGIN", "CITYPULSE_TENANT_DEMO"}
    assert not any("CITYPULSE_RO" in s for s in statements)
    (user,) = [s for s in statements if s.startswith("CREATE USER IF NOT EXISTS CITYPULSE_SCOPED_SVC")]
    assert "DEFAULT_ROLE = CITYPULSE_LOGIN" in user and "DEFAULT_SECONDARY_ROLES = ()" in user
    # The roles are created here and nothing on a table is granted: that is the loader's.
    assert not any(re.search(r"\bON (TABLE|ALL TABLES|SCHEMA|DATABASE)\b", s) for s in statements)


def test_the_admin_sql_gives_the_analysts_role_to_a_user_of_its_own_and_takes_it_from_the_login_user():
    statements = admin_statements()
    assert granted_to("CITYPULSE_ANALYST_SVC") == {"CITYPULSE_ANALYST"}
    (user,) = [s for s in statements if s.startswith("CREATE USER IF NOT EXISTS CITYPULSE_ANALYST_SVC")]
    assert "TYPE = SERVICE" in user and "DEFAULT_ROLE = CITYPULSE_ANALYST" in user
    # Off, or every role the user is ever granted would count on every statement.
    assert "DEFAULT_SECONDARY_ROLES = ()" in user and "{{ANALYST_PUBLIC_KEY}}" in user
    # An account set up when the login user held the role: the revoke is what closes it there.
    revoke = "REVOKE ROLE CITYPULSE_ANALYST FROM USER CITYPULSE_SCOPED_SVC"
    assert revoke in statements
    assert statements.index(revoke) > statements.index("GRANT ROLE CITYPULSE_ANALYST TO USER CITYPULSE_ANALYST_SVC")
    # Two users, two keys.
    assert sum("{{SCOPED_PUBLIC_KEY}}" in s for s in statements) == 1


pytest.importorskip("pandas")
connector = pytest.importorskip("snowflake.connector")


@pytest.fixture(scope="module")
def scoped():
    sys.path.insert(0, str(SNOWFLAKE))
    spec = importlib.util.spec_from_file_location("citypulse_scoped", SNOWFLAKE / "scoped.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_admin_step_renders_both_keys_and_prints_neither(scoped, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(scoped.bootstrap, "KEY_DIR", tmp_path / "keys")
    monkeypatch.setattr(scoped.bootstrap, "REPO", tmp_path)
    scoped.step_admin()
    rendered = (tmp_path / "tmp" / "snowflake_scoped.sql").read_text(encoding="utf-8")
    assert "{{" not in rendered
    keys = re.findall(r"RSA_PUBLIC_KEY = '([^']+)'", rendered)
    assert len(keys) == 2 and keys[0] != keys[1]
    for name in ("scoped", "analyst"):
        assert (tmp_path / "keys" / f"{name}_rsa_key.p8").stat().st_mode & 0o777 == 0o600
    out = capsys.readouterr().out
    assert "analyst_rsa_key.p8" in out and "PRIVATE KEY" not in out and keys[0] not in out


INSERT_HOLDERS = ("CITYPULSE_LOGIN",)
READERS = ("CITYPULSE_LOADER",)


class Cursor:
    """
    Answers the verify step's questions from ``sees`` (rows of any tenant
    table, per role) and refuses a role that was not granted. ``holders`` are
    the roles SHOW GRANTS reports an INSERT on the audit tables for and
    ``readers`` a SELECT; ``writer_exists``, whether the account has the
    audit writer's role; ``owners``, who owns an audit table the loader no
    longer does.
    """

    description = [("created_on",), ("privilege",), ("granted_on",), ("name",), ("granted_to",), ("grantee_name",)]

    def __init__(
        self, role, sees, granted=(), tables=("SERVICE_REQUESTS", "TENANTS"), holders=INSERT_HOLDERS, writer_exists=False,
        readers=READERS, owners=None,
    ):
        self.role, self.sees, self.granted, self.tables = role, sees, set(granted), tables
        self.holders, self.writer_exists, self.readers, self.owners = holders, writer_exists, readers, owners or {}
        self.statements, self._rows = [], []

    def execute(self, sql):
        self.statements.append(" ".join(sql.split()))
        if sql.startswith("USE ROLE "):
            role = sql.removeprefix("USE ROLE ")
            if role not in self.granted:
                raise connector.errors.ProgrammingError(f"Role '{role}' does not exist or not authorized")
            self.role = role
        elif "TO ROLE CITYPULSE_AUDIT_WRITER" in sql and not self.writer_exists:
            raise connector.errors.ProgrammingError("Role 'CITYPULSE_AUDIT_WRITER' does not exist or not authorized.")
        elif sql.startswith("SHOW GRANTS ON TABLE"):
            self._rows = [("", "SELECT", "TABLE", "T", "ROLE", reader) for reader in self.readers]
            self._rows += [("", "INSERT", "TABLE", "T", "ROLE", holder) for holder in self.holders]
        elif "table_owner" in sql:
            self._rows = list(self.owners.items())
        elif "CURRENT_ROLE()" in sql:
            self._rows = [(self.role,)]
        elif "column_name = 'TENANT_ID'" in sql:
            self._rows = [(t,) for t in self.tables]
        elif "INFORMATION_SCHEMA.COLUMNS" in sql:
            self._rows = [(40,)]
        elif "COUNT(*) FROM ANALYTICS." in sql:
            self._rows = [(self.sees[self.role],)]
        else:
            self._rows = []
        return self

    def fetchall(self):
        return self._rows


class Connection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


ANALYST_READS = [
    "GRANT USAGE ON DATABASE CITYPULSE_311 TO ROLE CITYPULSE_ANALYST",
    "GRANT USAGE ON SCHEMA CITYPULSE_311.ANALYTICS TO ROLE CITYPULSE_ANALYST",
    "GRANT SELECT ON ALL TABLES IN SCHEMA CITYPULSE_311.ANALYTICS TO ROLE CITYPULSE_ANALYST",
]


def test_without_a_writer_role_the_login_role_writes_the_audit_tables_and_nothing_else(scoped):
    cur = Cursor("CITYPULSE_LOADER", {})
    scoped.step_grant(Connection(cur))
    login = [s for s in cur.statements if s.endswith("TO ROLE CITYPULSE_LOGIN")]
    analyst = [s for s in cur.statements if s.endswith("TO ROLE CITYPULSE_ANALYST")]
    # The two statements besides: who owns the audit tables was asked, and
    # the writer role was tried, and the account has none.
    assert len(login) + len(analyst) + 2 == len(cur.statements)
    # The analysts' role reads the data and nothing in the audit schema.
    assert analyst == ANALYST_READS
    writes = [s for s in login if re.search(r"INSERT|UPDATE|DELETE|ALL PRIVILEGES|OWNERSHIP", s)]
    assert writes == [
        "GRANT INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG TO ROLE CITYPULSE_LOGIN",
        "GRANT INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK TO ROLE CITYPULSE_LOGIN",
    ]
    # It reads the role table and the switches, and neither audit table.
    assert [s for s in login if s.startswith("GRANT SELECT ON TABLE")] == [
        "GRANT SELECT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.USER_ROLE_ACCESS TO ROLE CITYPULSE_LOGIN",
        "GRANT SELECT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.SWITCHES TO ROLE CITYPULSE_LOGIN",
    ]
    # What makes the login role see nothing is the policy, and this step leaves it alone.
    assert not any("POLICY" in s or "TENANT_ROLE_ACCESS" in s for s in cur.statements)


def test_with_a_writer_role_the_login_role_is_granted_no_write_at_all(scoped):
    """CITYPULSE_RO's rule (load.py, step secure): a role users' queries are opened as writes nothing it need not."""
    cur = Cursor("CITYPULSE_LOADER", {}, writer_exists=True)
    scoped.step_grant(Connection(cur))
    login = [s for s in cur.statements if s.endswith("TO ROLE CITYPULSE_LOGIN")]
    assert not [s for s in login if re.search(r"INSERT|UPDATE|DELETE|ALL PRIVILEGES|OWNERSHIP", s)]
    # Nor a read of them: `agent-app feedback` reads as the loader.
    assert not [s for s in login if "QUERY_LOG" in s or "FEEDBACK" in s]
    writer = [s for s in cur.statements if s.endswith("TO ROLE CITYPULSE_AUDIT_WRITER")]
    assert len([s for s in writer if s.startswith("GRANT INSERT ON TABLE")]) == 2
    # And nothing is taken away here: that is `load.py --step audit-revoke`, in its order.
    assert not any(s.startswith("REVOKE") for s in cur.statements)
    assert [s for s in cur.statements if s.endswith("TO ROLE CITYPULSE_ANALYST")] == ANALYST_READS


def test_audit_tables_another_role_owns_are_granted_nothing_here(scoped):
    """After audit_owner.sql a GRANT from the loader is refused, and the step would stop half done."""
    moved = {"QUERY_LOG": "SYSADMIN", "FEEDBACK": "SYSADMIN"}
    for writer_exists in (True, False):
        cur = Cursor("CITYPULSE_LOADER", {}, writer_exists=writer_exists, owners=moved)
        scoped.step_grant(Connection(cur))
        assert not [s for s in cur.statements if "QUERY_LOG" in s or "FEEDBACK" in s]
        assert [s for s in cur.statements if s.endswith("TO ROLE CITYPULSE_ANALYST")] == ANALYST_READS


SEES = {"CITYPULSE_LOADER": 120, "CITYPULSE_LOGIN": 0, "CITYPULSE_ANALYST": 120, "CITYPULSE_TENANT_DEMO": 1}
GRANTED = ("CITYPULSE_LOGIN", "CITYPULSE_TENANT_DEMO")


def verify(scoped, sees=SEES, granted=GRANTED, role="CITYPULSE_LOGIN", analyst_granted=(), analyst_role="CITYPULSE_ANALYST",
           holders=INSERT_HOLDERS, readers=READERS):
    loader = Cursor("CITYPULSE_LOADER", SEES, holders=holders, readers=readers)
    login = Cursor(role, sees, granted)
    analyst = Cursor(analyst_role, sees, analyst_granted)
    return scoped.step_verify(Connection(loader), Connection(login), Connection(analyst))


def test_verify_passes_two_users_that_cannot_reach_each_others_rows(scoped, capsys):
    assert verify(scoped) is True
    out = capsys.readouterr().out
    assert "FAIL" not in out
    for said in (
        "CITYPULSE_SCOPED_SVC cannot take CITYPULSE_ANALYST",
        "CITYPULSE_SCOPED_SVC cannot take CITYPULSE_RO",
        "CITYPULSE_ANALYST_SVC connects as CITYPULSE_ANALYST",
        "CITYPULSE_ANALYST sees 120 of 120 tenants",
        "CITYPULSE_ANALYST_SVC cannot take CITYPULSE_RO",
        "CITYPULSE_LOGIN writes the audit tables (the account has no CITYPULSE_AUDIT_WRITER role)",
        "no role a user's query runs as can read the audit tables",
    ):
        assert said in out, said


def test_verify_passes_a_writer_role_that_alone_writes_the_audit_tables(scoped, capsys):
    assert verify(scoped, holders=("CITYPULSE_AUDIT_WRITER",)) is True
    assert "CITYPULSE_AUDIT_WRITER writes the audit tables and CITYPULSE_LOGIN holds no INSERT" in capsys.readouterr().out


@pytest.mark.parametrize(
    "change, said",
    [
        (dict(sees={**SEES, "CITYPULSE_LOGIN": 120}), "CITYPULSE_LOGIN sees rows it should not"),
        (dict(sees={**SEES, "CITYPULSE_ANALYST": 1}), "CITYPULSE_ANALYST sees 1 of 120"),
        (dict(sees={**SEES, "CITYPULSE_TENANT_DEMO": 120}), "CITYPULSE_TENANT_DEMO sees 120 row"),
        (dict(granted=GRANTED + ("CITYPULSE_RO",), sees={**SEES, "CITYPULSE_RO": 120}),
         "CITYPULSE_SCOPED_SVC was able to take CITYPULSE_RO"),
        (dict(role="CITYPULSE_TENANT_DEMO"), "connects as CITYPULSE_TENANT_DEMO"),
        # The account as it was before the analysts had a user: the login user still holds the role.
        (dict(granted=GRANTED + ("CITYPULSE_ANALYST",)), "CITYPULSE_SCOPED_SVC was able to take CITYPULSE_ANALYST: REVOKE ROLE"),
        (dict(analyst_role="CITYPULSE_LOGIN"), "CITYPULSE_ANALYST_SVC connects as CITYPULSE_LOGIN"),
        (dict(analyst_granted=("CITYPULSE_RO",), sees={**SEES, "CITYPULSE_RO": 120}),
         "CITYPULSE_ANALYST_SVC was able to take CITYPULSE_RO"),
        (dict(holders=("CITYPULSE_AUDIT_WRITER", "CITYPULSE_LOGIN")), "CITYPULSE_LOGIN still holds INSERT"),
        (dict(holders=("CITYPULSE_LOGIN", "CITYPULSE_ANALYST")), "CITYPULSE_ANALYST holds INSERT on the audit tables"),
        (dict(holders=()), "nobody the agent connects as may write the audit tables"),
        # An account granted before the reads were taken away, and `load.py --step secure` not rerun.
        (dict(readers=READERS + ("CITYPULSE_LOGIN",)), "CITYPULSE_LOGIN can read the audit tables"),
        (dict(readers=("CITYPULSE_RO", "CITYPULSE_TENANT_DEMO")), "CITYPULSE_RO, CITYPULSE_TENANT_DEMO can read the audit tables"),
    ],
)
def test_verify_fails_on_each_way_the_setup_can_be_wrong(scoped, capsys, change, said):
    assert verify(scoped, **change) is False
    failed = [line for line in capsys.readouterr().out.splitlines() if "FAIL" in line]
    assert any(said in line for line in failed), failed
