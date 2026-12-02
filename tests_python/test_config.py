# -*- coding: utf-8 -*-

"""
Test for Config.

Signature-level only: build a Config, touch every property and method, and check
the shape of what comes back. No environment mutation, no network, no I/O.
"""

import pytest

from agent_app.config import SCHEMA_NAME_PATTERN, Config
from agent_app.runtime import runtime


class TestConfig:
    def test_defaults(self):
        """A bare Config() fills in the selected provider's default model.

        The default is ``openai`` rather than ``bedrock`` on purpose: it needs
        one API key and no cloud account, which is the lowest barrier for
        someone opening this repo for the first time.
        """
        config = Config()
        assert config.llm_provider == "openai"
        assert config.model_id  # filled in by __post_init__

    def test_sql_writer_defaults(self):
        """The writer falls back to the agent's model, at temperature 0."""
        config = Config(model_id="m")
        assert config.sql_writer_model_id == "m"
        assert config.sql_writer_temperature == 0.0
        assert Config(model_id="m", sql_writer_model_id="w").sql_writer_model_id == "w"
        assert config.sql_writer_provider == config.llm_provider

    def test_sql_writer_on_another_provider_gets_that_providers_default(self):
        """The agent's model ID means nothing to a different provider."""
        from agent_app.constants import DEFAULT_MODEL_ID

        config = Config(llm_provider="bedrock", model_id="nova", sql_writer_provider=" Anthropic ")
        assert config.sql_writer_provider == "anthropic"
        assert config.sql_writer_model_id == DEFAULT_MODEL_ID["anthropic"]

    def test_judge_prefers_another_model_family_with_a_key(self):
        """The judge should not grade its own family's answers."""
        config = Config(llm_provider="anthropic", anthropic_api_key="a", openai_api_key="o")
        assert config.eval_judge_provider == "openai"
        assert not config.judge_is_self_graded

    def test_judge_skips_families_the_agent_or_writer_use(self):
        config = Config(
            llm_provider="anthropic",
            sql_writer_provider="openai",
            anthropic_api_key="a",
            openai_api_key="o",
            google_api_key="g",
        )
        assert config.eval_judge_provider == "google"

    def test_judge_without_another_key_falls_back_to_the_writer_and_says_so(self):
        config = Config(llm_provider="anthropic", anthropic_api_key="a")
        assert (config.eval_judge_provider, config.eval_judge_model_id) == (
            config.sql_writer_provider,
            config.sql_writer_model_id,
        )
        assert config.judge_is_self_graded

    def test_the_judge_has_its_own_temperature(self, monkeypatch):
        """0 unless told otherwise; "none" sends nothing, for a model that takes none."""
        assert Config.new_from_env_var().eval_judge_temperature == 0.0
        monkeypatch.setenv("EVAL_JUDGE_TEMPERATURE", "none")
        assert Config.new_from_env_var().eval_judge_temperature is None

    def test_explicit_judge_is_kept(self):
        config = Config(llm_provider="anthropic", eval_judge_provider=" Anthropic ", openai_api_key="o")
        assert config.eval_judge_provider == "anthropic"
        assert config.judge_is_self_graded

    @pytest.mark.parametrize(
        "provider, model_id, family",
        [
            ("anthropic", "claude-x", "anthropic"),
            ("openai", None, "openai"),
            ("bedrock", "us.anthropic.claude-sonnet-x", "anthropic"),
            ("bedrock", "us.amazon.nova-lite-v1:0", "amazon"),
            ("bedrock", "meta.llama3-70b", "meta"),
        ],
    )
    def test_model_family(self, provider, model_id, family):
        from agent_app.config import model_family

        assert model_family(provider, model_id) == family

    def test_bedrock_claude_agent_is_graded_as_anthropic(self):
        """Claude on Bedrock is still Claude: an Anthropic judge would be self-grading."""
        config = Config(
            llm_provider="bedrock",
            model_id="us.anthropic.claude-sonnet-x",
            anthropic_api_key="a",
        )
        assert config.eval_judge_provider == "bedrock"
        assert config.judge_is_self_graded

    def test_tenant_access_with_nothing_set_refuses(self):
        """Not set is not off: a Config that lost its environment must not serve everyone."""
        access = Config(warehouse="snowflake", snowflake_role="SHOP_RO").tenant_access
        assert not access.enabled and not access.unscoped and access.internal_role == "SHOP_RO"
        assert access.role_for("ada").refused
        assert Config().tenant_access.internal_role is None  # postgres: no role in the connection

    def test_tenant_scope_off_is_everyone_internal(self):
        access = Config(warehouse="snowflake", snowflake_role="SHOP_RO", tenant_scope=" Off ").tenant_access
        assert access.unscoped and not access.enabled
        assert access.role_for("ada") == access.role_for(None)
        assert access.role_for("ada").refused is None and not access.role_for("ada").switch

    def test_tenant_scope_on_with_no_map_refuses_everyone(self):
        access = Config(warehouse="snowflake", snowflake_role="SHOP_RO", tenant_scope="on").tenant_access
        assert access.enabled and not access.unscoped and access.role_for("ada").refused

    @pytest.mark.parametrize(
        "mapping, named",
        [
            (dict(tenant_role_map={"ada": "SHOP_PLANT_NORTH"}), "TENANT_ROLE_MAP"),
            (dict(tenant_default_role="SHOP_GUEST"), "TENANT_DEFAULT_ROLE"),
            (dict(tenant_role_table="AUDIT.USER_ROLE_ACCESS"), "TENANT_ROLE_TABLE"),
            (dict(tenant_internal_users=frozenset({"bo"})), "TENANT_INTERNAL_USERS"),
            (dict(tenant_internal_role="SHOP_ANALYST"), "TENANT_INTERNAL_ROLE"),
        ],
    )
    def test_tenant_scope_off_beside_a_map_is_an_error(self, mapping, named):
        """A map that is set and ignored looks, to whoever set it, like scope that is on."""
        with pytest.raises(ValueError, match=f"TENANT_SCOPE is off but {named}"):
            Config(tenant_scope="off", **mapping)

    def test_tenant_scope_must_be_on_or_off(self):
        with pytest.raises(ValueError, match="TENANT_SCOPE"):
            Config(tenant_scope="false")
        assert Config(tenant_scope="").tenant_scope is None

    def test_tenant_access_from_the_map(self):
        config = Config(
            warehouse="snowflake", snowflake_role="SHOP_RO",
            tenant_role_map={"ada": "SHOP_PLANT_NORTH"}, tenant_default_role="SHOP_GUEST",
        )
        access = config.tenant_access
        assert access.enabled
        assert access.role_for("ada").role == "SHOP_PLANT_NORTH"
        assert access.role_for("cy").role == "SHOP_GUEST"

    def test_internal_users_run_as_the_service_role_and_scope_everyone_else(self):
        config = Config(
            warehouse="snowflake", snowflake_role="SHOP_RO",
            tenant_role_map={"ada": "SHOP_PLANT_NORTH"}, tenant_internal_users={"bo"},
        )
        access = config.tenant_access
        bo = access.role_for("bo")
        assert (bo.role, bo.switch, bo.refused) == ("SHOP_RO", False, None)
        assert access.role_for("ada").role == "SHOP_PLANT_NORTH" and access.role_for("cy").refused
        only = Config(warehouse="snowflake", snowflake_role="SHOP_RO", tenant_internal_users={"bo"}).tenant_access
        assert only.enabled and only.role_for("ada").refused

    @pytest.mark.parametrize("role", ["SHOP_RO", "shop_ro"])
    def test_the_map_may_not_name_the_service_role(self, role):
        """Caught when the process starts, not when that user asks their first question."""
        with pytest.raises(ValueError, match="TENANT_ROLE_MAP maps 'ada' to the service role"):
            Config(warehouse="snowflake", snowflake_role="SHOP_RO", tenant_role_map={"ada": role})

    def test_the_default_may_not_be_the_service_role(self):
        with pytest.raises(ValueError, match="TENANT_DEFAULT_ROLE is the service role"):
            Config(warehouse="snowflake", snowflake_role="SHOP_RO", tenant_default_role="SHOP_RO")

    SCOPED = dict(warehouse="snowflake", snowflake_role="SHOP_LOGIN", tenant_internal_role="SHOP_ANALYST")

    def test_with_an_internal_role_the_connection_is_a_login_role_and_analysts_switch(self):
        access = Config(**self.SCOPED, tenant_internal_users={"bo"}, tenant_role_map={"ada": "SHOP_PLANT_NORTH"}).tenant_access
        assert (access.internal_role, access.login_role, access.connection_role) == ("SHOP_ANALYST", "SHOP_LOGIN", "SHOP_LOGIN")
        bo = access.role_for("bo")
        assert (bo.role, bo.switch, bo.internal) == ("SHOP_ANALYST", True, True)
        assert access.internal_run_as == dict(role="SHOP_ANALYST", restore_role="SHOP_LOGIN")
        # Without one nothing changed: the connection's own role is the analysts'.
        plain = Config(warehouse="snowflake", snowflake_role="SHOP_RO", tenant_internal_users={"bo"}).tenant_access
        assert plain.login_role is None and plain.internal_run_as == {}

    def test_the_internal_role_alone_does_not_configure_scope(self):
        """It says how analysts run, not who is one: with nothing else set, everyone is still refused."""
        access = Config(**self.SCOPED).tenant_access
        assert not access.enabled and access.role_for("bo").refused

    def test_the_internal_role_is_not_the_connections_own(self):
        with pytest.raises(ValueError, match="TENANT_INTERNAL_ROLE is SNOWFLAKE_ROLE itself"):
            Config(warehouse="snowflake", snowflake_role="SHOP_RO", tenant_internal_role="shop_ro")

    def test_the_internal_role_needs_a_warehouse_with_roles(self):
        with pytest.raises(ValueError, match="TENANT_INTERNAL_ROLE is set but WAREHOUSE is not snowflake"):
            Config(tenant_internal_role="SHOP_ANALYST")
        with pytest.raises(ValueError, match="TENANT_INTERNAL_ROLE"):
            Config(warehouse="snowflake", snowflake_role="SHOP_LOGIN", tenant_internal_role="SHOP ANALYST")

    @pytest.mark.parametrize("scope", [None, "off", "on"])
    @pytest.mark.parametrize("role", ["SHOP_ANALYST", "shop_analyst", "SYSADMIN"])
    def test_the_connection_does_not_log_in_as_another_cross_tenant_role(self, scope, role):
        """
        The way round the login role: connect as the analysts' role and say
        "off". Refused whatever TENANT_SCOPE says, since "off" is the case
        it is for.
        """
        with pytest.raises(ValueError, match="SNOWFLAKE_ROLE is .* a role the row access policy shows"):
            Config(
                warehouse="snowflake", snowflake_role=role, tenant_scope=scope,
                tenant_cross_tenant_roles={"SHOP_ANALYST"},
            )
        # The agent's own role is not in the list, and Postgres has no role at all.
        Config(warehouse="snowflake", snowflake_role="SHOP_RO", tenant_scope=scope, tenant_cross_tenant_roles={"SHOP_ANALYST"})
        Config(snowflake_role=role, tenant_scope=scope, tenant_cross_tenant_roles={"SHOP_ANALYST"})

    def test_the_committed_list_refuses_the_demo_warehouses_analyst_role_as_the_connection(self):
        """With .env.defaults as shipped, SNOWFLAKE_ROLE=CITYPULSE_ANALYST and "off" does not start."""
        from dotenv import dotenv_values

        from agent_app.paths import path_enum
        from agent_app.tenant_access import parse_roles

        committed = dotenv_values(path_enum.path_env_defaults)
        listed = parse_roles(committed["TENANT_CROSS_TENANT_ROLES"])
        assert not committed["TENANT_INTERNAL_ROLE"] and committed["SNOWFLAKE_ROLE"] not in listed
        with pytest.raises(ValueError, match="SNOWFLAKE_ROLE is CITYPULSE_ANALYST"):
            Config(warehouse="snowflake", snowflake_role="CITYPULSE_ANALYST", tenant_scope="off", tenant_cross_tenant_roles=listed)

    def test_with_an_internal_role_the_map_and_default_may_not_name_it(self):
        with pytest.raises(ValueError, match="TENANT_ROLE_MAP maps 'ada' to the internal analysts' role"):
            Config(**self.SCOPED, tenant_role_map={"ada": "shop_analyst"})
        with pytest.raises(ValueError, match="TENANT_DEFAULT_ROLE is the internal analysts' role"):
            Config(**self.SCOPED, tenant_default_role="SHOP_ANALYST")

    def test_the_internal_role_is_read_from_the_environment(self, monkeypatch):
        assert Config.new_from_env_var().tenant_internal_role is None
        monkeypatch.setenv("TENANT_INTERNAL_ROLE", "SHOP_ANALYST")
        assert Config.new_from_env_var(warehouse="snowflake", snowflake_role="SHOP_LOGIN").tenant_internal_role == "SHOP_ANALYST"

    def test_a_login_is_internal_or_mapped_not_both(self):
        with pytest.raises(ValueError, match="bo is in both TENANT_INTERNAL_USERS and TENANT_ROLE_MAP"):
            Config(
                warehouse="snowflake", snowflake_role="SHOP_RO",
                tenant_role_map={"bo": "SHOP_PLANT_NORTH"}, tenant_internal_users={"bo"},
            )

    def test_a_role_table_is_scope_before_it_is_read(self):
        """Naming a table configures scope; an unreadable or empty table must not switch it off."""
        config = Config(warehouse="snowflake", snowflake_role="SHOP_RO", tenant_role_table="AUDIT.USER_ROLE_ACCESS")
        access = config.tenant_access
        assert access.configured and access.enabled
        assert access.role_for("ada").refused  # nothing read yet, no default: refused, not internal

    def test_tenant_roles_must_be_identifiers(self):
        with pytest.raises(ValueError, match="TENANT_ROLE_MAP"):
            Config(tenant_role_map={"ada": "SHOP RO"})
        with pytest.raises(ValueError, match="TENANT_DEFAULT_ROLE"):
            Config(tenant_default_role="SHOP_RO; DROP")

    def test_fast_path_is_off_unless_asked_for(self, monkeypatch):
        assert Config().fast_path is False
        monkeypatch.setenv("FAST_PATH", "true")
        assert Config.new_from_env_var().fast_path is True
        monkeypatch.setenv("FAST_PATH", "nonsense")
        assert Config.new_from_env_var().fast_path is False

    def test_unverified_numbers_warn_unless_set_and_a_misspelling_is_refused(self, monkeypatch):
        assert Config().unverified_numbers == "warn"
        monkeypatch.delenv("UNVERIFIED_NUMBERS", raising=False)
        assert Config.new_from_env_var().unverified_numbers == "warn"
        monkeypatch.setenv("UNVERIFIED_NUMBERS", "Block")
        assert Config.new_from_env_var().unverified_numbers == "block"
        monkeypatch.setenv("UNVERIFIED_NUMBERS", "blok")
        with pytest.raises(ValueError, match="UNVERIFIED_NUMBERS"):
            Config.new_from_env_var()

    def test_tenant_role_table_must_be_a_table_name(self, monkeypatch):
        assert Config(tenant_role_table="CITYPULSE_AUDIT.USER_ROLE_ACCESS").tenant_role_table
        with pytest.raises(ValueError, match="TENANT_ROLE_TABLE"):
            Config(tenant_role_table="audit.users; DROP TABLE x")
        monkeypatch.setenv("TENANT_ROLE_TABLE", "")
        assert Config.new_from_env_var().tenant_role_table is None

    def test_switch_table_must_be_a_table_name(self, monkeypatch):
        assert Config(switch_table="CITYPULSE_AUDIT.SWITCHES").switch_table
        assert Config().switch_ttl_seconds == 30.0
        with pytest.raises(ValueError, match="SWITCH_TABLE"):
            Config(switch_table="audit.switches; DROP TABLE x")
        monkeypatch.setenv("SWITCH_TABLE", "")
        assert Config.new_from_env_var().switch_table is None

    def test_tenant_map_is_read_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("TENANT_SCOPE", "on")
        monkeypatch.setenv("TENANT_ROLE_MAP", "ada=SHOP_PLANT_NORTH, bo=SHOP_PLANT_SOUTH")
        monkeypatch.setenv("TENANT_DEFAULT_ROLE", "")
        monkeypatch.setenv("TENANT_INTERNAL_USERS", "cy, dee")
        config = Config.new_from_env_var()
        assert config.tenant_scope == "on"
        assert config.tenant_role_map == {"ada": "SHOP_PLANT_NORTH", "bo": "SHOP_PLANT_SOUTH"}
        assert config.tenant_default_role is None
        assert config.tenant_internal_users == frozenset({"cy", "dee"})

    def test_a_map_in_the_environment_beside_the_committed_off_does_not_start(self, monkeypatch):
        """A deployment that says "off" and is then given a map is caught, not ignored."""
        monkeypatch.setenv("TENANT_SCOPE", "off")
        monkeypatch.setenv("TENANT_ROLE_MAP", "ada=SHOP_PLANT_NORTH")
        with pytest.raises(ValueError, match="TENANT_SCOPE is off but TENANT_ROLE_MAP"):
            Config.new_from_env_var()

    def test_the_committed_defaults_do_not_say_what_scope_is(self):
        """
        .env.defaults ships in the image, so a TENANT_SCOPE line there is what
        a deployment falls back to when its own setting is lost, and "off" as
        a fallback is every tenant to everyone. Each deployment says it for
        itself (infra/app.py, the workflows, .env); with nothing said and no
        map, every query is refused. Parsed from the file, not the
        environment, which a developer's .env sets.
        """
        from dotenv import dotenv_values

        from agent_app.paths import path_enum
        from agent_app.tenant_access import NOT_CONFIGURED

        values = dotenv_values(path_enum.path_env_defaults)
        assert "TENANT_SCOPE" not in values
        assert not any(
            values[name]
            for name in ("TENANT_ROLE_MAP", "TENANT_DEFAULT_ROLE", "TENANT_ROLE_TABLE", "TENANT_INTERNAL_USERS")
        )
        # What that file alone amounts to: nobody is let through.
        access = Config(warehouse="snowflake", snowflake_role="CITYPULSE_RO").tenant_access
        assert access.role_for("anyone").refused == NOT_CONFIGURED

    @pytest.mark.parametrize("role", ["SHOP_LOADER", "shop_loader", "SYSADMIN", "accountadmin"])
    def test_a_map_or_default_naming_a_cross_tenant_role_is_refused_at_startup(self, role):
        """Every role the policy lets through, not only the connection's own; any spelling."""
        base = dict(warehouse="snowflake", snowflake_role="SHOP_RO", tenant_cross_tenant_roles={"shop_loader"})
        with pytest.raises(ValueError, match="TENANT_ROLE_MAP maps 'bo'.*shows every tenant"):
            Config(**base, tenant_role_map={"ada": "SHOP_PLANT_NORTH", "bo": role})
        with pytest.raises(ValueError, match="TENANT_DEFAULT_ROLE.*shows every tenant"):
            Config(**base, tenant_role_map={"ada": "SHOP_PLANT_NORTH"}, tenant_default_role=role)
        assert Config(**base, tenant_role_map={"ada": "SHOP_PLANT_NORTH"}).tenant_cross_tenant_roles == {"SHOP_LOADER"}

    def test_cross_tenant_roles_are_read_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("TENANT_CROSS_TENANT_ROLES", "shop_loader, SYSADMIN")
        assert Config.new_from_env_var().tenant_cross_tenant_roles == {"SHOP_LOADER", "SYSADMIN"}
        monkeypatch.setenv("TENANT_CROSS_TENANT_ROLES", "SHOP LOADER")
        with pytest.raises(ValueError, match="TENANT_CROSS_TENANT_ROLES"):
            Config.new_from_env_var()

    def test_the_committed_list_covers_every_role_the_policy_lets_through(self):
        """
        The row access policy's list lives in the loader and the agent's in
        .env.defaults. A role added to the first and not the second could be
        handed to a user by one row of the role table.
        """
        import re

        from dotenv import dotenv_values

        from agent_app.paths import path_enum
        from agent_app.tenant_access import SYSTEM_ROLES, parse_roles

        loader = (path_enum.dir_project_root / "infra" / "snowflake" / "load.py").read_text(encoding="utf-8")
        (listed,) = re.findall(r"CURRENT_ROLE\(\) IN \(([^)]*)\)", loader)
        policy = {role.strip().strip("'") for role in listed.split(",")}
        committed = dotenv_values(path_enum.path_env_defaults)
        refused = parse_roles(committed["TENANT_CROSS_TENANT_ROLES"]) | SYSTEM_ROLES | {committed["SNOWFLAKE_ROLE"]}
        assert len(policy) >= 4 and policy <= refused, policy - refused

    def test_the_audit_role_is_off_unless_set_and_the_committed_defaults_set_a_real_split(self):
        from dotenv import dotenv_values

        from agent_app.paths import path_enum

        assert Config().snowflake_audit_role is None
        committed = dotenv_values(path_enum.path_env_defaults)
        # The demo's warehouse has the writer role. A role and a user of
        # their own, or the query user holds both roles and it is one login.
        assert committed["SNOWFLAKE_AUDIT_ROLE"] not in ("", committed["SNOWFLAKE_ROLE"])
        assert committed["SNOWFLAKE_AUDIT_USER"] not in ("", committed["SNOWFLAKE_USER"])
        assert committed["SNOWFLAKE_AUDIT_PRIVATE_KEY_PATH"] not in ("", committed["SNOWFLAKE_PRIVATE_KEY_PATH"])

    def test_the_audit_role_is_read_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("SNOWFLAKE_ROLE", "SHOP_RO")
        monkeypatch.setenv("SNOWFLAKE_USER", "SHOP_RO_SVC")
        monkeypatch.setenv("SNOWFLAKE_AUDIT_ROLE", "SHOP_AUDIT_WRITER")
        monkeypatch.setenv("SNOWFLAKE_AUDIT_USER", "SHOP_AUDIT_SVC")
        monkeypatch.setenv("SNOWFLAKE_AUDIT_PRIVATE_KEY_PATH", "~/keys/audit.p8")
        config = Config.new_from_env_var()
        assert (config.snowflake_audit_role, config.snowflake_audit_user) == ("SHOP_AUDIT_WRITER", "SHOP_AUDIT_SVC")
        assert config.snowflake_audit_private_key_path == "~/keys/audit.p8"

    def test_an_audit_role_that_is_the_query_role_splits_nothing(self):
        with pytest.raises(ValueError, match="splits nothing"):
            Config(snowflake_role="SHOP_RO", snowflake_audit_role="shop_ro")
        with pytest.raises(ValueError, match="SNOWFLAKE_AUDIT_ROLE"):
            Config(snowflake_role="SHOP_RO", snowflake_audit_role="SHOP AUDIT; DROP")

    def test_an_audit_user_or_key_needs_the_role_and_each_other(self):
        split = dict(snowflake_role="SHOP_RO", snowflake_user="SHOP_RO_SVC", snowflake_audit_role="SHOP_AUDIT_WRITER")
        # The same user holding both roles: allowed, and it needs no second key.
        assert Config(**split).snowflake_audit_user is None
        assert Config(**split, snowflake_audit_user="shop_ro_svc").snowflake_audit_role
        assert Config(**split, snowflake_audit_user="SHOP_AUDIT_SVC", snowflake_audit_private_key_path="k.p8")
        with pytest.raises(ValueError, match="go together"):
            Config(**split, snowflake_audit_user="SHOP_AUDIT_SVC")
        with pytest.raises(ValueError, match="go together"):
            Config(**split, snowflake_audit_private_key="-----BEGIN PRIVATE KEY-----")
        with pytest.raises(ValueError, match="SNOWFLAKE_AUDIT_ROLE is not"):
            Config(snowflake_role="SHOP_RO", snowflake_audit_user="SHOP_AUDIT_SVC")

    ANALYSTS = dict(
        warehouse="snowflake", snowflake_role="SHOP_LOGIN", snowflake_user="SHOP_SCOPED_SVC",
        tenant_internal_role="SHOP_ANALYST",
    )

    def test_an_analysts_user_gives_the_internal_role_a_connection_of_its_own(self):
        config = Config(**self.ANALYSTS, snowflake_analyst_user="SHOP_ANALYST_SVC", snowflake_analyst_private_key_path="k.p8")
        access = config.tenant_access
        # Nothing switches to the role on the login connection, whose user does not hold it.
        assert access.internal_connection and access.internal_run_as == {}
        assert (access.internal_role, access.login_role) == ("SHOP_ANALYST", "SHOP_LOGIN")
        # Without one, the login connection switches, as before.
        plain = Config(**self.ANALYSTS).tenant_access
        assert not plain.internal_connection
        assert plain.internal_run_as == dict(role="SHOP_ANALYST", restore_role="SHOP_LOGIN")

    def test_the_analysts_user_is_off_by_default_and_read_from_the_environment(self, monkeypatch):
        from dotenv import dotenv_values

        from agent_app.paths import path_enum

        assert Config().snowflake_analyst_user is None
        assert dotenv_values(path_enum.path_env_defaults)["SNOWFLAKE_ANALYST_USER"] == ""
        monkeypatch.setenv("WAREHOUSE", "snowflake")
        monkeypatch.setenv("SNOWFLAKE_ROLE", "SHOP_LOGIN")
        monkeypatch.setenv("SNOWFLAKE_USER", "SHOP_SCOPED_SVC")
        monkeypatch.setenv("TENANT_INTERNAL_ROLE", "SHOP_ANALYST")
        monkeypatch.setenv("SNOWFLAKE_ANALYST_USER", "SHOP_ANALYST_SVC")
        monkeypatch.setenv("SNOWFLAKE_ANALYST_PRIVATE_KEY_PATH", "~/keys/analyst.p8")
        config = Config.new_from_env_var()
        assert config.snowflake_analyst_user == "SHOP_ANALYST_SVC"
        assert config.snowflake_analyst_private_key_path == "~/keys/analyst.p8"
        assert config.tenant_access.internal_connection

    def test_an_analysts_user_needs_the_role_its_key_and_to_be_someone_else(self):
        with pytest.raises(ValueError, match="go together"):
            Config(**self.ANALYSTS, snowflake_analyst_user="SHOP_ANALYST_SVC")
        with pytest.raises(ValueError, match="go together"):
            Config(**self.ANALYSTS, snowflake_analyst_private_key="-----BEGIN PRIVATE KEY-----")
        with pytest.raises(ValueError, match="TENANT_INTERNAL_ROLE is not"):
            Config(warehouse="snowflake", snowflake_role="SHOP_RO", snowflake_analyst_user="SHOP_ANALYST_SVC",
                   snowflake_analyst_private_key_path="k.p8")
        # The login user under a second name still holds the role: nothing was separated.
        with pytest.raises(ValueError, match="separates nothing"):
            Config(**self.ANALYSTS, snowflake_analyst_user="shop_scoped_svc", snowflake_analyst_private_key_path="k.p8")
        with pytest.raises(ValueError, match="SNOWFLAKE_AUDIT_USER too"):
            Config(
                **self.ANALYSTS, snowflake_audit_role="SHOP_AUDIT_WRITER", snowflake_audit_user="SHOP_AUDIT_SVC",
                snowflake_audit_private_key_path="a.p8",
                snowflake_analyst_user="SHOP_AUDIT_SVC", snowflake_analyst_private_key_path="k.p8",
            )

    def test_unknown_sql_writer_provider(self):
        with pytest.raises(ValueError, match="SQL_WRITER_PROVIDER"):
            Config(sql_writer_provider="llama")

    @pytest.mark.parametrize(
        "raw, expected",
        [(None, 0.0), ("", 0.0), ("0.2", 0.2), ("none", None), ("NONE", None), ("hot", 0.0)],
    )
    def test_parse_temperature(self, raw, expected):
        from agent_app.config import parse_temperature

        assert parse_temperature(raw) == expected

    @pytest.mark.parametrize(
        "raw, expected",
        [(None, None), ("", None), ("low", "low"), (" High ", "high"), ("turbo", None)],
    )
    def test_parse_effort(self, raw, expected):
        from agent_app.config import parse_effort

        assert parse_effort(raw) == expected

    def test_unknown_provider(self):
        """An unsupported LLM_PROVIDER fails loudly instead of silently."""
        with pytest.raises(ValueError):
            Config(llm_provider="llama")

    def test_llm_api_key(self):
        """llm_api_key returns the selected provider's key; bedrock has none."""
        assert Config(llm_provider="anthropic", anthropic_api_key="k").llm_api_key == "k"
        assert Config(llm_provider="openai", openai_api_key="k").llm_api_key == "k"
        assert Config(llm_provider="google", google_api_key="k").llm_api_key == "k"
        assert Config(llm_provider="bedrock").llm_api_key is None

    def test_validate(self):
        """validate() checks only the selected provider's credential."""
        Config(openai_api_key="k").validate()  # the default provider
        Config(llm_provider="bedrock", aws_region="us-east-1").validate()
        with pytest.raises(ValueError):
            Config().validate()  # openai, no key
        with pytest.raises(ValueError):
            Config(llm_provider="bedrock").validate()  # no region

    def test_factories(self):
        """Each factory returns a usable Config."""
        assert isinstance(Config.new_in_local_runtime(), Config)
        assert isinstance(Config.new_in_vercel_runtime(), Config)
        assert isinstance(Config.new(), Config)


