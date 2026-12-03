# -*- coding: utf-8 -*-

"""
Whether the roles tenant scope maps users to work in the warehouse.

:mod:`agent_app.tenant_access` checks a role's *name* only, so a mapping that
is wrong in the warehouse surfaces as someone's failed or empty question: a
role the service user cannot take fails at the first query; a role the row
access policy has no row for returns no rows and no error; a role as broad as
the service role sees every tenant, silently. This asks each mapped role the
same question -- how many tenants do you see -- and says which of those it is.
A map that names the service role itself, or another role the policy shows
every tenant to, is a failure without asking: the agent refuses that user
(TenantAccess.role_for).

A sanity check, not a proof. It catches a role that sees nothing and a role
that sees everything. A role meant for one tenant that sees five passes: the
count says how many tenants a role sees, and nothing here knows how many it
should. Which tenants a role is mapped to is TENANT_ROLE_ACCESS's to get
right, and a person's to read (``check-tenant-roles`` prints each count).

Twice over. ``agent-app check-tenant-roles`` asks every mapped role at once,
by hand, and reports. :class:`RoleVerifier` is the agent asking for itself:
the first time a role is about to run someone's query, and again when the
answer is a few minutes old, it asks that one role and refuses the user if
the role cannot be taken, sees nothing, or sees everything. Not at startup:
a role table changes while the process runs, and one bad row should cost
that row's users their answers, not everyone theirs.

Where the connection logs in as a role of its own (TENANT_INTERNAL_ROLE is
set), "the service role" below is the internal analysts' role, switched to for
the count, and the login role is asked too: it is there to see no tenant, and
``check-tenant-roles`` fails if it sees one. Where the analysts' role has a
user and a connection of its own as well (SNOWFLAKE_ANALYST_USER), the counts
every role is compared with are taken on that connection, and the check fails
if the login connection can still take the role: the second user is there so
that it cannot. :class:`UnscopedCheck` is the other end of the same
arrangement: a deployment that says TENANT_SCOPE=off against such a warehouse
is refused instead of answering "no rows" to everything, and
``check-tenant-roles`` asks the same of it.
"""

import dataclasses
import time
import typing as T

from . import sql_utils
from .tenant_access import NOT_CONFIGURED, TenantAccess, same_role

#: Two counts, both through the row access policy. ``tenants`` has one row
#: per tenant, so a role mapped to a tenant that has no request yet still
#: sees one: counting only the requests refused every new customer. The
#: requests are counted as well because they are what a query reads: a policy
#: that is on ``tenants`` and missing from ``service_requests`` would
#: otherwise pass.
TENANTS = (
    "SELECT (SELECT COUNT(*) FROM tenants) AS tenant_rows, "
    "(SELECT COUNT(DISTINCT tenant_id) FROM service_requests) AS in_requests"
)

CANNOT_TAKE = "cannot be taken"
NO_TENANT = "maps to no tenant"
EVERY_TENANT = "sees every tenant"
SERVICE_ROLE = "is the service role"
CROSS_TENANT_ROLE = "is a role the policy shows every tenant to"
OK = "ok"


@dataclasses.dataclass(frozen=True)
class Seen:
    #: Rows of the tenant table the role sees.
    tenants: int
    #: Distinct tenants among the requests it sees.
    in_requests: int

    def as_much_as(self, service: "Seen", more_than: int = 0) -> bool:
        """
        Everything the service role sees, in either count. One tenant with
        requests in the whole warehouse is not "every tenant": the role
        scoped to that tenant sees it too.
        """
        return (service.tenants > more_than and self.tenants >= service.tenants) or (
            service.in_requests > 1 and self.in_requests >= service.in_requests
        )


@dataclasses.dataclass(frozen=True)
class RoleCheck:
    role: str
    #: The logins mapped to it; ``(default)`` for TENANT_DEFAULT_ROLE.
    logins: list[str]
    #: One of CANNOT_TAKE, NO_TENANT, EVERY_TENANT, SERVICE_ROLE, CROSS_TENANT_ROLE, OK.
    outcome: str
    #: Tenants the role sees (rows of the tenant table), None when it could not be asked.
    tenants: int | None = None
    #: The warehouse's message when the role could not be taken.
    error: str | None = None
    #: Wrong enough to fix: everything but OK.
    problem: bool = False


