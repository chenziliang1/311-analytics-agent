# -*- coding: utf-8 -*-

"""
Asking each mapped role how many tenants it sees. Fictional roles throughout,
and a scripted fetch_rows: SQLite has no roles to switch.
"""

import types

import pytest

from agent_app import cli
from agent_app.tenant_access import RoleDirectory, TenantAccess
from agent_app.tenant_check import (
    CANNOT_TAKE,
    CROSS_TENANT_ROLE,
    EVERY_TENANT,
    NO_TENANT,
    OK,
    SERVICE_ROLE,
    SEES_NO_TENANT,
    RoleVerifier,
    UnscopedCheck,
    asker_refusal,
    check_tenant_roles,
    render,
)


@pytest.fixture
def fetches(monkeypatch):
    """
    Answer the tenant count per role from ``seen``: a number, or an error
    message for a role that cannot be taken. ``None`` is the service role.
    A pair is (rows of the tenant table, tenants among the requests) where
    the two differ. ``on`` answers for one engine apart from the rest, where
    a test has two connections: a name standing in for the engine, to its own
    ``seen``.
    """
    from agent_app import sql_utils
    from agent_app.sql_utils import QueryRows

    seen = {None: 3}
    on = {}
    calls, engines = [], []

    def fake(engine, sql, max_rows, timeout_seconds=None, role=None, restore_role=None, params=None):
        calls.append((role, restore_role))
        engines.append(engine)
        answer = on.get(engine, seen)[role]
        if isinstance(answer, QueryRows):
            return answer
        if isinstance(answer, str):
            return QueryRows([], [], False, error=answer)
        tenants, in_requests = answer if isinstance(answer, tuple) else (answer, answer)
        return QueryRows(["tenant_rows", "in_requests"], [[tenants, in_requests]], False)

    monkeypatch.setattr(sql_utils, "fetch_rows", fake)
    return types.SimpleNamespace(seen=seen, on=on, calls=calls, engines=engines)


def outcomes(report):
    return {c.role: (c.outcome, c.tenants, c.problem) for c in report.checks}


def test_a_role_scoped_to_some_tenants_is_ok_and_the_connection_is_restored(fetches):
    fetches.seen["SHOP_PLANT_NORTH"] = 1
    access = TenantAccess(internal_role="SHOP_RO", user_roles={"ada": "SHOP_PLANT_NORTH"})
    report = check_tenant_roles(None, access)
    assert report.ok and report.service_tenants == 3
    assert outcomes(report) == {"SHOP_PLANT_NORTH": (OK, 1, False)}
    assert fetches.calls == [(None, None), ("SHOP_PLANT_NORTH", "SHOP_RO")]


def test_a_role_the_service_user_cannot_take_is_a_problem_with_the_databases_code(fetches):
    from agent_app.sql_utils import QueryRows

    said = "Requested role 'SHOP_ADMIN' is not assigned to the executing user"
    fetches.seen["SHOP_ADMIN"] = QueryRows([], [], False, error=said, code="003013")
    report = check_tenant_roles(None, TenantAccess(internal_role="SHOP_RO", user_roles={"ada": "SHOP_ADMIN"}))
    assert not report.ok and outcomes(report) == {"SHOP_ADMIN": (CANNOT_TAKE, None, True)}
    assert report.checks[0].error == "query failed, 003013"
    # The report is a CI run's log, which anyone may read: not the database's sentence.
    assert "cannot be taken: query failed, 003013" in render(report, "SHOP_RO")
    assert "not assigned" not in render(report, "SHOP_RO")


def test_a_role_the_policy_maps_to_no_tenant_is_a_problem(fetches):
    """The one that fails silently at run time: no error, no rows."""
    fetches.seen["SHOP_PLANT_SOUTH"] = 0
    report = check_tenant_roles(None, TenantAccess(internal_role="SHOP_RO", default_role="SHOP_PLANT_SOUTH"))
    assert not report.ok and outcomes(report) == {"SHOP_PLANT_SOUTH": (NO_TENANT, 0, True)}
    assert report.checks[0].logins == ["(default)"]


