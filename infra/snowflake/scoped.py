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
tenant, and the role that sees every tenant, CITYPULSE_ANALYST, belongs to a
second user, CITYPULSE_ANALYST_SVC: a named internal analyst's query runs on
that user's connection and nothing else does. A query nobody switched a role
for returns no rows, and the login user cannot switch to the analysts' role
at all.

    admin   Generates the key pairs of CITYPULSE_SCOPED_SVC and
            CITYPULSE_ANALYST_SVC and renders scoped.sql.template into tmp/:
            the two roles and the two users, for an ACCOUNTADMIN to run in a
            worksheet.
    grant   As the loader: both roles get SELECT on ANALYTICS; the login role
            also gets what the agent reads with no user at all (the role
            table and the switches), and an INSERT on the audit tables only
            while the account has no CITYPULSE_AUDIT_WRITER. It reads neither
            audit table. The policy is not changed here: `load.py --step
            secure` rewrites it, and its list names CITYPULSE_ANALYST and not
            CITYPULSE_LOGIN.
    verify  Connects as both users and counts. As CITYPULSE_SCOPED_SVC: no
            row of any table with a tenant_id as the login role, one tenant
            as the demo role, and no way to CITYPULSE_ANALYST or
            CITYPULSE_RO. As CITYPULSE_ANALYST_SVC: every tenant, and no way
            to CITYPULSE_RO. And who may read and write the audit tables.

