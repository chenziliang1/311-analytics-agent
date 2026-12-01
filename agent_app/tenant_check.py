# -*- coding: utf-8 -*-

"""
Whether the roles tenant scope maps users to work in the warehouse.

:mod:`agent_app.tenant_access` checks a role's *name* only, so a mapping that
is wrong in the warehouse surfaces as someone's failed or empty question: a
role the service user cannot take fails at the first query; a role the row
access policy has no row for returns no rows and no error; a role as broad as
the service role sees every tenant, silently. This asks each mapped role the
same question -- how many tenants do you see -- and says which of those it is.
A map that names the service role itself is a failure without asking: the
agent refuses that user (TenantAccess.role_for).

Twice over. ``agent-app check-tenant-roles`` asks every mapped role at once,
by hand, and reports. :class:`RoleVerifier` is the agent asking for itself:
the first time a role is about to run someone's query, and again when the
answer is a few minutes old, it asks that one role and refuses the user if
the role cannot be taken, sees nothing, or sees everything. Not at startup:
a role table changes while the process runs, and one bad row should cost
that row's users their answers, not everyone theirs.
"""

import dataclasses
import time
import typing as T

from . import sql_utils
from .tenant_access import NOT_CONFIGURED, TenantAccess, same_role

TENANTS = "SELECT COUNT(DISTINCT tenant_id) AS n FROM service_requests"

CANNOT_TAKE = "cannot be taken"
NO_TENANT = "maps to no tenant"
EVERY_TENANT = "sees every tenant"
SERVICE_ROLE = "is the service role"
OK = "ok"


@dataclasses.dataclass(frozen=True)
class RoleCheck:
    role: str
    #: The logins mapped to it; ``(default)`` for TENANT_DEFAULT_ROLE.
    logins: list[str]
    #: One of CANNOT_TAKE, NO_TENANT, EVERY_TENANT, SERVICE_ROLE, OK.
    outcome: str
    #: Distinct tenants the role sees, None when it could not be asked.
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
    #: Distinct tenants the service role sees, None when it could not be asked.
    service_tenants: int | None = None
    #: Why the service role's own count failed; then no role was asked.
    error: str | None = None
    checks: list[RoleCheck] = dataclasses.field(default_factory=list)
    #: Logins that run as the service role (TENANT_INTERNAL_USERS): listed so
    #: whoever reads the report sees who has every tenant, not asked anything.
    internal_users: list[str] = dataclasses.field(default_factory=list)

    @property
    def problems(self) -> list[RoleCheck]:
        return [c for c in self.checks if c.problem]

    @property
    def ok(self) -> bool:
        return self.error is None and not self.problems


def _count(engine, **run_as) -> tuple[int | None, str | None]:
    result = sql_utils.fetch_rows(engine, TENANTS, 1, **run_as)
    if result.error:
        return None, result.error
    return (int(result.rows[0][0] or 0) if result.rows else 0), None


def check_tenant_roles(engine, access: TenantAccess) -> TenantRoleReport:
    """
    Ask every role in ``access`` -- each one the map names, and the default --
    how many tenants it sees, and compare it with the service role.

    Each role is asked the way :func:`~agent_app.mcp_server.warehouse.run_as_for`
    would run a user's query: switched to, and back to the internal role after.
    """
    if access.unscoped:
        return TenantRoleReport(enabled=False, unscoped=True)
    if not access.enabled:
        return TenantRoleReport(enabled=False, error=NOT_CONFIGURED)
    logins: dict[str, list[str]] = {}
    for login, role in dict(access.user_roles).items():
        logins.setdefault(role, []).append(login)
    if access.default_role is not None:
        logins.setdefault(access.default_role, []).append("(default)")

    service, error = _count(engine)
    if error:
        return TenantRoleReport(enabled=True, error=f"the service role's own count failed: {error}")
    checks = []
    for role, names in logins.items():
        if same_role(role, access.internal_role):
            # Not asked: the agent refuses these users whatever it would see.
            checks.append(RoleCheck(role, names, SERVICE_ROLE, problem=True))
            continue
        tenants, error = _count(engine, role=role, restore_role=access.internal_role)
        if error:
            check = RoleCheck(role, names, CANNOT_TAKE, error=error, problem=True)
        elif tenants == 0:
            check = RoleCheck(role, names, NO_TENANT, tenants=0, problem=True)
        elif tenants == service:
            check = RoleCheck(role, names, EVERY_TENANT, tenants=tenants, problem=True)
        else:
            check = RoleCheck(role, names, OK, tenants=tenants)
        checks.append(check)
    return TenantRoleReport(
        enabled=True, service_tenants=service, checks=checks, internal_users=sorted(access.internal_users)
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
    """

    def __init__(
        self,
        engine,
        internal_role: str | None,
        ttl_seconds: float = 300.0,
        clock: T.Callable[[], float] = time.monotonic,
        on_error: T.Callable[[str], None] | None = None,
    ):
        self._engine = engine
        self._internal_role = internal_role
        self._ttl = ttl_seconds
        self._clock = clock
        self._on_error = on_error
        self._service: tuple[float, int] | None = None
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
            service, error = _count(self._engine)
            if error:
                return self._failed("tenant scope could not be verified in the warehouse", error)
            self._service = (now, service)
        service = self._service[1]
        if service == 0:
            return None
        tenants, error = _count(self._engine, role=role, restore_role=self._internal_role)
        if error:
            return self._failed(f"the warehouse role {role} could not be used", error)
        if tenants == 0:
            verdict = f"the warehouse role {role} {NO_TENANT}"
        elif tenants == service and service > 1:
            verdict = f"the warehouse role {role} {EVERY_TENANT}; it may not run a user's query"
        else:
            verdict = None
        self._verdicts[role] = (now, verdict)
        return verdict


def render(report: TenantRoleReport, internal_role: str | None = None) -> str:
    if report.unscoped:
        return "Tenant scoping is off (TENANT_SCOPE=off): every user runs as the service role. Nothing to check."
    if not report.enabled:
        return f"FAIL  every query is refused: {report.error}"
    if report.service_tenants is None:
        return f"FAIL  {report.error}"
    who = internal_role or "the connection's own"
    lines = [f"The service role ({who}) sees {report.service_tenants} tenants."]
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
        elif c.outcome == NO_TENANT:
            detail = f"{NO_TENANT}: the row access policy matches nothing for it (no TENANT_ROLE_ACCESS row?)"
        else:
            detail = f"ok, {c.tenants} tenant{'s' if c.tenants != 1 else ''}"
        lines.append(f"  {mark}  {c.role:28s} {detail}  [{', '.join(c.logins)}]")
    problems = len(report.problems)
    lines.append(f"\n{problems} problem{'s' if problems != 1 else ''}." if problems else "\nEvery role checks out.")
    return "\n".join(lines)
