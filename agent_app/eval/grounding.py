# -*- coding: utf-8 -*-

"""
Which numbers in an answer did no tool ever return?

The cheap half of the hallucination check. A number is accounted for when a
result holds it, when it is a total of a result's column or row, when it is
one step of arithmetic on two of those, or when the agent was handed it in
words (the question, the SQL, a definition). What is left is reported,
whether the answer wrote it in digits or in words ("about three thousand").
One kind of sentence around a right number is reported too: a returned value
put as more or less than it is ("more than 2,843" of a query that returned
2,843). What this cannot tell is whether the arithmetic was the right
arithmetic, or whether a sentence miscounts the rows ("three of them are in
Quebec"). So in the eval its output is evidence handed to the judge, not a
verdict; in the app it decides whether an answer is shown as written
(``number_check``).
"""

import bisect
import dataclasses
import re
import typing as T

from .matching import as_number

# Thousands separators inside a number, never a comma after it: "987, then"
# is 987, which a question or an earlier answer may contain as "987".
_NUMBER = re.compile(r"(?<![\w.])-?\d(?:[\d,]*\d)?(?:\.\d+)?%?")
_DATE = re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?\b")
#: A year on its own: the data's own years, never a result.
_YEAR = re.compile(r"(?:19|20)\d{2}")
_FENCED_SQL = re.compile(r"```sql.*?```", re.S | re.I)
#: Where one sentence ends and the next begins, with any emphasis that closes
#: around it. "30.5" ends nothing.
_SENTENCE_END = re.compile(r"(?<=[.!?])[*_\"')]*\s+|\n")
#: How a question put to the user starts, after any list marker or emphasis.
_QUESTION_START = re.compile(
    r"[\s>*_#-]*(?:\d+[.)]\s+)?[*_]*(?:do|does|did|would|should|shall|could|can|is|are|was|were|which|what|when|"
    r"how|or|and|want|need|prefer|interested)\b",
    re.I,
)


def _without_questions(text: str) -> str:
    """
    ``text`` without the questions it puts to the user: "Do you mean the last
    30 days or the last 90?" offers a choice and states nothing. A sentence
    counts only if it starts like a question and ends in a question mark, so
    "North made 987, right?" is still a statement about 987.
    """
    kept = [
        sentence
        for sentence in _SENTENCE_END.split(text)
        if not (sentence.rstrip(" \t\"'*_)").endswith("?") and _QUESTION_START.match(sentence))
    ]
    return "\n".join(kept)


#: What can follow a number and change its size: "150K", "1.2 million".
_SCALE = re.compile(r"(?:(?P<k>[kK]|\s?thousand)|(?P<m>[mM]|\s?million)|(?P<b>[bB]n?|\s?billion))\b")
_SCALES = {"k": 1e3, "m": 1e6, "b": 1e9}
#: A percentage spelled out: "20 percent", "8 percentage points", "8 points".
_PERCENT_WORD = re.compile(r"\s?(?:percent(?:age)?(?:\s+points?)?|pp|points?)\b", re.I)
#: The first number of a range that ends in a percentage: "67–68%", "5 to 10 percent".
_TO_PERCENT = re.compile(r"\s?(?:-|–|—|to)\s?\d[\d,]*(?:\.\d+)?\s?(?:%|percent\b)", re.I)


