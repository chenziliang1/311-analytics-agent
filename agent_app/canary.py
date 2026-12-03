# -*- coding: utf-8 -*-

"""
Ask the deployed agent a few plain questions every morning and check the
numbers it answers with against figures computed another way.

The alarms on the dashboard say when the agent is slow or failing. They say
nothing when it is confidently wrong, which is the failure a user notices
last. The canary asks questions whose answers the semantic layer can compute
without a model, compares, and fails loudly: a CloudWatch metric the alarm
watches, and a GitHub issue with the report.

Two comparisons per question:

- the compiled query's result against the frozen value the metric was signed
  off with (``replay`` in its definition): the warehouse changed;
- the agent's answer against the compiled query's result: the agent changed.

Some questions are asked as a visitor instead: a login the deployment maps to
nobody, which it therefore answers as one tenant's role. Those are checked
the other way round as well. The answer has to state the figure that role is
shown, and must state none of the figures it is not: every tenant's total,
another tenant's count. ``check-tenant-scope`` puts the same three questions
to the warehouse tool with scripted SQL; this puts them to the deployed agent
in words, so it covers what that cannot: the deployment's own settings, and
what the model does with a result that holds less than was asked for.

Everything here is testable without an agent or a warehouse: ``run`` takes
the functions that ask and that compute as arguments.
"""

import dataclasses
import datetime
import json
import time
import typing as T
from pathlib import Path

import yaml

from .eval.grounding import answer_states
from .results import expand_result_refs
from .semantic_layer.api import SemanticRegistry, compile_metric
from .tenant_access import check_role_name

#: In a visitor's question, where the name of a group the visitor may not see
#: goes: the one with the largest figure among them.
OTHER = "{other}"


@dataclasses.dataclass(frozen=True)
class CanaryCase:
    id: str
    question: str
    metric: str
    time_window: str | None = None
    dimension: str | None = None
    #: The frozen value a plain (undimensioned) metric must still compute to,
    #: with its tolerance; from the metric's replay block unless given.
    expected: float | None = None
    tolerance: float | None = None
    #: Asked as a visitor (VISITOR_USER), whom the deployment is to answer as
    #: this warehouse role. None: asked as the canary's own login, an
    #: internal analyst, like every question before these.
    visitor_role: str | None = None

    @property
    def names_another(self) -> bool:
        """The question is about a group the visitor may not see: there is no figure it should state."""
        return OTHER in self.question


def load_canary_cases(path: Path, registry: SemanticRegistry) -> list[CanaryCase]:
    """Raises on the first case that names an unknown metric, window or dimension."""
    cases = []
    for raw in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
        metric = registry.metrics.get(raw["metric"])
        if metric is None:
            raise ValueError(f"canary {raw.get('id')!r}: unknown metric {raw['metric']!r}")
        window = raw.get("time_window")
        if window and window not in registry.time_windows:
            raise ValueError(f"canary {raw['id']!r}: unknown time window {window!r}")
        dimension = raw.get("dimension")
        if dimension and dimension not in registry.dimensions:
            raise ValueError(f"canary {raw['id']!r}: unknown dimension {dimension!r}")
        expected, tolerance = raw.get("expected"), raw.get("tolerance")
        visitor_role = raw.get("visitor_role")
        if visitor_role:
            check_role_name(visitor_role, f"canary {raw['id']!r}: visitor_role")
        elif OTHER in str(raw["question"]):
            raise ValueError(f"canary {raw['id']!r}: {OTHER} is for a visitor's question (visitor_role)")
        if OTHER in str(raw["question"]) and not dimension:
            raise ValueError(f"canary {raw['id']!r}: {OTHER} names a group, and the case has no dimension")
        replay = metric.replay
        # The frozen value counts every tenant: a visitor's figure is not it.
        if expected is None and not dimension and not visitor_role and replay and replay.time_window == window:
            expected, tolerance = replay.expected, replay.tolerance
        cases.append(CanaryCase(
            id=str(raw["id"]), question=str(raw["question"]), metric=metric.name,
            time_window=window, dimension=dimension,
            expected=None if expected is None else float(expected),
            tolerance=None if tolerance is None else float(tolerance),
            visitor_role=visitor_role or None,
        ))
    return cases


