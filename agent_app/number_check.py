# -*- coding: utf-8 -*-

"""
Which numbers in a live answer did no query return, and what happens to an
answer that has one.

The eval asks the first question of every golden answer; this asks it of every
real one. The failure it is for is the one the golden set caught with Nova as
the agent: a follow-up answered from the previous turn's text instead of a new
query, with confident numbers no query ever produced.

What counts as accounted for (``eval/grounding.py`` has the arithmetic): a
value a query returned, this turn or an earlier one; a total of a result's
column or row; one step of arithmetic on two of those ("3.2 times as many");
and a number the agent was handed in words: by the user, in the SQL, in a
warning, in a definition the query was built from, in its own instructions
(a share those instructions give of the data excepted: "about 8% of
requests" is the data described, and an answer that repeats it has queried
nothing). A number the answer writes out ("about three thousand") is read
as one in digits is.

One sentence around a right number is caught as well: a returned value put
as more or less than it is ("more than 2,843" of a query that returned
2,843).

What happens next is the deployment's choice (``UNVERIFIED_NUMBERS``):

- ``warn``: the answer is shown, with the numbers in a grey line under it.
- ``block``: the answer is not shown. The agent is told which numbers and
  writes it again (``chat``); if the second answer has one too, the user gets
  the query results themselves and a sentence saying why.

Either way the turn's metrics count it, so a rise shows on the dashboard.

What this does not do: check that the arithmetic was the right arithmetic, or
that the words around a number are true beyond that one case. A wrong label
on a right number passes; that is the judge's to catch, in the eval. Nor can
it tell a number the user stated and the answer repeats as a finding from one
the answer repeats to correct: both are the user's number, so both pass, and
the rule against the first is the prompt's.
"""

import json
import re
import typing as T

from .eval.grounding import is_misstated, misstated_values, stated_numbers, unsupported_numbers

WARN = "warn"
BLOCK = "block"


def parse_policy(value: str | None) -> str:
    """UNVERIFIED_NUMBERS as a policy. Nothing set is ``warn``; a misspelling is an error, not a default."""
    policy = (value or "").strip().lower() or WARN
    if policy not in (WARN, BLOCK):
        raise ValueError(f"UNVERIFIED_NUMBERS must be {WARN!r} or {BLOCK!r}, not {value!r}")
    return policy


#: The tools whose output is query rows. Anything else a tool returns (a chart
#: spec, a feedback receipt) is numbers the agent was handed, not data.
_TOOLS_WITH_ROWS = frozenset({"warehouse_query"})

#: A running total is looked for over this many leading rows: "the top three
#: account for 1,840" is said of the top of a ranking, not of row 40.
_RUNNING_ROWS = 10
#: A row's own total is taken when it has at least this many numbers: two are
#: one step of arithmetic already.
_ROW_TOTAL_CELLS = 3
#: And only in this many rows, so that a long table does not become a pool
#: any number can be found in.
_ROW_TOTAL_ROWS = 50
#: How many of a turn's handed numbers travel back with the history.
TURN_STATED = 300


#: A share, as instructions write one: "about 8% of requests", "20 percent".
_SHARE = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?\s?(?:%|percent\b)", re.I)


def instruction_parameters(instructions: str) -> str:
    """
    The agent's instructions without the shares in them. "311", "120 cities"
    and "within 60 days" are names and parameters an answer may restate. A
    share ("about 8% of requests land in Other", an example answer's "31.2%")
    describes the data or stands in for it: said in an answer, it is a figure
    no query returned, and has to be accounted for like any other. What is
    left accounts for a plain number only, never for a share
    (``grounding.unsupported_numbers``).
    """
    return _SHARE.sub(" ", instructions or "")


def _number(cell: T.Any) -> float | None:
    return float(cell) if isinstance(cell, (int, float)) and not isinstance(cell, bool) else None


def result_totals(output: dict) -> list[float]:
    """
    The totals an answer may state of one result without a query for them:
    each column's, the running total down its first rows, and each row's.
    """
    rows = [list(row) for row in output.get("rows") or []]
    totals: dict[float, None] = {}
    for column in range(max((len(row) for row in rows), default=0)):
        cells = [n for n in (_number(row[column]) if column < len(row) else None for row in rows) if n is not None]
        if len(cells) < 2:
            continue
        running = 0.0
        for i, cell in enumerate(cells):
            running += cell
            if 1 <= i < _RUNNING_ROWS:
                totals.setdefault(running, None)
        totals.setdefault(running, None)
    for row in rows[:_ROW_TOTAL_ROWS]:
        cells = [n for n in map(_number, row) if n is not None]
        if len(cells) >= _ROW_TOTAL_CELLS:
            totals.setdefault(sum(cells), None)
    return list(totals)


def _handed(results: T.Sequence[tuple[str, dict]]) -> list[str]:
    """The text the tools gave the agent this turn, other than rows."""
    seen = []
    for name, output in results:
        if name in _TOOLS_WITH_ROWS:
            # The query and what came with it are evidence too: "capped at
            # 5000 rows", a threshold the SQL filtered on, the scale a
            # definition gives ("-100 to 100").
            seen += [str(output.get(key) or "") for key in ("sql", "warning", "clarification")]
            for source in output.get("sources") or []:
                if isinstance(source, dict):
                    seen += [str(source.get("title") or ""), str(source.get("text") or "")]
        else:
            seen.append(json.dumps(output, default=str))
    return [text for text in seen if text]