@dataclasses.dataclass(frozen=True)
class TenantRoleReport:
    #: Per-user scope is configured at all; when not, nothing was asked.
    enabled: bool
    #: Scope is off because the deployment says so (TENANT_SCOPE=off), as
    #: opposed to not configured, which refuses every query.
    unscoped: bool = False
    #: Tenants the service role sees, None when it could not be asked.
    service_tenants: int | None = None
    #: Why the service role's own count failed; then no role was asked.
    error: str | None = None
    checks: list[RoleCheck] = dataclasses.field(default_factory=list)
    #: Logins that run as the service role (TENANT_INTERNAL_USERS): listed so
    #: whoever reads the report sees who has every tenant, not asked anything.
    internal_users: list[str] = dataclasses.field(default_factory=list)
    #: What the connection's own role sees where it is not the internal role
    #: (TenantAccess.login_role). Anything but nothing is a failure: it is
    #: what a query runs as when no role was switched to.
    login_sees: Seen | None = None
    #: The login connection was able to switch to the internal role although
    #: that role has a connection of its own (TenantAccess.internal_connection).
    #: None where there is no such connection, and nothing was tried.
    login_takes_internal: bool | None = None
    #: What the connection sees in a deployment that says nobody is scoped.
    #: Nothing is a failure there: every answer would be "no rows". None where
    #: the connection has no role to ask as (PostgreSQL).
    unscoped_sees: Seen | None = None

    @property
    def problems(self) -> list[RoleCheck]:
        return [c for c in self.checks if c.problem]

    @property
    def login_role_sees_a_tenant(self) -> bool:
        return self.login_sees is not None and (self.login_sees.tenants > 0 or self.login_sees.in_requests > 0)

    @property
    def unscoped_sees_no_tenant(self) -> bool:
        return self.unscoped_sees is not None and not (self.unscoped_sees.tenants or self.unscoped_sees.in_requests)

    @property
    def ok(self) -> bool:
        return (
            self.error is None
            and not self.problems
            and not self.login_role_sees_a_tenant
            and not self.login_takes_internal
            and not self.unscoped_sees_no_tenant
        )


def _count(engine, said: bool = True, **run_as) -> tuple[Seen | None, str | None]:
    """
    Through :func:`~agent_app.sql_utils.fetch_rows`, the function a user's
    query runs through: the same switch to the role, the same rolled-back
    transaction, the same return to the internal role or discarded connection.

    :param said: Whether a failure comes back as the database said it, for
        the audit log, or as what failed and its code only, for a report
        anyone may read: the database's sentence names the role and the
        warehouse.
    """
    result = sql_utils.fetch_rows(engine, TENANTS, 1, **run_as)
    if result.error:
        return None, result.error if said else result.failure
    row = result.rows[0] if result.rows else (0, 0)
    return Seen(int(row[0] or 0), int(row[1] or 0)), None