class TestQuotaConfig:
    def test_cap_on_without_a_table_is_refused(self):
        """
        Caught at start-up rather than on some user's first request. The check
        used to live in ``quota._table``, where a misconfigured public
        deployment booted fine and failed the moment someone typed.
        """
        with pytest.raises(ValueError, match="DYNAMODB_TABLE_NAME_QUOTA"):
            Config(quota_enabled=True)

    def test_cap_on_with_a_table_is_fine(self):
        assert Config(
            quota_enabled=True, dynamodb_table_name_quota="my-quota"
        ).quota_enabled is True

    def test_cap_off_needs_no_table(self):
        assert Config().quota_enabled is False


class TestFactories:
    """
    Two runtimes, one shared reader, exactly one difference between them.

    ``new_from_env_var`` does the reading; the factories differ only in whether
    they hand it AWS credentials. These tests pin that difference, because it is
    the entire reason there are two factories rather than one.
    """

    def test_new_from_env_var_reads_the_environment(self, monkeypatch):
        monkeypatch.setenv("SCHEMA_NAME", "acme_widgets")
        monkeypatch.setenv("LLM_PROVIDER", "openai")
        monkeypatch.setenv("DB_PORT", "5433")
        monkeypatch.setenv("QUOTA_ENABLED", "true")
        monkeypatch.setenv("DYNAMODB_TABLE_NAME_QUOTA", "my-quota")
        config = Config.new_from_env_var()
        assert config.schema_name == "acme_widgets"
        assert config.llm_provider == "openai"
        assert config.db_port == 5433
        assert config.quota_enabled is True

    def test_new_from_env_var_never_reads_aws_credentials(self, monkeypatch):
        """
        The trap this guards: boto3 checks the environment BEFORE
        ~/.aws/credentials, so a placeholder picked up here would shadow a
        working local profile and Bedrock would fail with an opaque
        UnrecognizedClientException.
        """
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAPLACEHOLDER")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "shhh")
        config = Config.new_from_env_var()
        assert config.aws_access_key_id is None
        assert config.aws_secret_access_key is None

    def test_overrides_win_over_the_environment(self, monkeypatch):
        """How a runtime states its one difference, instead of copying the lot."""
        monkeypatch.setenv("SCHEMA_NAME", "from_env")
        assert Config.new_from_env_var(schema_name="acme_override").schema_name == (
            "acme_override"
        )

    def test_local_leaves_aws_to_the_credential_chain(self, monkeypatch):
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAPLACEHOLDER")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "shhh")
        config = Config.new_in_local_runtime()
        assert config.aws_access_key_id is None
        assert config.aws_secret_access_key is None

    def test_vercel_takes_aws_from_the_environment(self, monkeypatch):
        """Serverless has no ~/.aws, so there is no chain to fall back to."""
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAREAL")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "real")
        config = Config.new_in_vercel_runtime()
        assert config.aws_access_key_id == "AKIAREAL"
        assert config.aws_secret_access_key == "real"

    def test_new_dispatches_to_the_vercel_factory(self, monkeypatch):
        """
        `new()` exists only to pick a factory, and picking the Vercel one is the
        half that never happens on a laptop. Forcing it here is what stops a
        broken dispatch from shipping green.

        `runtime` caches its answer, so the cache has to be dropped on the way
        in and on the way out -- a stale True would leak into every later test.
        """
        runtime.__dict__.pop("_is_vercel", None)
        try:
            monkeypatch.setenv("VERCEL", "1")
            monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAREAL")
            monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "real")
            assert runtime.is_vercel()
            # Reading AWS from the environment is what only the Vercel factory
            # does, so it is the proof of which branch ran.
            assert Config.new().aws_access_key_id == "AKIAREAL"
        finally:
            runtime.__dict__.pop("_is_vercel", None)

    def test_new_dispatches_to_the_local_factory(self, monkeypatch):
        runtime.__dict__.pop("_is_vercel", None)
        try:
            monkeypatch.delenv("VERCEL", raising=False)
            monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAPLACEHOLDER")
            assert runtime.is_local()
            assert Config.new().aws_access_key_id is None
        finally:
            runtime.__dict__.pop("_is_vercel", None)

    def test_placeholder_reads_as_unset(self, monkeypatch):
        """A .env copied from .env.example with "..." left in must not count."""
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "...")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "...")
        config = Config.new_in_vercel_runtime()
        assert config.aws_access_key_id is None
        assert config.aws_secret_access_key is None


