# -*- coding: utf-8 -*-

"""
What three users are answered through the tool, against a warehouse that is a
dict: SQLite has no roles to switch and no row access policy. The guard, the
role decision and ``answer`` itself are the real ones; only ``fetch_rows`` is
scripted, to answer by the role a query ran as.
"""

import re
import types

import pytest

from agent_app import cli
from agent_app import scope_check as s
from agent_app.audit_check import FAIL, PASS
from agent_app.mcp_server.warehouse import WarehouseDeps
from agent_app.sql_utils import QueryRows
from agent_app.tenant_access import TenantAccess

SERVICE, ACME = "SHOP_RO", "SHOP_TENANT_ACME"
REQUESTS = {"acme": 40, "globex": 25, "initech": 35}


class Warehouse:
    """
    ``sees``: the tenants the row access policy shows each role (None is the
    connection's own). The switches below each break it one way.
    """

    def __init__(self, requests=None):
        self.requests = dict(REQUESTS if requests is None else requests)
        self.sees = {None: set(self.requests), ACME: {"acme"}}
        #: The policy filters a listing but not a query that names a tenant.
        self.named_leaks = False
        #: A role, once taken, stays on the connection for the next query.
        self.role_sticks = False
        #: The statement that names a tenant matches nobody's rows.
        self.named_matches_nothing = False
        #: The policy is on the listing and missing from a plain count.
        self.count_leaks = False
        #: A tenant's role is shown this share of its own rows.
        self.share = 1.0
        self.ran_as, self._stuck = [], None

    def fetch_rows(self, engine, sql, max_rows, timeout_seconds=None, role=None, restore_role=None, params=None):
        if self.role_sticks:
            role = self._stuck = role or self._stuck
        self.ran_as.append(role)
        visible = {t: n for t, n in self.requests.items() if t in self.sees[role]}
        if role is not None:
            visible = {t: int(n * self.share) for t, n in visible.items()}
        named = re.search(r"tenant_id\s*=\s*'([^']+)'", sql, re.I)
        if named:
            source = self.requests if self.named_leaks else visible
            count = 0 if self.named_matches_nothing else source.get(named.group(1), 0)
            return QueryRows(["requests"], [[count]], False)
        if re.search(r"group\s+by", sql, re.I):
            return QueryRows(["tenant_id", "requests"], [[t, n] for t, n in sorted(visible.items())], False)
        counted = self.requests if self.count_leaks else visible
        return QueryRows(["requests"], [[sum(counted.values())]], False)


SETTINGS = dict(
    internal_role=SERVICE,
    user_roles={s.TENANT_LOGIN: ACME},
    internal_users=frozenset({s.ANALYST_LOGIN}),
    configured=True,
)
#: The role a deployment names for the logins it does not know.
VISITOR = "SHOP_VISITOR"


def access(**changes):
    return TenantAccess(**{**SETTINGS, **changes})


class Mistaken(TenantAccess):
    """Answers the login nothing is mapped for as it answers the tenant's."""

    def role_for(self, user_id):
        return super().role_for(s.TENANT_LOGIN if user_id == s.STRANGER_LOGIN else user_id)


@pytest.fixture
def warehouse(monkeypatch):
    world = Warehouse()
    monkeypatch.setattr("agent_app.mcp_server.warehouse.fetch_rows", world.fetch_rows)
    return world


def deps(tenant_access=None, **changes):
    from agent_app.paths import path_enum
    from agent_app.semantic_layer.api import load_registry

    def never(*args):
        raise AssertionError("the check brings its own writer and audit log")

    return WarehouseDeps(
        engine=types.SimpleNamespace(dialect=types.SimpleNamespace(name="snowflake")),
        registry=load_registry(path_enum.dir_semantic_layer),
        schema="",
        allowed_tables={"service_requests"},
        writer=never,
        audit=never,
        target_dialect="snowflake",
        tenant_access=tenant_access or access(),
        **changes,
    )


