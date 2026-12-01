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

    def test_an_audit_user_of_its_own_connects_with_its_own_key(self, tmp_path):
        o = self.one_with(
            tmp_path, snowflake_audit_role="SHOP_AUDIT_WRITER", snowflake_audit_user="SHOP_AUDIT_SVC", audit_key=True
        )
        assert o.audit_engine.url.username == "SHOP_AUDIT_SVC"
        assert o.engine.url.username == "SHOP_RO_SVC"
        assert o._snowflake_private_key(audit=True) != o._snowflake_private_key()
