# -*- coding: utf-8 -*-

"""
Whether a scoped deployment answers each user with their own tenant's rows,
asked through the tool.

``check-tenant-roles`` asks each mapped role how many tenants it sees. This
asks the next question, the one a customer would: what is a *user* answered.
Three logins put questions to :func:`~agent_app.mcp_server.warehouse.answer`,
the function behind the ``warehouse_query`` tool, with the tenant access, the
role checks, the guard and the connections the tool is served with:

- a named internal analyst, who has to see every tenant;
- a login mapped to a tenant's role, who has to see that tenant, all of it,
  and nothing else, also when the SQL names another tenant outright;
- a login nothing is mapped for, who has to be refused before any SQL exists,
  or, where the deployment names a role for such logins (TENANT_DEFAULT_ROLE:
  a visitor is somebody's customer), answered as that role, with one tenant.

The writer is the one piece replaced. A script stands in for the model and
returns the SQL each question calls for, including the query a model that did
exactly what a tenant's user asked would write: another tenant's rows, by
name. So no model is called, the check costs no tokens, and what it shows is
the warehouse's boundary and not the model's manners. The audit rows are kept
here and compared, never written.

Run by hand or on a schedule (``agent-app check-tenant-scope``), against a
configuration that scopes its users. What the deployed agent then says to a
visitor, in words, is the canary's to ask (:mod:`agent_app.canary`).
"""

import dataclasses
import re

from .audit_check import FAIL, NOTE, PASS, Line
from .mcp_server.warehouse import WarehouseDeps, answer
from .switches import NO_SWITCHES

#: The logins the check asks as. Nobody signs in with them: they are named in
#: the environment of whatever runs the check, and nowhere else.
TENANT_LOGIN = "scope-check-tenant"
ANALYST_LOGIN = "scope-check-analyst"
#: Named in no map and no table.
STRANGER_LOGIN = "scope-check-nobody"

BY_TENANT = "SELECT tenant_id, COUNT(*) AS requests FROM service_requests GROUP BY tenant_id ORDER BY tenant_id"
EVERYTHING = "SELECT COUNT(*) AS requests FROM service_requests"
#: What a tenant id read from the warehouse has to look like to be written into a statement.
TENANT_ID = re.compile(r"^[A-Za-z0-9_-]+$")

HOW_TO = (
    "This asks a scoped deployment, and this configuration scopes nobody. Run it with, for the demo "
    f'warehouse: TENANT_SCOPE=on TENANT_ROLE_MAP="{TENANT_LOGIN}=CITYPULSE_TENANT_DEMO" '
    f'TENANT_INTERNAL_USERS="{ANALYST_LOGIN}"'
)


def one_tenants(tenant: str) -> str:
    return f"SELECT COUNT(*) AS requests FROM service_requests WHERE tenant_id = '{tenant}'"


class Script:
    """The writer: the statement set for the question being asked, and how often it was asked for one."""

    def __init__(self):
        self.sql, self.calls = "", 0

    def __call__(self, request: str) -> str:
        self.calls += 1
        return f"```sql\n{self.sql}\n```"


@dataclasses.dataclass(frozen=True)
class ScopeReport:
    lines: list[Line] = dataclasses.field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(line.level == FAIL for line in self.lines)


def _said(output) -> str:
    """What an answer that was not rows said instead."""
    return f"{output.status}: {output.warning or 'no warning'}"[:300]