Nothing here touches CITYPULSE_RO or its user: the demo keeps working as it
did. The agent's side is SNOWFLAKE_USER, SNOWFLAKE_ROLE=CITYPULSE_LOGIN,
TENANT_INTERNAL_ROLE=CITYPULSE_ANALYST and SNOWFLAKE_ANALYST_USER
(.env.defaults).
"""

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import bootstrap  # noqa: E402
import load  # noqa: E402

#: What the agent connects as. In no list of the row access policy.
LOGIN_ROLE = load.LOGIN_ROLE
#: What an internal analyst's query runs as. In the policy's list.
ANALYST_ROLE = "CITYPULSE_ANALYST"
USER, KEY = "CITYPULSE_SCOPED_SVC", "scoped"
#: The one user that holds ANALYST_ROLE (SNOWFLAKE_ANALYST_USER).
ANALYST_USER, ANALYST_KEY = "CITYPULSE_ANALYST_SVC", "analyst"
AUDIT = f"{load.DATABASE}.CITYPULSE_AUDIT"


def step_admin() -> None:
    sql = (HERE / "scoped.sql.template").read_text(encoding="utf-8")
    sql = sql.replace("{{SCOPED_PUBLIC_KEY}}", bootstrap.ensure_key(KEY))
    sql = sql.replace("{{ANALYST_PUBLIC_KEY}}", bootstrap.ensure_key(ANALYST_KEY))
    out = bootstrap.REPO / "tmp" / "snowflake_scoped.sql"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(sql, encoding="utf-8")
    for key in (KEY, ANALYST_KEY):
        print(f"Private key: {bootstrap.private_key_path(key)} (mode 600, not printed)")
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
    # What the agent reads with no user: the login -> role table and the
    # operator's switches. Not the query log or feedback: a role users'
    # queries are opened as reads neither (load.py, step secure, which also
    # takes away a SELECT this step used to grant).
    load.run(cur, f"GRANT USAGE ON SCHEMA {AUDIT} TO ROLE {LOGIN_ROLE}")
    for table in (load.USER_ROLE_TABLE, load.SWITCH_TABLE):
        load.run(cur, f"GRANT SELECT ON TABLE {table} TO ROLE {LOGIN_ROLE}")
    # Who writes them is CITYPULSE_RO's rule (load.py, step secure): the
    # writer role where the account has one, and the role users' queries are
    # opened as only where it does not. Nothing is taken away here: an INSERT
    # granted before the writer role existed stays until `load.py --step
    # audit-revoke`, and `verify` fails until then. Only on the tables the
    # loader still owns: after audit_owner.sql the grants are the owner's.
    owned = load.loader_owned(cur)
    if load.grant_audit_writer(cur, owned):
        writes = f"{load.AUDIT_WRITER} writes the audit tables"
    else:
        for table in owned:
            load.run(cur, f"GRANT INSERT ON TABLE {AUDIT}.{table} TO ROLE {LOGIN_ROLE}")
        writes = f"it writes the audit tables too (the account has no {load.AUDIT_WRITER} role)"
    load.log(f"grants: {LOGIN_ROLE} = SELECT on ANALYTICS (no tenant's rows), the role table and the "
             f"switches; {writes}; {ANALYST_ROLE} = SELECT on ANALYTICS")


def tenant_tables(cur) -> list[str]:
    return [t for (t,) in load.run(cur, f"""
        SELECT table_name FROM {load.DATABASE}.INFORMATION_SCHEMA.COLUMNS
        WHERE table_schema = 'ANALYTICS' AND column_name = 'TENANT_ID' ORDER BY table_name""")]


def grant_holders(cur, privilege: str) -> set[str]:
    """The roles that hold a privilege on either audit table, as the loader (which reads both) sees the grants."""
    found = set()
    for table in load.AUDIT_TABLES:
        cur.execute(f"SHOW GRANTS ON TABLE {AUDIT}.{table}")
        names = [d[0] for d in cur.description]
        granted, grantee = names.index("privilege"), names.index("grantee_name")
        found |= {row[grantee] for row in cur.fetchall() if row[granted] == privilege}
    return found


def insert_holders(cur) -> set[str]:
    return grant_holders(cur, "INSERT")


def step_verify(conn, scoped, analyst) -> bool:
    """
    :param conn: The loader's connection: what there is to see.
    :param scoped: CITYPULSE_SCOPED_SVC's, as the agent would open it.
    :param analyst: CITYPULSE_ANALYST_SVC's, the internal analysts' own.
    """
    import snowflake.connector

    ok = True

    def check(passed: bool, msg: str) -> None:
        nonlocal ok
        ok &= passed
        load.log(f"{'PASS' if passed else 'FAIL'}  {msg}")

    def cannot_take(cursor, user: str, role: str, fix: str = "") -> None:
        try:
            cursor.execute(f"USE ROLE {role}")
            check(False, f"{user} was able to take {role}{fix}")
        except snowflake.connector.errors.ProgrammingError:
            check(True, f"{user} cannot take {role}")

    cur, scur, acur = conn.cursor(), scoped.cursor(), analyst.cursor()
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

    # The role that sees every tenant is the other user's: with it in reach
    # here, a second connection would separate nothing.
    cannot_take(scur, USER, ANALYST_ROLE, f": REVOKE ROLE {ANALYST_ROLE} FROM USER {USER} (scoped.sql.template)")
    scur.execute(f"USE ROLE {load.DEMO_ROLE}")
    rows = load.run(scur, "SELECT COUNT(*) FROM ANALYTICS.TENANTS")[0][0]
    check(rows == 1, f"{load.DEMO_ROLE} sees {rows} row(s) of TENANTS")
    cannot_take(scur, USER, "CITYPULSE_RO")
    # And back, as the agent puts the connection after each query.
    scur.execute(f"USE ROLE {LOGIN_ROLE}")
    rows = load.run(scur, "SELECT COUNT(*) FROM ANALYTICS.TENANTS")[0][0]
    check(rows == 0, f"back as {LOGIN_ROLE}: {rows} row(s) of TENANTS")

    role = load.run(acur, "SELECT CURRENT_ROLE()")[0][0]
    check(role == ANALYST_ROLE, f"{ANALYST_USER} connects as {role}")
    rows = load.run(acur, "SELECT COUNT(*) FROM ANALYTICS.TENANTS")[0][0]
    check(rows == every and every > 0, f"{ANALYST_ROLE} sees {rows} of {every} tenants")
    cannot_take(acur, ANALYST_USER, "CITYPULSE_RO")

    # Who may read the audit tables: no role a user's query runs as.
    readers = grant_holders(cur, "SELECT") & {"CITYPULSE_RO", LOGIN_ROLE, ANALYST_ROLE, load.DEMO_ROLE}
    check(not readers,
          f"{', '.join(sorted(readers))} can read the audit tables: `load.py --step secure` takes that away"
          if readers else "no role a user's query runs as can read the audit tables")

    # Who may write the audit tables: the writer role alone where the account
    # has one, the login role where it does not. Never the analysts' role.
    holders = insert_holders(cur)
    check(ANALYST_ROLE not in holders,
          f"{ANALYST_ROLE} holds INSERT on the audit tables: it is there to read" if ANALYST_ROLE in holders
          else f"{ANALYST_ROLE} holds no INSERT on the audit tables")
    if load.AUDIT_WRITER in holders:
        check(LOGIN_ROLE not in holders,
              f"{LOGIN_ROLE} still holds INSERT on the audit tables beside {load.AUDIT_WRITER}: "
              "`load.py --step audit-revoke`, once the agent writes as the writer role"
              if LOGIN_ROLE in holders
              else f"{load.AUDIT_WRITER} writes the audit tables and {LOGIN_ROLE} holds no INSERT")
    else:
        check(LOGIN_ROLE in holders,
              f"{LOGIN_ROLE} writes the audit tables (the account has no {load.AUDIT_WRITER} role)"
              if LOGIN_ROLE in holders
              else "nobody the agent connects as may write the audit tables: `scoped.py grant`")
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
        analyst = load.connect(ANALYST_USER, ANALYST_KEY, ANALYST_ROLE)
        ok = step_verify(conn, scoped, analyst)
        scoped.close()
        analyst.close()
    conn.close()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
