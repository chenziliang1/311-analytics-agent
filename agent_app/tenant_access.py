# -*- coding: utf-8 -*-

"""
Which warehouse role a signed-in user's queries run as.

The warehouse holds every tenant, and its row access policy decides what a
query sees by the session's *role*, not by who is signed in: the agent's
service connection is one identity, cross-tenant by design. Scoping a user to
their tenant therefore means running their query under a role the policy maps
to that tenant, and this is the one place that mapping is decided.

Fail closed. Once a map is configured, a user it does not name gets the
default role, and with no default their queries are refused -- never the
service connection's own, all-seeing role.

Running every user as the connection's role is something a deployment has to
say (``TENANT_SCOPE=off``): one that serves internal staff only has no mapping
to keep. It is never what is left over when nothing is configured. A map that
went missing and a deployment that never had one look the same from here, and
if "no map" meant "everyone is internal", losing the configuration would turn
tenant scope off without a word. With neither the switch nor a map, every
query is refused.

The connection's own role is not one a map can hand out, and neither is any
other role the row access policy shows every tenant to (the loader's, the
account's administrators: ``TENANT_CROSS_TENANT_ROLES``). In a scoped
deployment the people who see every tenant are named in their own list
(``TENANT_INTERNAL_USERS``), and a map entry, default or role table row naming
one of those roles is refused: one wrong role in a row otherwise turns a
customer's user into an analyst over all of them, and whoever may write the
role table would be deciding who that is.

All of that is this process keeping its own configuration straight, and a
deployment that says "off" where it should say "on" has told it the opposite
of the truth. Where that must not show every tenant either, the warehouse is
what holds: the connection logs in as a role the policy shows *no* tenant to
(``SNOWFLAKE_ROLE``, the login role), and the role that sees every tenant is a
second one (``TENANT_INTERNAL_ROLE``) that only an internal analyst's query
switches to, as a customer's switches to theirs. Whatever this process then
gets wrong, a query nobody switched a role for returns no rows.
"""

import dataclasses
import re
import time
import typing as T

#: Warehouse role names, as both Snowflake and PostgreSQL spell unquoted
#: identifiers. Role names come from configuration, never from the model, but
#: they are interpolated into a USE ROLE statement, so they are checked anyway.
ROLE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


def check_role_name(name: str, what: str = "role") -> str:
    if not ROLE_NAME.fullmatch(name or ""):
        raise ValueError(f"{what} {name!r} is not a plain identifier (letters, digits, _ and $)")
    return name


#: A table name as ``schema.table`` or ``db.schema.table``, each part a plain
#: identifier: it is interpolated into the SELECT that reads the role table.
TABLE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*){0,2}$")


def check_table_name(name: str, what: str = "table") -> str:
    if not TABLE_NAME.fullmatch(name or ""):
        raise ValueError(f"{what} {name!r} is not a plain table name (schema.table)")
    return name


#: TENANT_SCOPE: scope every user by the map, or say that nobody is scoped.
SCOPE_ON, SCOPE_OFF = "on", "off"


def parse_scope(text: str | None) -> str | None:
    """``"on"``, ``"off"``, or None when the switch is not set at all."""
    value = (text or "").strip().lower()
    if not value:
        return None
    if value not in (SCOPE_ON, SCOPE_OFF):
        raise ValueError(f"TENANT_SCOPE {text!r} is neither {SCOPE_ON!r} nor {SCOPE_OFF!r}")
    return value


def parse_logins(text: str | None) -> frozenset[str]:
    """``"alice, bob"`` -> ``{"alice", "bob"}``; case kept, as in the role map."""
    return frozenset(login.strip() for login in (text or "").split(",") if login.strip())


def same_role(a: str | None, b: str | None) -> bool:
    """Unquoted identifiers: both warehouses fold case, so SHOP_RO is shop_ro."""
    return a is not None and b is not None and a.upper() == b.upper()


#: Snowflake's own administration roles. No user's query runs as one,
#: whatever a deployment's list of cross-tenant roles says or has lost.
SYSTEM_ROLES = frozenset({"ACCOUNTADMIN", "SECURITYADMIN", "SYSADMIN", "USERADMIN", "ORGADMIN"})


