# -*- coding: utf-8 -*-

"""
Who runs as which role. Fictional roles throughout.
"""

import pytest

from agent_app.tenant_access import (
    NOT_CONFIGURED,
    RoleDirectory,
    TenantAccess,
    check_role_name,
    parse_role_map,
    parse_scope,
)


def test_scope_switched_off_switches_nothing():
    """A deployment serving internal staff only, and saying so: everyone is the connection's role."""
    access = TenantAccess(internal_role="SHOP_RO", unscoped=True)
    assert not access.enabled
    for user in ("ada", "", None, "anonymous"):
        decision = access.role_for(user)
        assert (decision.role, decision.switch, decision.refused) == (None, False, None)


def test_nothing_configured_refuses_everyone():
    """
    Fail closed: no map and no word that there should be none is what a lost
    configuration looks like, so it must not be what serving everyone looks like.
    """
    access = TenantAccess(internal_role="SHOP_RO")
    assert not access.enabled and not access.unscoped
    for user in ("ada", "", None, "anonymous"):
        decision = access.role_for(user)
        assert (decision.role, decision.switch, decision.refused) == (None, False, NOT_CONFIGURED)
    assert "TENANT_SCOPE=off" in NOT_CONFIGURED


def test_scope_on_with_nobody_mapped_refuses_each_user_by_name():
    access = TenantAccess(internal_role="SHOP_RO", configured=True)
    assert access.enabled and "'ada'" in access.role_for("ada").refused


@pytest.mark.parametrize("text, scope", [(None, None), ("", None), ("  ", None), ("on", "on"), (" OFF ", "off")])
def test_parse_scope(text, scope):
    assert parse_scope(text) == scope


@pytest.mark.parametrize("text", ["true", "0", "disabled", "on,off"])
def test_parse_scope_rejects_anything_but_on_and_off(text):
    """A switch this consequential is not guessed at: "false" must not read as either."""
    with pytest.raises(ValueError, match="TENANT_SCOPE"):
        parse_scope(text)


def test_mapped_user_runs_as_their_role():
    access = TenantAccess(internal_role="SHOP_RO", user_roles={"ada": "SHOP_PLANT_NORTH"})
    decision = access.role_for("ada")
    assert (decision.role, decision.switch, decision.refused) == ("SHOP_PLANT_NORTH", True, None)


def test_an_internal_user_runs_as_the_connection_with_no_switch():
    access = TenantAccess(internal_role="SHOP_RO", internal_users=frozenset({"bo"}))
    assert access.enabled
    decision = access.role_for("bo")
    assert (decision.role, decision.switch, decision.refused) == ("SHOP_RO", False, None)
    # Naming the analysts scopes everyone else: with no map for them, refused.
    assert access.role_for("ada").refused and access.role_for(None).refused
    assert access.role_for("Bo").refused  # logins are matched as written, like the map
    assert decision.internal and access.connection_role == "SHOP_RO" and access.internal_run_as == {}


def test_with_a_login_role_an_internal_user_switches_to_the_analysts_role():
    """The connection sees no tenant, so seeing every tenant is a switch like any other user's."""
    access = TenantAccess(internal_role="SHOP_ANALYST", login_role="SHOP_LOGIN", internal_users=frozenset({"bo"}))
    decision = access.role_for("bo")
    assert (decision.role, decision.switch, decision.internal, decision.refused) == ("SHOP_ANALYST", True, True, None)
    assert access.connection_role == "SHOP_LOGIN"
    assert access.internal_run_as == dict(role="SHOP_ANALYST", restore_role="SHOP_LOGIN")
    # Being named is still the one way to it.
    assert access.role_for("ada").refused and access.role_for(None).refused


def test_with_a_connection_of_their_own_the_analysts_role_is_never_switched_to_for_a_reference():
    """Who is an analyst is decided as before; where their query runs is the tools server's."""
    access = TenantAccess(
        internal_role="SHOP_ANALYST", login_role="SHOP_LOGIN", internal_connection=True,
        internal_users=frozenset({"bo"}),
    )
    assert access.internal_run_as == {} and access.connection_role == "SHOP_LOGIN"
    decision = access.role_for("bo")
    assert (decision.role, decision.switch, decision.internal, decision.refused) == ("SHOP_ANALYST", True, True, None)
    assert access.role_for("ada").refused and access.role_for(None).refused


def test_with_a_login_role_the_map_cannot_hand_out_the_analysts_role():
    access = TenantAccess(
        internal_role="SHOP_ANALYST", login_role="SHOP_LOGIN",
        user_roles={"mallory": "shop_analyst", "ada": "SHOP_PLANT_NORTH"},
    )
    refused = access.role_for("mallory")
    assert refused.role is None and "internal analysts' role shop_analyst" in refused.refused
    ada = access.role_for("ada")
    assert (ada.role, ada.switch, ada.internal) == ("SHOP_PLANT_NORTH", True, False)