class TestSchemaName:
    """
    The dataset's only identifier, from SCHEMA_NAME in the committed
    ``.env.defaults``.

    Checked at construction rather than at first use: the alternative failure is
    a query error from deep inside PostgreSQL, several layers from the typo. The
    value is also interpolated into a ``SET LOCAL search_path`` statement in
    ``one/one_02_db.py``, so it had better be an identifier.
    """

    @pytest.mark.parametrize("ok", ["a", "_private", "acme_widgets", "acme_2", "a" * 63])
    def test_legal_names_are_accepted(self, ok):
        assert Config(schema_name=ok).schema_name == ok
        assert SCHEMA_NAME_PATTERN.fullmatch(ok)

    @pytest.mark.parametrize(
        "bad",
        [
            "My-Schema",  # uppercase and a hyphen
            "acme widgets",  # whitespace
            "2acme",  # leading digit
            "acme;DROP",  # punctuation with no business in an identifier
            "a" * 64,  # one over PostgreSQL's limit
        ],
    )
    def test_illegal_names_are_rejected(self, bad):
        with pytest.raises(ValueError, match="SCHEMA_NAME"):
            Config(schema_name=bad)

    def test_unset_is_allowed_at_construction(self):
        """
        A bare ``Config()`` in a test must not have to know about the dataset.
        An empty schema name fails later, at reflection, with its own message.
        """
        assert Config().schema_name == ""

    def test_committed_default_is_loaded(self):
        """
        The real .env.defaults reaches Config. This is the one test that would
        catch the file being renamed, or Vercel's factory forgetting to load it.
        """
        for config in (Config.new_in_local_runtime(), Config.new_in_vercel_runtime()):
            assert SCHEMA_NAME_PATTERN.fullmatch(config.schema_name)


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.config",
        preview=False,
    )