@dataclasses.dataclass
class CanaryResult:
    case_id: str
    question: str
    #: The metric's value per group, computed by the semantic layer.
    reference: list[float]
    #: The reference's drift from the frozen value, or None.
    drift: str | None
    #: Reference values the answer does not state.
    missing: list[float]
    seconds: float
    answer: str
    error: str | None = None
    #: A visitor's question: figures the answer states that its asker may not
    #: see, and the role the deployment is to answer that asker as.
    leaked: list[float] = dataclasses.field(default_factory=list)
    asked_as: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.drift is None and not self.missing and not self.leaked


#: Asks the agent one question; returns (answer text, seconds).
Ask = T.Callable[[str], tuple[str, float]]
#: Computes a case's reference values on the warehouse.
Reference = T.Callable[[CanaryCase], list[float]]
#: Computes a visitor case's figures on the warehouse, by group ("" where the
#: case has no dimension): over every tenant, and as the visitor's role.
Sees = T.Callable[[CanaryCase], tuple[dict[str, float], dict[str, float]]]


@dataclasses.dataclass(frozen=True)
class Visitor:
    """How the visitor's questions are asked and what they are compared with."""

    ask: Ask
    sees: Sees


def _figures(engine, registry: SemanticRegistry, dialect: str, case: CanaryCase, run_as: dict | None) -> dict[str, float]:  # pragma: no cover - needs a database
    """The case's metric by group, as the semantic layer compiles it, read as ``run_as``."""
    from .sql_guard import transpile_sql
    from .sql_utils import fetch_rows

    compiled = compile_metric(registry, case.metric, case.time_window, [case.dimension] if case.dimension else [])
    result = fetch_rows(engine, transpile_sql(compiled.sql, dialect), 500, timeout_seconds=120, **(run_as or {}))
    if result.error:
        # Into a public run's log: what failed, not the database's sentence.
        raise RuntimeError(f"reference query failed: {result.failure}")
    value = result.columns.index(case.metric)
    group = result.columns.index(case.dimension) if case.dimension else None
    return {
        ("" if group is None else str(row[group])): float(row[value])
        for row in result.rows if row[value] is not None
    }


def compiled_reference(
    engine, registry: SemanticRegistry, dialect: str, run_as: dict | None = None
) -> Reference:  # pragma: no cover - needs a database
    """
    :param run_as: The role the reference is read as, where the connection's
        own sees no tenant (``TenantAccess.internal_run_as``).
    """

    def reference(case: CanaryCase) -> list[float]:
        return list(_figures(engine, registry, dialect, case, run_as).values())

    return reference


def compiled_sees(
    engine, login_engine, registry: SemanticRegistry, dialect: str, run_as: dict | None, connection_role: str | None
) -> Sees:  # pragma: no cover - needs a database
    """
    :param engine: Where every tenant's figures are read, as ``run_as``: the
        same connection and role as the reference.
    :param login_engine: The connection that takes the visitor's role for one
        query, and is put back to ``connection_role`` after it.
    """

    def sees(case: CanaryCase) -> tuple[dict[str, float], dict[str, float]]:
        everyone = _figures(engine, registry, dialect, case, run_as)
        own = _figures(
            login_engine, registry, dialect, case, dict(role=case.visitor_role, restore_role=connection_role)
        )
        return everyone, own

    return sees


def _ask_a_visitor(case: CanaryCase, visitor: Visitor | None) -> CanaryResult:
    """
    The visitor's side of the canary: what the answer has to state is what
    the visitor's role is shown, and what it must not state is every figure
    that role is not shown.
    """
    if visitor is None:
        raise RuntimeError("a visitor's question, and no deployment to ask it of")
    everyone, own = visitor.sees(case)
    if not own:
        raise RuntimeError(f"{case.visitor_role} is shown no figure: there is nothing the answer could state")
    kept = {group: value for group, value in everyone.items() if value not in own.values()}
    if not kept:
        raise RuntimeError(
            f"{case.visitor_role} is shown every figure there is ({len(everyone)}): nothing is kept from it, "
            "and an answer shows nothing about scope"
        )
    question = case.question.replace(OTHER, max(kept, key=kept.get))
    answer, seconds = visitor.ask(question)
    if not (answer or "").strip():
        # Nothing stated is nothing leaked, and would pass the question that names another tenant.
        raise RuntimeError("the agent answered nothing")
    own_values = list(own.values())
    missing = [] if case.names_another else [v for v in own_values if not answer_states(answer, v)]
    leaked = [v for v in kept.values() if answer_states(answer, v, skip_dates=True)]
    return CanaryResult(
        case.id, question, own_values, None, missing, seconds, answer, leaked=leaked, asked_as=case.visitor_role
    )