@pytest.mark.parametrize("role", ["SHOP_RO", "shop_ro", "Shop_Ro"])
def test_the_map_cannot_hand_out_the_internal_role(role):
    """
    One wrong role in one row must not make a customer's user an analyst over
    every tenant; the warehouse folds case, so the spelling does not matter.
    """
    access = TenantAccess(internal_role="SHOP_RO", user_roles={"bo": role})
    decision = access.role_for("bo")
    assert (decision.role, decision.switch) == (None, False)
    assert "service role" in decision.refused and "TENANT_INTERNAL_USERS" in decision.refused


def test_a_default_of_the_internal_role_refuses_everyone_unmapped():
    access = TenantAccess(internal_role="SHOP_RO", user_roles={"ada": "SHOP_PLANT_NORTH"}, default_role="SHOP_RO")
    assert access.role_for("ada").role == "SHOP_PLANT_NORTH"
    assert "service role" in access.role_for("cy").refused and "service role" in access.role_for(None).refused


def test_a_role_table_row_cannot_hand_out_the_internal_role():
    """Whoever may write the role table decides which tenant a user sees, not whether they see all of them."""
    rows = RoleDirectory(lambda: [("ada", "SHOP_PLANT_NORTH"), ("mallory", "SHOP_RO")])
    access = TenantAccess(internal_role="SHOP_RO", user_roles=rows, configured=True)
    assert access.role_for("ada").role == "SHOP_PLANT_NORTH"
    assert "service role" in access.role_for("mallory").refused


@pytest.mark.parametrize("role", ["SHOP_LOADER", "shop_loader", "ACCOUNTADMIN", "sysadmin", "SecurityAdmin"])
def test_the_map_cannot_hand_out_any_role_the_policy_lets_through(role):
    """
    The service role is one name in the policy's list. The loader's is another,
    listed by the deployment; the account's administrators need no listing.
    """
    access = TenantAccess(
        internal_role="SHOP_RO", user_roles={"bo": role}, cross_tenant_roles=frozenset({"SHOP_LOADER"})
    )
    decision = access.role_for("bo")
    assert (decision.role, decision.switch) == (None, False)
    assert "shows every tenant" in decision.refused


def test_a_role_table_row_or_a_default_cannot_hand_one_out_either():
    rows = RoleDirectory(lambda: [("ada", "SHOP_PLANT_NORTH"), ("mallory", "shop_loader")])
    access = TenantAccess(
        internal_role="SHOP_RO", user_roles=rows, configured=True, default_role="SYSADMIN",
        cross_tenant_roles=frozenset({"SHOP_LOADER"}),
    )
    assert access.role_for("ada").role == "SHOP_PLANT_NORTH"
    assert "shows every tenant" in access.role_for("mallory").refused
    assert "shows every tenant" in access.role_for("someone-new").refused


def test_parse_roles_folds_case_and_checks_names():
    from agent_app.tenant_access import parse_roles

    assert parse_roles(" shop_loader, SYSADMIN ,") == {"SHOP_LOADER", "SYSADMIN"}
    assert parse_roles(None) == frozenset()
    with pytest.raises(ValueError):
        parse_roles("SHOP LOADER; DROP")


def test_with_no_internal_role_nothing_is_mistaken_for_it():
    """PostgreSQL: the connection has no role to name, so no mapped role can be it."""
    access = TenantAccess(internal_role=None, user_roles={"ada": "SHOP_PLANT_NORTH"})
    assert access.role_for("ada").role == "SHOP_PLANT_NORTH"


def test_parse_logins():
    from agent_app.tenant_access import parse_logins

    assert parse_logins(" alice, Bob ,,") == frozenset({"alice", "Bob"})
    assert parse_logins(None) == parse_logins("") == frozenset()


def test_unmapped_user_gets_the_default_role():
    access = TenantAccess(internal_role="SHOP_RO", user_roles={"ada": "SHOP_PLANT_NORTH"}, default_role="SHOP_GUEST")
    assert access.role_for("cy").role == "SHOP_GUEST"
    assert access.role_for(None).role == "SHOP_GUEST"


def test_unmapped_user_without_a_default_is_refused():
    """Fail closed: an unknown user is not an internal one."""
    access = TenantAccess(internal_role="SHOP_RO", user_roles={"ada": "SHOP_PLANT_NORTH"})
    for user in ("cy", "", None):
        decision = access.role_for(user)
        assert decision.role is None and decision.refused
    assert "anonymous" in access.role_for(None).refused


def test_a_default_role_alone_enables_scope():
    access = TenantAccess(internal_role="SHOP_RO", default_role="SHOP_GUEST")
    assert access.enabled
    assert access.role_for("anyone").role == "SHOP_GUEST"