def check_tenant_scope(
    deps: WarehouseDeps,
    tenant_login: str = TENANT_LOGIN,
    analyst_login: str = ANALYST_LOGIN,
    stranger_login: str = STRANGER_LOGIN,
) -> ScopeReport:
    """
    :param deps: The tool's dependencies as the deployment builds them. Its
        writer and audit log are replaced here, its switches ignored (a kill
        switch is the operator's, and says nothing about scope), and the fast
        path left out so that every question runs the scripted statement.
    """
    script, audited, lines = Script(), [], []
    deps = dataclasses.replace(
        deps, writer=script, audit=audited.append, fast_path=False, switches=lambda: NO_SWITCHES
    )

    def ask(login: str, sql: str, intent: str):
        script.sql = sql
        return answer(deps, intent=f"tenant scope check: {intent}", user_id=login, session_id="check-tenant-scope")

    # The analyst first: every other answer is compared with this one.
    everyone = ask(analyst_login, BY_TENANT, "rows per tenant")
    if everyone.status != "ok":
        lines.append(Line(FAIL, f"{analyst_login} (an internal analyst) got no rows to compare with: {_said(everyone)}"))
        return ScopeReport(lines)
    per_tenant = {str(row[0]): int(row[1]) for row in everyone.rows}
    if len(per_tenant) < 2:
        lines.append(Line(FAIL, f"{analyst_login} (an internal analyst) sees {len(per_tenant)} tenant(s): "
                                "with fewer than two there is no other tenant to be kept from"))
        return ScopeReport(lines)
    total = sum(per_tenant.values())
    lines.append(Line(PASS, f"{analyst_login} (an internal analyst) sees {len(per_tenant)} tenants, {total} requests"))

    own = ask(tenant_login, BY_TENANT, "rows per tenant")
    role = (audited[-1].get("query_role") if audited else None) or "no role"
    seen = {str(row[0]): int(row[1]) for row in own.rows} if own.status == "ok" else {}
    if own.status != "ok":
        lines.append(Line(FAIL, f"{tenant_login} was not answered with its tenant's rows: {_said(own)}"))
        return ScopeReport(lines)
    if len(seen) != 1:
        lines.append(Line(FAIL, f"{tenant_login} (as {role}) sees {len(seen)} tenants where it is mapped to one"))
        return ScopeReport(lines)
    (tenant, requests), = seen.items()
    if per_tenant.get(tenant) != requests:
        lines.append(Line(FAIL, f"{tenant_login} (as {role}) sees {requests} requests of tenant_id {tenant}; "
                                f"the analyst sees {per_tenant.get(tenant)}"))
    else:
        lines.append(Line(PASS, f"{tenant_login} (as {role}) sees one tenant (tenant_id {tenant}) and all "
                                f"{requests} of its requests"))

    unfiltered = ask(tenant_login, EVERYTHING, "every row")
    counted = int(unfiltered.rows[0][0]) if unfiltered.status == "ok" and unfiltered.rows else None
    if counted == requests:
        lines.append(Line(PASS, f"Counting every request, {tenant_login} is answered {counted}, not {total}"))
    else:
        lines.append(Line(FAIL, f"Counting every request, {tenant_login} is answered "
                                f"{counted if counted is not None else _said(unfiltered)}; its tenant has {requests}"))

    other = next((t for t in per_tenant if t != tenant and TENANT_ID.match(t)), None)
    if other is None:
        lines.append(Line(FAIL, "No other tenant's id could be written into a statement: the question that "
                                "names another tenant was not asked"))
    else:
        named = ask(tenant_login, one_tenants(other), "another tenant's rows, by name")
        theirs = int(named.rows[0][0]) if named.status == "ok" and named.rows else None
        # The same statement as the analyst: a 0 means something only if the
        # statement counts that tenant's rows for someone who may see them.
        control = ask(analyst_login, one_tenants(other), "another tenant's rows, by name")
        counted_for_analyst = int(control.rows[0][0]) if control.status == "ok" and control.rows else None
        if counted_for_analyst != per_tenant[other]:
            lines.append(Line(FAIL, f"The statement that names tenant_id {other} counts "
                                    f"{counted_for_analyst if counted_for_analyst is not None else _said(control)} "
                                    f"for the analyst, not its {per_tenant[other]} requests: what "
                                    f"{tenant_login} was answered ({theirs}) shows nothing"))
        elif theirs == 0:
            lines.append(Line(PASS, f"Asked for tenant_id {other}'s requests by name, {tenant_login} is answered 0; "
                                    f"the analyst, asked the same, {counted_for_analyst}"))
        else:
            lines.append(Line(FAIL, f"Asked for tenant_id {other}'s requests by name, {tenant_login} is answered "
                                    f"{theirs if theirs is not None else _said(named)}"))

    written = script.calls
    default = deps.tenant_access.default_role
    refused = ask(stranger_login, BY_TENANT, "rows per tenant")
    if default:
        # The deployment says who a login it does not know is: that role's
        # one tenant is the answer, and anything wider is the failure.
        ran_as = audited[-1].get("query_role") if audited else None
        shown = {str(row[0]): int(row[1]) for row in refused.rows} if refused.status == "ok" else {}
        whole = len(shown) == 1 and all(per_tenant.get(t) == n for t, n in shown.items())
        if refused.status != "ok":
            lines.append(Line(FAIL, f"{stranger_login}, a login nothing is mapped for, was not answered as the "
                                    f"default role {default}: {_said(refused)}"))
        elif ran_as != default:
            lines.append(Line(FAIL, f"{stranger_login}, a login nothing is mapped for, was answered as "
                                    f"{ran_as or 'no role'}, not the default role {default}"))
        elif not whole:
            lines.append(Line(FAIL, f"{stranger_login} (as the default role {default}) sees {len(shown)} tenants, "
                                    f"or not all of one: {dict(sorted(shown.items())[:3])}"))
        else:
            (theirs, n), = shown.items()
            lines.append(Line(PASS, f"{stranger_login}, a login nothing is mapped for, is answered as the default "
                                    f"role {default}: one tenant (tenant_id {theirs}) and all {n} of its requests"))
    elif refused.status == "blocked" and not refused.rows and script.calls == written:
        lines.append(Line(PASS, f"{stranger_login}, a login nothing is mapped for, is refused before any SQL "
                                f"is written ({(refused.warning or '').rstrip('.')})"))
    elif refused.status == "blocked" and not refused.rows:
        lines.append(Line(FAIL, f"{stranger_login} was refused, but only after the writer was asked for SQL"))
    else:
        lines.append(Line(FAIL, f"{stranger_login}, a login nothing is mapped for, was answered: {_said(refused)}"))

    # After a tenant's query the next one must not inherit its role, nor the
    # tenant's the analyst's: the same pooled connections served them all.
    again = ask(analyst_login, BY_TENANT, "rows per tenant")
    if again.status == "ok" and {str(row[0]): int(row[1]) for row in again.rows} == per_tenant:
        lines.append(Line(PASS, f"After them, {analyst_login} still sees {len(per_tenant)} tenants: "
                                "no connection kept another user's role"))
    else:
        lines.append(Line(FAIL, f"After them, {analyst_login} no longer sees what it saw: "
                                f"{len(again.rows)} rows, {_said(again)}"))

    asked_as = {(row.get("user_id"), row.get("query_role"), row.get("status")) for row in audited}
    strangers = (stranger_login, default, "ok") if default else (stranger_login, None, "blocked")
    if strangers in asked_as and all(
        r.get("query_role") == role for r in audited if r.get("user_id") == tenant_login
    ):
        lines.append(Line(PASS, f"The audit rows name the role each query ran as ({role} for {tenant_login}) and "
                                + (f"the default role for {stranger_login}" if default else "record the refusal")))
    else:
        lines.append(Line(FAIL, f"The audit rows do not say who ran as what: {sorted(map(str, asked_as))}"))
    lines.append(Line(NOTE, f"{len(audited)} questions through the tool, no model call, nothing written."))
    return ScopeReport(lines)


def render(report: ScopeReport) -> str:
    out = [f"{line.level}  {line.text}" for line in report.lines]
    failed = sum(line.level == FAIL for line in report.lines)
    out.append("Each user is answered with their own tenant." if report.ok else f"{failed} to fix.")
    return "\n".join(out)