def check_tenant_roles(engine, access: TenantAccess, internal_engine=None) -> TenantRoleReport:
    """
    Ask every role in ``access`` -- each one the map names, and the default --
    how many tenants it sees, and compare it with the service role.

    Each role is asked the way :func:`~agent_app.mcp_server.warehouse.run_as_for`
    would run a user's query: switched to, and back to the connection's own
    role after. A deployment that says nobody is scoped has no role to ask,
    and is asked what :class:`UnscopedCheck` asks it before a query: whether
    its connection sees a tenant at all.

    :param internal_engine: The analysts' own connection, where the internal
        role has one (``TenantAccess.internal_connection``).
    """
    if access.unscoped:
        if access.connection_role is None:
            return TenantRoleReport(enabled=False, unscoped=True)
        seen, error = _count(engine, said=False)
        if error:
            return TenantRoleReport(enabled=False, unscoped=True, error=f"the connection's own count failed: {error}")
        return TenantRoleReport(enabled=False, unscoped=True, service_tenants=seen.tenants, unscoped_sees=seen)
    if not access.enabled:
        return TenantRoleReport(enabled=False, error=NOT_CONFIGURED)
    if access.internal_connection and internal_engine is None:
        return TenantRoleReport(enabled=True, error="the internal analysts' connection was not given to the check")
    logins: dict[str, list[str]] = {}
    for login, role in dict(access.user_roles).items():
        logins.setdefault(role, []).append(login)
    if access.default_role is not None:
        logins.setdefault(access.default_role, []).append("(default)")

    reference_engine = internal_engine if access.internal_connection else engine
    service, error = _count(reference_engine, said=False, **access.internal_run_as)
    if error:
        return TenantRoleReport(enabled=True, error=f"the {access.internal_role_label}'s own count failed: {error}")
    login_sees, login_takes_internal = None, None
    if access.login_role is not None:
        login_sees, error = _count(engine, said=False)
        if error:
            return TenantRoleReport(enabled=True, error=f"the login role's count failed: {error}")
    if access.internal_connection:
        # After the login role's own count: that the connection works is
        # known, so a refusal here is the warehouse's and not the network's.
        _, error = _count(engine, role=access.internal_role, restore_role=access.login_role)
        login_takes_internal = error is None
    checks = []
    for role, names in logins.items():
        if same_role(role, access.internal_role) or access.cross_tenant(role):
            # Not asked: the agent refuses these users whatever it would see.
            outcome = SERVICE_ROLE if same_role(role, access.internal_role) else CROSS_TENANT_ROLE
            checks.append(RoleCheck(role, names, outcome, problem=True))
            continue
        seen, error = _count(engine, said=False, role=role, restore_role=access.connection_role)
        if error:
            check = RoleCheck(role, names, CANNOT_TAKE, error=error, problem=True)
        elif seen.tenants == 0:
            check = RoleCheck(role, names, NO_TENANT, tenants=0, problem=True)
        elif seen.as_much_as(service):
            check = RoleCheck(role, names, EVERY_TENANT, tenants=seen.tenants, problem=True)
        else:
            check = RoleCheck(role, names, OK, tenants=seen.tenants)
        checks.append(check)
    return TenantRoleReport(
        enabled=True,
        service_tenants=service.tenants,
        checks=checks,
        internal_users=sorted(access.internal_users),
        login_sees=login_sees,
        login_takes_internal=login_takes_internal,
    )