def turn_stated(results: T.Sequence[tuple[str, dict]]) -> list[float]:
    """
    The numbers this turn's tools stated in words, for the next turn's check:
    a follow-up may repeat the threshold the first query filtered on. Sent to
    the browser and back with the history, as the returned values are.
    """
    return stated_numbers("\n".join(_handed(results)))[:TURN_STATED]


def unverified_numbers(
    answer: str,
    results: T.Sequence[tuple[str, dict]],
    conversation: T.Sequence[str] = (),
    earlier_values: T.Sequence[float] = (),
    earlier_stated: T.Sequence[float] = (),
    instructions: str = "",
) -> list[str]:
    """
    Numbers in ``answer`` that nothing the agent was given accounts for.

    :param results: (tool name, output) for each tool call this turn, as
        :class:`~agent_app.turn_observer.TurnObserver` collects them.
    :param conversation: What the user asked, this turn and before. A number
        in it is the user's, not new.
    :param earlier_values: The numbers earlier turns' queries returned, which
        the browser sends back with the history. An earlier answer's *text*
        is deliberately not evidence: a number invented in turn one would
        otherwise be verified in turn two by having been said.
    :param earlier_stated: The numbers earlier turns' tools stated in words
        (:func:`turn_stated`), sent back the same way.
    :param instructions: The agent's own instructions. "311" and "120
        cities" are in them, and are not data; a share in them is
        (:func:`instruction_parameters`).
    :return: Each number nothing accounts for, as written, and after them
        each returned value the answer puts as more or less than it is
        ("more than 2,843"; see ``grounding.misstated_values``).
    """
    if not answer:
        return []
    # A ```chart block stays in the answer on purpose: a chart drawn with a
    # number no query returned is the same claim as a sentence with it.
    values: list = list(earlier_values)
    totals: list[float] = []
    for name, output in results:
        if name not in _TOOLS_WITH_ROWS:
            continue
        for row in output.get("rows") or []:
            values.extend(row)
        if output.get("row_count") is not None:
            values.append(output["row_count"])
        totals += result_totals(output)
    question, handed, told = "\n".join(conversation), "\n".join(_handed(results)), instruction_parameters(instructions)
    flagged = unsupported_numbers(
        answer, values, question, totals=totals, handed=handed, stated=earlier_stated, instructions=told
    )
    flagged += misstated_values(answer, values, question, "\n".join([handed, told]))
    return list(dict.fromkeys(flagged))


#: How many numbers the agent is told about. An answer with more than this
#: has a different problem than a list would fix.
_NAMED_NUMBERS = 20


def correction(numbers: T.Sequence[str]) -> str:
    """
    What the agent is told when its answer is held back, as the next user message.

    :param numbers: What :func:`unverified_numbers` reported: numbers nothing
        accounts for, and returned values put as more or less than they are.
    """
    misstated = [n for n in numbers if is_misstated(n)]
    unaccounted = [n for n in numbers if not is_misstated(n)]
    found = []
    if unaccounted:
        found.append(
            "These numbers in it are in no query result, and are not one step of arithmetic on two returned values: "
            f"{', '.join(unaccounted[:_NAMED_NUMBERS])}."
        )
    if misstated:
        found.append(
            "These put a value a query returned as more or less than it is: "
            f"{', '.join(misstated[:_NAMED_NUMBERS])}."
        )
    return (
        "Automatic check, not the user: your last message was not shown to the user. "
        + " ".join(found)
        + "\n\n"
        "Write the answer to the user's question again, complete, as if for the first time. For each number that "
        "is in no result, either run a query that returns it (the warehouse computes totals, shares, averages and "
        "differences exactly) or leave it out. A value a query did return is written as it was returned, never as "
        "more than, less than or nearly that value. Keep the [RESULT:...] lines, chart blocks and [KB:...] citations "
        "that still apply. Do not mention this check or the earlier message."
    )


#: Shown in place of an answer whose numbers could not be accounted for twice.
WITHHELD = (
    "I could not confirm every number in my written summary against the query results, "
    "so I am showing the results themselves instead."
)
WITHHELD_NO_RESULTS = (
    "I could not confirm the numbers in my answer against a query result, so I am not showing it. "
    "Please ask again, or ask for one figure at a time."
)


def withheld_answer(results: T.Sequence[tuple[str, dict]]) -> str:
    """
    The answer a user gets when the agent's own could not be shown: every
    result with rows, by reference (the browser draws the table from the
    kept rows, as in any answer), every chart drawn from them, and the
    definitions the queries were built from. No sentence of the agent's.
    """
    tables, charts, sources = [], [], {}
    for name, output in results:
        if name in _TOOLS_WITH_ROWS and output.get("status") == "ok" and output.get("rows") and output.get("result_id"):
            tables.append(f"[RESULT:{output['result_id']}]")
            for source in output.get("sources") or []:
                if isinstance(source, dict) and source.get("citation"):
                    sources.setdefault(str(source["citation"]), str(source.get("title") or ""))
        elif name == "visualize" and output.get("status") == "ok" and output.get("block"):
            charts.append(str(output["block"]).strip())
    if not tables:
        return WITHHELD_NO_RESULTS
    parts = [WITHHELD, *tables, *charts]
    if sources:
        parts.append("Computed from: " + "; ".join(f"{title} {citation}".strip() for citation, title in sources.items()))
    return "\n\n".join(parts)