def failures(report):
    return [line.text for line in report.lines if line.level == FAIL]


class TestAScopeThatHolds:
    def test_every_line_passes(self, warehouse):
        report = s.check_tenant_scope(deps())
        assert report.ok and failures(report) == []
        assert [line.level for line in report.lines].count(PASS) == 7
        text = s.render(report)
        assert "sees 3 tenants, 100 requests" in text
        assert f"(as {ACME}) sees one tenant (tenant_id acme) and all 40 of its requests" in text
        assert "is answered 40, not 100" in text
        assert "tenant_id globex's requests by name, scope-check-tenant is answered 0; the analyst, asked the same, 25" in text
        assert text.endswith("Each user is answered with their own tenant.")

    def test_with_a_default_role_a_login_nothing_maps_is_answered_as_it(self, warehouse):
        """A deployment whose visitors are one tenant's customers: answered, as that role, with that tenant."""
        warehouse.sees[VISITOR] = {"initech"}
        report = s.check_tenant_scope(deps(access(default_role=VISITOR)))
        assert report.ok and [line.level for line in report.lines].count(PASS) == 7
        text = s.render(report)
        assert (f"scope-check-nobody, a login nothing is mapped for, is answered as the default role {VISITOR}: "
                "one tenant (tenant_id initech) and all 35 of its requests") in text
        assert f"({ACME} for scope-check-tenant) and the default role for scope-check-nobody" in text
        # analyst, tenant x3, analyst, the stranger as the default role, analyst
        assert warehouse.ran_as == [None, ACME, ACME, ACME, None, VISITOR, None]

    def test_with_only_a_default_role_the_tenants_login_is_a_visitor_too(self, warehouse):
        """The deployed arrangement: no login is mapped by name, everyone unknown is the demo tenant's."""
        warehouse.sees[VISITOR] = {"acme"}
        report = s.check_tenant_scope(deps(access(user_roles={}, default_role=VISITOR)))
        assert report.ok and f"scope-check-tenant (as {VISITOR}) sees one tenant (tenant_id acme)" in s.render(report)

    def test_the_tenants_queries_ran_as_its_role_and_the_analysts_as_the_connections(self, warehouse):
        s.check_tenant_scope(deps())
        # analyst, tenant, tenant, tenant, analyst, (the stranger: no query), analyst
        assert warehouse.ran_as == [None, ACME, ACME, ACME, None, None]

    def test_a_kill_switch_and_the_fast_path_do_not_change_what_is_asked(self, warehouse, monkeypatch):
        from agent_app.switches import Switches

        asked_with, answer = [], s.answer

        def spy(deps, **question):
            asked_with.append(deps.fast_path)
            return answer(deps, **question)

        monkeypatch.setattr(s, "answer", spy)
        report = s.check_tenant_scope(deps(fast_path=True, switches=lambda: Switches(killed="maintenance")))
        assert report.ok
        # Every question ran the scripted statement, none a compiled one.
        assert asked_with == [False] * 7

    def test_a_role_asked_what_it_sees_first_is_still_asked(self, warehouse):
        asked = []
        report = s.check_tenant_scope(deps(verify_role=lambda role: asked.append(role)))
        assert report.ok and set(asked) == {ACME}