def test_a_role_that_sees_every_tenant_is_a_problem_and_so_is_the_service_role_in_the_map(fetches):
    fetches.seen["SHOP_ANALYST"] = 3
    access = TenantAccess(
        internal_role="SHOP_RO",
        user_roles={"ada": "SHOP_ANALYST", "bo": "shop_ro"},
        internal_users=frozenset({"dee", "cy"}),
    )
    report = check_tenant_roles(None, access)
    assert outcomes(report) == {
        "SHOP_ANALYST": (EVERY_TENANT, 3, True),
        "shop_ro": (SERVICE_ROLE, None, True),
    }
    assert not report.ok and len(report.problems) == 2
    # The service role in the map is not asked: its users are refused anyway.
    assert fetches.calls == [(None, None), ("SHOP_ANALYST", "SHOP_RO")]
    text = render(report, "SHOP_RO")
    assert "is the service role: these users are refused" in text and "[bo]" in text
    # Who does see every tenant is on the page, not in a config file somewhere.
    assert "TENANT_INTERNAL_USERS): cy, dee" in text


def test_a_role_the_policy_shows_every_tenant_to_is_a_problem_without_being_asked(fetches):
    """The loader's role by the deployment's list, an administrator's without one."""
    access = TenantAccess(
        internal_role="SHOP_RO",
        user_roles={"bo": "shop_loader", "cy": "SysAdmin"},
        cross_tenant_roles=frozenset({"SHOP_LOADER"}),
    )
    report = check_tenant_roles(None, access)
    assert outcomes(report) == {
        "shop_loader": (CROSS_TENANT_ROLE, None, True),
        "SysAdmin": (CROSS_TENANT_ROLE, None, True),
    }
    assert fetches.calls == [(None, None)]
    assert "no user's query runs as it" in render(report, "SHOP_RO")


def test_a_tenant_with_no_request_yet_is_still_a_tenant(fetches):
    """One row of the tenant table and nothing among the requests: a new customer, not a typo."""
    fetches.seen["SHOP_PLANT_NEW"] = (1, 0)
    access = TenantAccess(internal_role="SHOP_RO", user_roles={"ada": "SHOP_PLANT_NEW"})
    report = check_tenant_roles(None, access)
    assert outcomes(report) == {"SHOP_PLANT_NEW": (OK, 1, False)}
    assert RoleVerifier(None, "SHOP_RO")("SHOP_PLANT_NEW") is None


def test_one_tenant_row_and_every_tenants_requests_is_every_tenant(fetches):
    """The policy on the tenant table and missing from the requests: what a query reads is what counts."""
    fetches.seen["SHOP_PLANT_NORTH"] = (1, 3)
    access = TenantAccess(internal_role="SHOP_RO", user_roles={"ada": "SHOP_PLANT_NORTH"})
    assert outcomes(check_tenant_roles(None, access)) == {"SHOP_PLANT_NORTH": (EVERY_TENANT, 1, True)}
    assert "sees every tenant" in RoleVerifier(None, "SHOP_RO")("SHOP_PLANT_NORTH")


