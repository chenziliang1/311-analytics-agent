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
    check_tenant_roles,
    render,
)


@pytest.fixture
def fetches(monkeypatch):
    """
    Answer the tenant count per role from ``seen``: a number, or an error
    message for a role that cannot be taken. ``None`` is the service role.
    A pair is (rows of the tenant table, tenants among the requests) where
    the two differ.
    """
    from agent_app import sql_utils
    from agent_app.sql_utils import QueryRows

    seen = {None: 3}
    calls = []

    def fake(engine, sql, max_rows, timeout_seconds=None, role=None, restore_role=None, params=None):
        calls.append((role, restore_role))
        answer = seen[role]
        if isinstance(answer, str):
            return QueryRows([], [], False, error=answer)
        tenants, in_requests = answer if isinstance(answer, tuple) else (answer, answer)
        return QueryRows(["tenant_rows", "in_requests"], [[tenants, in_requests]], False)

    monkeypatch.setattr(sql_utils, "fetch_rows", fake)
    return types.SimpleNamespace(seen=seen, calls=calls)


def outcomes(report):
    return {c.role: (c.outcome, c.tenants, c.problem) for c in report.checks}


def test_a_role_scoped_to_some_tenants_is_ok_and_the_connection_is_restored(fetches):
    fetches.seen["SHOP_PLANT_NORTH"] = 1
    access = TenantAccess(internal_role="SHOP_RO", user_roles={"ada": "SHOP_PLANT_NORTH"})
    report = check_tenant_roles(None, access)
    assert report.ok and report.service_tenants == 3
    assert outcomes(report) == {"SHOP_PLANT_NORTH": (OK, 1, False)}
    assert fetches.calls == [(None, None), ("SHOP_PLANT_NORTH", "SHOP_RO")]


def test_a_role_the_service_user_cannot_take_is_a_problem_with_the_message(fetches):
    fetches.seen["SHOP_ADMIN"] = "Requested role 'SHOP_ADMIN' is not assigned to the executing user"
    report = check_tenant_roles(None, TenantAccess(internal_role="SHOP_RO", user_roles={"ada": "SHOP_ADMIN"}))
    assert not report.ok and outcomes(report) == {"SHOP_ADMIN": (CANNOT_TAKE, None, True)}
    assert "not assigned" in report.checks[0].error
    assert "not assigned" in render(report, "SHOP_RO")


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
    fetches.seen[None] = "warehouse suspended"
    report = check_tenant_roles(None, TenantAccess(internal_role="SHOP_RO", user_roles={"ada": "SHOP_PLANT_NORTH"}))
    assert not report.ok and report.checks == [] and "warehouse suspended" in report.error
    assert fetches.calls == [(None, None)]


def test_with_scoping_off_nothing_is_asked(fetches):
    report = check_tenant_roles(None, TenantAccess(internal_role="SHOP_RO", unscoped=True))
    assert report.ok and not report.enabled and fetches.calls == []
    assert "scoping is off (TENANT_SCOPE=off)" in render(report)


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
            tenant_access=TenantAccess(internal_role="SHOP_RO", **access),
            tenant_role_table=None,
            tenant_role_map=access.get("user_roles", {}),
        )
        monkeypatch.setattr("agent_app.one.api.one.config", config, raising=False)
        monkeypatch.setattr("agent_app.one.api.one.engine", None, raising=False)

    def test_scoping_off_exits_zero_and_says_so(self, monkeypatch, fetches, capsys):
        self.configure(monkeypatch, unscoped=True)
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_tenant_roles()
        assert exc.value.code == 0 and fetches.calls == []
        assert "scoping is off" in capsys.readouterr().out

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
