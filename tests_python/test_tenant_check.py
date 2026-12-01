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
    EVERY_TENANT,
    NO_TENANT,
    OK,
    SERVICE_ROLE,
    RoleVerifier,
    check_tenant_roles,
    render,
)


@pytest.fixture
def fetches(monkeypatch):
    """
    Answer the tenant count per role from ``seen``: a number, or an error
    message for a role that cannot be taken. ``None`` is the service role.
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
        return QueryRows(["n"], [[answer]], False)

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
