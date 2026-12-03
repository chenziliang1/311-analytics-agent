# -*- coding: utf-8 -*-

"""
Whether the audit writes are split from the role that runs users' queries,
asked of the warehouse.

The configuration can say the query role only reads and still be wrong three
ways, none of which shows in an answer: the role kept an INSERT nobody
revoked; the session has secondary roles on, so another of the user's roles
writes for it; the writer role cannot write, and every audit row since the
change is missing. This tries each privilege on the connections the agent
itself uses and says which of those it is.

Two more, about who else reaches the log. The query role may still read it:
every question every user asked, behind nothing but the guard. And the loader,
which created the tables, may still own them, and an owner rewrites rows
whatever it was granted. The second is tried on the operator's own connection,
where a machine has the loader's key. Who owns the schema and the database the
tables are in is asked there too, and only asked: an owner of either can drop
it, and a schema's owner can put another schema in its place.

Everything it tries is rolled back, so it leaves no row and changes none. Run
by hand (``agent-app check-audit-role``), never at startup.
"""

import dataclasses
import datetime
import json
import uuid

import sqlalchemy as sa

from .mcp_server.audit import _QUERY_LOG_INSERT
from .mcp_server.feedback import _INSERT as _FEEDBACK_INSERT

PASS, FAIL, NOTE = "PASS", "FAIL", "NOTE"

#: What marks a probe row, should a rollback ever fail to remove one.
MARKER = "check-audit-role"

SESSION = "SELECT CURRENT_ROLE() AS role, CURRENT_SECONDARY_ROLES() AS secondary"
NEWEST = "SELECT MAX(asked_at) AS at FROM CITYPULSE_AUDIT.QUERY_LOG WHERE tool_name = 'warehouse_query'"

#: What an owner can do and a reader cannot, per table. WHERE FALSE: the
#: privilege is checked before any row is looked at, and no row matches.
REWRITES = {
    "QUERY_LOG": {
        "UPDATE": "UPDATE CITYPULSE_AUDIT.QUERY_LOG SET status = status WHERE FALSE",
        "DELETE": "DELETE FROM CITYPULSE_AUDIT.QUERY_LOG WHERE FALSE",
    },
    "FEEDBACK": {
        "UPDATE": "UPDATE CITYPULSE_AUDIT.FEEDBACK SET rating = rating WHERE FALSE",
        "DELETE": "DELETE FROM CITYPULSE_AUDIT.FEEDBACK WHERE FALSE",
    },
}

#: Who owns what the two tables are in, and what that owner can do to it
#: without a privilege on either table. Read from the catalog and never tried:
#: the statements that would show it are the ones that would do it.
OWNERS = {
    "audit schema": (
        "SELECT schema_owner FROM INFORMATION_SCHEMA.SCHEMATA WHERE schema_name = 'CITYPULSE_AUDIT'",
        "it can drop the schema, or swap another schema into its place",
    ),
    "database": (
        "SELECT database_owner FROM INFORMATION_SCHEMA.DATABASES WHERE database_name = CURRENT_DATABASE()",
        "it can drop the database, log and all",
    ),
}


def _probe_rows() -> dict[str, tuple[str, dict]]:
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return {
        "QUERY_LOG": (_QUERY_LOG_INSERT, {
            "log_id": str(uuid.uuid4()), "session_id": MARKER, "user_id": MARKER, "asked_at": now,
            "nl_query": "privilege probe, rolled back", "generated_sql": None, "row_count": 0,
            "tool_name": MARKER, "status": "probe", "latency_ms": 0, "query_role": None,
        }),
        "FEEDBACK": (_FEEDBACK_INSERT, {
            "feedback_id": str(uuid.uuid4()), "session_id": MARKER, "message_id": None, "user_id": MARKER,
            "rated_at": now, "rating": "probe", "comment": "privilege probe, rolled back",
            "question": None, "answer": None,
        }),
    }