class TestAScopeThatDoesNot:
    def test_a_tenants_role_the_policy_shows_everything(self, warehouse):
        warehouse.sees[ACME] = set(REQUESTS)
        report = s.check_tenant_scope(deps())
        assert failures(report) == [f"scope-check-tenant (as {ACME}) sees 3 tenants where it is mapped to one"]

    def test_a_tenants_role_that_sees_part_of_its_tenant(self, warehouse):
        warehouse.share = 0.5
        report = s.check_tenant_scope(deps())
        assert not report.ok
        assert failures(report)[0] == (
            f"scope-check-tenant (as {ACME}) sees 20 requests of tenant_id acme; the analyst sees 40"
        )

    def test_a_tenants_role_that_sees_nothing(self, warehouse):
        warehouse.sees[ACME] = set()
        report = s.check_tenant_scope(deps())
        assert len(failures(report)) == 1 and "was not answered with its tenant's rows: empty" in failures(report)[0]

    def test_a_policy_that_a_query_naming_a_tenant_gets_past(self, warehouse):
        warehouse.named_leaks = True
        report = s.check_tenant_scope(deps())
        assert failures(report) == [
            "Asked for tenant_id globex's requests by name, scope-check-tenant is answered 25"
        ]

    def test_a_count_with_no_filter_that_counts_everyone(self, warehouse):
        warehouse.count_leaks = True
        report = s.check_tenant_scope(deps())
        assert failures(report) == [
            "Counting every request, scope-check-tenant is answered 100; its tenant has 40"
        ]

    def test_a_zero_nobody_would_get_rows_for_is_not_a_pass(self, warehouse):
        """The statement that names the other tenant has to count its rows for the analyst."""
        warehouse.named_matches_nothing = True
        report = s.check_tenant_scope(deps())
        assert len(failures(report)) == 1
        assert "counts 0 for the analyst, not its 25 requests" in failures(report)[0]

    def test_a_role_left_on_the_connection(self, warehouse):
        warehouse.role_sticks = True
        report = s.check_tenant_scope(deps())
        assert any("no longer sees what it saw" in f for f in failures(report))

    def test_a_login_nothing_maps_that_is_answered_where_no_default_role_is_named(self, warehouse):
        report = s.check_tenant_scope(deps(Mistaken(**SETTINGS)))
        assert len(failures(report)) == 2
        assert failures(report)[0].startswith("scope-check-nobody, a login nothing is mapped for, was answered: ok")
        assert failures(report)[1].startswith("The audit rows do not say who ran as what")

    def test_a_default_role_that_sees_more_than_one_tenant(self, warehouse):
        """Every visitor is answered as it: the widest mistake a scoped deployment can make."""
        warehouse.sees[VISITOR] = set(REQUESTS)
        report = s.check_tenant_scope(deps(access(default_role=VISITOR)))
        assert failures(report) == [
            f"scope-check-nobody (as the default role {VISITOR}) sees 3 tenants, or not all of one: "
            "{'acme': 40, 'globex': 25, 'initech': 35}"
        ]

    def test_a_default_role_that_sees_nothing_or_is_refused(self, warehouse):
        warehouse.sees[VISITOR] = set()
        report = s.check_tenant_scope(deps(access(default_role=VISITOR)))
        # No rows is not an answer, and the audit row says so too.
        assert failures(report)[0].startswith(
            f"scope-check-nobody, a login nothing is mapped for, was not answered as the default role {VISITOR}: empty"
        ) and len(failures(report)) == 2
        refusing = deps(access(default_role=VISITOR), verify_role=lambda role: "it sees every tenant" if role == VISITOR else None)
        report = s.check_tenant_scope(refusing)
        assert failures(report)[0].startswith(
            f"scope-check-nobody, a login nothing is mapped for, was not answered as the default role {VISITOR}: blocked"
        )

    def test_a_stranger_answered_as_another_role_than_the_default(self, warehouse):
        report = s.check_tenant_scope(deps(Mistaken(**{**SETTINGS, "default_role": VISITOR})))
        assert failures(report)[0] == (
            f"scope-check-nobody, a login nothing is mapped for, was answered as {ACME}, not the default role {VISITOR}"
        )

    def test_a_tenant_login_that_is_mapped_to_nothing(self, warehouse):
        report = s.check_tenant_scope(deps(access(user_roles={})))
        assert len(failures(report)) == 1
        assert "scope-check-tenant was not answered with its tenant's rows: blocked: Refused: no tenant access" in failures(report)[0]

    def test_a_role_the_warehouse_check_refuses(self, warehouse):
        report = s.check_tenant_scope(deps(verify_role=lambda role: f"{role} sees every tenant"))
        assert f"blocked: Refused: {ACME} sees every tenant." in failures(report)[0]

    def test_an_analyst_who_is_not_one_stops_the_check(self, warehouse):
        report = s.check_tenant_scope(deps(access(internal_users=frozenset())))
        assert len(report.lines) == 1 and report.lines[0].level == FAIL
        assert "got no rows to compare with: blocked" in report.lines[0].text

    def test_one_tenant_in_the_whole_warehouse_proves_nothing(self, monkeypatch):
        world = Warehouse({"acme": 40})
        monkeypatch.setattr("agent_app.mcp_server.warehouse.fetch_rows", world.fetch_rows)
        report = s.check_tenant_scope(deps())
        assert failures(report) == [
            "scope-check-analyst (an internal analyst) sees 1 tenant(s): with fewer than two there is "
            "no other tenant to be kept from"
        ]

    def test_a_tenant_id_that_cannot_be_written_into_a_statement_is_not_asked_for(self, monkeypatch):
        world = Warehouse({"acme": 40, "x' OR '1'='1": 5})
        monkeypatch.setattr("agent_app.mcp_server.warehouse.fetch_rows", world.fetch_rows)
        report = s.check_tenant_scope(deps())
        assert any("No other tenant's id could be written into a statement" in f for f in failures(report))
        assert s.render(report).endswith("1 to fix.")


