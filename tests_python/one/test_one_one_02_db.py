# -*- coding: utf-8 -*-

import types

import pytest
import sqlalchemy as sa

from agent_app.one.one_00_main import one


@pytest.mark.warehouse
class TestDbMixin:
    def test_database_schema_str(self):
        _ = one.database_schema_str

    def test_execute_sql_query(self):
        sql = "SELECT 1;"
        _ = one.execute_sql_query(sql)


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.one.one_02_db",
        preview=False,
    )


class TestEngines:
    # Builds the warehouse engine, which on Snowflake reads the private key.
    @pytest.mark.warehouse
    def test_remote_postgres_engine_is_unscoped(self):
        """
        The sync needs this one rather than `engine`: it creates the schema, so
        it cannot assume there is already one to pin `search_path` to.

        Building an engine opens no connection, so this needs no server.
        """
        assert one.remote_postgres_engine is not one.engine
        assert one.remote_postgres_engine.url.drivername.startswith("postgresql")


class TestSnowflakeSessions:
    """What every Snowflake connection is, before it runs anything. No account needed."""

    @staticmethod
    def one_with(tmp_path, **settings):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        from agent_app.config import Config
        from agent_app.one.one_00_main import One

        def key_file(name):
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            path = tmp_path / name
            path.write_bytes(key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            ))
            return str(path)

        if settings.pop("audit_key", False):
            settings["snowflake_audit_private_key_path"] = key_file("audit.p8")
        if settings.pop("analyst_key", False):
            settings["snowflake_analyst_private_key_path"] = key_file("analyst.p8")
        o = One()
        o.config = Config(
            warehouse="snowflake", snowflake_account="acme-1", snowflake_user="SHOP_RO_SVC",
            snowflake_role="SHOP_RO", snowflake_warehouse="SHOP_WH", snowflake_database="SHOP",
            snowflake_schema="DATA", snowflake_private_key_path=key_file("ro.p8"), **settings,
        )
        return o

    def test_secondary_roles_go_off_and_a_failure_fails_the_connection(self):
        from agent_app.one.one_02_db import secondary_roles_off

        class Cursor:
            statements, closed = [], False

            def execute(self, sql):
                self.statements.append(sql)

            def close(self):
                self.closed = True

        cursor = Cursor()
        secondary_roles_off(types.SimpleNamespace(cursor=lambda: cursor))
        assert cursor.statements == ["USE SECONDARY ROLES NONE"] and cursor.closed

        class Refusing(Cursor):
            def execute(self, sql):
                raise RuntimeError("not allowed")

        refusing = Refusing()
        with pytest.raises(RuntimeError):
            secondary_roles_off(types.SimpleNamespace(cursor=lambda: refusing))
        assert refusing.closed

    def test_every_snowflake_engine_turns_them_off_on_connect(self, tmp_path):
        from agent_app.one.one_02_db import secondary_roles_off

        o = self.one_with(tmp_path, snowflake_audit_role="SHOP_AUDIT_WRITER")
        # Building an engine opens no connection, so this needs no account.
        assert sa.event.contains(o.engine, "connect", secondary_roles_off)
        assert sa.event.contains(o.audit_engine, "connect", secondary_roles_off)

    def test_without_an_audit_role_the_audit_engine_is_the_query_engine(self, tmp_path):
        o = self.one_with(tmp_path)
        assert o.audit_engine is o.engine

    def test_the_audit_engine_is_its_own_role_in_the_audit_schema(self, tmp_path):
        o = self.one_with(tmp_path, snowflake_audit_role="SHOP_AUDIT_WRITER")
        url = o.audit_engine.url
        assert o.audit_engine is not o.engine
        # The same user here: it holds both roles, and only the role differs.
        assert (url.username, url.query["role"], url.database) == ("SHOP_RO_SVC", "SHOP_AUDIT_WRITER", "SHOP/CITYPULSE_AUDIT")
        assert (o.engine.url.query["role"], o.engine.url.database) == ("SHOP_RO", "SHOP/DATA")

    def test_without_an_analysts_user_the_internal_engine_is_the_query_engine(self, tmp_path):
        assert (o := self.one_with(tmp_path)).internal_engine is o.engine
        # A second role on the one user: still the one connection, which switches.
        assert (o := self.one_with(tmp_path, tenant_internal_role="SHOP_ANALYST")).internal_engine is o.engine

    def test_the_analysts_user_connects_as_the_internal_role_with_its_own_key(self, tmp_path):
        from agent_app.one.one_02_db import secondary_roles_off

        o = self.one_with(
            tmp_path, tenant_internal_role="SHOP_ANALYST", snowflake_analyst_user="SHOP_ANALYST_SVC", analyst_key=True
        )
        url = o.internal_engine.url
        assert o.internal_engine is not o.engine
        # The data's schema, unlike the audit writer's connection: it reads what users read.
        assert (url.username, url.query["role"], url.database) == ("SHOP_ANALYST_SVC", "SHOP_ANALYST", "SHOP/DATA")
        assert (o.engine.url.username, o.engine.url.query["role"]) == ("SHOP_RO_SVC", "SHOP_RO")
        assert o._snowflake_private_key(analyst=True) != o._snowflake_private_key()
        assert sa.event.contains(o.internal_engine, "connect", secondary_roles_off)

    def test_each_connection_is_opened_with_its_own_users_key(self, tmp_path, monkeypatch):
        """A second user opened with the first one's key is refused by the warehouse, at the first query."""
        from agent_app.one import one_02_db

        opened, create_engine = {}, sa.create_engine

        def recording(url, **kwargs):
            opened[url.username] = kwargs["connect_args"]["private_key"]
            return create_engine(url, **kwargs)

        monkeypatch.setattr(one_02_db.sa, "create_engine", recording)
        o = self.one_with(
            tmp_path, tenant_internal_role="SHOP_ANALYST", snowflake_analyst_user="SHOP_ANALYST_SVC", analyst_key=True
        )
        o.engine, o.internal_engine
        assert opened == {
            "SHOP_RO_SVC": o._snowflake_private_key(),
            "SHOP_ANALYST_SVC": o._snowflake_private_key(analyst=True),
        }

    def test_an_audit_user_of_its_own_connects_with_its_own_key(self, tmp_path):
        o = self.one_with(
            tmp_path, snowflake_audit_role="SHOP_AUDIT_WRITER", snowflake_audit_user="SHOP_AUDIT_SVC", audit_key=True
        )
        assert o.audit_engine.url.username == "SHOP_AUDIT_SVC"
        assert o.engine.url.username == "SHOP_RO_SVC"
        assert o._snowflake_private_key(audit=True) != o._snowflake_private_key()

    def test_the_operator_engine_is_the_loader_in_the_audit_schema(self, tmp_path, monkeypatch):
        """What reads QUERY_LOG and FEEDBACK: no role a user's query runs as does."""
        from agent_app.one.one_02_db import secondary_roles_off

        o = self.one_with(tmp_path, snowflake_audit_role="SHOP_AUDIT_WRITER")
        key = tmp_path / "ro.p8"  # any key file: building an engine reads none
        monkeypatch.setenv("SNOWFLAKE_LOADER_USER", "SHOP_LOADER_SVC")
        monkeypatch.setenv("SNOWFLAKE_LOADER_ROLE", "SHOP_LOADER")
        monkeypatch.setenv("SNOWFLAKE_LOADER_KEY_PATH", str(key))
        url = o.operator_engine.url
        assert (url.username, url.query["role"], url.database) == ("SHOP_LOADER_SVC", "SHOP_LOADER", "SHOP/CITYPULSE_AUDIT")
        assert o.operator_engine is not o.engine and o.operator_engine is not o.audit_engine
        assert sa.event.contains(o.operator_engine, "connect", secondary_roles_off)

    def test_the_loaders_key_is_named_by_path_and_never_read_into_the_config(self, tmp_path, monkeypatch):
        from agent_app.one import one_02_db

        opened, create_engine = {}, sa.create_engine

        def recording(url, **kwargs):
            opened[url.username] = kwargs["connect_args"]
            return create_engine(url, **kwargs)

        monkeypatch.setattr(one_02_db.sa, "create_engine", recording)
        o = self.one_with(tmp_path)
        monkeypatch.setenv("SNOWFLAKE_LOADER_KEY_PATH", str(tmp_path / "ro.p8"))
        monkeypatch.delenv("SNOWFLAKE_LOADER_USER", raising=False)
        o.operator_engine
        assert opened["CITYPULSE_LOADER_SVC"]["private_key_file"] == str(tmp_path / "ro.p8")
        assert "private_key" not in opened["CITYPULSE_LOADER_SVC"]
        # push-secrets uploads what the Config holds, and the runtimes read it back.
        assert not [f for f in vars(o.config) if "loader" in f.lower()]

    def test_no_loader_key_on_the_machine_means_no_operator_engine(self, tmp_path, monkeypatch):
        """Every deployed runtime and CI: the loader's key never leaves the operator's machine."""
        o = self.one_with(tmp_path)
        monkeypatch.setenv("SNOWFLAKE_LOADER_KEY_PATH", str(tmp_path / "absent.p8"))
        assert o.operator_engine is None

    def test_postgres_has_no_operator_engine(self, tmp_path, monkeypatch):
        from agent_app.config import Config
        from agent_app.one.one_00_main import One

        monkeypatch.setenv("SNOWFLAKE_LOADER_KEY_PATH", str(tmp_path / "ro.p8"))
        (tmp_path / "ro.p8").write_text("not read")
        o = One()
        o.config = Config(warehouse="postgres")
        assert o.operator_engine is None
