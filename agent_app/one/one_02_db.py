# -*- coding: utf-8 -*-

"""Database mixin for the One class."""

import os
import typing as T
from functools import cached_property
from pathlib import Path

import sqlalchemy as sa

from ..constants import DbTypeEnum
from ..db_schema.api import new_schema_info
from ..db_schema.api import new_database_info
from ..db_schema.api import encode_database_info
from ..sql_utils import execute_sql_query

if T.TYPE_CHECKING:  # pragma: no cover
    from .one_00_main import One

#: The Snowflake schema QUERY_LOG and FEEDBACK live in.
AUDIT_SCHEMA = "CITYPULSE_AUDIT"
#: Where an operator's machine keeps the loader's key (infra/snowflake/bootstrap.py).
LOADER_KEY_PATH = "~/.snowflake/citypulse/loader_rsa_key.p8"


def loader_login() -> tuple[str, str, Path]:
    """
    The loader's (user, role, key file): what an operator's own commands
    connect as (``agent-app switch``, ``feedback``, ``check-audit-role``).

    From the environment and not the Config on purpose. The Config is what a
    deployed runtime is given and what ``push-secrets`` uploads, and no
    runtime should hold a key that writes the switches and reads the audit
    tables.
    """
    return (
        os.environ.get("SNOWFLAKE_LOADER_USER", "CITYPULSE_LOADER_SVC"),
        os.environ.get("SNOWFLAKE_LOADER_ROLE", "CITYPULSE_LOADER"),
        Path(os.environ.get("SNOWFLAKE_LOADER_KEY_PATH", LOADER_KEY_PATH)).expanduser(),
    )