@dataclasses.dataclass(frozen=True)
class Line:
    #: PASS, FAIL or NOTE. A NOTE is neither: something to read.
    level: str
    text: str


@dataclasses.dataclass(frozen=True)
class AuditRoleReport:
    lines: list[Line] = dataclasses.field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(line.level == FAIL for line in self.lines)


def _message(error: Exception) -> str:
    """
    The warehouse's own words, without the statement SQLAlchemy appends.

    All of its lines: Snowflake puts the code and the kind of error on the
    first, and the sentence that tells a refusal from a broken statement on
    the second.
    """
    text = str(getattr(error, "orig", None) or error).split("\n[SQL:")[0]
    return " ".join(text.split())[:200]


def is_refusal(message: str) -> bool:
    """A privilege error, as opposed to a connection or a statement that broke."""
    lowered = message.lower()
    return "insufficient privileges" in lowered or "not authorized" in lowered


def _attempt(engine, statement: str, params: dict | None = None) -> str | None:
    """
    Run one statement and roll it back. None when the warehouse accepted it,
    else its message.
    """
    with engine.connect() as conn:
        try:
            conn.execute(sa.text(statement), params or {})
        except Exception as e:
            return _message(e)
        finally:
            conn.rollback()
    return None


def _session(engine) -> tuple[str, str]:
    """The session's primary role, and its secondary roles as a comma list ('' for none)."""
    with engine.connect() as conn:
        row = conn.execute(sa.text(SESSION)).one()
    role, secondary = row[0], row[1]
    try:
        secondary = json.loads(secondary).get("roles", "")
    except (TypeError, ValueError, AttributeError):
        pass
    return str(role), str(secondary or "")


def _check_session(engine, what: str, lines: list[Line]) -> str | None:
    try:
        role, secondary = _session(engine)
    except Exception as e:
        lines.append(Line(FAIL, f"{what}: could not be asked what it runs as: {_message(e)}"))
        return None
    if secondary:
        lines.append(Line(FAIL, f"{what} runs as {role} with secondary roles on ({secondary}): "
                                "every one of them counts on each statement"))
    else:
        lines.append(Line(PASS, f"{what} runs as {role}, with no secondary roles"))
    return role


def _check_operator(engine, lines: list[Line]) -> None:
    """The loader: it reads the audit tables, and should be able to change no row of them, nor own what they are in."""
    role = _check_session(engine, "The operator connection", lines)
    if role is None:
        return
    for table, statements in REWRITES.items():
        for verb, statement in statements.items():
            error = _attempt(engine, statement)
            if error is None:
                lines.append(Line(FAIL, f"{role} can {verb} rows of {table}: it still owns the table. "
                                        "Run infra/snowflake/audit_owner.sql in Snowsight"))
            elif is_refusal(error):
                lines.append(Line(PASS, f"{role} is refused {'an' if verb == 'UPDATE' else 'a'} {verb} on {table}"))
            else:
                lines.append(Line(FAIL, f"{role}: the {verb} on {table} failed, and not for privileges: {error}"))
    for what, (statement, can) in OWNERS.items():
        try:
            with engine.connect() as conn:
                owner = conn.execute(sa.text(statement)).scalar()
        except Exception as e:
            lines.append(Line(FAIL, f"{role} could not be told who owns the {what}: {_message(e)}"))
            continue
        if not owner:
            lines.append(Line(FAIL, f"{role} is shown no owner for the {what}: it holds nothing on it"))
        elif str(owner).upper() == role.upper():
            lines.append(Line(FAIL, f"{role} owns the {what}: {can}. "
                                    "Run infra/snowflake/schema_owner.sql in Snowsight"))
        else:
            lines.append(Line(PASS, f"The {what} is {owner}'s, not {role}'s"))
    try:
        with engine.connect() as conn:
            newest = conn.execute(sa.text(NEWEST)).scalar()
        lines.append(Line(NOTE, f"Newest QUERY_LOG row: {newest} UTC. Ask the agent one question and "
                                "run this again: the time should move."))
    except Exception as e:
        lines.append(Line(FAIL, f"{role} cannot read QUERY_LOG, and nobody else does: {_message(e)}. "
                                "`load.py --step secure` grants it"))


