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
as one in digits is, and one grouped the German or French way ("2.843",
"2 843", "24,1 %") is read that way where that is what a query returned.

Two kinds of sentence without a wrong number in them are caught as well: a
returned value put as more or less than it is ("more than 2,843" of a query
that returned 2,843), and a share or a multiple said in words that no two
returned values bear out ("nearly half", "twice as many", "one in four",
"most", "the majority"; "die Hälfte", "le double", "uno de cada cuatro",
"约占一半"). Of a result with several rows, a sentence that names a row is
held to that row and to the columns it has.

What happens next is the deployment's choice (``UNVERIFIED_NUMBERS``):

- ``warn``: the answer is shown, with the numbers in a grey line under it.
- ``block``: the answer is not shown. The agent is told which numbers and
  writes it again (``chat``); if the second answer has one too, the user gets
  the query results themselves and a sentence saying why, in the language
  they asked in where that is one of five (:func:`notice_language`).

Either way the turn's metrics count it, so a rise shows on the dashboard.

What this does not do: check that the arithmetic was the right arithmetic, or
that the words around a number are true beyond those two cases. A wrong label
on a right number passes; that is the judge's to catch, in the eval. The wrong
side of a share ("most were late" of a ``late_rate`` of 0.25) is held back
where the column's name says the side, or the expression the query gives that
name to does, in the five languages of the notice. It passes where neither
does (``AVG(flag) AS share``, ``closed_at > due_at``, a ``UNION``): the 75%
that were not late is one step away. Nor can it tell a number the user stated
and the answer repeats as a finding from one the answer repeats to correct:
both are the user's number, so both pass, and the rule against the first is
the prompt's.
"""

import json
import re
import typing as T

from .eval.grounding import Table, is_misstated, is_worded, misstated_values, stated_numbers, unsupported_numbers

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


#: What a column is named for when its values are settings and not
#: measurements: "target_business_days", "sla_days", "threshold",
#: "due_in_days", "expected_hours".
_SETTING = frozenset(
    "target targets threshold thresholds limit limits goal goals cutoff allowed allowance quota benchmark budget "
    "escalation sla policy cap ceiling floor deadline due expected standard required requirement objective "
    "tolerance window grace commitment promised promise".split()
)
#: And what makes such a column a measurement after all: "pct_within_target",
#: "sla_breach_rate", "avg_target_days".
_MEASURED = frozenset(
    "within over under met missed above below pct percent percentage rate share ratio count cnt num total sum "
    "breach breached breaches attainment avg average mean median actual diff gap vs".split()
)


def result_parameters(output: dict) -> list[float]:
    """
    The values in one result that are settings and not measurements, by the
    name of their column. "Open more than 45 days" restates a target of 45
    the query returned; "more than 2,843 requests" of a count of 2,843 says
    something that is not so (``grounding.misstated_values``). A threshold
    written into the SQL needs none of this: the SQL is text the agent was
    handed.

    A column whose name says neither ("business_days") is a setting when it
    holds one value on every row of several: a measurement varies from one
    group to the next, and what was joined in to compare them with does not.
    """
    out: dict[float, None] = {}
    rows = [list(row) for row in output.get("rows") or []]
    columns = list(output.get("columns") or [])
    cells = [[_number(row[i]) if i < len(row) else None for row in rows] for i in range(len(columns))]
    # One value on every row, beside a column of numbers that differ: where
    # every number is the same there is no telling which was the measurement.
    same = [len(column) >= 2 and column[0] is not None and len(set(column)) == 1 for column in cells]
    differ = [len({n for n in column if n is not None}) > 1 for column in cells]
    for i, column in enumerate(columns):
        words = set(re.findall(r"[a-z]+", str(column).lower().replace("cut_off", "cutoff")))
        if words & _MEASURED:
            continue
        if words & _SETTING or (same[i] and any(differ)):
            out.update((n, None) for n in cells[i] if n is not None)
    return list(out)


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
    a follow-up may repeat the threshold the first query filtered on, or the
    target it returned (:func:`result_parameters`). Sent to the browser and
    back with the history, as the returned values are.
    """
    settings = [n for name, output in results if name in _TOOLS_WITH_ROWS for n in result_parameters(output)]
    return list(dict.fromkeys([*stated_numbers("\n".join(_handed(results))), *settings]))[:TURN_STATED]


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
    :return: Each number nothing accounts for, as written; each share or
        multiple said in words that nothing bears out ("nearly half"); and
        after them each returned value the answer puts as more or less than
        it is ("more than 2,843"; see ``grounding.misstated_values``).
    """
    if not answer:
        return []
    # A ```chart block stays in the answer on purpose: a chart drawn with a
    # number no query returned is the same claim as a sentence with it.
    cells: list = list(earlier_values)
    totals: list[float] = []
    row_counts: list[int] = []
    # A setting an earlier turn's query returned came back with what that turn stated.
    settings: list[float] = list(earlier_stated)
    # This turn's results as they were returned: where a share said in words
    # is looked for depends on which row and column a value is in.
    tables: list[Table] = []
    for name, output in results:
        if name not in _TOOLS_WITH_ROWS:
            continue
        rows = [list(row) for row in output.get("rows") or []]
        for row in rows:
            cells.extend(row)
        row_count = int(output["row_count"]) if _number(output.get("row_count")) is not None else None
        if row_count is not None:
            row_counts.append(row_count)
        tables.append(Table(list(output.get("columns") or []), rows, row_count, str(output.get("sql") or "")))
        totals += result_totals(output)
        settings += result_parameters(output)
    values = [*cells, *row_counts]
    question, handed, told = "\n".join(conversation), "\n".join(_handed(results)), instruction_parameters(instructions)
    flagged = unsupported_numbers(
        answer, values, question, totals=totals, handed=handed, stated=earlier_stated, instructions=told,
        row_counts=row_counts, tables=tables,
    )
    flagged += misstated_values(
        answer, values, question, "\n".join([handed, told]), parameters=settings, cells=cells
    )
    return list(dict.fromkeys(flagged))


#: How many numbers the agent is told about. An answer with more than this
#: has a different problem than a list would fix.
_NAMED_NUMBERS = 20


def correction(numbers: T.Sequence[str]) -> str:
    """
    What the agent is told when its answer is held back, as the next user message.

    :param numbers: What :func:`unverified_numbers` reported: numbers nothing
        accounts for, shares and multiples said in words that nothing bears
        out, and returned values put as more or less than they are.
    """
    worded = [n for n in numbers if is_worded(n)]
    misstated = [n for n in numbers if is_misstated(n)]
    unaccounted = [n for n in numbers if not is_worded(n) and not is_misstated(n)]
    found = []
    if unaccounted:
        found.append(
            "These numbers in it are in no query result, and are not one step of arithmetic on two returned values: "
            f"{', '.join(unaccounted[:_NAMED_NUMBERS])}."
        )
    if worded:
        found.append(
            "These words state a share or a multiple that no returned value is and no two returned values bear out: "
            f"{', '.join(worded[:_NAMED_NUMBERS])}."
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
        "differences exactly) or leave it out. The same goes for a share or a multiple said in words (half, a "
        "third, twice, double, one in four, most, the majority, in any language): say it only of a share or a "
        "ratio a query returned, or of two returned values that stand in it, and of the row it is true of. "
        "A value a query did return is written as it was returned, never as "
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
#: The same three pieces of text by language: with results, without, and what
#: introduces the definitions. Written by hand, with no number in them: the
#: notice is all the user gets, and has to read as meant.
_NOTICES = {
    "en": (WITHHELD, WITHHELD_NO_RESULTS, "Computed from: "),
    "de": (
        "Ich konnte nicht jede Zahl in meiner schriftlichen Zusammenfassung anhand der Abfrageergebnisse "
        "bestätigen. Deshalb zeige ich stattdessen die Ergebnisse selbst.",
        "Ich konnte die Zahlen in meiner Antwort nicht anhand eines Abfrageergebnisses bestätigen und zeige sie "
        "deshalb nicht an. Bitte stellen Sie die Frage noch einmal oder fragen Sie nach einer Kennzahl nach der "
        "anderen.",
        "Berechnet aus: ",
    ),
    "fr": (
        "Je n'ai pas pu confirmer chaque chiffre de mon résumé écrit à partir des résultats des requêtes ; "
        "j'affiche donc les résultats eux-mêmes à la place.",
        "Je n'ai pas pu confirmer les chiffres de ma réponse à partir d'un résultat de requête, je ne l'affiche "
        "donc pas. Veuillez reposer la question, ou demander un chiffre à la fois.",
        "Calculé à partir de : ",
    ),
    "es": (
        "No pude confirmar cada cifra de mi resumen escrito con los resultados de las consultas, así que muestro "
        "los resultados directamente.",
        "No pude confirmar las cifras de mi respuesta con el resultado de una consulta, así que no la muestro. "
        "Vuelva a preguntar, o pida una cifra cada vez.",
        "Calculado a partir de: ",
    ),
    "zh": (
        "我无法用查询结果逐一核实文字总结里的每个数字，所以改为直接展示查询结果。",
        "我无法用查询结果核实回答里的数字，所以没有展示这段回答。请再问一次，或者一次只问一个数字。",
        "计算依据：",
    ),
}

#: A language asked for by name, in any of the five: "auf Deutsch", "in
#: German", "en allemand", "用德语". Asking wins over the language of the asking.
_ASKED_FOR = {
    "de": r"\b(?:auf|in)\s+deutsch\b|\bin\s+german\b|\ben\s+allemand\b|\ben\s+alemán\b|用德[语語文]",
    "fr": r"\ben\s+français\b|\bin\s+french\b|\bauf\s+französisch\b|\ben\s+francés\b|用法[语語文]",
    "es": r"\ben\s+español\b|\bin\s+spanish\b|\bauf\s+spanisch\b|\ben\s+espagnol\b|用西班牙[语語文]",
    "zh": r"\bin\s+(?:mandarin\s+)?chinese\b|\bauf\s+chinesisch\b|\ben\s+chinois\b|\ben\s+chino\b|用中文|中文回答",
    "en": r"\bin\s+english\b|\bauf\s+englisch\b|\ben\s+anglais\b|\ben\s+inglés\b|用英[语語文]",
}
#: Common words that belong to one of the four and to none of the others
#: ("in", "was", "die", "es" and "que" are left out for that reason).
_COMMON_WORDS = {
    "en": "the is are was were how many what which of and to for with show me my do does did have has open "
    "requests last days by this that these those it there",
    "de": "der das und ist nicht wie viele wurden wurde für mit im dem ein eine einer auf von bis welche welcher "
    "welches gibt sind waren wird werden zeige zeig mir bitte letzten tagen noch über ich wir oder aber nach "
    "zum zur anfragen offen",
    "fr": "le les des est et combien dans pour avec sont une quel quelle quels quelles ont été au aux sur pas "
    "nous où jours dernier derniers cette ces je demandes ouvertes",
    "es": "el los las y del con para por una qué cuál cuáles hay están está fueron días últimos solicitudes "
    "más pero al cuántas cuántos cuantas cuantos sus muestra abiertas",
}
_COMMON_WORDS = {language: frozenset(words.split()) for language, words in _COMMON_WORDS.items()}
_HAN = re.compile(r"[\u4e00-\u9fff]")
_KANA = re.compile(r"[\u3040-\u30ff]")


def _language_of(text: str) -> str | None:
    """The language one message is in or asks for, among the five; None when it does not say."""
    for language, asked_for in _ASKED_FOR.items():
        if re.search(asked_for, text, re.I):
            return language
    if len(_HAN.findall(text)) >= 2 and not _KANA.search(text):
        return "zh"
    words = re.findall(r"[^\W\d_]+", text.lower())
    hits = {language: sum(word in common for word in words) for language, common in _COMMON_WORDS.items()}
    best = max(hits, key=hits.get)
    if hits[best] == 0 or (best != "en" and (hits[best] < 2 or hits[best] <= hits["en"])):
        return "en" if hits["en"] else None
    return best


def notice_language(conversation: T.Sequence[str]) -> str:
    """
    The language to say an answer was withheld in: the last message's, or
    that of the one before when the last is too short to tell ("und im
    Mai?"). Decided from the words, with no model call: by the time this is
    needed the model has had its two tries. English when nothing says.
    """
    for text in reversed(list(conversation)):
        language = _language_of(text or "")
        if language:
            return language
    return "en"


def withheld_answer(results: T.Sequence[tuple[str, dict]], conversation: T.Sequence[str] = ()) -> str:
    """
    The answer a user gets when the agent's own could not be shown: every
    result with rows, by reference (the browser draws the table from the
    kept rows, as in any answer), every chart drawn from them, and the
    definitions the queries were built from. No sentence of the agent's.

    :param conversation: What the user asked, this turn and before: the
        notice is in their language (:func:`notice_language`). The titles of
        the definitions stay as the knowledge base has them.
    """
    with_results, without, computed_from = _NOTICES[notice_language(conversation)]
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
        return without
    parts = [with_results, *tables, *charts]
    if sources:
        parts.append(computed_from + "; ".join(f"{title} {citation}".strip() for citation, title in sources.items()))
    return "\n\n".join(parts)