class RoleVerifier:
    """
    ``verifier(role)``: why ``role`` may not run a user's query, or None.

    Asked of the warehouse, not of the configuration: the role is switched
    to and counted, and the count compared with the service role's own. A
    verdict is kept for ``ttl_seconds`` -- a refusal as long as a pass, so a
    fixed mapping starts working within the TTL and a role that was widened
    stops within it. What could not be asked is never kept and is refused:
    not knowing what a role sees is no reason to run a query as it.

    Two things it cannot tell apart, and lets through: a warehouse where the
    service role itself sees one tenant (a scoped role seeing "all one" is
    right), and one where it sees none (nothing to compare with, and nothing
    to leak).

    And one it does not look for: a role that sees more tenants than it
    should and fewer than all. See the module docstring.

    :param connection_role: What the session is put back to after each count.
    :param reference_run_as: How the count every role is compared with is
        taken, where the connection's own role is not the one that sees every
        tenant (``TenantAccess.internal_run_as``).
    :param reference_engine: Where it is taken, when the role that sees every
        tenant has a connection of its own; ``engine`` otherwise.
    """

    def __init__(
        self,
        engine,
        connection_role: str | None,
        ttl_seconds: float = 300.0,
        clock: T.Callable[[], float] = time.monotonic,
        on_error: T.Callable[[str], None] | None = None,
        reference_run_as: dict | None = None,
        reference_engine=None,
    ):
        self._engine = engine
        self._reference_engine = reference_engine if reference_engine is not None else engine
        self._connection_role = connection_role
        self._reference_run_as = dict(reference_run_as or {})
        self._ttl = ttl_seconds
        self._clock = clock
        self._on_error = on_error
        self._service: tuple[float, Seen] | None = None
        self._verdicts: dict[str, tuple[float, str | None]] = {}

    def _fresh(self, kept: tuple[float, T.Any] | None, now: float) -> bool:
        return kept is not None and now - kept[0] < self._ttl

    def _failed(self, what: str, error: str) -> str:
        # The warehouse's message goes to the log; the user is told only that
        # the check did not happen.
        if self._on_error is not None:
            self._on_error(f"{what}: {error}")
        return what

    def __call__(self, role: str) -> str | None:
        now = self._clock()
        kept = self._verdicts.get(role)
        if self._fresh(kept, now):
            return kept[1]
        if not self._fresh(self._service, now):
            service, error = _count(self._reference_engine, **self._reference_run_as)
            if error:
                return self._failed("tenant scope could not be verified in the warehouse", error)
            self._service = (now, service)
        service = self._service[1]
        if service.tenants == 0:
            return None
        seen, error = _count(self._engine, role=role, restore_role=self._connection_role)
        if error:
            return self._failed(f"the warehouse role {role} could not be used", error)
        if seen.tenants == 0:
            verdict = f"the warehouse role {role} {NO_TENANT}"
        elif seen.as_much_as(service, more_than=1):
            verdict = f"the warehouse role {role} {EVERY_TENANT}; it may not run a user's query"
        else:
            verdict = None
        self._verdicts[role] = (now, verdict)
        return verdict


#: What an unscoped deployment is told when its connection sees no tenant.
SEES_NO_TENANT = (
    "this deployment says TENANT_SCOPE=off, but its warehouse role sees no tenant: either "
    "nothing is loaded, or this warehouse scopes its users and the setting is wrong here "
    "(TENANT_SCOPE=on, with TENANT_INTERNAL_ROLE and a map)"
)


def asker_refusal(access: TenantAccess, login: str) -> str | None:
    """
    Why a run that asks every question as ``login`` should not start, or None.

    The eval and the canary compare each answer with a figure counted over
    every tenant, so the login they ask as has to see every tenant: anyone
    where the deployment scopes nobody, a named internal analyst where it
    scopes its users. Asked of the configuration before a model is called: a
    login that is refused, or scoped to one tenant, costs a whole run of
    wrong answers to find out.
    """
    decision = access.role_for(login)
    if access.unscoped or decision.internal:
        return None
    if decision.refused:
        why = f"every question would be refused ({decision.refused})"
    else:
        why = (
            f"it is mapped to {decision.role}, which is scoped to its tenants, while the figures "
            "the answers are compared with count every tenant"
        )
    fix = f"name it in TENANT_INTERNAL_USERS (TENANT_INTERNAL_USERS=\"{login}\")" if access.enabled else (
        "say TENANT_SCOPE=off where every user is internal (the demo warehouse), or name it in "
        "TENANT_INTERNAL_USERS where users are scoped"
    )
    return f"This run asks as the login {login!r}, and {why}. Nothing was asked: {fix}."


