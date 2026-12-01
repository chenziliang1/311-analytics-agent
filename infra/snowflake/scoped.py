# -*- coding: utf-8 -*-

"""
A warehouse that serves customers: the agent logs in as a role that sees no
tenant.

    .venv/bin/python infra/snowflake/scoped.py admin    # key pair + the admin SQL
    .venv/bin/python infra/snowflake/load.py --step secure
    .venv/bin/python infra/snowflake/scoped.py grant
    .venv/bin/python infra/snowflake/scoped.py verify

The demo's agent connects as CITYPULSE_RO, and the row access policy shows
that role every tenant. Tenant scope is then the agent's to get right: it
switches to a customer's role before their query, and a deployment that does
not (its map was lost, or it says TENANT_SCOPE=off) reads everything. Here
the connection's own role, CITYPULSE_LOGIN, is in no list and mapped to no
tenant, and the role that sees every tenant, CITYPULSE_ANALYST, is one the
agent switches to for a named internal analyst's query and for nothing else.
A query nobody switched a role for returns no rows.

    admin   Generates the key pair of CITYPULSE_SCOPED_SVC and renders
            scoped.sql.template into tmp/: the two roles and the user, for an
            ACCOUNTADMIN to run in a worksheet.
    grant   As the loader: both roles get SELECT on ANALYTICS; the login role
            also gets what the agent does with no user at all (the audit
            tables, the role table, the switches). The policy is not changed
            here: `load.py --step secure` rewrites it, and its list names
            CITYPULSE_ANALYST and not CITYPULSE_LOGIN.
    verify  Connects as CITYPULSE_SCOPED_SVC and counts: no row of any table
            with a tenant_id as the login role, every tenant as the analysts'
            role, one as the demo role, and no way to CITYPULSE_RO.

Nothing here touches CITYPULSE_RO or its user: the demo keeps working as it
did. The agent's side is SNOWFLAKE_USER, SNOWFLAKE_ROLE=CITYPULSE_LOGIN and
TENANT_INTERNAL_ROLE=CITYPULSE_ANALYST (.env.defaults).
"""

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import bootstrap  # noqa: E402
import load  # noqa: E402

#: What the agent connects as. In no list of the row access policy.
LOGIN_ROLE = "CITYPULSE_LOGIN"
#: What an internal analyst's query runs as. In the policy's list.
ANALYST_ROLE = "CITYPULSE_ANALYST"
USER, KEY = "CITYPULSE_SCOPED_SVC", "scoped"
AUDIT = f"{load.DATABASE}.CITYPULSE_AUDIT"


def step_admin() -> None:
    sql = (HERE / "scoped.sql.template").read_text(encoding="utf-8")
    sql = sql.replace("{{SCOPED_PUBLIC_KEY}}", bootstrap.ensure_key(KEY))
    out = bootstrap.REPO / "tmp" / "snowflake_scoped.sql"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(sql, encoding="utf-8")
    print(f"Private key: {bootstrap.private_key_path(KEY)} (mode 600, not printed)")
    print(f"Admin SQL:   {out}")


def step_grant(conn) -> None:
    cur = conn.cursor()
    for role in (LOGIN_ROLE, ANALYST_ROLE):
        load.run(cur, f"GRANT USAGE ON DATABASE {load.DATABASE} TO ROLE {role}")
        load.run(cur, f"GRANT USAGE ON SCHEMA {load.DATABASE}.ANALYTICS TO ROLE {role}")
        # The login role too: the agent reads the table definitions as it,
        # and a role sees those only for tables it holds a privilege on. What
        # the grant lets it read is the policy's to decide, which is nothing
        # in a table with a tenant_id; the shared lookups it reads in full,
        # as every tenant's role does.
        load.run(cur, f"GRANT SELECT ON ALL TABLES IN SCHEMA {load.DATABASE}.ANALYTICS TO ROLE {role}")
    # What the agent does with no user: write the audit log and feedback,
    # read the login -> role table and the operator's switches.
    load.run(cur, f"GRANT USAGE ON SCHEMA {AUDIT} TO ROLE {LOGIN_ROLE}")
    for table in ("QUERY_LOG", "FEEDBACK"):
        load.run(cur, f"GRANT SELECT, INSERT ON TABLE {AUDIT}.{table} TO ROLE {LOGIN_ROLE}")
    for table in (load.USER_ROLE_TABLE, load.SWITCH_TABLE):
        load.run(cur, f"GRANT SELECT ON TABLE {table} TO ROLE {LOGIN_ROLE}")
    load.log(f"grants: {LOGIN_ROLE} = SELECT on ANALYTICS (no tenant's rows), the audit tables, the role "
             f"table and the switches; {ANALYST_ROLE} = SELECT on ANALYTICS")


