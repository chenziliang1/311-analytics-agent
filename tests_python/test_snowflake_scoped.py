# -*- coding: utf-8 -*-

"""
The scoped warehouse's setup (infra/snowflake/scoped.py and its admin SQL),
without a warehouse: what the files say, the statements the grant step sends
to a recording cursor, and what the verify step concludes from scripted
answers. That the warehouse then behaves as granted is `scoped.py verify`'s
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
    assert 'LOGIN_ROLE = "CITYPULSE_LOGIN"' in script and 'ANALYST_ROLE = "CITYPULSE_ANALYST"' in script


def test_the_admin_sql_gives_the_scoped_user_no_way_to_the_demo_role():
    sql = (SNOWFLAKE / "scoped.sql.template").read_text(encoding="utf-8")
    statements = [s.strip() for s in re.sub(r"--[^\n]*", "", sql).split(";") if s.strip()]
    granted = {m.group(1) for s in statements if (m := re.fullmatch(r"GRANT ROLE (\w+) TO USER CITYPULSE_SCOPED_SVC", s))}
    assert granted == {"CITYPULSE_LOGIN", "CITYPULSE_ANALYST", "CITYPULSE_TENANT_DEMO"}
    assert not any("CITYPULSE_RO" in s for s in statements)
    (user,) = [s for s in statements if s.startswith("CREATE USER")]
    assert "DEFAULT_ROLE = CITYPULSE_LOGIN" in user and "DEFAULT_SECONDARY_ROLES = ()" in user
    # The roles are created here and nothing on a table is granted: that is the loader's.
    assert not any(re.search(r"\bON (TABLE|ALL TABLES|SCHEMA|DATABASE)\b", s) for s in statements)


pytest.importorskip("pandas")
connector = pytest.importorskip("snowflake.connector")


@pytest.fixture(scope="module")
def scoped():
    sys.path.insert(0, str(SNOWFLAKE))
    spec = importlib.util.spec_from_file_location("citypulse_scoped", SNOWFLAKE / "scoped.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Cursor:
    """
    Answers the verify step's questions from ``sees`` (rows of any tenant
    table, per role) and refuses a role that was not granted.
    """

    def __init__(self, role, sees, granted=(), tables=("SERVICE_REQUESTS", "TENANTS")):
        self.role, self.sees, self.granted, self.tables = role, sees, set(granted), tables
        self.statements, self._rows = [], []

    def execute(self, sql):
        self.statements.append(" ".join(sql.split()))
        if sql.startswith("USE ROLE "):
            role = sql.removeprefix("USE ROLE ")
            if role not in self.granted:
                raise connector.errors.ProgrammingError(f"Role '{role}' does not exist or not authorized")
            self.role = role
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


def test_the_grant_step_gives_the_login_role_no_more_than_the_agent_does_without_a_user(scoped):
    cur = Cursor("CITYPULSE_LOADER", {})
    scoped.step_grant(Connection(cur))
    login = [s for s in cur.statements if s.endswith("TO ROLE CITYPULSE_LOGIN")]
    analyst = [s for s in cur.statements if s.endswith("TO ROLE CITYPULSE_ANALYST")]
    assert len(login) + len(analyst) == len(cur.statements)
    # The analysts' role reads the data and nothing in the audit schema.
    assert analyst == [
        "GRANT USAGE ON DATABASE CITYPULSE_311 TO ROLE CITYPULSE_ANALYST",
        "GRANT USAGE ON SCHEMA CITYPULSE_311.ANALYTICS TO ROLE CITYPULSE_ANALYST",
        "GRANT SELECT ON ALL TABLES IN SCHEMA CITYPULSE_311.ANALYTICS TO ROLE CITYPULSE_ANALYST",
    ]
    writes = [s for s in login if re.search(r"INSERT|UPDATE|DELETE|ALL PRIVILEGES|OWNERSHIP", s)]
    assert writes == [
        "GRANT SELECT, INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.QUERY_LOG TO ROLE CITYPULSE_LOGIN",
        "GRANT SELECT, INSERT ON TABLE CITYPULSE_311.CITYPULSE_AUDIT.FEEDBACK TO ROLE CITYPULSE_LOGIN",
    ]
    # What makes the login role see nothing is the policy, and this step leaves it alone.
    assert not any("POLICY" in s or "TENANT_ROLE_ACCESS" in s for s in cur.statements)


SEES = {"CITYPULSE_LOADER": 120, "CITYPULSE_LOGIN": 0, "CITYPULSE_ANALYST": 120, "CITYPULSE_TENANT_DEMO": 1}
GRANTED = ("CITYPULSE_LOGIN", "CITYPULSE_ANALYST", "CITYPULSE_TENANT_DEMO")


def verify(scoped, sees=SEES, granted=GRANTED, role="CITYPULSE_LOGIN", capsys=None):
    loader = Cursor("CITYPULSE_LOADER", SEES)
    return scoped.step_verify(Connection(loader), Connection(Cursor(role, sees, granted)))


def test_verify_passes_a_login_role_that_sees_nothing(scoped, capsys):
    assert verify(scoped) is True
    out = capsys.readouterr().out
    assert "FAIL" not in out and "CITYPULSE_SCOPED_SVC cannot take CITYPULSE_RO" in out


@pytest.mark.parametrize(
    "change, said",
    [
        (dict(sees={**SEES, "CITYPULSE_LOGIN": 120}), "CITYPULSE_LOGIN sees rows it should not"),
        (dict(sees={**SEES, "CITYPULSE_ANALYST": 1}), "CITYPULSE_ANALYST sees 1 of 120"),
        (dict(sees={**SEES, "CITYPULSE_TENANT_DEMO": 120}), "CITYPULSE_TENANT_DEMO sees 120 row"),
        (dict(granted=GRANTED + ("CITYPULSE_RO",), sees={**SEES, "CITYPULSE_RO": 120}), "was able to take CITYPULSE_RO"),
        (dict(role="CITYPULSE_ANALYST"), "connects as CITYPULSE_ANALYST"),
    ],
)
def test_verify_fails_on_each_way_the_setup_can_be_wrong(scoped, capsys, change, said):
    assert verify(scoped, **change) is False
    failed = [line for line in capsys.readouterr().out.splitlines() if "FAIL" in line]
    assert any(said in line for line in failed), failed
