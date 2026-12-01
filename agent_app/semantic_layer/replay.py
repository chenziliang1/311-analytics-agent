# -*- coding: utf-8 -*-

"""
Prove every metric still reproduces its reference value on the real database.

A formula edit that changes a number is a definition change, and a definition
change has to be deliberate. Replaying each metric against the value it was
signed off with is what turns "someone tidied the SQL" into a failing check
instead of a quietly different answer.

Needs a database, so it is a command (``agent-app replay-semantic-layer``), not
a pytest test: no test in this repo opens a network connection.
"""

import dataclasses
import time
import typing as T

import sqlalchemy as sa

from .compiler import compile_metric
from .registry import SemanticRegistry


@dataclasses.dataclass(frozen=True)
class ReplayResult:
    metric: str
    expected: float
    #: None when the query failed; ``error`` then says why.
    actual: float | None
    tolerance: float
    seconds: float
    error: str | None = None

    @property
    def ok(self) -> bool:
        return (
            self.actual is not None
            and abs(self.actual - self.expected) <= self.tolerance
        )


def replay(
    engine: sa.Engine,
    registry: SemanticRegistry,
    dialect: str = "postgres",
    run_as: T.Optional[dict] = None,
) -> list[ReplayResult]:
    """
    Run every metric that declares a ``replay`` block. Never raises.

    :param dialect: The warehouse's SQL dialect. Metrics are written in
        PostgreSQL and transpiled exactly as the agent's queries are.
    :param run_as: The role the reference values are read as, where the
        connection's own sees no tenant (``TenantAccess.internal_run_as``).
    """
    from ..sql_guard import transpile_sql
    from ..sql_utils import fetch_rows

    results = []
    for metric in registry.metrics.values():
        if metric.replay is None:
            continue
        query = compile_metric(registry, metric.name, metric.replay.time_window)
        started = time.monotonic()
        actual: T.Optional[float] = None
        error = None
        try:
            result = fetch_rows(engine, transpile_sql(query.sql, dialect), 1, **(run_as or {}))
            if result.error:
                error = result.error
            else:
                [row] = result.rows
                actual = float(row[result.columns.index(metric.name)])
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
        results.append(
            ReplayResult(
                metric=metric.name,
                expected=metric.replay.expected,
                actual=actual,
                tolerance=metric.replay.tolerance,
                seconds=time.monotonic() - started,
                error=error,
            )
        )
    return results