class TestSystemPromptContent:
    """The prompt is a committed file; reading it needs no infrastructure."""

    def test_reads_the_committed_prompt(self):
        from agent_app.paths import path_enum

        content = path_enum.path_bi_agent_system_prompt_content
        assert isinstance(content, str)
        assert content.strip(), "an empty system prompt would give the agent no brain"

    def test_read_once_per_process(self):
        """cached_property: the agent is rebuilt more often than the file changes."""
        from agent_app.paths import path_enum

        assert (
            path_enum.path_bi_agent_system_prompt_content
            is path_enum.path_bi_agent_system_prompt_content
        )


class TestEnvReaders:
    """
    The three readers between ``os.environ`` and a typed field. Small, but every
    branch is a decision about what a malformed value means, and getting one
    wrong changes behaviour silently rather than raising.
    """

    def test_placeholder_and_unset_both_read_as_none(self, monkeypatch):
        from agent_app.config import PLACEHOLDER, get_env

        monkeypatch.setenv("X_TEST", PLACEHOLDER)
        assert get_env("X_TEST") is None
        monkeypatch.delenv("X_TEST")
        assert get_env("X_TEST") is None

    def test_a_real_value_comes_through(self, monkeypatch):
        from agent_app.config import get_env

        monkeypatch.setenv("X_TEST", "value")
        assert get_env("X_TEST") == "value"

    @pytest.mark.parametrize("spelling", ["1", "true", "TRUE", "Yes", " on "])
    def test_bool_accepts_what_people_actually_type(self, monkeypatch, spelling):
        from agent_app.config import get_env_bool

        monkeypatch.setenv("X_FLAG", spelling)
        assert get_env_bool("X_FLAG") is True

    @pytest.mark.parametrize("spelling", ["0", "false", "NO", "Off"])
    def test_bool_falsy_spellings(self, monkeypatch, spelling):
        from agent_app.config import get_env_bool

        monkeypatch.setenv("X_FLAG", spelling)
        assert get_env_bool("X_FLAG", default=True) is False

    def test_bool_unset_takes_the_default(self, monkeypatch):
        from agent_app.config import get_env_bool

        monkeypatch.delenv("X_FLAG", raising=False)
        assert get_env_bool("X_FLAG", default=True) is True

    def test_bool_gibberish_takes_the_default(self, monkeypatch):
        """A malformed flag should leave its feature off, not stop the app booting."""
        from agent_app.config import get_env_bool

        monkeypatch.setenv("X_FLAG", "maybe")
        assert get_env_bool("X_FLAG") is False
        assert get_env_bool("X_FLAG", default=True) is True

    def test_int_parses(self, monkeypatch):
        from agent_app.config import get_env_int

        monkeypatch.setenv("X_PORT", "5432")
        assert get_env_int("X_PORT") == 5432

    def test_int_unset_or_malformed_is_none(self, monkeypatch):
        """
        None is what callers already treat as "not configured", so a typo in
        DB_PORT degrades instead of raising at import time.
        """
        from agent_app.config import get_env_int

        monkeypatch.delenv("X_PORT", raising=False)
        assert get_env_int("X_PORT") is None
        monkeypatch.setenv("X_PORT", "not-a-number")
        assert get_env_int("X_PORT") is None