def tenant_tables(cur) -> list[str]:
    return [t for (t,) in load.run(cur, f"""
        SELECT table_name FROM {load.DATABASE}.INFORMATION_SCHEMA.COLUMNS
        WHERE table_schema = 'ANALYTICS' AND column_name = 'TENANT_ID' ORDER BY table_name""")]


def step_verify(conn, scoped) -> bool:
    """
    :param conn: The loader's connection: what there is to see.
    :param scoped: CITYPULSE_SCOPED_SVC's, as the agent would open it.
    """
    import snowflake.connector

    ok = True

    def check(passed: bool, msg: str) -> None:
        nonlocal ok
        ok &= passed
        load.log(f"{'PASS' if passed else 'FAIL'}  {msg}")

    cur, scur = conn.cursor(), scoped.cursor()
    every = load.run(cur, "SELECT COUNT(*) FROM ANALYTICS.TENANTS")[0][0]
    tables = tenant_tables(cur)

    role = load.run(scur, "SELECT CURRENT_ROLE()")[0][0]
    check(role == LOGIN_ROLE, f"{USER} connects as {role}")
    seen = {t: load.run(scur, f"SELECT COUNT(*) FROM ANALYTICS.{t}")[0][0] for t in tables}
    leaking = {t: n for t, n in seen.items() if n}
    check(bool(tables) and not leaking,
          f"{LOGIN_ROLE} sees rows it should not: {leaking}" if leaking
          else f"{LOGIN_ROLE} sees no row in {len(tables)} tables with a tenant_id")
    columns = load.run(scur, f"""SELECT COUNT(*) FROM {load.DATABASE}.INFORMATION_SCHEMA.COLUMNS
        WHERE table_schema = 'ANALYTICS'""")[0][0]
    check(columns > 0, f"{LOGIN_ROLE} reads the table definitions ({columns} columns)")

    scur.execute(f"USE ROLE {ANALYST_ROLE}")
    rows = load.run(scur, "SELECT COUNT(*) FROM ANALYTICS.TENANTS")[0][0]
    check(rows == every and every > 0, f"{ANALYST_ROLE} sees {rows} of {every} tenants")
    scur.execute(f"USE ROLE {load.DEMO_ROLE}")
    rows = load.run(scur, "SELECT COUNT(*) FROM ANALYTICS.TENANTS")[0][0]
    check(rows == 1, f"{load.DEMO_ROLE} sees {rows} row(s) of TENANTS")
    try:
        scur.execute("USE ROLE CITYPULSE_RO")
        check(False, f"{USER} was able to take CITYPULSE_RO")
    except snowflake.connector.errors.ProgrammingError:
        check(True, f"{USER} cannot take CITYPULSE_RO")
    # And back, as the agent puts the connection after each query.
    scur.execute(f"USE ROLE {LOGIN_ROLE}")
    rows = load.run(scur, "SELECT COUNT(*) FROM ANALYTICS.TENANTS")[0][0]
    check(rows == 0, f"back as {LOGIN_ROLE}: {rows} row(s) of TENANTS")
    return ok


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("step", choices=["admin", "grant", "verify"])
    step = parser.parse_args().step
    if step == "admin":
        step_admin()
        return
    conn = load.connect()
    ok = True
    if step == "grant":
        step_grant(conn)
    else:
        scoped = load.connect(USER, KEY, LOGIN_ROLE)
        ok = step_verify(conn, scoped)
        scoped.close()
    conn.close()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