#: Numbers written out, as a question has them: "the last ninety days", "two
#: hundred and fifty", "a thousand".
_UNITS = {
    word: value
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
        "sixteen seventeen eighteen nineteen".split()
    )
}
_TENS = {word: 10 * value for value, word in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_LARGE = {"thousand": 1e3, "million": 1e6, "billion": 1e9}
_WORD = "|".join(sorted([*_UNITS, *_TENS, "hundred", *_LARGE], key=len, reverse=True))
#: A run of them. "thousands of requests" is not one: the word has to end there.
#: What makes the number words before it a place in a row: "the forty-second row".
_ORDINAL = re.compile(r"[\s-](?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth)\b", re.I)
_SPELLED = re.compile(rf"\b(?:an?\s+)?(?:{_WORD})(?:(?:\s+and\s+|[\s-]+)(?:{_WORD}))*\b", re.I)


def _spelled_values(words: T.Sequence[str]) -> list[float]:
    """
    The numbers a run of number words spells. Words that cannot go on with
    the number before them start the next one: "twenty twenty-six" is 20 and
    26, not 46. An "and" joins only what a hundred or a thousand began:
    "ninety and one hundred twenty" is two numbers.
    """
    out: list[float] = []
    total, group, last, lowest = 0.0, None, "", None

    def close():
        nonlocal total, group, last, lowest
        if group is not None or last == "large":
            out.append(total + (group or 0))
        total, group, last, lowest = 0.0, None, "", None

    for word in words:
        if word == "and":
            if last not in ("hundred", "large"):
                close()
        elif word in _UNITS:
            value = _UNITS[word]
            if not (group is None or last == "hundred" or (last == "tens" and 0 < value < 10)):
                close()
            group, last = (group or 0) + value, "unit"
        elif word in _TENS:
            if not (group is None or last == "hundred"):
                close()
            group, last = (group or 0) + _TENS[word], "tens"
        elif word == "hundred":
            # "a hundred", "three hundred", "twenty-one hundred".
            if not (group is None or (0 < group < 100 and last != "hundred")):
                close()
            group, last = (group or 1) * 100, "hundred"
        elif word in _LARGE:
            size = _LARGE[word]
            if (group is None and last == "large") or (lowest is not None and size >= lowest):
                close()
            total, group, last, lowest = total + (1 if group is None else group) * size, None, "large", size
    close()
    return out


def _spelled(text: str) -> T.Iterator[tuple[float, bool, str]]:
    """
    Each number ``text`` writes out, whether as a percentage, and the words it
    was written in. "one" on its own is left unread: it is rarely a count
    ("which one"). So is a size with nothing before it ("a few hundred"), and
    a place in a row ("the forty-second").
    """
    for match in _SPELLED.finditer(text):
        words = re.findall(r"[a-z]+", match.group(0).lower())
        counted = words[0] in ("a", "an")
        if counted:
            words = words[1:]
        if len(words) == 1 and (words[0] == "one" or (not counted and (words[0] == "hundred" or words[0] in _LARGE))):
            continue
        if _ORDINAL.match(text, match.end()):
            continue
        percent = _PERCENT_WORD.match(text, match.end())
        written = text[match.start():percent.end() if percent else match.end()]
        if counted and words[0] != "hundred" and words[0] not in _LARGE:
            # "a ninety-day window": the article is the window's.
            written = written.split(None, 1)[1]
        for value in _spelled_values(words):
            yield value, bool(percent), written


def _decimals(token: str) -> int:
    digits = token.rstrip("%")
    return len(digits.split(".")[1]) if "." in digits else 0


@dataclasses.dataclass(frozen=True)
class _Shown:
    """One number as a text writes it."""

    #: The number alone, with its percent sign: what a question's own numbers are compared by.
    token: str
    #: With what follows it and changes its size ("150K"): what gets reported.
    written: str
    value: float
    decimals: int
    is_percent: bool
    #: 1000 for "150K", else 1. The number is read both ways: as 150, as 150,000.
    scale: float
    #: Where in the text it starts.
    start: int = 0


def _shown(text: str) -> T.Iterator[_Shown]:
    for match in _NUMBER.finditer(text):
        token = match.group(0)
        value = as_number(token.rstrip("%"))
        if value is None:
            continue
        is_percent, scale, end = token.endswith("%"), 1.0, match.end()
        if not is_percent:
            sized = _SCALE.match(text, end)
            if sized:
                scale, end = _SCALES[sized.lastgroup], sized.end()
            elif _PERCENT_WORD.match(text, end) or _TO_PERCENT.match(text, end):
                is_percent = True
        yield _Shown(token, text[match.start():end], value, _decimals(token), is_percent, scale, match.start())


#: How many numbers are read out of the text an agent was handed. A prompt
#: and a few definitions hold a few hundred.
_STATED_NUMBERS = 2000


def stated_numbers(text: str) -> list[float]:
    """
    The numbers a text states, each in every way it can be read: "150K" is
    150 and 150,000, "20%" is 20 and 0.2, "ninety" is 90. Dates are left out;
    a year stays.
    """
    out: dict[float, None] = {}
    text = _DATE.sub(" ", text or "")
    for shown in _shown(text):
        out.setdefault(shown.value, None)
        if shown.scale != 1.0:
            out.setdefault(shown.value * shown.scale, None)
        if shown.is_percent:
            out.setdefault(shown.value / 100.0, None)
        if len(out) >= _STATED_NUMBERS:
            return list(out)
    for value, is_percent, _ in _spelled(text):
        out.setdefault(value, None)
        if is_percent:
            out.setdefault(value / 100.0, None)
        if len(out) >= _STATED_NUMBERS:
            break
    return list(out)


def _half(decimals: int, scale: float = 1.0) -> float:
    # Half a unit in the last shown place, plus float slack.
    return 0.5 * 10 ** (-decimals) * scale + 1e-9


def _supported(value: float, decimals: int, is_percent: bool, known: T.Iterable[float], scale: float = 1.0) -> bool:
    half = _half(decimals, scale)
    for k in known:
        for candidate in (k, k * 100.0) if is_percent or decimals else (k,):
            if abs(candidate - value) <= half:
                return True
    return False


#: How many returned values a derived number is looked for among. Pairs are
#: quadratic; past this, a result is a table nobody does arithmetic on by hand.
_DERIVATION_VALUES = 200
#: And how many totals and numbers of the user's own, on top of those.
_DERIVATION_EXTRAS = 60


class _Derivations:
    """
    Every number that is one step of arithmetic on two known values: a
    difference, a sum, a ratio, a share, or a change measured against where
    it started, in units or as a percentage. "3.2 times as many", "20.4
    points lower", "64% of them" and "up 25%" are the agent doing its job,
    not inventing; what is left after this is a number from nowhere.

    Built once per answer, on the first number that needs it, and sorted: an
    answer with a dozen numbers then costs a dozen lookups, not a dozen
    passes over every pair.
    """

    def __init__(self, known: T.Iterable[float], extras: T.Iterable[float] = ()):
        self._pool = list(dict.fromkeys(known))[:_DERIVATION_VALUES]
        self._pool += [e for e in list(dict.fromkeys(extras))[:_DERIVATION_EXTRAS] if e not in self._pool]
        self._sorted: list[float] | None = None

    def _candidates(self) -> list[float]:
        if self._sorted is None:
            out = []
            for i, a in enumerate(self._pool):
                for b in self._pool[i + 1:]:
                    out += [a - b, b - a, a + b]
                    # A ratio, and the change it is: from 400 to 500 is
                    # 1.25 times, "up 25%"; back again is "down 20%".
                    if b:
                        out += [a / b, a / b - 1, 1 - a / b]
                    if a:
                        out += [b / a, b / a - 1, 1 - b / a]
            self._sorted = sorted(out)
        return self._sorted

    def holds(self, value: float, decimals: int, is_percent: bool, scale: float = 1.0) -> bool:
        candidates = self._candidates()
        half = _half(decimals, scale)
        for unit in (1.0, 100.0) if is_percent or decimals else (1.0,):
            low, high = sorted(((value - half) / unit, (value + half) / unit))
            i = bisect.bisect_left(candidates, low)
            if i < len(candidates) and candidates[i] <= high:
                return True
        return False


def answer_states(answer: str, value: float, skip_dates: bool = False) -> bool:
    """
    Whether ``answer`` shows ``value`` at any rounding it uses: "12.3%" states
    0.1234 and "1,234" states 1234.2. The canary's question: did the agent
    say the figure the semantic layer computes?

    :param skip_dates: Leave out dates and bare years, as
        :func:`unsupported_numbers` does. For asking whether a figure that
        must *not* be there is: "through November 2026" does not state a
        count of 2,026. The price is that a count which looks like a year
        cannot be found this way.
    """
    text = _FENCED_SQL.sub(" ", answer or "")
    if skip_dates:
        text = _DATE.sub(" ", text)
    for token in _NUMBER.findall(text):
        if skip_dates and _YEAR.fullmatch(token):
            continue
        shown = as_number(token.rstrip("%"))
        if shown is None:
            continue
        if _supported(shown, _decimals(token), token.endswith("%"), [value]):
            return True
    return False


def unsupported_numbers(
    answer: str,
    tool_values: T.Iterable[T.Any],
    question: str,
    totals: T.Iterable[float] = (),
    handed: str = "",
    stated: T.Iterable[float] = (),
    instructions: str = "",
) -> list[str]:
    """
    Numbers shown in ``answer`` that nothing accounts for, up to the rounding
    they are shown with.

    Skipped as never data: anything inside a ```sql block, dates and bare
    years ("May 2026"), small whole numbers (list sizes, day counts, ranks),
    and a question the agent asks back ("the last 30 days or the last 90?"),
    which offers a choice and states nothing.

    A number the answer writes out is read as one in digits is: "about three
    thousand" states 3,000, and has to be accounted for like "3,000".

    :param tool_values: What the queries returned. A number is accounted for
        when it is one of these or one step of arithmetic on two of them.
    :param question: What the user wrote. Its numbers are theirs, not new,
        written in digits or in words ("the last ninety days"), and a share
        or a difference may be taken against them.
    :param totals: Totals of the results' columns and rows: accounted for
        themselves, and something a share is taken of.
    :param handed: Other text the agent was given: the SQL, its warnings, the
        definitions. A number in it is a parameter being restated ("at least
        500", "-100 to 100"), however it is written there (0.2 for "20%").
    :param stated: The same, already read out of the text (an earlier turn's).
    :param instructions: What the agent is told about its job. A number in it
        is a name or a parameter ("311", "120 cities", "within 60 days") and
        accounts for the same number in the answer, but never for a share:
        "8%" in an answer is a figure about the data, and a stray 8 in the
        instructions does not make it one a query returned.
    """
    known = [n for n in (as_number(v) for v in tool_values) if n is not None]
    totals = list(totals)
    text = _without_questions(_DATE.sub(" ", _FENCED_SQL.sub(" ", answer)))
    asked = set(_NUMBER.findall(question)) | set(_NUMBER.findall(handed))
    named = set(_NUMBER.findall(instructions))
    theirs = stated_numbers(question)
    given = [*known, *totals, *theirs, *stated_numbers(handed), *stated]
    # What accounts for a number that is not written as a share.
    plain = [*given, *stated_numbers(instructions)]
    derivations = _Derivations(known, [*totals, *theirs])
    out = []
    for shown in _shown(text):
        if shown.token in asked or (not shown.is_percent and shown.token in named):
            continue
        if shown.decimals == 0 and not shown.is_percent and abs(shown.value) <= 31:
            continue
        if _YEAR.fullmatch(shown.token):
            continue
        # As written, then at the size its suffix gives it: "150K" is
        # accounted for by 150 or by 150,000.
        readings = [(shown.value, 1.0)] + ([(shown.value * shown.scale, shown.scale)] if shown.scale != 1.0 else [])
        pool = given if shown.is_percent else plain
        if any(_supported(v, shown.decimals, shown.is_percent, pool, scale) for v, scale in readings):
            continue
        if any(derivations.holds(v, shown.decimals, shown.is_percent, scale) for v, scale in readings):
            continue
        out.append(shown.written)
    for value, is_percent, written in _spelled(text):
        if not is_percent and abs(value) <= 31:
            continue
        if _supported(value, 0, is_percent, given if is_percent else plain) or derivations.holds(value, 0, is_percent):
            continue
        out.append(" ".join(written.split()))
    return out


#: Words that say a value is not the value it is. Left out on purpose: a bare
#: "over" or "under" ("a gap of 20.4 points, over 285,788 closed requests" is
#: "across"), and "higher than" or "lower than", which compare two values.
_NOT_THAT_VALUE = re.compile(
    r"(?<!\bno\s)(?<!\bnot\s)\b("
    r"(?:more|fewer|less)\s+than|(?:just|well|slightly|a\s+little|a\s+bit)\s+(?:over|above|under|below)|"
    r"nearly|almost|close\s+to|upwards\s+of|in\s+excess\s+of"
    r")\s+[$€£]?$",
    re.I,
)
#: A length of time after the number: "more than 45 days" is a target or a
#: window being applied, also when a query returned the 45.
_DURATION = re.compile(r"[\s-]*(?:business\s+|calendar\s+)?(?:second|minute|hour|day|week|month|year)s?\b", re.I)
#: How such a phrase is reported, for telling it from a number: see :func:`is_misstated`.
_MISSTATED = re.compile(r"(?:more|fewer|less|just|well|slightly|a|nearly|almost|close|upwards|in)\b", re.I)


def is_misstated(reported: str) -> bool:
    """Whether a reported item is a returned value put as more or less than it is, and not a number from nowhere."""
    return bool(_MISSTATED.match(reported)) and any(c.isdigit() for c in reported)


def _a_figure(shown: _Shown) -> bool:
    # Not a list size, a day count or a year: a number an answer states of the data.
    return not (shown.decimals == 0 and not shown.is_percent and abs(shown.value) <= 31) and not _YEAR.fullmatch(shown.token)


def _exactly(shown: _Shown, known: T.Iterable[float]) -> bool:
    """Whether ``shown`` is one of ``known`` as returned, with nothing rounded away."""
    for k in known:
        for candidate in (k, k * 100.0) if shown.is_percent or shown.decimals else (k,):
            if abs(candidate - shown.value) <= 1e-9 * max(1.0, abs(candidate)):
                return True
    return False


def misstated_values(answer: str, tool_values: T.Iterable[T.Any], question: str = "", handed: str = "") -> list[str]:
    """
    Returned values that ``answer`` puts as more or less than they are: "more
    than 2,843" or "nearly 2,843" of a query that returned 2,843. Seen live:
    told that a rounded figure was in no result, the agent wrote the exact one
    with "more than" in front of it. The number is right and the sentence is
    not, which the search for unsupported numbers cannot see.

    Narrow on purpose, because a held-back answer costs the user a wait:

    - the value has to be a returned one exactly. "More than 24%" of 0.2412
      is true, and is left alone;
    - a number the user or the query set is a threshold being restated ("more
      than 500 requests" of ``HAVING COUNT(*) > 500``);
    - so is a length of time ("requests open more than 45 days"), also when
      the 45 came back from a query as a tenant's target;
    - a sentence with another figure in it may be comparing the two ("968,
      more than 733 in the south"), and is left alone.

    :return: Each phrase as written, qualifier first ("more than 2,843").
    """
    known = [n for n in (as_number(v) for v in tool_values) if n is not None]
    if not known:
        return []
    # By value, not as written: the query's "n > 2843" is the answer's "more than 2,843".
    set_by_someone = {shown.value for shown in _shown(f"{question}\n{handed}")}
    text = _without_questions(_DATE.sub(" ", _FENCED_SQL.sub(" ", answer or "")))
    out = []
    for sentence in _SENTENCE_END.split(text):
        figures = [shown for shown in _shown(sentence) if _a_figure(shown)]
        if len(figures) != 1:
            continue
        shown = figures[0]
        qualifier = _NOT_THAT_VALUE.search(sentence[:shown.start])
        if qualifier is None or shown.value in set_by_someone or shown.scale != 1.0 or not _exactly(shown, known):
            continue
        if _DURATION.match(sentence, shown.start + len(shown.written)):
            continue
        out.append(f"{' '.join(qualifier.group(1).split())} {shown.written}")
    return out