def test_the_count_is_one_query_a_warehouse_can_run():
    """Not scripted: the statement itself, through fetch_rows, on tables shaped like the warehouse's."""
    import sqlalchemy as sa
    import sqlglot

    from agent_app.tenant_check import TENANTS, Seen, _count

    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE tenants (tenant_id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("CREATE TABLE service_requests (request_id INTEGER, tenant_id INTEGER)")
        conn.exec_driver_sql("INSERT INTO tenants VALUES (1), (2), (3)")
        conn.exec_driver_sql("INSERT INTO service_requests VALUES (10, 1), (11, 1), (12, 2)")
    assert _count(engine) == (Seen(tenants=3, in_requests=2), None)
    # Sent as written, not through the guard's transpiler: the same text has to be Snowflake's too.
    assert sqlglot.transpile(TENANTS, read="snowflake", write="snowflake") == [TENANTS]


def test_internal_users_alone_are_scope_with_no_role_to_ask(fetches):
    report = check_tenant_roles(None, TenantAccess(internal_role="SHOP_RO", internal_users=frozenset({"bo"})))
    assert report.ok and report.enabled and report.checks == [] and report.internal_users == ["bo"]
    assert fetches.calls == [(None, None)]


def test_each_role_is_asked_once_however_many_logins_share_it(fetches):
    fetches.seen["SHOP_PLANT_NORTH"] = 1
    access = TenantAccess(
        internal_role="SHOP_RO",
        user_roles={"ada": "SHOP_PLANT_NORTH", "cy": "SHOP_PLANT_NORTH"},
        default_role="SHOP_PLANT_NORTH",
    )
    report = check_tenant_roles(None, access)
    assert [c.logins for c in report.checks] == [["ada", "cy", "(default)"]]
    assert len(fetches.calls) == 2


def test_the_roles_in_a_role_table_are_checked_too(fetches):
    fetches.seen["SHOP_PLANT_NORTH"] = 1
    directory = RoleDirectory(lambda: [("ada", "SHOP_PLANT_NORTH")])
    report = check_tenant_roles(None, TenantAccess(internal_role="SHOP_RO", user_roles=directory, configured=True))
    assert outcomes(report) == {"SHOP_PLANT_NORTH": (OK, 1, False)}


def test_a_failed_service_count_fails_the_check_without_asking_any_role(fetches):
    from agent_app.sql_utils import QueryRows

    said = "Warehouse 'SHOP_WH' cannot be resumed because resource monitor 'SHOP_CAP' has exceeded its quota."
    fetches.seen[None] = QueryRows([], [], False, error=said, unavailable=True, code="090073")
    report = check_tenant_roles(None, TenantAccess(internal_role="SHOP_RO", user_roles={"ada": "SHOP_PLANT_NORTH"}))
    assert not report.ok and report.checks == []
    assert report.error == "the service role's own count failed: warehouse unavailable, 090073"
    assert fetches.calls == [(None, None)]


def test_with_scoping_off_the_connection_is_asked_whether_it_sees_a_tenant(fetches):
    """No role to ask, and one thing left that can be wrong: the question the server asks before a query."""
    report = check_tenant_roles(None, TenantAccess(internal_role="SHOP_RO", unscoped=True))
    assert report.ok and not report.enabled and fetches.calls == [(None, None)]
    text = render(report, "SHOP_RO")
    assert "scoping is off (TENANT_SCOPE=off)" in text and "(SHOP_RO), which sees 3 tenants" in text


@pytest.mark.parametrize("seen, ok", [(0, False), ((0, 0), False), ((0, 2), True), (1, True)])
def test_scoping_off_on_a_connection_that_sees_no_tenant_is_a_failure(fetches, seen, ok):
    """"off" on a login role that sees nothing: every answer would be "no rows", and the check said "nothing to check"."""
    fetches.seen[None] = seen
    report = check_tenant_roles(None, TenantAccess(internal_role="SHOP_LOGIN", unscoped=True))
    assert report.ok is ok and report.unscoped_sees_no_tenant is not ok
    assert (SEES_NO_TENANT in render(report, "SHOP_LOGIN")) is not ok


def test_scoping_off_and_a_count_that_failed_is_a_failure_that_says_what_failed(fetches):
    fetches.seen[None] = "warehouse is suspended"
    report = check_tenant_roles(None, TenantAccess(internal_role="SHOP_RO", unscoped=True))
    assert not report.ok and "the connection's own count failed: query failed" in render(report)
    assert "suspended" not in render(report)


def test_scoping_off_with_no_role_in_the_connection_asks_nothing(fetches):
    """PostgreSQL: no role, no policy, nothing "sees no tenant" could mean."""
    fetches.seen[None] = 0
    report = check_tenant_roles(None, TenantAccess(internal_role=None, unscoped=True))
    assert report.ok and fetches.calls == [] and render(report).endswith("Nothing to check.")


def test_nothing_configured_is_a_failure_not_scoping_off(fetches):
    """Every query would be refused; a check that said "off, nothing to do" would be the last to notice."""
    report = check_tenant_roles(None, TenantAccess(internal_role="SHOP_RO"))
    assert not report.ok and not report.enabled and fetches.calls == []
    assert render(report).startswith("FAIL") and "not configured" in render(report)


class TestLoginRole:
    """The connection logs in as a role that sees no tenant; the analysts' role is a second one."""

    ACCESS = dict(internal_role="SHOP_ANALYST", login_role="SHOP_LOGIN", user_roles={"ada": "SHOP_PLANT_NORTH"})

    def test_every_tenant_is_counted_as_the_analysts_role_and_the_login_role_must_see_none(self, fetches):
        fetches.seen.update({None: 0, "SHOP_ANALYST": 3, "SHOP_PLANT_NORTH": 1})
        report = check_tenant_roles(None, TenantAccess(**self.ACCESS))
        assert report.ok and report.service_tenants == 3
        assert outcomes(report) == {"SHOP_PLANT_NORTH": (OK, 1, False)}
        # Each switch goes back to the login role, not to the analysts'.
        assert fetches.calls == [("SHOP_ANALYST", "SHOP_LOGIN"), (None, None), ("SHOP_PLANT_NORTH", "SHOP_LOGIN")]
        text = render(report, "SHOP_ANALYST", "SHOP_LOGIN")
        assert "internal analysts' role (SHOP_ANALYST) sees 3 tenants" in text
        assert "ok    the login role (SHOP_LOGIN) sees no tenant" in text and text.endswith("Every role checks out.")

    @pytest.mark.parametrize("seen", [3, 1, (0, 2)])
    def test_a_login_role_that_sees_a_tenant_fails_the_check(self, fetches, seen):
        """It is what a query runs as when nothing switched a role: one tenant is one too many."""
        fetches.seen.update({None: seen, "SHOP_ANALYST": 3, "SHOP_PLANT_NORTH": 1})
        report = check_tenant_roles(None, TenantAccess(**self.ACCESS))
        assert not report.ok and report.login_role_sees_a_tenant and not report.problems
        text = render(report, "SHOP_ANALYST", "SHOP_LOGIN")
        assert "FAIL  the login role (SHOP_LOGIN) sees" in text and text.endswith("1 problem.")

    def test_a_login_role_that_could_not_be_counted_fails_the_check(self, fetches):
        fetches.seen.update({None: "warehouse is suspended", "SHOP_ANALYST": 3})
        report = check_tenant_roles(None, TenantAccess(**self.ACCESS))
        assert not report.ok and "the login role's count failed" in report.error

    def test_the_analysts_role_that_cannot_be_taken_fails_the_check(self, fetches):
        fetches.seen.update({None: 0, "SHOP_ANALYST": "Role 'SHOP_ANALYST' does not exist or not authorized"})
        report = check_tenant_roles(None, TenantAccess(**self.ACCESS))
        assert not report.ok and "the internal analysts' role's own count failed" in report.error
        assert fetches.calls == [("SHOP_ANALYST", "SHOP_LOGIN")]

    def test_the_verifier_compares_a_role_with_the_analysts_not_with_the_login_role(self, fetches):
        """Compared with the login role's nothing, every role would be "as broad as the service role"."""
        fetches.seen.update({None: 0, "SHOP_ANALYST": 3, "SHOP_PLANT_NORTH": 1, "SHOP_ADMIN": 3})
        v = RoleVerifier(None, "SHOP_LOGIN", reference_run_as=dict(role="SHOP_ANALYST", restore_role="SHOP_LOGIN"))
        assert v("SHOP_PLANT_NORTH") is None
        assert fetches.calls == [("SHOP_ANALYST", "SHOP_LOGIN"), ("SHOP_PLANT_NORTH", "SHOP_LOGIN")]
        assert "SHOP_ADMIN sees every tenant" in v("SHOP_ADMIN")


class TestAnalystConnection:
    """The analysts' role belongs to a second user: counted on its connection, out of the login connection's reach."""

    ACCESS = dict(
        internal_role="SHOP_ANALYST",
        login_role="SHOP_LOGIN",
        internal_connection=True,
        user_roles={"ada": "SHOP_PLANT_NORTH"},
    )
    REFUSED = "Requested role 'SHOP_ANALYST' is not assigned to the executing user"

    def test_every_tenant_is_counted_on_the_analysts_connection_and_the_login_one_is_refused_the_role(self, fetches):
        fetches.on["analysts"] = {None: 3}
        fetches.seen.update({None: 0, "SHOP_ANALYST": self.REFUSED, "SHOP_PLANT_NORTH": 1})
        report = check_tenant_roles("login", TenantAccess(**self.ACCESS), "analysts")
        assert report.ok and report.service_tenants == 3 and report.login_takes_internal is False
        assert outcomes(report) == {"SHOP_PLANT_NORTH": (OK, 1, False)}
        # No switch on the analysts' connection: it logs in as the role.
        assert list(zip(fetches.engines, fetches.calls)) == [
            ("analysts", (None, None)),
            ("login", (None, None)),
            ("login", ("SHOP_ANALYST", "SHOP_LOGIN")),
            ("login", ("SHOP_PLANT_NORTH", "SHOP_LOGIN")),
        ]
        text = render(report, "SHOP_ANALYST", "SHOP_LOGIN")
        assert "ok    the login connection cannot take SHOP_ANALYST" in text and text.endswith("Every role checks out.")

    def test_a_login_connection_that_can_still_take_the_role_fails_the_check(self, fetches):
        """The role was granted to the second user and never revoked from the first: two connections, one reach."""
        fetches.on["analysts"] = {None: 3}
        fetches.seen.update({None: 0, "SHOP_ANALYST": 3, "SHOP_PLANT_NORTH": 1})
        report = check_tenant_roles("login", TenantAccess(**self.ACCESS), "analysts")
        assert not report.ok and report.login_takes_internal is True and not report.problems
        text = render(report, "SHOP_ANALYST", "SHOP_LOGIN")
        assert "FAIL  the login connection can take SHOP_ANALYST" in text and "REVOKE" in text
        assert text.endswith("1 problem.")

    def test_without_the_analysts_connection_nothing_is_asked(self, fetches):
        report = check_tenant_roles("login", TenantAccess(**self.ACCESS))
        assert not report.ok and "analysts' connection was not given" in report.error and fetches.calls == []

    def test_an_analysts_connection_that_fails_is_the_checks_failure(self, fetches):
        fetches.on["analysts"] = {None: "JWT token is invalid"}
        report = check_tenant_roles("login", TenantAccess(**self.ACCESS), "analysts")
        assert not report.ok and report.error.endswith("own count failed: query failed")
        assert fetches.engines == ["analysts"]

    def test_one_connection_for_both_tries_nothing_and_says_nothing_about_it(self, fetches):
        fetches.seen.update({None: 0, "SHOP_ANALYST": 3, "SHOP_PLANT_NORTH": 1})
        report = check_tenant_roles("login", TenantAccess(**{**self.ACCESS, "internal_connection": False}))
        assert report.ok and report.login_takes_internal is None
        assert "login connection" not in render(report, "SHOP_ANALYST", "SHOP_LOGIN")

    def test_the_verifier_takes_its_reference_on_the_analysts_connection(self, fetches):
        fetches.on["analysts"] = {None: 3}
        fetches.seen.update({None: 0, "SHOP_PLANT_NORTH": 1, "SHOP_ADMIN": 3})
        access = TenantAccess(**self.ACCESS)
        v = RoleVerifier("login", "SHOP_LOGIN", reference_run_as=access.internal_run_as, reference_engine="analysts")
        assert access.internal_run_as == {} and v("SHOP_PLANT_NORTH") is None
        assert list(zip(fetches.engines, fetches.calls)) == [
            ("analysts", (None, None)),
            ("login", ("SHOP_PLANT_NORTH", "SHOP_LOGIN")),
        ]
        assert "SHOP_ADMIN sees every tenant" in v("SHOP_ADMIN")

    def test_the_server_hands_the_verifier_the_analysts_connection(self, fetches):
        from agent_app.mcp_server.server import tenant_checks

        fetches.on["analysts"] = {None: 3}
        fetches.seen.update({None: 0, "SHOP_PLANT_NORTH": 1})
        verify_role, _ = tenant_checks("login", TenantAccess(**self.ACCESS), internal_engine="analysts")
        assert verify_role("SHOP_PLANT_NORTH") is None and fetches.engines == ["analysts", "login"]


class TestAskerRefusal:
    """The eval's and the canary's own logins: whether a run as one would be answered, before it is paid for."""

    def test_where_nobody_is_scoped_any_login_may_ask(self):
        assert asker_refusal(TenantAccess(internal_role="SHOP_RO", unscoped=True), "golden-set-eval") is None

    def test_where_users_are_scoped_the_login_has_to_be_a_named_analyst(self):
        scoped = dict(internal_role="SHOP_ANALYST", login_role="SHOP_LOGIN", user_roles={"ada": "SHOP_PLANT_NORTH"})
        refusal = asker_refusal(TenantAccess(**scoped), "golden-set-eval")
        assert "every question would be refused" in refusal and "no tenant access is configured" in refusal
        assert 'TENANT_INTERNAL_USERS="golden-set-eval"' in refusal
        named = TenantAccess(**scoped, internal_users=frozenset({"golden-set-eval"}))
        assert asker_refusal(named, "golden-set-eval") is None and asker_refusal(named, "canary")

    def test_a_login_scoped_to_a_tenant_would_be_answered_and_every_figure_would_differ(self):
        """Not refused by the agent, so nothing but the scores would say so."""
        access = TenantAccess(internal_role="SHOP_RO", default_role="SHOP_PLANT_NORTH")
        refusal = asker_refusal(access, "golden-set-eval")
        assert "mapped to SHOP_PLANT_NORTH" in refusal and "count every tenant" in refusal

    def test_with_nothing_configured_it_says_which_setting_is_missing(self):
        """A laptop whose .env never got its TENANT_SCOPE line: the commonest way to pay for a run of refusals."""
        refusal = asker_refusal(TenantAccess(internal_role="SHOP_RO"), "golden-set-eval")
        assert "tenant scope is not configured" in refusal and "TENANT_SCOPE=off where every user is internal" in refusal

    def test_the_names_are_the_ones_the_runs_ask_as(self):
        from agent_app.canary import CANARY_USER
        from agent_app.eval.live import EVAL_USER

        assert (EVAL_USER, CANARY_USER) == ("golden-set-eval", "canary")

    @pytest.mark.parametrize("command", ["grade", "canary"])
    def test_the_commands_stop_before_anything_is_asked(self, monkeypatch, command):
        config = types.SimpleNamespace(tenant_access=TenantAccess(internal_role="SHOP_RO"))
        monkeypatch.setattr("agent_app.one.api.one.config", config, raising=False)
        with pytest.raises(SystemExit) as exc:
            cli.Cli().grade() if command == "grade" else cli.Cli().canary(target="local")
        assert "golden-set-eval" in str(exc.value.code) and "Nothing was asked" in str(exc.value.code)


class TestUnscopedCheck:
    """TENANT_SCOPE=off, asked of the warehouse: does this connection see a tenant at all."""

    @staticmethod
    def check():
        clock, errors = {"t": 0.0}, []
        return UnscopedCheck(None, ttl_seconds=300, clock=lambda: clock["t"], on_error=errors.append), clock, errors

    def test_a_connection_that_sees_tenants_is_asked_once(self, fetches):
        check, clock, errors = self.check()
        assert check() is None and check() is None
        clock["t"] = 10_000
        assert check() is None and fetches.calls == [(None, None)] and not errors

    def test_a_connection_that_sees_no_tenant_refuses_everyone(self, fetches):
        """"off" in a warehouse whose login role sees nothing: say so, do not answer "no rows" all day."""
        fetches.seen[None] = 0
        check, clock, _ = self.check()
        assert check() == SEES_NO_TENANT and check() == SEES_NO_TENANT
        assert len(fetches.calls) == 1  # the refusal is kept for the TTL
        assert "TENANT_SCOPE=on" in SEES_NO_TENANT and "TENANT_INTERNAL_ROLE" in SEES_NO_TENANT
        # Loaded, or re-granted, since: asked again once the refusal is stale.
        fetches.seen[None] = 3
        assert check() == SEES_NO_TENANT
        clock["t"] = 301
        assert check() is None and len(fetches.calls) == 2

    def test_requests_with_a_tenant_count_as_seeing_one(self, fetches):
        fetches.seen[None] = (0, 2)
        check, _, _ = self.check()
        assert check() is None

    def test_a_count_that_fails_refuses_and_is_asked_again(self, fetches):
        fetches.seen[None] = "warehouse is suspended"
        check, _, errors = self.check()
        assert check() == "tenant scope could not be verified in the warehouse"
        assert "suspended" in errors[0]  # the warehouse's words go to the log, not the user
        fetches.seen[None] = 3
        assert check() is None and len(fetches.calls) == 2


class TestServerWiring:
    """Which of the two questions the tools server asks, for what the deployment says."""

    @staticmethod
    def checks(**access):
        from agent_app.mcp_server.server import tenant_checks

        errors = []
        return (*tenant_checks(None, TenantAccess(**access), on_error=errors.append), errors)

    def test_scope_off_on_a_connection_with_a_role_asks_whether_it_sees_a_tenant(self, fetches):
        fetches.seen[None] = 0
        verify_role, verify_unscoped, _ = self.checks(internal_role="SHOP_LOGIN", unscoped=True)
        assert verify_unscoped() == SEES_NO_TENANT and verify_role("SHOP_PLANT_NORTH") is None
        assert fetches.calls == [(None, None)]

    def test_scope_off_with_no_role_in_the_connection_asks_nothing(self, fetches):
        """PostgreSQL: no role, no policy, nothing "sees no tenant" could mean."""
        fetches.seen[None] = 0
        _, verify_unscoped, _ = self.checks(internal_role=None, unscoped=True)
        assert verify_unscoped() is None and fetches.calls == []

    def test_a_scoped_deployment_asks_about_roles_against_the_analysts_and_restores_the_login_role(self, fetches):
        fetches.seen.update({None: 0, "SHOP_ANALYST": 3, "SHOP_PLANT_NORTH": 1, "SHOP_GONE": "not authorized"})
        verify_role, verify_unscoped, errors = self.checks(
            internal_role="SHOP_ANALYST", login_role="SHOP_LOGIN", user_roles={"ada": "SHOP_PLANT_NORTH"}
        )
        assert verify_unscoped() is None and verify_role("SHOP_PLANT_NORTH") is None
        assert fetches.calls == [("SHOP_ANALYST", "SHOP_LOGIN"), ("SHOP_PLANT_NORTH", "SHOP_LOGIN")]
        assert verify_role("SHOP_GONE") and errors[0].startswith("role check failed") and "not authorized" in errors[0]


class TestRoleVerifier:
    """The agent asking the warehouse about one role, the first time it is used."""

    @staticmethod
    def verifier(**kwargs):
        clock, errors = {"t": 0.0}, []
        v = RoleVerifier(None, "SHOP_RO", ttl_seconds=300, clock=lambda: clock["t"], on_error=errors.append, **kwargs)
        return v, clock, errors

    def test_a_scoped_role_passes_and_is_asked_once_per_ttl(self, fetches):
        fetches.seen["SHOP_PLANT_NORTH"] = 1
        v, clock, errors = self.verifier()
        assert v("SHOP_PLANT_NORTH") is None and v("SHOP_PLANT_NORTH") is None
        # The service role's count, then the role's, switched to and restored; the second call asks nothing.
        assert fetches.calls == [(None, None), ("SHOP_PLANT_NORTH", "SHOP_RO")] and not errors
        clock["t"] = 301
        assert v("SHOP_PLANT_NORTH") is None and len(fetches.calls) == 4

    def test_a_role_as_broad_as_the_service_role_is_refused(self, fetches):
        """The role exists, its name is fine, and the policy hands it every tenant: only the warehouse knows."""
        fetches.seen["SHOP_ADMIN"] = 3
        v, _, _ = self.verifier()
        assert "SHOP_ADMIN sees every tenant" in v("SHOP_ADMIN")
        assert "sees every tenant" in v("SHOP_ADMIN") and len(fetches.calls) == 2  # the refusal is kept too

    def test_a_role_the_policy_has_no_row_for_is_refused(self, fetches):
        """Otherwise every answer is a confident zero."""
        fetches.seen["SHOP_TYPO"] = 0
        v, _, _ = self.verifier()
        assert "SHOP_TYPO maps to no tenant" in v("SHOP_TYPO")

    def test_a_role_that_cannot_be_taken_is_refused_and_asked_again_next_time(self, fetches):
        fetches.seen["SHOP_GONE"] = "Role 'SHOP_GONE' does not exist or not authorized"
        v, _, errors = self.verifier()
        reason = v("SHOP_GONE")
        assert reason == "the warehouse role SHOP_GONE could not be used"
        assert "does not exist" in errors[0]  # the warehouse's words go to the log, not the user
        # Granted since: the failure was not kept.
        fetches.seen["SHOP_GONE"] = 1
        assert v("SHOP_GONE") is None

    def test_when_the_service_count_fails_nobody_is_let_through(self, fetches):
        fetches.seen[None] = "warehouse is suspended"
        fetches.seen["SHOP_PLANT_NORTH"] = 1
        v, _, errors = self.verifier()
        assert v("SHOP_PLANT_NORTH") == "tenant scope could not be verified in the warehouse"
        assert fetches.calls == [(None, None)] and "suspended" in errors[0]
        fetches.seen[None] = 3
        assert v("SHOP_PLANT_NORTH") is None

    def test_a_fixed_role_passes_once_the_refusal_is_stale(self, fetches):
        fetches.seen["SHOP_PLANT_NORTH"] = 3
        v, clock, _ = self.verifier()
        assert v("SHOP_PLANT_NORTH")
        fetches.seen["SHOP_PLANT_NORTH"] = 1
        assert v("SHOP_PLANT_NORTH")  # still kept
        clock["t"] = 301
        assert v("SHOP_PLANT_NORTH") is None

    def test_a_role_that_was_widened_stops_passing_once_the_pass_is_stale(self, fetches):
        fetches.seen["SHOP_PLANT_NORTH"] = 1
        v, clock, _ = self.verifier()
        assert v("SHOP_PLANT_NORTH") is None
        fetches.seen["SHOP_PLANT_NORTH"] = 3
        clock["t"] = 301
        assert "sees every tenant" in v("SHOP_PLANT_NORTH")

    def test_one_tenant_in_the_whole_warehouse_is_not_every_tenant(self, fetches):
        """Seeing "all one" is what a correctly scoped role does there; refusing would refuse everyone."""
        fetches.seen[None] = 1
        fetches.seen["SHOP_PLANT_NORTH"] = 1
        v, _, _ = self.verifier()
        assert v("SHOP_PLANT_NORTH") is None

    def test_an_empty_warehouse_refuses_nobody_and_keeps_nothing(self, fetches):
        fetches.seen[None] = 0
        fetches.seen["SHOP_PLANT_NORTH"] = 0
        v, clock, _ = self.verifier()
        assert v("SHOP_PLANT_NORTH") is None and fetches.calls == [(None, None)]
        # Loaded later: the role is asked then, and a role with no row is caught.
        fetches.seen[None] = 3
        clock["t"] = 301
        assert "maps to no tenant" in v("SHOP_PLANT_NORTH")


class TestCommand:
    """The exit code is what a person or a task reads."""

    @staticmethod
    def configure(monkeypatch, **access):
        config = types.SimpleNamespace(
            tenant_access=TenantAccess(**{"internal_role": "SHOP_RO", **access}),
            tenant_role_table=None,
            tenant_role_map=access.get("user_roles", {}),
        )
        monkeypatch.setattr("agent_app.one.api.one.config", config, raising=False)
        monkeypatch.setattr("agent_app.one.api.one.engine", "login", raising=False)
        monkeypatch.setattr("agent_app.one.api.one.internal_engine", "analysts", raising=False)

    def test_scoping_off_exits_zero_and_says_what_the_connection_sees(self, monkeypatch, fetches, capsys):
        self.configure(monkeypatch, unscoped=True)
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_tenant_roles()
        assert exc.value.code == 0 and fetches.calls == [(None, None)]
        # Asked on the connection queries run on, not on no connection at all.
        assert fetches.engines == ["login"]
        out = capsys.readouterr().out
        assert "scoping is off" in out and "(SHOP_RO), which sees 3 tenants" in out

    def test_scoping_off_on_a_connection_that_sees_no_tenant_exits_one(self, monkeypatch, fetches, capsys):
        """The one this command used to pass without asking: `off` where the login role sees nothing."""
        fetches.seen[None] = 0
        self.configure(monkeypatch, unscoped=True)
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_tenant_roles()
        assert exc.value.code == 1 and SEES_NO_TENANT in capsys.readouterr().out

    def test_scoping_off_with_no_role_in_the_connection_exits_zero_unasked(self, monkeypatch, fetches, capsys):
        self.configure(monkeypatch, unscoped=True, internal_role=None)
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_tenant_roles()
        assert exc.value.code == 0 and fetches.calls == []
        assert "Nothing to check." in capsys.readouterr().out

    def test_the_analysts_connection_is_the_one_the_reference_is_counted_on(self, monkeypatch, fetches, capsys):
        fetches.on["analysts"] = {None: 3}
        fetches.seen.update({None: 0, "SHOP_ANALYST": "not authorized", "SHOP_PLANT_NORTH": 1})
        access = dict(TestAnalystConnection.ACCESS)
        self.configure(monkeypatch, **access)
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_tenant_roles()
        assert exc.value.code == 0 and fetches.engines[0] == "analysts" and set(fetches.engines[1:]) == {"login"}
        # Still held by the login user: the command fails on it.
        fetches.seen["SHOP_ANALYST"] = 3
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_tenant_roles()
        assert exc.value.code == 1 and "can take SHOP_ANALYST" in capsys.readouterr().out

    def test_nothing_configured_exits_one(self, monkeypatch, fetches, capsys):
        self.configure(monkeypatch)
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_tenant_roles()
        assert exc.value.code == 1 and fetches.calls == []
        assert "every query is refused" in capsys.readouterr().out

    def test_a_problem_exits_one(self, monkeypatch, fetches):
        fetches.seen["SHOP_PLANT_SOUTH"] = 0
        self.configure(monkeypatch, user_roles={"ada": "SHOP_PLANT_SOUTH"})
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_tenant_roles()
        assert exc.value.code == 1

    def test_every_role_ok_exits_zero(self, monkeypatch, fetches):
        fetches.seen["SHOP_PLANT_NORTH"] = 1
        self.configure(monkeypatch, user_roles={"ada": "SHOP_PLANT_NORTH"})
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_tenant_roles()
        assert exc.value.code == 0