def secondary_roles_off(dbapi_connection, connection_record=None) -> None:
    """
    Leave a new Snowflake session with its primary role's privileges only.

    A user whose DEFAULT_SECONDARY_ROLES was never set gets ``('ALL')``
    (Snowflake's 2024_08 bundle): every role granted to the user counts on
    every statement, whichever role the connection named. Then a role that
    holds only SELECT can still write wherever another of the user's roles
    can, and splitting privileges across roles splits nothing. A failure
    here fails the connection: a session that may hold more than its role
    runs no query.
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("USE SECONDARY ROLES NONE")
    finally:
        cursor.close()


class DbMixin:
    """Mixin providing database connection and query execution capabilities."""

    def _new_postgres_engine(self: "One", schema_name: str | None = None) -> sa.Engine:
        """
        Open the shared PostgreSQL instance, optionally scoped to one schema.

        When ``schema_name`` is given, every transaction pins ``search_path`` to
        it, which is what lets the agent write ``SELECT ... FROM widget`` and
        have it resolve without ever naming the schema.

        ``None`` leaves the server default -- what the sync needs while it is
        still creating that schema.
        """
        url = sa.URL.create(
            drivername="postgresql+psycopg2",
            username=self.config.db_user,
            password=self.config.db_pass,
            host=self.config.db_host,
            port=self.config.db_port,
            database=self.config.db_name,
        )
        engine = sa.create_engine(url)

        if schema_name:
            # Three ways to pin `search_path`, and only the third one holds.
            #
            # The libpq start-up option (`options=-csearch_path=...`) is the
            # obvious one. A pooled endpoint rejects the *connection*, not the
            # query: Neon's `-pooler` host, and PgBouncer generally, answer with
            # "unsupported startup parameter in options: search_path". It fails
            # inside the driver before anything runs, so it surfaces as the app
            # being unable to reach the database at all.
            #
            # A plain `SET search_path` on the `connect` event is what people try
            # next. It appears to work and is not safe: under transaction pooling
            # the proxy hands out a server connection per *transaction*, so the
            # connection the SET ran on need not be the one a later query gets.
            # That failure looks like a table that exists going missing on load.
            #
            # `SET LOCAL` inside the transaction survives both, because the
            # transaction is the unit the proxy already keeps on one server
            # connection. SQLAlchemy opens one implicitly on first execute, so
            # schema reflection and the agent's SQL tool both get it for free.
            quoted_schema = schema_name.replace('"', '""')

            @sa.event.listens_for(engine, "begin")
            def _pin_search_path(connection):
                connection.exec_driver_sql(
                    f'SET LOCAL search_path TO "{quoted_schema}"'
                )

        return engine

    def _snowflake_private_key(self: "One", audit: bool = False, analyst: bool = False) -> bytes:
        """
        The key-pair private key as DER bytes, from PEM text or a file.

        :param audit: The audit user's key (SNOWFLAKE_AUDIT_PRIVATE_KEY*)
            rather than the query user's.
        :param analyst: The analysts' user's (SNOWFLAKE_ANALYST_PRIVATE_KEY*).
        """
        from cryptography.hazmat.primitives import serialization

        c = self.config
        name = (
            "SNOWFLAKE_ANALYST_PRIVATE_KEY" if analyst
            else "SNOWFLAKE_AUDIT_PRIVATE_KEY" if audit
            else "SNOWFLAKE_PRIVATE_KEY"
        )
        pem, path = getattr(c, name.lower()), getattr(c, f"{name.lower()}_path")
        if pem:
            # Secrets and environment variables flatten newlines; restore them.
            data = pem.replace("\\n", "\n").encode("utf-8")
        elif path:
            data = Path(path).expanduser().read_bytes()
        else:
            raise ValueError(
                f"WAREHOUSE is snowflake but neither {name} nor {name}_PATH is set."
            )
        key = serialization.load_pem_private_key(data, password=None)
        return key.private_bytes(
            serialization.Encoding.DER,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )

    def _new_snowflake_engine(self: "One", audit: bool = False, analyst: bool = False) -> sa.Engine:
        """
        The Snowflake warehouse, as the read-only service user.

        Key-pair authentication: no password exists for this user, and nothing
        prompts for MFA. The 45s statement timeout is set per session, under
        the warehouse's own 60s cap, so a slow query comes back as a
        timeout the agent can explain rather than a hung turn.

        :param audit: Connect as the audit writer instead (SNOWFLAKE_AUDIT_ROLE,
            and SNOWFLAKE_AUDIT_USER with its key when one is named), in the
            audit schema: that role has no USAGE on the data's.
        :param analyst: Connect as the internal analysts' own user
            (SNOWFLAKE_ANALYST_USER) and role (TENANT_INTERNAL_ROLE).
        """
        c = self.config
        separate_user = audit and bool(c.snowflake_audit_private_key or c.snowflake_audit_private_key_path)
        if analyst:
            username, role = c.snowflake_analyst_user, c.tenant_internal_role
        else:
            username = c.snowflake_audit_user if separate_user else c.snowflake_user
            role = c.snowflake_audit_role if audit else c.snowflake_role
        url = sa.URL.create(
            drivername="snowflake",
            username=username,
            host=c.snowflake_account,
            database=f"{c.snowflake_database}/{AUDIT_SCHEMA if audit else c.snowflake_schema}",
            query={"warehouse": c.snowflake_warehouse, "role": role},
        )
        engine = sa.create_engine(
            url,
            connect_args={
                "private_key": self._snowflake_private_key(audit=separate_user, analyst=analyst),
                "session_parameters": {
                    "STATEMENT_TIMEOUT_IN_SECONDS": 45,
                    "QUERY_TAG": "citypulse-311-lens",
                },
            },
        )
        sa.event.listen(engine, "connect", secondary_roles_off)
        return engine

    @property
    def warehouse_schema(self: "One") -> str:
        """The schema the agent's tables live in, as SQLAlchemy names it."""
        if self.config.warehouse == "snowflake":
            return (self.config.snowflake_schema or "ANALYTICS").lower()
        return self.config.schema_name

    @property
    def sql_dialect(self: "One") -> str:
        """The sqlglot dialect queries must be in to run on the warehouse."""
        return "snowflake" if self.config.warehouse == "snowflake" else "postgres"

    @cached_property
    def remote_postgres_engine(self: "One") -> sa.Engine:
        """
        The shared PostgreSQL instance, unscoped.

        For work that has to reach across schemas -- creating this project's
        schema, inspecting what exists. The agent never uses this one.
        """
        return self._new_postgres_engine()

    @cached_property
    def engine(self: "One") -> sa.Engine:
        """
        The engine everything is served from: our schema in the shared database.

        **The same database in every environment, laptop included.** It used to
        follow the runtime, which meant one prompt and two dialects: SQL examples
        written against SQLite shipped to PostgreSQL, where ``JULIANDAY`` and
        ``strftime`` do not exist. Nothing failed loudly, because the SQL tool
        hands database errors back to the model as text -- the symptom was worse
        answers. The cost of the fix is that local development needs the ``DB_*``
        variables and a completed sync.

        WAREHOUSE=snowflake serves the same tables from Snowflake instead; the
        SQL the agent writes stays PostgreSQL and is transpiled on the way in.
        """
        if self.config.warehouse == "snowflake":
            return self._new_snowflake_engine()
        return self._new_postgres_engine(schema_name=self.config.schema_name)

    @cached_property
    def internal_engine(self: "One") -> sa.Engine:
        """
        The engine a read that needs every tenant goes through: an internal
        analyst's query, a reference value, the count a role is compared with.

        With SNOWFLAKE_ANALYST_USER set, a connection of its own as that user
        and TENANT_INTERNAL_ROLE, which the login connection's user then does
        not hold. Without it, the query engine: the read switches to the role
        there (``TenantAccess.internal_run_as``), or already runs as it.
        """
        if self.config.warehouse == "snowflake" and self.config.snowflake_analyst_user:
            return self._new_snowflake_engine(analyst=True)
        return self.engine

    @cached_property
    def audit_engine(self: "One") -> sa.Engine:
        """
        The engine QUERY_LOG and FEEDBACK rows are written through.

        With SNOWFLAKE_AUDIT_ROLE set, a connection of its own as that role,
        so the role a user's query runs as needs no INSERT on anything.
        Without it, the query engine: the writes run as SNOWFLAKE_ROLE, as
        they did before the role existed.
        """
        if self.config.warehouse == "snowflake" and self.config.snowflake_audit_role:
            return self._new_snowflake_engine(audit=True)
        return self.engine

    @cached_property
    def operator_engine(self: "One") -> sa.Engine | None:
        """
        The loader's connection, in the audit schema: the one that reads
        QUERY_LOG and FEEDBACK. No role a user's query runs as holds a SELECT
        on either, so nothing the model writes can reach them, and the
        operator's commands that read them come here.

        None where the warehouse is not Snowflake or the loader's key is not
        on this machine, which is every deployed runtime and CI.
        """
        if self.config.warehouse != "snowflake":
            return None
        user, role, key_path = loader_login()
        if not key_path.exists():
            return None
        c = self.config
        url = sa.URL.create(
            drivername="snowflake",
            username=user,
            host=c.snowflake_account,
            database=f"{c.snowflake_database}/{AUDIT_SCHEMA}",
            query={"warehouse": c.snowflake_warehouse, "role": role},
        )
        engine = sa.create_engine(
            url,
            connect_args={
                "private_key_file": str(key_path),
                "session_parameters": {
                    "STATEMENT_TIMEOUT_IN_SECONDS": 45,
                    "QUERY_TAG": "citypulse-311-lens-operator",
                },
            },
        )
        sa.event.listen(engine, "connect", secondary_roles_off)
        return engine

    @cached_property
    def database_schema_str(self: "One") -> str:
        """
        The database schema, encoded in the compact format the agent reads.

        Scoped to this project's schema, so the agent never sees another
        project's tables in the shared instance.

        An absent schema and an empty one look identical to the reflector, so an
        unsynced database would otherwise hand the agent no tables at all -- it
        would invent plausible ones and answer confidently out of thin air.
        """
        # The schema goes on the MetaData, not only on reflect(): the encoder
        # labels the block with `metadata.schema`, and without it the agent is
        # told it is looking at a schema called "default".
        schema = self.warehouse_schema
        if self.config.warehouse == "snowflake":
            # Three queries instead of reflection's hundred-odd; see
            # db_schema/snowflake.py for why that is a cold-start problem.
            from ..db_schema.snowflake import snowflake_metadata

            metadata = snowflake_metadata(self.engine, self.config.snowflake_database, schema)
        else:
            metadata = sa.MetaData(schema=schema)
            metadata.reflect(bind=self.engine, schema=schema)
        schema_info = new_schema_info(
            engine=self.engine,
            metadata=metadata,
            schema_name=schema,
        )
        database_info = new_database_info(
            # Labelled with the schema name: there is one schema, and a
            # second hand-written name for it was one more thing to keep
            # in step for no reader.
            name=schema,
            # PostgreSQL even on Snowflake: the label tells the SQL writer
            # which dialect to write, and the writer always writes PostgreSQL.
            # The guard transpiles to the warehouse's dialect.
            db_type=DbTypeEnum.POSTGRESQL,
            schemas=[
                schema_info,
            ],
        )
        if not schema_info.tables:  # pragma: no cover - needs an unsynced schema
            raise RuntimeError(
                f"PostgreSQL schema {self.config.schema_name!r} has no tables. "
                f"An absent schema and an empty one look identical to the "
                f"reflector, so this is almost certainly a database that was "
                f"never loaded. Load the dataset into it first."
            )
        return encode_database_info(database_info=database_info)

    def execute_sql_query(self: "One", sql: str) -> str:
        """Execute a SELECT query and return results as a Markdown table."""
        return execute_sql_query(
            engine=self.engine,
            sql=sql,
        )