class TestRoleDirectory:
    """A map read from somewhere that can change, refreshed on a clock."""

    @staticmethod
    def directory(rows, **kwargs):
        from agent_app.tenant_access import RoleDirectory

        reads = []

        def source():
            reads.append(1)
            result = rows[0]
            if isinstance(result, Exception):
                raise result
            return result

        clock = {"t": 0.0}
        errors = []
        d = RoleDirectory(source, ttl_seconds=300, clock=lambda: clock["t"], on_error=errors.append, **kwargs)
        return d, reads, clock, errors

    def test_reads_once_per_ttl(self):
        rows = [[("ada", "SHOP_PLANT_NORTH")]]
        d, reads, clock, _ = self.directory(rows)
        assert d["ada"] == "SHOP_PLANT_NORTH" and d.get("bo") is None and len(d) == 1
        assert len(reads) == 1
        rows[0] = [("ada", "SHOP_PLANT_NORTH"), ("bo", "SHOP_RO")]
        assert "bo" not in d and len(reads) == 1  # still cached
        clock["t"] = 301
        assert d["bo"] == "SHOP_RO" and len(reads) == 2

    def test_overrides_win_and_count_as_mapped(self):
        d, _, _, _ = self.directory([[("ada", "SHOP_PLANT_NORTH")]], overrides={"ada": "SHOP_RO", "cy": "SHOP_GUEST"})
        assert d["ada"] == "SHOP_RO" and d["cy"] == "SHOP_GUEST" and set(d) == {"ada", "cy"}

    def test_a_failed_read_keeps_the_last_good_map(self):
        rows = [[("ada", "SHOP_PLANT_NORTH")]]
        d, _, clock, errors = self.directory(rows)
        assert d["ada"] == "SHOP_PLANT_NORTH"
        rows[0] = RuntimeError("warehouse down")
        clock["t"] = 301
        assert d["ada"] == "SHOP_PLANT_NORTH" and len(errors) == 1

    def test_before_any_good_read_nobody_is_mapped(self):
        """
        Fail closed: a table that cannot be read maps nobody, and with no
        default role nobody runs a query. The empty map must not pass for
        "no map configured", which would run everyone as the service role.
        """
        rows = [RuntimeError("warehouse down")]
        d, _, clock, errors = self.directory(rows)
        assert len(d) == 0 and errors
        access = TenantAccess(internal_role="SHOP_RO", user_roles=d, configured=True)
        assert access.enabled
        decision = access.role_for("ada")
        assert decision.role is None and decision.switch is False and decision.refused
        with_default = TenantAccess(internal_role="SHOP_RO", user_roles=d, default_role="SHOP_GUEST", configured=True)
        assert with_default.role_for("ada").role == "SHOP_GUEST"
        # Once the table can be read, the same access object maps ada.
        rows[0] = [("ada", "SHOP_PLANT_NORTH")]
        clock["t"] = 301
        assert access.role_for("ada").role == "SHOP_PLANT_NORTH"

    def test_an_unconfigured_empty_map_is_not_scope_and_not_permission(self):
        """An empty map nobody declared is nothing configured: no scope to apply, and nobody runs."""
        d, _, _, _ = self.directory([[]])
        access = TenantAccess(internal_role="SHOP_RO", user_roles=d)
        assert not access.enabled and access.role_for("ada").refused

    def test_a_bad_role_name_in_the_table_fails_the_read(self):
        rows = [[("ada", "SHOP RO; DROP")]]
        d, _, _, errors = self.directory(rows)
        assert len(d) == 0 and "not a plain identifier" in str(errors[0])

    def test_refresh_forces_the_next_read(self):
        rows = [[("ada", "SHOP_PLANT_NORTH")]]
        d, reads, _, _ = self.directory(rows)
        d["ada"]
        d.refresh()
        d["ada"]
        assert len(reads) == 2


def test_parse_role_map():
    assert parse_role_map(None) == {}
    assert parse_role_map(" , ") == {}
    assert parse_role_map("ada=SHOP_PLANT_NORTH, Bo = SHOP_RO,") == {"ada": "SHOP_PLANT_NORTH", "Bo": "SHOP_RO"}


@pytest.mark.parametrize("text", ["ada", "=SHOP_RO", "ada=SHOP RO", "ada=SHOP_RO; DROP"])
def test_parse_role_map_rejects(text):
    with pytest.raises(ValueError):
        parse_role_map(text)


@pytest.mark.parametrize("name", ["SHOP_RO", "shop_ro", "_X$1"])
def test_role_names_are_identifiers(name):
    assert check_role_name(name) == name


@pytest.mark.parametrize("name", ["", "1ROLE", "A B", "A;B", "A--", "A\"B", None])
def test_role_names_that_are_not_identifiers_are_refused(name):
    with pytest.raises(ValueError):
        check_role_name(name)
