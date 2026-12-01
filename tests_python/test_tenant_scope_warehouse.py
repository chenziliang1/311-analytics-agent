# -*- coding: utf-8 -*-

"""
Per-user tenant scope against the real warehouse: the one claim no fixture
can stand in for. Skipped without the warehouse's credentials (conftest).

Two warehouses' worth, and the configuration says which one this machine is
connected to. The demo (no TENANT_INTERNAL_ROLE): the agent's own role sees
every tenant, the demo role the loader maps to one tenant sees one, and the
pooled connection comes back as the service role. A scoped warehouse
(TENANT_INTERNAL_ROLE set, infra/snowflake/scoped.py): the connection's own
role sees no tenant at all, the demo role still sees one, every tenant is
seen only as the analysts' role, and where that role has a user of its own
the login connection cannot take it.
"""

import pytest

from agent_app.sql_utils import fetch_rows

TENANTS = "SELECT COUNT(DISTINCT tenant_id) AS n FROM service_requests"
TENANT_ROWS = "SELECT COUNT(*) AS n FROM tenants"
ROLE = "SELECT CURRENT_ROLE() AS r"
DEMO_ROLE = "CITYPULSE_TENANT_DEMO"


def connection(scoped: bool):
    """``one``, on the kind of warehouse the test is about; skipped on the other."""
    from agent_app.api import one

    if one.config.warehouse != "snowflake":
        pytest.skip("role switching is checked on Snowflake")
    if bool(one.config.tenant_internal_role) is not scoped:
        pytest.skip(
            "this connection logs in as a role that sees no tenant (TENANT_INTERNAL_ROLE is set)"
            if not scoped
            else "the demo connection: its own role sees every tenant (TENANT_INTERNAL_ROLE is not set)"
        )
    return one


@pytest.mark.warehouse
def test_a_query_run_as_the_demo_role_sees_one_tenant_and_the_connection_comes_back():
    one = connection(scoped=False)
    engine, own = one.engine, one.config.snowflake_role

    scoped = fetch_rows(engine, TENANTS, 10, role=DEMO_ROLE, restore_role=own)
    assert scoped.error is None, scoped.error
    assert scoped.rows == [[1]]

    # The same pool, no role: the service role again, and every tenant.
    assert fetch_rows(engine, ROLE, 10).rows == [[own]]
    assert fetch_rows(engine, TENANTS, 10).rows[0][0] > 1


@pytest.mark.warehouse
def test_a_role_the_user_cannot_take_fails_closed():
    one = connection(scoped=False)
    engine, own = one.engine, one.config.snowflake_role
    result = fetch_rows(engine, TENANTS, 10, role="ACCOUNTADMIN", restore_role=own)
    assert result.error and result.rows == []
    assert fetch_rows(engine, ROLE, 10).rows == [[own]]


@pytest.mark.warehouse
def test_scoped_the_connections_own_role_sees_no_tenant():
    """What a query runs as when nothing switched a role: the mistake that used to read everything reads nothing."""
    one = connection(scoped=True)
    assert fetch_rows(one.engine, ROLE, 10).rows == [[one.config.snowflake_role]]
    assert fetch_rows(one.engine, TENANT_ROWS, 10).rows == [[0]]
    assert fetch_rows(one.engine, TENANTS, 10).rows == [[0]]


@pytest.mark.warehouse
def test_scoped_the_demo_role_sees_one_tenant_and_the_connection_comes_back_seeing_none():
    one = connection(scoped=True)
    engine, own = one.engine, one.config.snowflake_role
    scoped = fetch_rows(engine, TENANTS, 10, role=DEMO_ROLE, restore_role=own)
    assert scoped.error is None, scoped.error
    assert scoped.rows == [[1]]
    assert fetch_rows(engine, ROLE, 10).rows == [[own]]
    assert fetch_rows(engine, TENANTS, 10).rows == [[0]]


@pytest.mark.warehouse
def test_scoped_every_tenant_is_seen_as_the_analysts_role_and_only_so():
    """The read an internal analyst's query and every reference value goes through."""
    one = connection(scoped=True)
    access = one.config.tenant_access
    seen = fetch_rows(one.internal_engine, TENANTS, 10, **access.internal_run_as)
    assert seen.error is None, seen.error
    assert seen.rows[0][0] > 1
    # The login connection is where it was: its own role, and no tenant.
    assert fetch_rows(one.engine, ROLE, 10).rows == [[one.config.snowflake_role]]
    assert fetch_rows(one.engine, TENANTS, 10).rows == [[0]]


@pytest.mark.warehouse
def test_scoped_the_login_connection_cannot_take_the_analysts_role():
    """With a user of their own for the analysts, the warehouse refuses what the agent should never ask."""
    one = connection(scoped=True)
    if not one.config.snowflake_analyst_user:
        pytest.skip("the login user holds the analysts' role here (SNOWFLAKE_ANALYST_USER is not set)")
    engine, own = one.engine, one.config.snowflake_role
    assert fetch_rows(one.internal_engine, ROLE, 10).rows == [[one.config.tenant_internal_role]]
    taken = fetch_rows(engine, TENANTS, 10, role=one.config.tenant_internal_role, restore_role=own)
    assert taken.error and taken.rows == []
    assert fetch_rows(engine, ROLE, 10).rows == [[own]]
    assert fetch_rows(engine, TENANTS, 10).rows == [[0]]


@pytest.mark.warehouse
def test_scoped_a_role_the_user_cannot_take_fails_closed():
    one = connection(scoped=True)
    engine, own = one.engine, one.config.snowflake_role
    for role in ("CITYPULSE_RO", "ACCOUNTADMIN"):
        result = fetch_rows(engine, TENANTS, 10, role=role, restore_role=own)
        assert result.error and result.rows == [], role
    assert fetch_rows(engine, ROLE, 10).rows == [[own]]