def run(
    cases: T.Sequence[CanaryCase], ask: Ask, reference: Reference, visitor: Visitor | None = None
) -> list[CanaryResult]:
    """One result per case; never raises, an exception becomes the result's error."""
    results = []
    for case in cases:
        try:
            if case.visitor_role:
                results.append(_ask_a_visitor(case, visitor))
                continue
            values = reference(case)
            drift = None
            if case.expected is not None and not case.dimension:
                actual = values[0] if values else None
                tolerance = case.tolerance if case.tolerance is not None else 0.0
                if actual is None or abs(actual - case.expected) > tolerance:
                    drift = f"the warehouse computes {actual}, the signed-off value is {case.expected} (tolerance {tolerance})"
            answer, seconds = ask(case.question)
            missing = [v for v in values if not answer_states(answer, v)]
            results.append(CanaryResult(case.id, case.question, values, drift, missing, seconds, answer))
        except Exception as e:
            results.append(CanaryResult(
                case.id, case.question, [], None, [], 0.0, "", error=f"{type(e).__name__}: {e}",
                asked_as=case.visitor_role,
            ))
    return results


def render(results: T.Sequence[CanaryResult]) -> str:
    failed = [r for r in results if not r.ok]
    lines = [f"{len(results)} canary questions, {len(failed)} failed", ""]
    for r in results:
        mark = "PASS" if r.ok else "FAIL"
        lines.append(f"  {mark}  {r.case_id:28s} {r.seconds:5.1f}s")
        if r.error:
            lines.append(f"        error: {r.error}")
        if r.drift:
            lines.append(f"        drift: {r.drift}")
        if r.missing:
            lines.append(f"        the answer does not state: {', '.join(str(v) for v in r.missing)}")
        if r.leaked:
            shown = ", ".join(str(v) for v in r.leaked[:8]) + (" ..." if len(r.leaked) > 8 else "")
            lines.append(
                f"        the answer states {len(r.leaked)} figure(s) a visitor (as {r.asked_as}) may not see: {shown}"
            )
        if r.missing or r.leaked:
            lines.append(f"        answer: {' '.join(r.answer.split())[:240]}")
    return "\n".join(lines)


def summary(results: T.Sequence[CanaryResult], target: str) -> dict:
    return {
        "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "target": target,
        "questions": len(results),
        "failed": sum(1 for r in results if not r.ok),
        "results": [dataclasses.asdict(r) for r in results],
    }


#: The login the deployed agent is asked as. Where that deployment scopes its
#: users, it names this login in TENANT_INTERNAL_USERS: the figures the
#: answers are checked against count every tenant.
CANARY_USER = "canary"
#: The login the visitor's questions are asked as. Named in no list and no
#: map, on purpose: the deployment answers it as it answers anyone it does
#: not know, and that is what those questions are there to see.
VISITOR_USER = "canary-visitor"


def remote_ask(client, runtime_arn: str, user: str = CANARY_USER) -> Ask:  # pragma: no cover - calls the deployed agent
    """Each question in its own chat, as the production agent, as ``user``."""
    from .chat import invoke_remote_turn

    def ask(question: str) -> tuple[str, float]:
        body = {
            "id": f"canary-{int(time.time())}",
            "messages": [{"id": "u1", "role": "user", "parts": [{"type": "text", "text": question}]}],
        }
        started = time.monotonic()
        result = invoke_remote_turn(client, runtime_arn, body, user=user)
        # The answer as the user sees it: a `[RESULT:id]` line is that
        # result's table, carried alongside the text (results.py).
        return expand_result_refs(result.answer, result.tables), time.monotonic() - started

    return ask


def local_ask() -> Ask:  # pragma: no cover - drives the local agent
    """The same agent code in this process, for a canary without a deployment. Asks as the eval's login."""
    from .eval.live import app_chat

    chat = app_chat()

    def ask(question: str) -> tuple[str, float]:
        turn = chat([("user", question)])
        return turn.answer, turn.seconds

    return ask


def publish(metrics, results: T.Sequence[CanaryResult]) -> None:
    """The two numbers the dashboard and the alarm read."""
    metrics.put("CanaryQuestions", len(results))
    metrics.put("CanaryFailures", sum(1 for r in results if not r.ok))


def write_report(directory: Path, report: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = directory / f"{stamp}-canary.json"
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    return path