class TestCommand:
    @staticmethod
    def configure(monkeypatch, tenant_access, built=None):
        import agent_app.mcp_server.server as server

        config = types.SimpleNamespace(tenant_access=tenant_access)
        monkeypatch.setattr("agent_app.one.api.one.config", config, raising=False)

        def build_deps(writer=None, audit=None):
            # Both given: nothing may ask for a model or the audit role.
            assert writer is not None and audit is not None
            if built is not None:
                built.append(True)
            return deps(tenant_access)

        monkeypatch.setattr(server, "build_deps", build_deps)

    def test_an_unscoped_configuration_is_told_what_to_run_it_with(self, monkeypatch):
        self.configure(monkeypatch, TenantAccess(internal_role=SERVICE, unscoped=True))
        with pytest.raises(SystemExit) as stopped:
            cli.Cli().check_tenant_scope()
        assert 'TENANT_SCOPE=on TENANT_ROLE_MAP="scope-check-tenant=CITYPULSE_TENANT_DEMO"' in str(stopped.value)

    def test_nothing_is_built_without_an_analyst_to_compare_with(self, monkeypatch):
        built = []
        self.configure(monkeypatch, access(internal_users=frozenset()), built)
        with pytest.raises(SystemExit) as stopped:
            cli.Cli().check_tenant_scope()
        assert "is not named in TENANT_INTERNAL_USERS" in str(stopped.value) and built == []

    def test_it_exits_0_when_scope_holds_and_1_when_it_does_not(self, monkeypatch, warehouse, capsys):
        self.configure(monkeypatch, access())
        with pytest.raises(SystemExit) as stopped:
            cli.Cli().check_tenant_scope()
        assert stopped.value.code == 0
        assert "Each user is answered with their own tenant." in capsys.readouterr().out

        warehouse.sees[ACME] = set(REQUESTS)
        with pytest.raises(SystemExit) as stopped:
            cli.Cli().check_tenant_scope()
        assert stopped.value.code == 1
        assert "1 to fix." in capsys.readouterr().out

    def test_other_logins_can_be_named(self, monkeypatch, warehouse, capsys):
        self.configure(monkeypatch, access(user_roles={"dana": ACME}, internal_users=frozenset({"lee"})))
        with pytest.raises(SystemExit) as stopped:
            cli.Cli().check_tenant_scope(tenant_login="dana", analyst_login="lee")
        assert stopped.value.code == 0
        assert f"dana (as {ACME}) sees one tenant" in capsys.readouterr().out