class UnscopedCheck:
    """
    ``check()``: why a deployment that says TENANT_SCOPE=off may not run a
    query, or None.

    "off" runs every user as the connection's own role, which is right where
    that role sees every tenant. Where the connection logs in as a role that
    sees none, "off" is a mistake the warehouse has already made harmless,
    and every answer would be "no rows matched" with nothing to say why.
    Asked once: a connection that sees a tenant is kept for the life of the
    process, one that sees none for ``ttl_seconds``, and a count that failed
    is not kept and is refused.
    """

    def __init__(
        self,
        engine,
        ttl_seconds: float = 300.0,
        clock: T.Callable[[], float] = time.monotonic,
        on_error: T.Callable[[str], None] | None = None,
    ):
        self._engine = engine
        self._ttl = ttl_seconds
        self._clock = clock
        self._on_error = on_error
        self._sees_a_tenant = False
        self._refused_at: float | None = None

    def __call__(self) -> str | None:
        if self._sees_a_tenant:
            return None
        now = self._clock()
        if self._refused_at is not None and now - self._refused_at < self._ttl:
            return SEES_NO_TENANT
        seen, error = _count(self._engine)
        if error:
            if self._on_error is not None:
                self._on_error(f"tenant scope could not be verified in the warehouse: {error}")
            return "tenant scope could not be verified in the warehouse"
        if seen.tenants == 0 and seen.in_requests == 0:
            self._refused_at = now
            return SEES_NO_TENANT
        self._sees_a_tenant = True
        return None


def render(report: TenantRoleReport, internal_role: str | None = None, login_role: str | None = None) -> str:
    if report.unscoped:
        off = "Tenant scoping is off (TENANT_SCOPE=off): every user runs as the service role"
        if report.error:
            return f"{off}.\n  FAIL  {report.error}"
        if report.unscoped_sees is None:
            return f"{off}. Nothing to check."
        if report.unscoped_sees_no_tenant:
            return f"{off}.\n  FAIL  {SEES_NO_TENANT}"
        return f"{off} ({internal_role or 'the connection\'s own'}), which sees {report.service_tenants} tenants."
    if not report.enabled:
        return f"FAIL  every query is refused: {report.error}"
    if report.service_tenants is None:
        return f"FAIL  {report.error}"
    who = internal_role or "the connection's own"
    label = "service role" if report.login_sees is None else "internal analysts' role"
    lines = [f"The {label} ({who}) sees {report.service_tenants} tenants."]
    login = login_role or "the connection's own"
    if report.login_role_sees_a_tenant:
        lines.append(
            f"  FAIL  the login role ({login}) sees {report.login_sees.tenants} tenants "
            f"({report.login_sees.in_requests} among the requests): it is there to see none, and it is "
            "what a query runs as when no role was switched to"
        )
    elif report.login_sees is not None:
        lines.append(f"  ok    the login role ({login}) sees no tenant")
    if report.login_takes_internal:
        lines.append(
            f"  FAIL  the login connection can take {who}: its user still holds the role, so the "
            "analysts' own connection (SNOWFLAKE_ANALYST_USER) separates nothing. REVOKE the role "
            "from SNOWFLAKE_USER"
        )
    elif report.login_takes_internal is not None:
        lines.append(f"  ok    the login connection cannot take {who}")
    if report.internal_users:
        lines.append(f"  Run as it, seeing every tenant (TENANT_INTERNAL_USERS): {', '.join(report.internal_users)}")
    for c in report.checks:
        mark = "FAIL" if c.problem else "ok  "
        if c.outcome == CANNOT_TAKE:
            detail = f"{CANNOT_TAKE}: {c.error}"
        elif c.outcome == EVERY_TENANT:
            detail = f"{EVERY_TENANT} ({c.tenants})"
        elif c.outcome == SERVICE_ROLE:
            detail = f"{SERVICE_ROLE}: these users are refused; an internal analyst goes in TENANT_INTERNAL_USERS"
        elif c.outcome == CROSS_TENANT_ROLE:
            detail = f"{CROSS_TENANT_ROLE}: these users are refused; no user's query runs as it"
        elif c.outcome == NO_TENANT:
            detail = f"{NO_TENANT}: the row access policy matches nothing for it (no TENANT_ROLE_ACCESS row?)"
        else:
            detail = f"ok, {c.tenants} tenant{'s' if c.tenants != 1 else ''}"
        lines.append(f"  {mark}  {c.role:28s} {detail}  [{', '.join(c.logins)}]")
    problems = len(report.problems) + report.login_role_sees_a_tenant + bool(report.login_takes_internal)
    lines.append(f"\n{problems} problem{'s' if problems != 1 else ''}." if problems else "\nEvery role checks out.")
    return "\n".join(lines)