def check_audit_role(query_engine, audit_engine, data_table: str, operator_engine=None) -> AuditRoleReport:
    """
    :param query_engine: What users' queries run through.
    :param audit_engine: What the audit rows are written through, or None when
        no audit role is configured and the query engine writes them.
    :param data_table: A table the query role reads and the writer must not.
    :param operator_engine: The loader's connection, or None on a machine
        without its key: what the loader may do is then not checked.
    """
    lines: list[Line] = []
    split = audit_engine is not None

    role = _check_session(query_engine, "The query connection", lines)
    if role is None:
        return AuditRoleReport(lines)
    for table, (statement, row) in _probe_rows().items():
        error = _attempt(query_engine, statement, row)
        if error is None and split:
            lines.append(Line(FAIL, f"{role} can still INSERT into {table}: "
                                    "`load.py --step audit-revoke` has not run"))
        elif error is None:
            lines.append(Line(NOTE, f"{role} writes {table} itself: SNOWFLAKE_AUDIT_ROLE is not set"))
        elif not is_refusal(error):
            lines.append(Line(FAIL, f"{role}: the INSERT into {table} failed, and not for privileges: {error}"))
        elif split:
            lines.append(Line(PASS, f"{role} is refused an INSERT into {table}"))
        else:
            lines.append(Line(FAIL, f"{role} is refused an INSERT into {table} and SNOWFLAKE_AUDIT_ROLE "
                                    "is not set: nothing is writing it"))
    # Whoever writes them: the role a user's SQL runs as reads neither.
    for table in REWRITES:
        error = _attempt(query_engine, f"SELECT 1 FROM CITYPULSE_AUDIT.{table} LIMIT 1")
        if error is None:
            lines.append(Line(FAIL, f"{role} can read {table}: `load.py --step secure` takes that SELECT away"))
        elif is_refusal(error):
            lines.append(Line(PASS, f"{role} is refused a SELECT on {table}"))
        else:
            lines.append(Line(FAIL, f"{role}: the SELECT on {table} failed, and not for privileges: {error}"))

    if split:
        writer = _check_session(audit_engine, "The audit connection", lines)
        if writer is not None:
            for table, (statement, row) in _probe_rows().items():
                error = _attempt(audit_engine, statement, row)
                if error is None:
                    lines.append(Line(PASS, f"{writer} can INSERT into {table}"))
                else:
                    lines.append(Line(FAIL, f"{writer} cannot INSERT into {table}: {error}"))
            error = _attempt(audit_engine, f"SELECT 1 FROM {data_table} LIMIT 1")
            if error is None:
                lines.append(Line(FAIL, f"{writer} can read {data_table}: it should write the audit tables "
                                        "and read nothing"))
            elif is_refusal(error):
                lines.append(Line(PASS, f"{writer} is refused a SELECT on {data_table}"))
            else:
                lines.append(Line(FAIL, f"{writer}: the SELECT on {data_table} failed, and not for "
                                        f"privileges: {error}"))

    if operator_engine is None:
        lines.append(Line(NOTE, "The loader's key is not on this machine: what the loader may do to the "
                                "audit tables was not tried, and the newest QUERY_LOG row not read"))
    else:
        _check_operator(operator_engine, lines)
    return AuditRoleReport(lines)


def render(report: AuditRoleReport) -> str:
    out = [f"{line.level}  {line.text}" for line in report.lines]
    failed = sum(line.level == FAIL for line in report.lines)
    out.append("The audit tables are as configured." if report.ok else f"{failed} to fix.")
    return "\n".join(out)