def parse_roles(text: str | None, what: str = "role") -> frozenset[str]:
    """``"SHOP_LOADER, sysadmin"`` -> ``{"SHOP_LOADER", "SYSADMIN"}``: upper case, as the warehouse folds them."""
    return frozenset(
        check_role_name(role.strip(), what).upper() for role in (text or "").split(",") if role.strip()
    )


def parse_role_map(text: str | None) -> dict[str, str]:
    """
    ``"octocat=CITYPULSE_TENANT_DEMO, ada=CITYPULSE_TENANT_X"`` -> ``{"octocat": ..., "ada": ...}``.

    Logins keep their case as the sign-in provider reports them; roles are
    checked as identifiers.
    """
    roles: dict[str, str] = {}
    for entry in (text or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        if "=" not in entry:
            raise ValueError(f"TENANT_ROLE_MAP entry {entry!r} is not login=ROLE")
        login, role = (part.strip() for part in entry.split("=", 1))
        if not login:
            raise ValueError(f"TENANT_ROLE_MAP entry {entry!r} has no login")
        roles[login] = check_role_name(role, "TENANT_ROLE_MAP role")
    return roles


class RoleDirectory(T.Mapping[str, str]):
    """
    Login -> role, read from somewhere that can change (a warehouse table)
    and refreshed every ``ttl_seconds``, with a static map laid over it.

    A customer is added by one row in the table, not by a redeploy. When the
    source fails, the last good reading stays in force rather than every
    user becoming unmapped at once; before any good reading, nobody is
    mapped, which with no default role means nobody runs a query: fail
    closed, loudly. That last part holds only because the TenantAccess
    holding this directory is marked ``configured``: an empty directory on
    its own looks like no map at all.
    """

    def __init__(
        self,
        source: T.Callable[[], T.Iterable[tuple[str, str]]],
        overrides: T.Mapping[str, str] | None = None,
        ttl_seconds: float = 300.0,
        clock: T.Callable[[], float] = time.monotonic,
        on_error: T.Callable[[Exception], None] | None = None,
    ):
        self._source = source
        self._overrides = dict(overrides or {})
        self._ttl = ttl_seconds
        self._clock = clock
        self._on_error = on_error
        self._loaded: dict[str, str] = {}
        self._read_at: float | None = None

    def _current(self) -> dict[str, str]:
        now = self._clock()
        if self._read_at is None or now - self._read_at >= self._ttl:
            try:
                rows = {}
                for login, role in self._source():
                    rows[str(login)] = check_role_name(str(role), "role table role")
                self._loaded = rows
            except Exception as e:
                if self._on_error is not None:
                    self._on_error(e)
            self._read_at = now
        return {**self._loaded, **self._overrides}

    def __getitem__(self, login: str) -> str:
        return self._current()[login]

    def __iter__(self):
        return iter(self._current())

    def __len__(self) -> int:
        return len(self._current())

    def refresh(self) -> None:
        """Read the source again on the next lookup."""
        self._read_at = None


#: The refusal when a deployment has neither said who its users are scoped as
#: nor that they are not scoped.
NOT_CONFIGURED = (
    "tenant scope is not configured for this deployment: set TENANT_SCOPE=off if every "
    "user is an internal analyst, or map users to warehouse roles (TENANT_ROLE_MAP, "
    "TENANT_ROLE_TABLE, TENANT_DEFAULT_ROLE)"
)


@dataclasses.dataclass(frozen=True)
class TenantAccess:
    #: The role an internal analyst's queries run as: cross-tenant. The
    #: service connection's own unless ``login_role`` is set. None where the
    #: warehouse has no role in its connection (local PostgreSQL).
    internal_role: str | None
    #: Sign-in login -> the role that user's queries run as.
    user_roles: T.Mapping[str, str] = dataclasses.field(default_factory=dict)
    #: The role for a user the map does not name. None refuses their queries.
    default_role: str | None = None
    #: Logins that run as ``internal_role`` in a scoped deployment. The only
    #: way to it: the map cannot name ``internal_role``.
    internal_users: frozenset[str] = frozenset()
    #: Per-user scope was configured, whatever the map holds right now. Set
    #: when a role table is named: a table that cannot be read yet (or is
    #: empty) leaves ``user_roles`` empty, and an empty map must not read as
    #: "nothing configured, everyone is internal", or the one failure the
    #: directory is built to survive would hand every user the service
    #: connection's cross-tenant role.
    configured: bool = False
    #: The deployment says every user is an internal analyst (TENANT_SCOPE=off):
    #: queries run as the connection's own role. Stated, never inferred from
    #: an absent map, and never set together with one.
    unscoped: bool = False
    #: The other roles the row access policy shows every tenant to. Like
    #: ``internal_role``, none is a role the map can hand out. SYSTEM_ROLES
    #: are refused whether or not they are listed.
    cross_tenant_roles: frozenset[str] = frozenset()
    #: The connection's own role, where that is not ``internal_role``
    #: (TENANT_INTERNAL_ROLE is set): one the row access policy shows no
    #: tenant to. An internal analyst's query then switches role like anyone
    #: else's, and a query nothing switched a role for sees no rows.
    login_role: str | None = None
    #: ``internal_role`` has a connection of its own, as a user of its own
    #: (SNOWFLAKE_ANALYST_USER): the login connection's user does not hold the
    #: role, so nothing that goes wrong on that connection can reach it.
    internal_connection: bool = False

    @property
    def connection_role(self) -> str | None:
        """What the session logs in as, and is put back to after a query ran as another role."""
        return self.login_role or self.internal_role

    @property
    def internal_run_as(self) -> dict:
        """
        ``fetch_rows`` keyword arguments for a read that has no user and needs
        every tenant (a reference value, the count a role is compared with):
        nothing where the connection already is the internal role, which the
        analysts' own connection is too (``internal_connection``; the read
        then goes through that engine, not the login one).
        """
        if self.login_role is None or self.internal_connection:
            return {}
        return dict(role=self.internal_role, restore_role=self.login_role)

    @property
    def internal_role_label(self) -> str:
        return "service role" if self.login_role is None else "internal analysts' role"

    def cross_tenant(self, role: str | None) -> bool:
        """``role`` sees every tenant by the policy's own list, the service role apart."""
        return role is not None and role.upper() in SYSTEM_ROLES | {r.upper() for r in self.cross_tenant_roles}

    @property
    def enabled(self) -> bool:
        """Per-user scope is configured at all."""
        return (
            self.configured
            or bool(self.internal_users)
            or bool(self.user_roles)
            or self.default_role is not None
        )

    def role_for(self, user_id: str | None) -> "RoleDecision":
        """The role ``user_id``'s queries run as, or the refusal."""
        if self.unscoped:
            return RoleDecision(role=None, switch=False)
        if not self.enabled:
            return RoleDecision(role=None, switch=False, refused=NOT_CONFIGURED)
        if user_id and user_id in self.internal_users:
            # Nothing to switch where the connection already is the internal role.
            return RoleDecision(role=self.internal_role, switch=self.login_role is not None, internal=True)
        role = self.user_roles.get(user_id or "", self.default_role)
        if role is None:
            return RoleDecision(
                role=None,
                switch=False,
                refused=f"no tenant access is configured for user {user_id or 'anonymous'!r}",
            )
        if same_role(role, self.internal_role):
            # Whatever the row was meant to say, it does not make an analyst.
            return RoleDecision(
                role=None,
                switch=False,
                refused=(
                    f"user {user_id or 'anonymous'!r} is mapped to the {self.internal_role_label} {role}, "
                    "which sees every tenant; internal analysts are named in TENANT_INTERNAL_USERS"
                ),
            )
        if self.cross_tenant(role):
            return RoleDecision(
                role=None,
                switch=False,
                refused=(
                    f"user {user_id or 'anonymous'!r} is mapped to {role}, a role the row access "
                    "policy shows every tenant to; no user's query runs as it"
                ),
            )
        return RoleDecision(role=role, switch=True)


@dataclasses.dataclass(frozen=True)
class RoleDecision:
    #: The role the query runs as. None: the connection's own.
    role: str | None
    #: The session must switch to ``role`` before the query runs.
    switch: bool
    #: Why the query may not run at all, else None.
    refused: str | None = None
    #: The user is a named internal analyst: ``role`` sees every tenant and is
    #: meant to, so it is not asked what it sees.
    internal: bool = False
