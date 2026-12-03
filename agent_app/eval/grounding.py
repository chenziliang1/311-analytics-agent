# -*- coding: utf-8 -*-

"""
Which numbers in an answer did no tool ever return?

The cheap half of the hallucination check. A number is accounted for when a
result holds it, when it is a total of a result's column or row, when it is
one step of arithmetic on two of those, or when the agent was handed it in
words (the question, the SQL, a definition). What is left is reported,
whether the answer wrote it in digits or in words ("about three thousand"),
and however it groups its digits ("2.843" and "2 843" are 2,843 to a German
or a French reader).

Two kinds of sentence without a wrong number in them are reported too. A
returned value put as more or less than it is: "more than 2,843" of a query
that returned 2,843. And a share or a multiple said in words that no two
returned values bear out: "nearly half are still open" of 150 in 2,843.
Those words are read in English, German, French, Spanish and Chinese, and
where the results are given as tables (:class:`Table`) a sentence that names
a row is held to that row: some share of four rows is always a half.

What this cannot tell is whether the arithmetic was the right arithmetic, or
whether a sentence miscounts the rows ("three of them are in Quebec"). So in
the eval its output is evidence handed to the judge, not a verdict; in the
app it decides whether an answer is shown as written (``number_check``).
"""

import bisect
import dataclasses
import decimal
import itertools
import math
import re
import typing as T

import sqlglot
from sqlglot import exp

from .matching import as_number

# Thousands separators inside a number, never a comma after it: "987, then"
# is 987, which a question or an earlier answer may contain as "987".
_NUMBER = re.compile(r"(?<![\w.])-?\d(?:[\d,]*\d)?(?:\.\d+)?%?")
_DATE = re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?\b")
#: A date written with dots: "31.05.2026", "3.5.2026", "31.05.26". Seen live:
#: "vom 03.03. bis 31.05.2026" read as the numbers 03.03 and 31.05. The short
#: form counts only where a date goes on ("03.03. bis", "03.03.–31.05."), so
#: that a decimal at the end of a sentence ("... was 12.05. The ...") is
#: still a number.
_DOTTED_DATE = re.compile(
    r"(?<![\w.,])(?:"
    r"(?:0?[1-9]|[12]\d|3[01])\.(?:0?[1-9]|1[0-2])\.(?:19|20)\d{2}\b"
    r"|(?:0[1-9]|[12]\d|3[01])\.(?:0[1-9]|1[0-2])\.(?:\d{2}\b|(?=[ \t\u00a0]?[-–—][ \t\u00a0]?\d|[ \t\u00a0]+[a-zäöüß(]))"
    r")"
)
#: A year on its own: the data's own years, never a result.
_YEAR = re.compile(r"(?:19|20)\d{2}")
_FENCED_SQL = re.compile(r"```sql.*?```", re.S | re.I)
#: Where one sentence ends and the next begins, with any emphasis that closes
#: around it. "30.5" ends nothing.
_SENTENCE_END = re.compile(r"(?<=[.!?])[*_\"')]*\s+|\n")
#: The same for reading what a sentence claims in words, where a Chinese
#: full stop ends one too.
_CLAIM_SENTENCE_END = re.compile(r"(?<=[.!?])[*_\"')]*\s+|\n|(?<=[。！？])")
#: How a question put to the user starts, after any list marker or emphasis.
_QUESTION_START = re.compile(
    r"[\s>*_#-]*(?:\d+[.)]\s+)?[*_]*(?:do|does|did|would|should|shall|could|can|is|are|was|were|which|what|when|"
    r"how|or|and|want|need|prefer|interested)\b",
    re.I,
)


def _without_dates(text: str) -> str:
    """``text`` without its dates, ISO or dotted. A bare year stays: see ``_YEAR``."""
    return _DOTTED_DATE.sub(" ", _DATE.sub(" ", text))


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
#: Or with its sign after a space, as German and French set it ("24,1 %"), or
#: with their word for it.
_PERCENT_WORD = re.compile(
    r"\s?(?:%|(?:percent(?:age)?(?:\s+points?)?|pp|points?|prozent(?:punkte?n?)?|pour\s?cent|por\s+ciento)\b)", re.I
)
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
#: Two numbers under one size: "two or three hundred" is 200 and 300, not 2
#: and 300. An "and" joins them only after "between".
_SMALL_WORD = "|".join(sorted([*_UNITS, *_TENS], key=len, reverse=True))
_SMALL_NUMBER = rf"(?:{_SMALL_WORD})(?:[\s-](?:{_SMALL_WORD}))?"
_SHARED_SIZE = re.compile(
    rf"\b(?P<between>between\s+)?(?P<first>{_SMALL_NUMBER})\s+(?P<joiner>or|to|and)\s+(?P<second>{_SMALL_NUMBER})"
    rf"\s+(?P<size>hundred|thousand|million|billion)\b(?![\s-]+(?:and\s+)?(?:{_WORD})\b)",
    re.I,
)
#: An even split, which is a share and no number: read with the shares (``_WORDED``).
_EVEN_SPLIT = re.compile(r"fifty[\s-]+fifty", re.I)
#: What makes "a million" a part of one: "half a million", "a quarter of a million".
_PART_OF = re.compile(r"\b(?:(?P<half>half)|(?P<quarter>a\s+quarter\s+of)|(?P<three>three[\s-]quarters\s+of))\s+$", re.I)
_PART_SIZES = {"half": 0.5, "quarter": 0.25, "three": 0.75}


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
    a place in a row ("the forty-second"). An even split ("fifty-fifty") is a
    share, read with the other shares said in words.
    """
    shared: list[tuple[int, int]] = []
    for match in _SHARED_SIZE.finditer(text):
        if match["joiner"].lower() == "and" and not match["between"]:
            continue
        size = 100.0 if match["size"].lower() == "hundred" else _LARGE[match["size"].lower()]
        both = [_spelled_values(re.findall(r"[a-z]+", match[part].lower())) for part in ("first", "second")]
        if any(len(values) != 1 for values in both):
            continue
        shared.append((match.start("first"), match.end()))
        for (value,) in both:
            yield value * size, False, text[match.start("first"):match.end()]
    for match in _SPELLED.finditer(text):
        if any(start <= match.start() < end for start, end in shared) or _EVEN_SPLIT.fullmatch(match.group(0)):
            continue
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
        # "half a million" is 500,000.
        part = _PART_OF.search(text, 0, match.start()) if counted and len(words) == 1 else None
        if part:
            written = text[part.start():match.start()] + written
        for value in _spelled_values(words):
            yield value * _PART_SIZES[part.lastgroup] if part else value, bool(percent), written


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


#: A number grouped the way German, French or Swiss writing groups it:
#: "2.843", "2 843", "2'843", "2.843,5", and a decimal comma ("24,1"). After
#: a comma, one or two digits, or any after "0": "1,204" is English for 1204.
_CONTINENTAL = re.compile(
    r"(?<![\w.,])(?:"
    r"(?P<dotted>[1-9]\d{0,2}(?:\.\d{3})+)(?:,(?P<dotted_decimals>\d+))?"
    r"|(?P<spaced>[1-9]\d{0,2}(?:[ \u00a0\u2009\u202f'’]\d{3})+)(?:[.,](?P<spaced_decimals>\d+))?"
    r"|(?P<whole>\d+),(?P<decimals>\d{1,2}|(?<=\b0,)\d+)"
    r")(?!\d|[.,]\d)"
)


def _in_english(match: re.Match) -> str:
    """The number ``_CONTINENTAL`` found, as English writes it: "2.843,5" is "2,843.5"."""
    if match["dotted"]:
        whole, decimals = match["dotted"].replace(".", ","), match["dotted_decimals"]
    elif match["spaced"]:
        whole, decimals = re.sub(r"[^\d]", ",", match["spaced"]), match["spaced_decimals"]
    else:
        whole, decimals = match["whole"], match["decimals"]
    return f"{whole}.{decimals}" if decimals else whole


def _read_as_grouped(text: str, accounted: T.Callable[["_Shown"], bool]) -> str:
    """
    ``text`` with each number that is grouped the continental way rewritten
    the English way, where that reading is one ``accounted`` says yes to.
    Seen live: asked for German formatting, the agent wrote the returned
    2,843 as "2.843", which was read as 2.843 and held back.

    Only ever a second reading: a number nothing accounts for either way
    stays as it was written, and is reported as written. So "2 843" passes
    when a query returned 2843, and an invented "3.000" does not start
    passing because of this.
    """
    def swap(match: re.Match) -> str:
        english = _in_english(match)
        # With what follows it: "24,1 %" is a percentage.
        shown = next(_shown(english + text[match.end():match.end() + 24]), None)
        return english if shown is not None and accounted(shown) else match.group(0)

    return _CONTINENTAL.sub(swap, text)


def _grouped_values(text: str) -> list[float]:
    """The continental readings of the numbers in ``text``: what a user who writes "2.843" may mean."""
    values = (as_number(_in_english(match)) for match in _CONTINENTAL.finditer(text or ""))
    return [value for value in values if value is not None]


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
    text = _without_dates(text or "")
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


class _Ratios:
    """
    Every ratio of two known values, and what is left of one that is a
    share: what a share or a multiple said in words is looked for among.
    Sums and differences are left out on purpose: any two counts add up to
    "more than double" something. For the same reason a column's total is
    among the values for a share ("about half of all widgets") and not for
    a multiple: two plants that made much the same are each half of their
    total, and neither made twice what the other did.
    """

    def __init__(self, values: T.Iterable[float]):
        self._pool = [v for v in dict.fromkeys(values) if v > 0][:_DERIVATION_VALUES + _DERIVATION_EXTRAS]
        self._sorted: list[float] | None = None

    def between(self, low: float, high: float) -> bool:
        if self._sorted is None:
            out = []
            for i, a in enumerate(self._pool):
                for b in self._pool[i + 1:]:
                    for ratio in (a / b, b / a):
                        out.append(ratio)
                        # 150 open of 2,843 is also 94.7% not open.
                        if ratio < 1:
                            out.append(1 - ratio)
            self._sorted = sorted(out)
        i = bisect.bisect_left(self._sorted, low)
        return i < len(self._sorted) and self._sorted[i] <= high


#: A share or a multiple said in words: "half", "a third of", "three quarters
#: of", "fifty-fifty", "halved", "twice as many", "doubled", "threefold",
#: "three times as many", "3x the". "twice" and "three times" on their own
#: are how often ("reopened twice"), and are left alone.
_COUNT_WORD = "two|three|four|five|six|seven|eight|nine|ten"
_COMPARED = (
    r"(?=\s+(?:as|the|that|what|its|their|those|more|less|fewer|higher|lower|greater|larger|bigger|smaller|faster|"
    r"slower|longer)\b)"
)
_WORDED = re.compile(
    r"(?<![\w-])(?:"
    rf"(?P<n>a|one|{_COUNT_WORD})[\s-]+(?P<part>third|quarter|fifth|tenth)(?P<plural>s?)(?![\w-])"
    r"|(?P<half>half)(?![\w-])"
    r"|(?P<even>fifty[\s-]fifty)(?![\w-])"
    r"|(?P<halved>halv(?:ed|ing))(?![\w-])"
    rf"|(?P<twice>twice){_COMPARED}"
    r"|(?P<double>doubl(?:e|es|ed|ing))(?![\w-])"
    r"|(?P<triple>(?:tripl|trebl)(?:e|es|ed|ing))(?![\w-])"
    r"|(?P<quadruple>quadrupl(?:e|es|ed|ing))(?![\w-])"
    rf"|(?P<fold>{_COUNT_WORD}|(?<![\d.,])\d{{1,2}})[\s-]?fold\b"
    rf"|(?P<times>{_COUNT_WORD}|(?<![\d.,])\d{{1,2}})(?:\s+times|\s?[x×]){_COMPARED}"
    rf"|(?P<in_n>one|{_COUNT_WORD}|(?<![\d.,])\d{{1,2}})\s+(?P<in_how>in|out\s+of|(?:in|of|out\s+of)\s+every)\s+"
    rf"(?P<in_m>{_COUNT_WORD}|\d{{1,2}})(?![\w-]|[.,]?\d|\s?%)"
    r"|(?P<majority>majority)(?![\w-])"
    r"|(?P<minority>minority)(?![\w-])"
    r"|(?P<most>most)(?![\w-])"
    r")",
    re.I,
)
_PARTS = {"third": 3, "quarter": 4, "fifth": 5, "tenth": 10}
_NUMERATORS = {"a": 1, **{word: value for word, value in _UNITS.items() if 1 <= value <= 10}}
#: "half" that is a place or an addition, not a share: "the first half of
#: 2026", "two and a half days".
_NOT_A_SHARE_BEFORE = re.compile(
    r"(?:\b(?:first|second|latter|former|top|bottom|upper|lower|each|every|per|other)\s+|\band\s+(?:an?\s+|one[\s-]+)?)$",
    re.I,
)
#: Or a measure: "half an hour", "half a million".
_NOT_A_SHARE_AFTER = re.compile(r"\s+(?:an?|past)\b", re.I)
_OF = re.compile(r"\s+of\b", re.I)
#: "half" that is one value against another and no part of a whole: "half as
#: many", "half of what it was", "half of north's", "half the citywide rate".
_HALF_OF_ANOTHER = re.compile(
    r"\s+(?:as\s+(?:many|much|often|long|likely|high|large|big|fast|frequent)\b|of\s+what\b|(?:of\s+)?that\s+of\b"
    r"|of\s+[\w-]+['’]s?(?!\w)"
    r"|(?:of\s+)?the\s+(?:[\w-]+\s+){0,2}?(?:figure|level|rate|average|median|volume)\b)",
    re.I,
)
#: "Four out of five stars" is a score.
_A_RATING = re.compile(r"\s+(?:stars?|points?)\b", re.I)
#: French for a duplicate ("en double"), where English reads a multiple.
_NOT_A_MULTIPLE_BEFORE = re.compile(r"\ben\s+$", re.I)
#: "most" that ranks and counts nothing: "the most requests", "at most".
_NOT_A_QUANTITY_BEFORE = re.compile(
    r"\b(?:the|at|a|an|its|their|his|her|our|your|my|whose|second|third|next|very|mak(?:e|es|ing)|made)\s+$", re.I
)
#: "most of the time", "most of the way": no share of the data.
_MOST_OF_A_WHILE = re.compile(r"\s+of\s+(?:(?:the|that|this|last|each)\s+)?(?:time|way|year|day|week|month|night|period)\b", re.I)
#: Where a bare "most" counts ("Most reopens happened ...", "..., and most
#: complaints were letters"): at the start of a clause. After a verb it is
#: "the most" more often than not.
_CLAUSE_START = re.compile(
    r"(?:^|[.,;:(–—]|\b(?:and|but|while|whereas|where|that|because|since|as|so|although|though|with|in|for|of|by|from|"
    r"across|among|when|if|yet|or))[\s*_>#\"'“-]*$",
    re.I,
)
#: And what follows it there is the thing counted, not a quality: "most
#: requests", never "most recent", "most notably", "most affected".
_MOST_COUNTED = re.compile(
    r"\s+(?!(?:common|recent|likely|often|popular|open|active|busy|new|old|high|low|late|early|severe|notable|part|"
    r"of|to|in|is|was|has)\b)"
    r"(?![\w'’-]*(?:ly|ed|ing|ous|ive|ful|ent|ant|al|ic|able|ible)\b)[a-z]",
    re.I,
)
#: Or what most of them did, or which of them most are: "most breached SLA",
#: "most closed requests were on time".
_MOST_DID = re.compile(
    r"\s+(?:breached|missed|violated|closed|resolved|completed|reopened|escalated|misrouted|misclassified)\b", re.I
)
#: "a quarter of 2026" is three months, and "a quarter of a million" is a number.
_OF_A_PERIOD = re.compile(
    r"\s+of\s+(?:(?:(?:the|a|this|last|that|each|next)\s+)?(?:(?:fiscal|calendar)\s+)?(?:year|fy|19\d\d|20\d\d)"
    r"|an?\s+(?:hundred|thousand|million|billion|century|mile|second|minute|hour|day))\b",
    re.I,
)
#: "double-check" is excluded where the word is found; this is the same with a space.
_NOT_A_MULTIPLE_AFTER = re.compile(r"\s+(?:check|count|digit|click|book|entr|dip|duty|shift|standard|precision)", re.I)
#: What comes before one and gives it a side: "more than half", "nearly double".
_CLAIM_QUALIFIER = re.compile(
    r"(?:"
    r"\b(?P<up>(?:more|greater|higher|larger|bigger)\s+than|(?:(?:just|well|slightly|far)\s+)?(?:over|above)|at\s+least|"
    r"upwards\s+of|in\s+excess\s+of|exceed(?:s|ed|ing)?)"
    r"|\b(?P<down>(?:fewer|less|lower|smaller)\s+than|(?:(?:just|well|slightly|far)\s+)?(?:under|below)|at\s+most|up\s+to|"
    r"short\s+of|shy\s+of)"
    r"|\b(?P<near>nearly|almost|close\s+to|approaching)"
    r"|(?P<about>\b(?:about|around|roughly|approximately|exactly|precisely|just)|~)"
    r")\s*(?:an?\s+|one[\s-]+)?$",
    re.I,
)
#: "did not double", "no more than half": nothing is claimed, or the other side is.
_NEGATED = re.compile(r"(?:\b(?:not|no|never|neither|nor|without|hardly|barely)|n['’]t)\s+(?:\w+\s+){0,2}$", re.I)
#: Each claim's own words, for finding them in a question.
_SAID = {
    "half": r"\b(?:hal(?:f|ves|ved|ving)|fifty[\s-]fifty)\b",
    "double": r"\b(?:twice|doubl(?:e|es|ed|ing))\b(?!\s+precision)",
    "triple": r"\b(?:tripl|trebl)(?:e|es|ed|ing)\b",
    "quadruple": r"\bquadrupl(?:e|es|ed|ing)\b",
    "most": r"\bmost\b",
    "majority": r"\b(?:major|minor)ity\b",
}


@dataclasses.dataclass(frozen=True)
class _Claim:
    """One share or multiple as a text says it in words."""

    #: "share" (of a whole: half is 0.5) or "multiple" (of another value: double is 2).
    kind: str
    value: float
    #: "up" (more than), "down" (less than), "near" (nearly), or "" (about, or nothing).
    direction: str
    #: With its qualifier: what gets reported.
    written: str
    #: How the same claim reads in a question, as a pattern.
    said: str
    #: Whether it is a part of a whole ("half of them"), which a total or a
    #: count of rows may be, or one value against another ("halved").
    of_whole: bool = True
    #: "most": also said, loosely, of the largest group among several.
    plurality: bool = False
    #: "most", "the majority": a way of talking where there is no data
    #: ("most questions I can answer"), a claim where there is.
    quantifier: bool = False
    #: Where it stands in the text it was read from.
    span: tuple[int, int] = dataclasses.field(default=(0, 0), compare=False)
    #: The language it was read in, where that is not English: "de", "fr", "es", "zh".
    tongue: str = dataclasses.field(default="", compare=False)

    def said_in(self, text: str) -> bool:
        """Whether ``text`` uses the word itself: "is it more than half?" makes "half" the user's."""
        return bool(re.search(self.said, text, re.I))

    def range(self) -> tuple[float, float]:
        """
        The values that make it true enough to show. Wide on purpose: "about
        half" is said of 41%, and a held-back answer costs the user a wait.
        """
        value = self.value
        if self.kind == "share":
            slack = max(0.05, 0.2 * value)
            sides = {"up": (value, 1.0), "down": (0.0, value), "near": (value - slack, value + 0.005)}
        else:
            slack = 0.2 * value
            sides = {"up": (value, math.inf), "down": (1.0, value), "near": (value - slack, 1.01 * value)}
        return sides.get(self.direction, (value - slack, value + slack))


def _worded(text: str) -> T.Iterator[_Claim]:
    """
    Each share or multiple ``text`` states in words and not in digits. An
    answer told that "2,800" was in no result may say "nearly three
    thousand" next, which is read as a number, or "more than half", which is
    read here. Left unread: a claim that is denied ("did not double"), a
    half that is a period ("the first half of 2026"), and a "most" that
    ranks ("the most requests").
    """
    for match in _WORDED.finditer(text):
        kind, said, of_whole = "share", _SAID["half"], True
        own_side, plurality, quantifier = "", False, False
        if match["in_n"]:
            n, m = (match[name].lower() for name in ("in_n", "in_m"))
            # In digits only where the words say it is a share ("3 of
            # every 10"): "3 in 10 days" is a count, "2 in 2026" a place and
            # "4 out of 5" a rating as often as not.
            if "every" not in match["in_how"].lower() and (n.isdigit() or m.isdigit()):
                continue
            if _A_RATING.match(text, match.end()):
                continue
            n, m = (float(_NUMERATORS[word]) if word in _NUMERATORS else float(word) for word in (n, m))
            if not 1 <= n < m <= 31:
                continue
            value, said = n / m, r"\b" + r"\s+".join(map(re.escape, match.group(0).lower().split()))
        elif match["majority"] or match["minority"]:
            value, said, quantifier = 0.5, _SAID["majority"], True
            own_side = "up" if match["majority"] else "down"
        elif match["most"]:
            if _NOT_A_QUANTITY_BEFORE.search(text, 0, match.start()):
                continue
            if _OF.match(text, match.end()):
                if _MOST_OF_A_WHILE.match(text, match.end()):
                    continue
            elif not _CLAUSE_START.search(text, 0, match.start()) or not (
                _MOST_COUNTED.match(text, match.end()) or _MOST_DID.match(text, match.end())
            ):
                continue
            value, said, own_side, plurality, quantifier = 0.5, _SAID["most"], "up", True, True
        elif match["part"]:
            n, part = _NUMERATORS[match["n"].lower()], match["part"].lower()
            # "two thirds were late" needs no "of"; "a third" and "a quarter" do,
            # or they are the third item and three months.
            if n >= _PARTS[part] or (n > 1) != bool(match["plural"]):
                continue
            if not _OF.match(text, match.end()) and (n == 1 or part == "quarter"):
                continue
            if part == "quarter" and _OF_A_PERIOD.match(text, match.end()):
                continue
            value, said = n / _PARTS[part], rf"\b{part}s?\b"
        elif match["half"]:
            if _NOT_A_SHARE_BEFORE.search(text, 0, match.start()) or _NOT_A_SHARE_AFTER.match(text, match.end()):
                continue
            value, of_whole = 0.5, not _HALF_OF_ANOTHER.match(text, match.end())
        elif match["even"]:
            value = 0.5
        elif match["halved"]:
            value, of_whole = 0.5, False
        elif match["fold"] or match["times"]:
            count = (match["fold"] or match["times"]).lower()
            value = float(_NUMERATORS[count]) if count in _NUMERATORS else float(count)
            # Past 31 a number in digits is checked as a number already.
            if not 2 <= value <= 31:
                continue
            kind, said, of_whole = "multiple", r"\b" + r"\s*".join(map(re.escape, match.group(0).lower().split())), False
        else:
            if _NOT_A_MULTIPLE_AFTER.match(text, match.end()) or _NOT_A_MULTIPLE_BEFORE.search(text, 0, match.start()):
                continue
            name = "double" if match["twice"] or match["double"] else match.lastgroup
            kind, value, said, of_whole = "multiple", {"double": 2.0, "triple": 3.0, "quadruple": 4.0}[name], _SAID[name], False
        qualifier = _CLAIM_QUALIFIER.search(text, 0, match.start())
        start = qualifier.start() if qualifier else match.start()
        if _NEGATED.search(text, 0, start):
            continue
        direction = qualifier.lastgroup if qualifier and qualifier.lastgroup != "about" else ""
        if match["halved"]:
            # "More than halved" is less than half of what it was, and
            # "nearly halved" a little more.
            direction = {"up": "down", "down": "up"}.get(direction, "")
        if own_side:
            # "The majority" is more than half whatever stands before it.
            start, direction = match.start(), own_side
        yield _Claim(
            kind, value, direction, " ".join(text[start:match.end()].split()), said, of_whole,
            plurality=plurality, quantifier=quantifier, span=(start, match.end()),
        )


@dataclasses.dataclass(frozen=True)
class _Phrase:
    """One way a language says a share or a multiple."""

    #: "share" or "multiple", as in :class:`_Claim`.
    kind: str = "share"
    #: Its value, or None where the words give it: ``n`` over ``part`` ("zwei
    #: Drittel"), ``n`` over ``m`` ("un sur quatre"), or ``n`` ("tres veces").
    value: float | None = None
    of_whole: bool = True
    #: The side it is on by itself: "la majorité" is more than half.
    direction: str = ""
    #: "halbiert": "more than" in front of it means less.
    flip: bool = False
    plurality: bool = False
    quantifier: bool = False
    #: What has to follow one part for it to be a share: "ein Viertel der",
    #: "un tiers des". "Ein Viertel" alone is a neighbourhood and "un tiers"
    #: a third party.
    one_needs: str = ""
    #: What may not follow: "un quart d'heure".
    never: str = ""


@dataclasses.dataclass(frozen=True)
class _Tongue:
    """How one language other than English says shares and multiples in words."""

    phrases: tuple[tuple[re.Pattern, _Phrase], ...]
    numbers: dict[str, int]
    parts: dict[str, int]
    #: What stands right before a phrase and gives it a side (up, down, near, about).
    qualifier: re.Pattern
    #: What denies it from before: "hat sich nicht verdoppelt".
    negated: re.Pattern
    #: What stands right after it and gives it a side: "一半以上".
    after: re.Pattern = re.compile(r"(?!)")


def _tongue(phrases, numbers, parts, qualifier, negated, after=None, spaced=True) -> _Tongue:
    # Words stand apart in four of the languages; in Chinese nothing does.
    wrap = r"(?<![\w-])(?:{})(?![\w-])" if spaced else "(?:{})"
    return _Tongue(
        tuple((re.compile(wrap.format(pattern), re.I), phrase) for pattern, phrase in phrases),
        numbers,
        parts,
        re.compile(rf"(?:{qualifier})\s*$", re.I),
        re.compile(negated, re.I),
        re.compile(after, re.I) if after else re.compile(r"(?!)"),
    )


_HALVED = _Phrase(value=0.5, of_whole=False, flip=True)
_MAJORITY = _Phrase(value=0.5, direction="up", quantifier=True)
#: A language's "most": said of more than half, and of the largest group.
_MOST = _Phrase(value=0.5, direction="up", quantifier=True, plurality=True)
_MINORITY = _Phrase(value=0.5, direction="down", quantifier=True)
_GERMAN_COUNT = "zwei|drei|vier|fünf|sechs|sieben|acht|neun|zehn"
_FRENCH_COUNT = "deux|trois|quatre|cinq|six|sept|huit|neuf|dix"
_SPANISH_COUNT = "dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez"
_CHINESE_COUNT = "两二三四五六七八九十"
_SMALL_DIGITS = r"(?<![\d.,])\d{1,2}"
_NO_MORE_DIGITS = r"(?![.,]?\d|\s?%)"

#: "die Hälfte", "zwei Drittel", "doppelt so viele", "das Dreifache",
#: "verdoppelt", "halbiert", "die Mehrheit", "einer von vier". Left alone:
#: "die erste Hälfte", "zweimal" on its own (how often), and "die meisten",
#: which is "the most" as often as it is "most".
_GERMAN = _tongue(
    [
        (r"(?:die|der|eine|einer|zur)\s+hälfte", _Phrase(value=0.5)),
        (r"halb\s+so", _Phrase(value=0.5, of_whole=False)),
        (r"halbier(?:t|te|ten|en|ung)", _HALVED),
        (
            r"(?P<n>ein|zwei|drei|vier)\s?(?P<part>drittel|viertel|fünftel|zehntel)",
            _Phrase(one_needs=r"\s+(?:der|des|aller|von|davon|dieser|unserer|ihrer|seiner)\b", never=r"\s+(?:nach|vor)\b"),
        ),
        (r"doppelt\s+so|(?:das|dem|des)\s+doppelten?|verdoppel\w*", _Phrase("multiple", 2.0, False)),
        (r"verdreifach\w*", _Phrase("multiple", 3.0, False)),
        (r"vervierfach\w*", _Phrase("multiple", 4.0, False)),
        (
            rf"(?P<n>{_GERMAN_COUNT}|{_SMALL_DIGITS})[\s-]?mal\s+(?:so|mehr|höher|größer|häufiger|länger|schneller)",
            _Phrase("multiple", None, False),
        ),
        (rf"(?P<n>{_GERMAN_COUNT}|{_SMALL_DIGITS})[\s-]?fach(?:e[nrs]?)?", _Phrase("multiple", None, False)),
        (r"mehrheit", _MAJORITY),
        (r"mehrzahl|großteil", _MOST),
        (r"minderheit", _MINORITY),
        # The part in words: "2 von 10" is a place in a ranking as often as a share.
        (rf"(?P<n>einer?|eine|zwei|drei)\s+von\s+(?P<m>{_GERMAN_COUNT}|\d{{1,2}}){_NO_MORE_DIGITS}", _Phrase()),
        (r"jede[rs]?\s+(?P<part>zweite|dritte|vierte|fünfte|zehnte)", _Phrase()),
    ],
    numbers={"ein": 1, "eine": 1, "einer": 1, **{w: i for i, w in enumerate(_GERMAN_COUNT.split("|"), 2)}},
    parts={
        "drittel": 3, "viertel": 4, "fünftel": 5, "zehntel": 10,
        "zweite": 2, "dritte": 3, "vierte": 4, "fünfte": 5, "zehnte": 10,
    },
    qualifier=(
        r"\b(?P<up>mehr\s+als|über|mindestens|gut)|\b(?P<down>weniger\s+als|unter|höchstens|bis\s+zu)"
        r"|\b(?P<near>fast|knapp|nahezu|beinahe|annähernd)|\b(?P<about>etwa|rund|ungefähr|circa|ca\.|genau)"
    ),
    negated=r"\b(?:nicht|kein\w*|nie|niemals|weder|ohne)\s+(?:[\w-]+\s+){0,2}$",
)

#: "la moitié", "deux tiers", "trois quarts", "le double", "doublé", "trois
#: fois plus", "la majorité", "la plupart", "un sur quatre". Left alone: "la
#: première moitié", "un quart d'heure".
_FRENCH = _tongue(
    [
        (r"la\s+moitié", _Phrase(value=0.5)),
        (r"de\s+moitié|moitié\s+moins|deux\s+fois\s+moins", _HALVED),
        (
            r"(?P<n>un|deux|trois|quatre)[\s-]+(?P<part>tiers|quarts?|cinquièmes?|dixièmes?)",
            _Phrase(one_needs=r"\s+(?:de\b|des\b|du\b|d['’])", never=r"\s+d['’]heure"),
        ),
        (r"(?:le|du|au)\s+double|doubl(?:ée?s?|ent|er|ait|aient|ant)", _Phrase("multiple", 2.0, False)),
        (r"(?:le|du|au)\s+triple|tripl(?:ée?s?|ent|er|ait|aient|ant)", _Phrase("multiple", 3.0, False)),
        (r"(?:le|du|au)\s+quadruple|quadrupl(?:ée?s?|ent|er|ait|aient|ant)", _Phrase("multiple", 4.0, False)),
        (
            rf"(?P<n>{_FRENCH_COUNT}|{_SMALL_DIGITS})\s+fois\s+(?:plus|supérieure?s?|autant|le|la|les|celui|celle)",
            _Phrase("multiple", None, False),
        ),
        (r"majorité", _MAJORITY),
        (r"plupart|majeure\s+partie", _MOST),
        (r"minorité", _MINORITY),
        # The part in words: "4 sur 5" is a score as often as a share.
        # "Une demande sur quatre" too, and never "un effet sur trois
        # districts" or "une hausse sur deux ans", where "sur" is "on" and "over".
        (
            rf"(?P<n>une?|deux|trois)(?:\s+(?!sur\b)[\w'’-]+)?\s+sur\s+(?P<m>{_FRENCH_COUNT}|\d{{1,2}}){_NO_MORE_DIGITS}",
            _Phrase(never=r"\s+(?!des\b|les\b|ces\b)[\w'’-]*[sx]\b"),
        ),
    ],
    numbers={"un": 1, "une": 1, **{w: i for i, w in enumerate(_FRENCH_COUNT.split("|"), 2)}},
    parts={"tiers": 3, "quart": 4, "quarts": 4, "cinquième": 5, "cinquièmes": 5, "dixième": 10, "dixièmes": 10},
    qualifier=(
        r"\b(?P<up>plus(?:\s+d[eu]\b|\s+d['’]|\s+que)?|au\s+moins)|\b(?P<down>moins(?:\s+d[eu]\b|\s+d['’]|\s+que)?|au\s+plus)"
        r"|\b(?P<near>près\s+d[eu]\b|près\s+d['’]|presque|quasiment|pratiquement)"
        r"|\b(?P<about>environ|à\s+peu\s+près|autour\s+d[eu]\b|exactement|approximativement)"
    ),
    negated=r"\b(?:pas|aucune?|jamais|sans|ni|guère)\s+(?:[\w'’-]+\s+){0,2}$",
)

#: "la mitad", "dos tercios", "tres cuartas partes", "el doble", "se
#: duplicó", "tres veces más", "la mayoría", "uno de cada cuatro". Left
#: alone: "la primera mitad", "un cuarto de hora".
_SPANISH = _tongue(
    [
        (r"la\s+mitad", _Phrase(value=0.5)),
        (
            r"(?P<n>un|dos|tres|cuatro)\s+(?P<part>tercios?|cuartos?|quintos?|décimos?)",
            _Phrase(one_needs=r"\s+del?\b", never=r"\s+de\s+hora"),
        ),
        (r"(?P<n>una|dos|tres|cuatro)\s+(?P<part>terceras?|cuartas?|quintas?|décimas?)\s+partes?", _Phrase()),
        # "Un registro duplicado" is a duplicate; "se ha duplicado" has doubled.
        (
            r"(?:el|al|del)\s+doble|duplic(?:ó|aron|a|an|aba|aban|ar)|(?:ha|han|había|habían)\s+duplicado",
            _Phrase("multiple", 2.0, False),
        ),
        (r"(?:el|al|del)\s+triple|triplic(?:ó|aron|a|an|ado|aba|aban|ar)", _Phrase("multiple", 3.0, False)),
        (r"(?:el|al|del)\s+cuádruple|cuadruplic(?:ó|aron|a|an|ado|aba|aban|ar)", _Phrase("multiple", 4.0, False)),
        (r"(?:a|en)\s+la\s+mitad", _HALVED),
        (
            rf"(?P<n>{_SPANISH_COUNT}|{_SMALL_DIGITS})\s+veces\s+(?:más|mayor(?:es)?|superior(?:es)?|el|la|lo|los|las)",
            _Phrase("multiple", None, False),
        ),
        (r"(?:gran|inmensa|amplia|clara)\s+mayoría", _MAJORITY),
        (r"mayoría|mayor\s+parte", _MOST),
        (r"minoría", _MINORITY),
        (rf"(?P<n>uno|una|dos|tres|\d)\s+de\s+cada\s+(?P<m>{_SPANISH_COUNT}|\d{{1,2}}){_NO_MORE_DIGITS}", _Phrase()),
    ],
    numbers={"un": 1, "una": 1, "uno": 1, **{w: i for i, w in enumerate(_SPANISH_COUNT.split("|"), 2)}},
    parts={
        stem + ending: size
        for stem, size in (("terci", 3), ("tercer", 3), ("cuart", 4), ("quint", 5), ("décim", 10))
        for ending in ("o", "os", "a", "as")
    },
    qualifier=(
        r"\b(?P<up>más(?:\s+de|\s+que)?|al\s+menos|por\s+encima\s+de)|\b(?P<down>menos(?:\s+de|\s+que)?|como\s+máximo|hasta)"
        r"|\b(?P<near>casi|cerca\s+de|prácticamente)"
        r"|\b(?P<about>aproximadamente|alrededor\s+de|en\s+torno\s+a|exactamente)"
    ),
    negated=r"\b(?:no|ni|sin|nunca|jamás|tampoco)\s+(?:[\w-]+\s+){0,2}$",
)

#: "一半", "过半", "三分之一", "三成", "两倍", "翻倍", "翻了一番", "减半",
#: "大多数", "每四个中有一个". "不到一半" is under half, and denies nothing.
#: A decimal ("1.5倍") is a number already, and "百分之四十" is not read.
_NOT_AFTER_A_NUMBER = r"(?<![一二两三四五六七八九十百千万点第\d.])"
_CHINESE = _tongue(
    [
        (r"过半数?|超半数?", _Phrase(value=0.5, direction="up")),
        (r"一半|半数|对半", _Phrase(value=0.5)),
        (rf"{_NOT_AFTER_A_NUMBER}(?P<m>[{_CHINESE_COUNT}])分之(?P<n>[一{_CHINESE_COUNT}])", _Phrase()),
        (rf"{_NOT_AFTER_A_NUMBER}(?P<n>[一{_CHINESE_COUNT}])(?P<part>成)(?![为功员立了])", _Phrase()),
        (r"翻了?两番", _Phrase("multiple", 4.0, False)),
        (r"翻了?一?番|翻倍|加倍|(?:增加|增长|上升|提高|多)了?一倍", _Phrase("multiple", 2.0, False)),
        (rf"{_NOT_AFTER_A_NUMBER}(?P<n>[{_CHINESE_COUNT}]|\d{{1,2}})倍", _Phrase("multiple", None, False)),
        (r"减半|腰斩|折半", _HALVED),
        (r"绝大多数|绝大部分", _MAJORITY),
        # "很多数据" is a lot of data, "大半年" most of a year.
        (r"大多数|(?<![很许好太])多数(?!据)|大部分|大半(?![年天夜个])", _MOST),
        (r"少数", _MINORITY),
        (
            rf"每(?P<m>[{_CHINESE_COUNT}]|\d{{1,2}})[^，。,.；;\d]{{0,8}}?[中里][^，。,.；;\d]{{0,3}}?有(?P<n>[一{_CHINESE_COUNT}]|\d)",
            _Phrase(),
        ),
    ],
    numbers={"一": 1, "两": 2, **{c: i for i, c in enumerate(_CHINESE_COUNT[1:], 2)}},
    parts={"成": 10},
    qualifier=(
        r"(?P<up>超过|多于|高于|大于|至少|不少于|不低于|逾|超)|(?P<down>不到|少于|低于|不足|小于|至多|不超过|最多)"
        r"|(?P<near>将近|接近|几乎|差不多|(?<!最)近)|(?P<about>大约|大概|约为|约占|约|正好|恰好|占)"
    ),
    negated=r"(?:没有|不是|并非|并未|未能|没能|不会|未|没)[^，。,.；;！？!?]{0,3}$",
    after=r"(?P<up>以上|有余|多(?!数))|(?P<down>以下|以内)|(?P<about>左右|上下)",
    spaced=False,
)

_TONGUES = (_GERMAN, _FRENCH, _SPANISH, _CHINESE)
_TONGUE_NAMES = ("de", "fr", "es", "zh")


def _worded_elsewhere(text: str) -> T.Iterator[_Claim]:
    """
    What :func:`_worded` reads, in German, French, Spanish and Chinese: the
    languages a withheld answer's notice is written in. An answer in one of
    them says "die Hälfte" or "两倍" where an English one says "half" or
    "twice", and states as much.
    """
    for name, tongue in zip(_TONGUE_NAMES, _TONGUES):
        for pattern, phrase in tongue.phrases:
            for match in pattern.finditer(text):
                claim = _phrase_claim(tongue, phrase, match, text)
                if claim is not None:
                    yield dataclasses.replace(claim, tongue=name)


def _phrase_claim(tongue: _Tongue, phrase: _Phrase, match: re.Match, text: str) -> _Claim | None:
    groups = match.groupdict()

    def number(name: str) -> int | None:
        word = (groups.get(name) or "").lower()
        return int(word) if word.isdigit() else tongue.numbers.get(word)

    n, m, part = number("n"), number("m"), tongue.parts.get((groups.get("part") or "").lower())
    kind, value = phrase.kind, phrase.value
    if value is None and part:
        n = 1 if n is None else n
        if not 1 <= n < part:
            return None
        value = n / part
    elif value is None and m:
        if n is None or not 1 <= n < m <= 31:
            return None
        value = n / m
    elif value is None:
        # Past 31 a number in digits is checked as a number already.
        if n is None or not 2 <= n <= 31:
            return None
        value = float(n)
    if phrase.never and re.compile(phrase.never, re.I).match(text, match.end()):
        return None
    if phrase.one_needs and n == 1 and not re.compile(phrase.one_needs, re.I).match(text, match.end()):
        return None
    qualifier = tongue.qualifier.search(text, 0, match.start())
    start = qualifier.start() if qualifier else match.start()
    if tongue.negated.search(text, 0, start):
        return None
    after = tongue.after.match(text, match.end())
    end = after.end() if after else match.end()
    side = (after.lastgroup if after else None) or (qualifier.lastgroup if qualifier else "")
    direction = phrase.direction or ("" if side == "about" else side)
    if phrase.flip:
        direction = {"up": "down", "down": "up"}.get(direction, "")
    core = match.group(0).lower().split()
    return _Claim(
        kind, value, direction, " ".join(text[start:end].split()), r"\s*".join(map(re.escape, core)), phrase.of_whole,
        plurality=phrase.plurality, quantifier=phrase.quantifier, span=(start, end),
    )


def _claims(text: str) -> list[_Claim]:
    """
    The shares and multiples ``text`` states in words, in English or in one
    of the four other languages an answer is written in, each once: French
    "le double" is also English "double", and the reading that takes in its
    qualifier ("plus du double") is the one kept.
    """
    found = sorted([*_worded(text), *_worded_elsewhere(text)], key=lambda c: (c.span[0], c.span[0] - c.span[1]))
    out: list[_Claim] = []
    for claim in found:
        if not out or claim.span[0] >= out[-1].span[1]:
            out.append(claim)
    return out


@dataclasses.dataclass(frozen=True)
class Table:
    """One query result with its shape: which value is in which row and column."""

    columns: T.Sequence[T.Any] = ()
    rows: T.Sequence[T.Sequence[T.Any]] = ()
    #: How many rows the query said it has; the rows given, when it did not.
    row_count: int | None = None
    #: The query, where it is known: what a column called "pct" is the share of.
    sql: str = ""


#: How many of a result's rows are looked at one by one. A column's total is
#: taken over all of them.
_TABLE_ROWS = 200
#: A column whose whole numbers are shares ("pct_within_target" of 47), and
#: one whose whole numbers are ratios ("ratio" of 2).
_SHARE_COLUMN = frozenset("pct percent percentage share rate ratio proportion fraction".split())
_RATIO_COLUMN = frozenset("ratio multiple multiplier times factor fold".split())
#: Words of a column's name that say how it was computed and not what it counts.
_NOT_A_THING = frozenset(
    "count cnt num number total sum pct percent percentage share rate ratio avg average mean median min max n of "
    "the in per by with within and to on at for is are day hour minute business id name key".split()
)
#: How a row that holds the whole of the others is labelled.
_WHOLE_LABEL = frozenset(
    "all total overall combined citywide statewide everything gesamt insgesamt alle todos todas tous toutes "
    "总计 合计 全部 总数".split()
) | {"grand total", "all requests", "all cities", "total general"}


def _measure(cell: T.Any) -> float | None:
    """
    A cell as a number, if it is one. Text is one when it is a decimal the
    query formatted ("0.47"); a label that looks like a number ("78701") is
    still a label.
    """
    if isinstance(cell, bool):
        return None
    if isinstance(cell, (int, float, decimal.Decimal)):
        return float(cell)
    if isinstance(cell, str) and "." in cell:
        return as_number(cell)
    return None


#: What a column is the share or the count of, where its name says, and how
#: a sentence says the same thing: the side of a share it is about. Late and
#: on time, open and closed, wrong and right are the two sides of one thing
#: (-1 and 1); the others have the one.
_SIDES: tuple[tuple[str, int, re.Pattern], ...] = tuple(
    (family, side, re.compile(rf"\b(?:{words})\b", re.I))
    for family, side, words in (
        ("on time", -1, r"breach\w*|late|overdue|miss(?:ed|es|ing)?|violat\w*"),
        (
            "on time",
            1,
            r"on[ -]time|in time|timely|within (?:the |their |its |an? )?(?:sla\w*|targets?|deadlines?|standards?)|met|meets?|"
            r"meeting|complian\w*|complied",
        ),
        ("closed", -1, r"open|unresolved|pending|outstanding"),
        ("closed", 1, r"closed|resolved|completed"),
        ("right", -1, r"inaccura\w*|incorrect\w*|wrong\w*|errors?|misclassif\w*|mislabel\w*"),
        ("right", 1, r"accura\w*|correct\w*"),
        ("reopened", 1, r"re-?open\w*"),
        ("escalated", 1, r"escalat\w*"),
        ("misrouted", 1, r"mis-?rout\w*"),
        ("repeat", 1, r"repeat\w*"),
        ("duplicate", 1, r"duplicat\w*"),
    )
)
#: A side said of the things counted and not of the share: the "late" of
#: "three quarters of late requests stayed closed" (a word before a plural),
#: and the "reopens" of "most reopens came within a month".
_SAID_OF_THE_THINGS = re.compile(r"[\w-]+\s+(?:service\s+)?[\w-]+(?<!s)s\b", re.I)
_THE_THINGS_NEXT = re.compile(r"\s*(?:of\s+)?(?:(?:the|all|these|those|its|their)\s+)*[\w-]+(?<!s)s\b", re.I)
#: What a request is held to. In the plural after what was done to it, it is
#: still that ("breached SLAs", "missed targets") and not the things counted,
#: unless the two stand where the things are said and a verb follows them
#: ("most missed deadlines were in Parks").
_HELD_TO = r"slas|targets|deadlines|standards|commitments|goals|windows|thresholds|timelines|limits"
_DONE_TO_THEM = re.compile(rf"(?:breach\w*|miss(?:ed|es|ing)?|met|meets?|meeting|violat\w*)\s+(?:{_HELD_TO})$", re.I)
_THE_THINGS_DONE_TO = re.compile(
    rf"\s*(?:of\s+)?(?:(?:the|all|these|those|its|their)\s+)*[\w-]+\s+(?:{_HELD_TO})"
    r"(?=\s+(?:were|are|was|is|came|come|occurred|happened|fell|fall|belong\w*|involv\w*|had|have)\b)",
    re.I,
)
#: Words that turn a side into the other one, or to what is left of it.
_TURNED = re.compile(
    r"\b(?:not|no|non|never|without|none|neither|nor|cannot|fail\w*|lack\w*|rest|remainder|remaining|instead|rather|"
    r"except\w*|exclud\w*|avoid\w*|escap\w*|free|clear|beat|before|under|below|inside|short)\b|n['’]t\b",
    re.I,
)
#: Where the part of a sentence that a share is said in ends.
_CLAUSE_ENDS = re.compile(r"[,;:()—–]|\s-\s|\b(?:so|while|whereas|but|and|which|meaning|versus|vs|against|compared)\b", re.I)


#: Words by which a sentence that names no row is still about one of them
#: or about some of them: "the worst department", "in one city". What it
#: says of a side is then not held to all the rows together.
_POINTS_AT_A_ROW = re.compile(
    r"\b(?:some|certain|several|few|couple|worst|best|top|bottom|highest|lowest|leading|largest|smallest|biggest|"
    r"outliers?|exceptions?|another|others?|each|every|both|there|here|its|latter|former|elsewhere|where|whose|"
    r"single|particular|specific|individual|respective\w*)\b"
    r"|\b(?:one|two|three|four|five)\s+(?!in\b|out\b|of\b|thirds?\b|quarters?\b|fifths?\b|half\b)[a-z]",
    re.I,
)
#: The same of rows that are stretches of time: "last month", "in March".
_POINTS_AT_A_TIME = re.compile(
    r"\b(?:january|february|march|april|june|july|august|september|october|november|december|last|latest|"
    r"recent\w*|past|previous|earlier|during|since|weeks?|weekly|months?|monthly|quarters?|quarterly|years?|yearly|"
    r"spring|summer|autumn|winter|q[1-4]|(?:19|20)\d\d)\b",
    re.I,
)
#: How a column of such rows is named, and how one of them is written.
_TIME_LABEL = frozenset("date day week month quarter year period time season".split())
_A_TIME = re.compile(r"\s*(?:19|20)\d\d(?:\s*$|[-/ ]?(?:\d{1,2}|q[1-4]|w\d{1,2})\b)", re.I)
#: And words by which it is about all of them, whatever the rows are called.
_OVER_THEM_ALL = re.compile(
    r"\b(?:overall|altogether|combined|citywide|statewide|in total|in all|across|as a whole|taken together)\b", re.I
)


def _found(text: str, sides: tuple = _SIDES) -> set[tuple[str, int]]:
    return {(family, side) for family, side, said in sides if said.search(text)}


def _settled(found: set[tuple[str, int]]) -> set[tuple[str, int]]:
    # Both sides of one thing in a breath do not say which is meant.
    return {(family, side) for family, side in found if (family, -side) not in found}


def _sides(text: str) -> set[tuple[str, int]]:
    return _settled(_found(text))


def _said_of_a_share(said: set[tuple[str, int]]) -> set[tuple[str, int]]:
    # "Closed late" is late: what was on time or not is a closed request already.
    return said - {("closed", 1)} if any(family == "on time" for family, _ in said) else said


@dataclasses.dataclass(frozen=True)
class _SideTongue:
    """How one language other than English says which side of a share a sentence is about."""

    sides: tuple[tuple[str, int, re.Pattern], ...]
    turned: re.Pattern
    clause_ends: re.Pattern
    #: As :data:`_POINTS_AT_A_ROW` and :data:`_POINTS_AT_A_TIME`.
    points: re.Pattern
    times: re.Pattern
    #: What stands between a share and its side where the side is said of
    #: the share: "waren", "ont été", "se", or a verb that is the side
    #: ("überschritten"). None where nothing has to (Chinese).
    tells: re.Pattern | None = None
    #: What follows a side that is said of the things counted ("offene
    #: Anfragen", "已关闭的请求"), and what stands before one ("des demandes
    #: ouvertes").
    things_after: re.Pattern = re.compile(r"(?!)")
    things_before: re.Pattern = re.compile(r"(?!)")


def _side_tongue(
    sides: dict, turned: str, clause_ends: str, points: str, times: str, tells: str = "", spaced: bool = True, **things
):
    # Words stand apart in three of the languages; in Chinese nothing does.
    wrap = r"(?<![\w-])(?:{})(?![\w-])" if spaced else "(?:{})"
    return _SideTongue(
        tuple((family, side, re.compile(wrap.format(words), re.I)) for (family, side), words in sides.items()),
        re.compile(turned, re.I),
        re.compile(clause_ends, re.I),
        re.compile(points, re.I),
        re.compile(times, re.I),
        re.compile(tells, re.I) if tells else None,
        **things,
    )


_CLAUSE_MARKS = r"[,;:()—–]|\s-\s"
#: The same sides as :data:`_SIDES`, as an answer in German, French, Spanish
#: or Chinese says them. The columns keep their English names. A side is
#: read only where it is said of the share, after it: "drei Viertel der
#: Anfragen waren verspätet". Anything else leaves both sides, as before.
_SIDE_TONGUES: dict[str, _SideTongue] = {
    "de": _side_tongue(
        {
            ("on time", -1): r"verspätet\w*|zu\s+spät|überfällig\w*|überschr[ei]\w*|verletz\w*|verfehl\w*|versäum\w*|unpünktlich\w*",
            ("on time", 1): (
                r"pünktlich\w*|rechtzeitig\w*|fristgerecht\w*|termingerecht\w*|eingehalten|erfüll\w*|"
                r"innerhalb\s+(?:der\s+|des\s+|ihrer\s+|seiner\s+)?(?:sla\w*|frist\w*|ziel\w*|vorgabe\w*)"
            ),
            ("closed", -1): r"offen(?:e[nrsm]?)?|ungelöst\w*|unerledigt\w*|ausstehend\w*|unbearbeitet\w*",
            ("closed", 1): r"geschlossen\w*|abgeschlossen\w*|gelöst\w*|erledigt\w*|behoben\w*",
            ("right", -1): r"falsch\w*|fehlerhaft\w*|inkorrekt\w*",
            ("right", 1): r"richtig\w*|korrekt\w*",
            ("reopened", 1): r"wieder\s?geöffnet\w*|wiedereröffnet\w*|erneut\s+geöffnet\w*",
            ("escalated", 1): r"eskaliert\w*",
            ("misrouted", 1): r"fehlgeleitet\w*",
            ("duplicate", 1): r"duplikate?n?|dubletten?",
        },
        turned=(
            r"\b(?:nicht|nie|niemals|kein\w*|ohne|weder|rest|restlich\w*|übrig\w*|stattdessen|außer|vermied\w*|"
            r"vermeid\w*|vor|unter|unterhalb)\b"
        ),
        clause_ends=_CLAUSE_MARKS + r"|\b(?:und|aber|während|wohingegen|sodass|also|gegenüber|verglichen|sondern|jedoch|wobei)\b",
        points=(
            r"\b(?:(?:in|bei|für)\s+eine[rm]|eine[rs]?\s+der|einige[nrms]?|manche[nrms]?|mehrere[nr]?|schlechtest\w*|"
            r"best\w*|höchst\w*|niedrigst\w*|größt\w*|kleinst\w*|schlimmst\w*|dort|hier|jeweils|jede[rmns]?|"
            r"beide[nr]?|andere[nrms]?|dessen|deren|ausreißer\w*|ausnahme\w*)\b"
        ),
        times=r"\b(?:letzt\w*|zuletzt|seit|woche\w*|monat\w*|quartal\w*|jahr\w*|(?:19|20)\d\d)\b",
        tells=(
            r"\b(?:ist|sind|war|waren|wurde|wurden|wird|werden|hat|haben|hatte|hatten|bleibt|bleiben|blieb|blieben)\b"
            r"|(?=\b(?:überschr|verletz|verfehl|versäum|erfüll)\w+)"
        ),
        # An adjective with its ending, before a noun: "offene Anfragen".
        things_after=re.compile(r"(?<=[enrsm])\s+[A-ZÄÖÜ]"),
    ),
    "fr": _side_tongue(
        {
            ("on time", -1): r"en\s+retard|retard\w*|tardi\w*|dépass\w*|manqu\w*|hors\s+délais?|enfrei\w*|viol\w*|échu\w*",
            ("on time", 1): r"à\s+temps|dans\s+les?\s+délais?|à\s+l['’]heure|ponctuel\w*|respect\w*|conform\w*",
            ("closed", -1): r"ouvert\w*|en\s+attente|en\s+cours|en\s+suspens",
            ("closed", 1): r"fermé\w*|clôtur\w*|résolu\w*|traité\w*|terminé\w*",
            ("right", -1): r"incorrect\w*|erroné\w*",
            ("right", 1): r"correct\w*",
            ("reopened", 1): r"rouvert\w*|réouvert\w*",
            ("escalated", 1): r"escalad\w*",
            ("misrouted", 1): r"mal\s+(?:achemin|orient|aiguill)\w*",
            ("duplicate", 1): r"doublons?",
        },
        turned=(
            r"\b(?:ne|pas|non|jamais|sans|aucun\w*|ni|plutôt|sauf|hormis|avant|sous|évit\w*|échapp\w*|restant\w*)\b"
            r"|\bn['’]|\b(?:le|du|au)\s+reste\b"
        ),
        clause_ends=_CLAUSE_MARKS + r"|\b(?:et|mais|tandis|alors|donc|contre|comparé\w*|car|soit)\b",
        points=(
            r"\b(?:(?:dans|pour|chez)\s+une?|l['’]une?\s+des|certain\w*|quelques|plusieurs|pire\w*|meilleur\w*|"
            r"plus\s+(?:élevé|haut|bas|faible|grand|petit)\w*|chaque|chacun\w*|autres?|là|où|dont|exception\w*)\b"
        ),
        times=(
            r"\b(?:derni[eè]r\w*|récen\w*|depuis|pendant|semaine\w*|mois|trimestre\w*|année\w*|ans?|(?:19|20)\d\d)\b"
        ),
        tells=(
            r"\b(?:est|sont|était|étaient|été|fut|furent|sera|seront|restent|restaient|demeurent|a|ont|avait|avaient)\b"
            r"|(?=\b(?:dépass|respect|manqu|enfrei|viol)\w+)"
        ),
        # An adjective after the noun it is said of: "ont des demandes ouvertes".
        things_before=re.compile(
            r"(?:\b(?:des|les|ces|ses|leurs|aux|plusieurs|quelques|de)\s+|\bd['’]|\d\s*)[\w'’-]+[sx]\s+$", re.I
        ),
    ),
    "es": _side_tongue(
        {
            ("on time", -1): (
                r"(?<!la\s)(?<!esta\s)tarde|con\s+retraso|retras\w*|atrasad\w*|vencid\w*|venci(?:ó|eron)|incumpl\w*|"
                r"fuera\s+del?\s+plazo|super(?:ó|aron|an|a)\s+el\s+plazo|exced\w*|demorad\w*"
            ),
            ("on time", 1): r"a\s+tiempo|puntual\w*|dentro\s+del?\s+(?:plazo|sla\w*|objetivo)|cumpl\w*|en\s+plazo",
            ("closed", -1): r"abiert\w*|pendientes?|en\s+curso",
            ("closed", 1): r"cerrad\w*|cerr(?:ó|aron)|resuelt\w*|resolvi\w*|completad\w*|finalizad\w*",
            ("right", -1): r"incorrect\w*|erróne\w*|equivocad\w*",
            ("right", 1): r"correct\w*|acertad\w*",
            ("reopened", 1): r"reabiert\w*|reabri\w*",
            ("escalated", 1): r"escalad\w*|escal(?:ó|aron)",
            ("misrouted", 1): r"mal\s+(?:dirigid|enrutad|asignad|derivad)\w*",
            ("duplicate", 1): r"duplicad[oa]s?",
        },
        turned=r"\b(?:no|nunca|sin|ningun\w*|ni|tampoco|resto|restante\w*|demás|excepto|salvo|antes|bajo|evit\w*)\b",
        clause_ends=_CLAUSE_MARKS + r"|\b(?:y|e|pero|mientras|aunque|así|frente|comparad\w*|sino)\b",
        points=(
            r"\b(?:(?:en|para)\s+un[ao]?|un[ao]\s+de\s+l[ao]s|algun\w*|ciert\w*|vari[ao]s|peor\w*|mejor\w*|"
            r"más\s+(?:alt|baj|grande|pequeñ)\w*|cada|otr[ao]s?|allí|ahí|donde|cuy[ao]s?|excepci\w*)\b"
        ),
        times=r"\b(?:últim\w*|recient\w*|desde|durante|semana\w*|mes(?:es)?|trimestre\w*|años?|(?:19|20)\d\d)\b",
        tells=(
            r"\b(?:es|son|era|eran|fue|fueron|está|están|estaba|estaban|estuvo|estuvieron|sido|se|sigue|siguen|"
            r"queda|quedan|quedó|quedaron|ha|han|había|habían)\b"
            r"|(?=\b(?:incumpl|cumpl|super|venci|exced|lleg)\w+)"
        ),
        things_before=re.compile(
            r"(?:\b(?:las|los|unas|unos|sus|estas|estos|esas|esos|varias|varios|algunas|algunos|muchas|muchos|de)\s+"
            r"|\d\s*)[\wáéíóúñü-]+s\s+$",
            re.I,
        ),
    ),
    "zh": _side_tongue(
        {
            ("on time", -1): r"逾期|超时|超期|延误|违反|违约|超出了?(?:SLA|时限|期限|目标)",
            ("on time", 1): r"按时|准时|及时|如期|按期|达标|符合(?:SLA|时限|期限|目标|标准)|(?:SLA|时限|期限|目标)(?:之|以)?内",
            ("closed", -1): r"待处理|处理中|待办|积压",
            ("closed", 1): r"关闭|解决|完成|结案|办结",
            ("right", -1): r"错误|误分类|分错|误判",
            ("right", 1): r"正确|准确",
            ("reopened", 1): r"重新打开|重开|再次打开|重新开启",
            ("escalated", 1): r"升级",
            ("misrouted", 1): r"错派|误派|派错",
            ("duplicate", 1): r"重复",
        },
        turned=r"不|未|没|非|无|其余|剩余|剩下|余下|以外|除了|避免|之前|低于",
        clause_ends=r"[,;:()—–，；：（）、]|而|但|所以|因此|其中|相比|同时",
        points=r"某|有的|有些|个别|部分|最高|最低|最差|最好|最大|最小|排名|每个|各|该|那里|这里|例外|其他",
        times=r"最近|上个?[周月]|去年|今年|本[周月]|季度|月份|(?:19|20)\d\d",
        spaced=False,
        things_after=re.compile(r"的|(?:服务)?(?:请求|工单|案件|投诉|事项|问题|个案|报修|诉求|记录)"),
    ),
}


def _side_said(sentence: str, span: tuple[int, int], tongue: str = "") -> set[tuple[str, int]]:
    """
    Which side of a share the words around ``span`` say it is of: late, of
    "most closed requests breached SLA". None where they deny it ("did not
    breach"). In another language (``tongue``) only what follows the share
    and its verb is read.
    """
    words = _SIDE_TONGUES.get(tongue)
    clause_ends, turned = (words.clause_ends, words.turned) if words else (_CLAUSE_ENDS, _TURNED)
    start = max((ends.end() for ends in clause_ends.finditer(sentence, 0, span[0])), default=0)
    ends = clause_ends.search(sentence, span[1])
    before, after = sentence[start : span[0]], sentence[span[1] : ends.start() if ends else len(sentence)]
    if turned.search(before) or turned.search(after):
        return set()
    if words is None:
        things = _THE_THINGS_DONE_TO.match(after) or _THE_THINGS_NEXT.match(after)
        after = after[things.end() if things else 0 :]
        return _said_of_a_share(
            _sides(_SAID_OF_THE_THINGS.sub(lambda pair: pair[0] if _DONE_TO_THEM.match(pair[0]) else " ", f"{before} {after}"))
        )
    told = words.tells.search(after) if words.tells else None
    if words.tells and not told:
        return set()
    after = after[told.start() if told else 0 :]
    found = {
        (family, side)
        for family, side, said in words.sides
        if any(
            not words.things_after.match(after, match.end()) and not words.things_before.search(after, 0, match.start())
            for match in said.finditer(after)
        )
    }
    return _said_of_a_share(_settled(found))


class _Turned(Exception):
    """An expression counts the other side of what its words say, or may."""


#: The dialect the warehouse's queries are written in.
_SQL_DIALECT = "snowflake"
#: The functions that leave what an expression counts as it is.
_COUNTS = (exp.Sum, exp.Count, exp.CountIf, exp.Avg, exp.If, exp.Case, exp.Coalesce, exp.Nullif, exp.Round, exp.Cast)
#: What turns it into the other side, and what says nothing of a side: a
#: comparison of sizes ("closed_at > due_at"), a query inside the query.
_TURNS = (exp.Not, exp.NEQ, exp.Is, exp.Sub, exp.Neg)
_NOT_READ = (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between, exp.Subquery, exp.Select)
_SAYS_NO = frozenset(("0", "n", "no", "false", "f"))


def _says_no(node: T.Any) -> bool:
    if isinstance(node, exp.Boolean):
        return not node.this
    return isinstance(node, exp.Literal) and str(node.this).strip().lower() in _SAYS_NO


def _is_number(node: T.Any, zero: bool) -> bool:
    if not isinstance(node, exp.Literal) or node.is_string:
        return False
    number = as_number(str(node.this))
    return number is not None and (number == 0) == zero


def _counted(node: T.Any, defined: dict[str, list], seen: frozenset = frozenset()) -> set[tuple[str, int]]:
    """
    The sides the flags and the statuses of an expression say, as
    :func:`_found` reads them: late, of ``COUNT_IF(is_late)`` and of
    ``AVG(IFF(status = 'breached', 1, 0))``. Of a division the part's, and
    not the whole's. A name the query itself defines is followed to what
    defines it.

    :raises _Turned: Where it counts what is not so ("NOT late", "1 - …",
        "<> 'closed'", "THEN 0").
    """
    if node is None or isinstance(node, _NOT_READ):
        return set()
    if isinstance(node, exp.Not) and isinstance(node.this, exp.Is) and isinstance(node.this.expression, exp.Null):
        # "breach_id IS NOT NULL": there is one.
        return _counted(node.this.this, defined, seen)
    if isinstance(node, _TURNS):
        raise _Turned
    if isinstance(node, exp.Column):
        name = node.name.lower()
        found = _found(_spoken(name))
        if found or name in seen:
            return found
        readings = [
            _counted(definition, defined, seen | {name})
            for definition in defined.get(name, ())
            if not (isinstance(definition, exp.Column) and definition.name.lower() == name)
        ]
        if any(reading != readings[0] for reading in readings):
            raise _Turned
        return readings[0] if readings else set()
    if isinstance(node, exp.Literal):
        return _found(_spoken(node.this)) if node.is_string else set()
    if isinstance(node, exp.Div):
        return _counted(node.this, defined, seen) - _counted(node.expression, defined, seen)
    if isinstance(node, exp.If):
        yes, no = node.args.get("true"), node.args.get("false")
        if _is_number(yes, zero=True) and isinstance(no, exp.Div):
            # DIV0, as it is parsed: nothing where the whole is nothing.
            return _counted(no, defined, seen)
        if _is_number(yes, zero=True) or _is_number(no, zero=False):
            raise _Turned
    if isinstance(node, exp.Case) and _is_number(node.args.get("default"), zero=False):
        raise _Turned
    if isinstance(node, exp.EQ) and (_says_no(node.this) or _says_no(node.expression)):
        raise _Turned
    if isinstance(node, exp.Window):
        return _counted(node.this, defined, seen)
    if isinstance(node, exp.Func) and not isinstance(node, _COUNTS):
        return set()
    return set().union(*(_counted(part, defined, seen) for part in node.iter_expressions()))


def _defined_sides(sql: str) -> dict[str, set[tuple[str, int]]]:
    """
    Which side each column a query returns is of, by the expression that
    defines it: ``COUNT_IF(is_late) / COUNT(*) AS pct`` is late whatever it
    is called. Nothing for a query that cannot be read, or one that puts
    several queries together, where a column is not one expression.
    """
    try:
        tree = sqlglot.parse_one(sql, read=_SQL_DIALECT)
        if tree is None or tree.find(exp.SetOperation):
            return {}
        defined: dict[str, list] = {}
        for alias in tree.find_all(exp.Alias):
            defined.setdefault(alias.alias.lower(), []).append(alias.this)
        sides = {}
        for name in defined:
            try:
                sides[name] = _settled(_counted(exp.column(name), defined))
            except _Turned:
                continue
        return {name: said for name, said in sides.items() if said}
    except Exception:  # A query this cannot read says nothing, and the check goes on as before.
        return {}


def _singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    return word[:-1] if word.endswith("s") and not word.endswith("ss") and len(word) > 3 else word


def _name_words(name: T.Any) -> set[str]:
    return {_singular(word) for word in re.findall(r"[^\W\d_]+", str(name).lower())}


def _spoken(text: T.Any) -> str:
    """A label or a sentence as it is compared: "austin_tx" is named by "Austin TX", and by "**austin-tx**"."""
    return " ".join(re.sub(r"[_\-–—/*`]+", " ", str(text).lower()).split())


class _Shape:
    """One :class:`Table`, read once for what :class:`_Results` asks of it."""

    def __init__(self, table: Table):
        rows = [list(row) for row in table.rows]
        self.row_count = len(rows) if table.row_count is None else int(table.row_count)
        self.names_known = bool(table.columns)
        names = [str(name) for name in table.columns]
        width = max([len(names), *(len(row) for row in rows)], default=0)
        names += [""] * (width - len(names))
        measured = [{j: n for j, n in enumerate(map(_measure, row)) if n is not None} for row in rows]
        #: Each row's positive numbers by column: a share is of something.
        self.numbers = [{j: n for j, n in cells.items() if n > 0} for cells in measured[:_TABLE_ROWS]]
        #: The same without the cells whose whole numbers are counts.
        self._typed = [
            {j for j, n in cells.items() if not isinstance(row[j], int)} for row, cells in zip(rows, self.numbers)
        ]
        number_columns = {j for cells in measured for j in cells}
        label_columns = {j for row in rows[:_TABLE_ROWS] for j, cell in enumerate(row) if isinstance(cell, str)}
        label_columns -= number_columns
        self.share_columns = {j for j in number_columns if _name_words(names[j]) & _SHARE_COLUMN}
        self.ratio_columns = {j for j in number_columns if _name_words(names[j]) & _RATIO_COLUMN}
        #: Which side of what each column is, where its name says ("sla_breach_rate": late).
        self.sides = {j: sides for j in number_columns for sides in [_sides(_spoken(names[j]))] if sides}
        # Where the name says none ("pct", "share", "n"), what defines the column may.
        unnamed = number_columns - self.sides.keys()
        if unnamed and table.sql:
            defined = _defined_sides(table.sql)
            self.sides.update((j, defined[name]) for j in unnamed for name in [names[j].strip('"').lower()] if name in defined)
        #: Whether every row of the result is here to be looked at.
        self.complete = self.row_count <= len(rows) <= _TABLE_ROWS
        self._measured = measured[:_TABLE_ROWS]
        #: The columns that count things, and the ones that are a rate on
        #: each row: named for one, or a fraction wherever there is a value.
        self._counts = {
            j
            for j in number_columns - self.share_columns
            if all(isinstance(row[j], int) for row, cells in zip(rows, measured) if j in cells)
        }
        self.rate_columns = self.share_columns | {
            j for j in number_columns - self._counts if all(0 <= cells.get(j, 0) <= 1 for cells in measured)
        }
        #: The wholes a count of one side has beside it on every row: the
        #: closed requests beside the breached ones.
        self.beside = {
            j: wholes
            for j in self._counts & self.sides.keys()
            for wholes in [
                [
                    of
                    for of in self._counts - {j}
                    if not self.sides.get(of, set()) & self.sides[j]
                    and all(cells.get(of, 0) >= cells.get(j, 0) for cells in measured)
                    and any(cells.get(of, 0) > cells.get(j, 0) for cells in measured)
                ]
            ]
            if wholes
        }
        #: What the rows are, by the last word of a label's column ("city",
        #: the "bucket" of "reopen_bucket"), and what is counted in them
        #: ("request", the "reopen" of "reopens").
        self.label_words = {
            _singular(words[-1]) for j in label_columns for words in [re.findall(r"[^\W\d_]+", names[j].lower())] if words
        } - _NOT_A_THING
        self.measure_words = set().union(*(_name_words(names[j]) for j in number_columns)) - _NOT_A_THING - self.label_words
        labels = [
            [_spoken(cell) if isinstance(cell, str) else None for j, cell in enumerate(row) if j in label_columns]
            for row in rows[:_TABLE_ROWS]
        ]
        self._labels = [[label for label in row if label] for row in labels]
        self._row_labels = labels
        #: Whether the rows are stretches of time: months, weeks, years.
        self.timed = bool(self.label_words & _TIME_LABEL) or any(
            _A_TIME.match(cell)
            for row in rows[:_TABLE_ROWS]
            for j, cell in enumerate(row)
            if j in label_columns and isinstance(cell, str)
        )
        #: The words of the rows' labels: "pothole" points at the row of
        #: "pothole repair" without naming it.
        self.label_parts = (
            {_singular(word) for row in self._labels for label in row for word in re.findall(r"[^\W\d_]{4,}", label)}
            - self.measure_words
            - self.label_words
            - _NOT_A_THING
        )
        self._patterns: list[tuple[int, re.Pattern]] | None = None
        #: What a cell of a column may be a share of: the column's total, or
        #: the one row that is the total of the others (a rollup, an "all" row).
        self.wholes: dict[int, float] = {}
        #: Which row that is, where it is one.
        self.whole_rows: dict[int, int] = {}
        #: The columns that share a whole out among the rows: each group's
        #: part of the total, which add up to all of it.
        self.shared_out: set[int] = set()
        #: The largest of a column's groups, that row left out.
        self.peaks: dict[int, float] = {}
        #: The largest value of a column, whatever its row is.
        self.tops: dict[int, float] = {}
        #: The totals down a column's first rows: "the top three account for half".
        self.running: dict[int, list[float]] = {}
        for j in number_columns:
            column = [(i, cells[j]) for i, cells in enumerate(measured) if cells.get(j, 0) > 0]
            if len(column) < 2:
                continue
            total = sum(n for _, n in column)
            top_row, top = max(column, key=lambda cell: cell[1])
            is_whole = (len(column) >= 3 and abs(2 * top - total) <= 1e-6 * top) or self._whole_row(labels, top_row)
            groups = [n for i, n in column if not (is_whole and i == top_row)]
            self.wholes[j] = top if is_whole else total
            if is_whole:
                self.whole_rows[j] = top_row
            by_name = _name_words(names[j]) & {"share", "proportion", "fraction"}
            if by_name or any(abs(total - all_of_it) <= 0.02 * all_of_it for all_of_it in (1.0, 100.0)):
                self.shared_out.add(j)
            self.peaks[j] = max(groups)
            self.tops[j] = top
            self.running[j] = list(itertools.accumulate(groups[:10]))[1:-1 if len(groups) <= 10 else None]

    @staticmethod
    def _whole_row(labels: list[list[str | None]], i: int) -> bool:
        if i >= len(labels) or not labels[i]:
            return False
        # A rollup's row has no label where the others have one.
        return any(label is None or label in _WHOLE_LABEL for label in labels[i])

    def named_in(self, sentence: str) -> list[int]:
        """The rows a sentence names, by a label of theirs: "Austin" names the row of "austin_tx"."""
        if self._patterns is None:
            self._patterns = []
            for i, labels in enumerate(self._labels):
                for label in labels:
                    said = [label]
                    # A state or a country code after the name is seldom said.
                    head, _, tail = label.rpartition(" ")
                    if head and len(tail) <= 2:
                        said.append(head)
                    for form in said:
                        if not 3 <= len(form) <= 60 or not any(c.isalpha() for c in form):
                            continue
                        if form.isascii():
                            plural = rf"{re.escape(form[:-1])}(?:y|ies)" if form.endswith("y") else rf"{re.escape(form)}(?:e?s)?"
                            self._patterns.append((i, re.compile(rf"(?<![a-z0-9]){plural}(?![a-z0-9])")))
                        else:
                            self._patterns.append((i, re.compile(re.escape(form))))
        return sorted({i for i, pattern in self._patterns if pattern.search(sentence)})

    def cells(self, rows: T.Iterable[int]) -> T.Iterator[tuple[int, int, float]]:
        for i in rows:
            for j, n in self.numbers[i].items():
                yield i, j, n

    def bears_out(self, said: set, j: int, of: int | None = None) -> tuple[bool, bool]:
        """
        Whether a share that column ``j`` is the part of (of column ``of``,
        where it is of a column) may be what a sentence that says the side
        ``said`` is about, and whether what is left of that share may be.
        Both where it says none. Else a column named for that side is held
        to the share itself, one named for the other side to what is left
        of it, and no other column is what the sentence is about.
        """
        if not said:
            return True, True
        sides = self.sides.get(j, set()) - self.sides.get(of, set())
        return bool(sides & said), any((family, -side) in said for family, side in sides)

    def is_about(self, said: set, rates: bool = False) -> bool:
        """
        Whether a column here is of a side in ``said`` or of its other side.
        With ``rates``, one that is a rate, or a count with its whole
        beside it: what a share of that side is, row by row.
        """
        return any(
            (family, side) in said or (family, -side) in said
            for j, sides in self.sides.items()
            if not rates or (j in self.rate_columns and j not in self.shared_out) or j in self.beside
            for family, side in sides
        )

    def overall(self, j: int) -> list[tuple[float, ...]]:
        """
        What the rate in column ``j`` may be over all the rows together.
        Each entry is one way to read it, and a share has to be borne out by
        every value of a way: the rollup's rate, where a row is one; else
        the lowest rate with the highest, between which it lies whatever
        the rows weigh, the plain mean of the rates, and the rates weighted
        by each count beside them that may be what they are rates of.
        """
        cells = {i: row[j] for i, row in enumerate(self._measured) if j in row}
        if j not in self.rate_columns or j in self.shared_out or len(cells) < 2 or min(cells.values()) < 0:
            return []
        scale = next((scale for scale in (1.0, 100.0) if max(cells.values()) <= scale), None)
        if scale is None:
            return []
        rates = {i: n / scale for i, n in cells.items()}
        rollups = [i for i in rates if self._whole_row(self._row_labels, i)]
        if rollups:
            return [(rates[rollups[0]],)]
        ways = [(min(rates.values()), max(rates.values())), (sum(rates.values()) / len(rates),)]
        for of in self._counts - {j}:
            weights = [self._measured[i].get(of, -1) for i in rates]
            if self.sides.get(of, set()) & self.sides.get(j, set()) or min(weights) < 0 or not sum(weights):
                continue
            ways.append((sum(rate * weight for rate, weight in zip(rates.values(), weights)) / sum(weights),))
        return ways

    def totals(self) -> dict[int, float]:
        """Each count over all the rows: its column's total, or the rollup's."""
        return {j: whole for j, whole in self.wholes.items() if j in self._counts}

    def is_share(self, i: int, j: int) -> bool:
        """Whether a whole number there may be a percentage: a count of 47 is not "nearly half"."""
        return not self.names_known or j in self.share_columns or j in self._typed[i]

    def is_ratio(self, i: int, j: int) -> bool:
        """Whether a whole number there may be a ratio: 2.0 from a division is "double", a count of 2 is not."""
        return j in self.ratio_columns or j in self._typed[i]


class _Results:
    """
    What a share or a multiple said in words may be said of, given the
    results as tables. With the values in one pool, some pair of them is in
    nearly any ratio: of three plants that made 987, 800 and 1,900, "north
    made half of all widgets" was borne out by 987 against 1,900, and "half
    of the plants" by two rows of four whatever was said. Here the sentence
    decides where to look:

    - a row it names ("North", for the row of ``north``) narrows that result
      to the rows named;
    - a part of a whole ("half of", "a third", "most") is a returned share,
      two values of one row, a value against its column's total or its row's
      (the total being the row that is the sum of the others, where there is
      one), the named rows together against it, or the first rows together
      where none is named. Not two values of two rows that nothing relates;
    - what is left of a share ("94.7% are not open") counts within a row,
      of a returned rate, and of a column's total only where no row is
      named: "north made more than half" is not borne out by north's small
      share of the total;
    - a sentence that says a side a column is named for is held to that
      column: "most breached SLA" of an ``sla_breach_rate`` of 0.25 is not
      borne out by the 0.75 that did not, nor by another column of the row,
      and "most met SLA" is borne out by what is left of that rate and not
      by the rate ("most did not breach" says no side: both, as before).
      The side of a column whose name says none ("pct") is read from what
      defines it in the query;
    - a sentence that says a side and names no row, of a result with a rate
      for each of several rows, is held to all of them together: the rate
      over them, and not the one row that happens to fit. Unless it points
      at a row some other way ("the worst department"; "last month" where
      the rows are months), or the sentence before named one ("Dallas is
      the outlier. Most of its requests breached SLA."), which it is then
      held to;
    - one value against another ("twice as many", "halved", "half of
      north's") is two values of one row or of one column, between the
      named rows when several are named and from a named row to any other
      when one is;
    - a share of the rows ("half of the districts") counts unless the words
      after it are what a column counts ("half of all requests"), or rows
      are named and what follows is not what the rows are;
    - "most" is also said of the largest group among several, and is taken
      so where a named row is its column's largest, or no row is named.

    Values with no shape (an earlier turn's, the user's) stand against
    everything, as before.
    """

    def __init__(
        self,
        tables: T.Sequence[Table],
        cells: T.Iterable[float],
        theirs: T.Iterable[float],
        told: T.Iterable[float],
    ):
        self._shapes = [_Shape(table) for table in tables]
        # By what the flat list reads as a number, so that a label that
        # looks like one ("78701") is not a value with no row either.
        shaped = {n for table in tables for row in table.rows for n in map(as_number, row) if n is not None}

        def some(values: T.Iterable[float], limit: int) -> list[float]:
            return [v for v in dict.fromkeys(values) if v > 0][:limit]

        #: Returned by an earlier turn, or said by the user: no row, no column.
        self._loose = some([*(v for v in cells if v not in shaped), *theirs], _DERIVATION_VALUES)
        self._told = list(told)

    def bear_out(self, claim: _Claim, sentence: str, before: str = "") -> bool:
        """
        Whether something returned makes ``claim`` true, where ``sentence``
        says to look. ``before`` is the sentence ahead of it, for the row
        an "its" may mean.
        """
        low, high = claim.range()
        low, high = low - 1e-9, high + 1e-9
        named = [shape.named_in(_spoken(sentence)) for shape in self._shapes]
        picked = [rows or range(len(shape.numbers)) for shape, rows in zip(self._shapes, named)]
        said = _side_said(sentence, claim.span, claim.tongue) if claim.kind == "share" else set()
        if not any(shape.is_about(said) for shape in self._shapes):
            # No column is named for that side: nothing says where to look.
            said = set()
        # The results a side is said of with no row named: held to all the
        # rows together, and to the rows the sentence before named.
        together = {
            t: shape.named_in(_spoken(before))
            for t, shape in enumerate(self._shapes)
            if said and not named[t] and self._is_about_them_all(shape, claim, sentence, said)
        }
        if claim.plurality and self._largest(named, said):
            return True
        if self._returned(claim, picked, low, high, said, together):
            return True
        if not claim.of_whole:
            return any(low <= ratio <= high for ratio in self._against_each_other(named, picked))
        if any(low <= share <= high for share in self._parts(named, picked, said, together)):
            return True
        return self._of_the_rows(sentence[claim.span[1]:], named, low, high, said)

    @staticmethod
    def _is_about_them_all(shape: _Shape, claim: _Claim, sentence: str, said: set) -> bool:
        """
        Whether a sentence that says a side and names no row of a result is
        about all its rows together: there is a rate of that side for each
        of several rows, every row is here, and nothing in the sentence
        points at one of them.
        """
        if len(shape.numbers) < 2 or not shape.complete or not shape.is_about(said, rates=True):
            return False
        around = f"{sentence[: claim.span[0]]} {sentence[claim.span[1] :]}"
        words = _SIDE_TONGUES.get(claim.tongue)
        points, times = (words.points, words.times) if words else (_POINTS_AT_A_ROW, _POINTS_AT_A_TIME)
        if points.search(around) or (shape.timed and times.search(around)):
            return False
        mentioned = {_singular(word) for word in re.findall(r"[^\W\d_]+", around.lower())}
        if mentioned & shape.label_parts:
            return False
        return not mentioned & shape.label_words or bool(_OVER_THEM_ALL.search(around))

    def _returned(self, claim: _Claim, picked: list, low: float, high: float, said: set, together: dict) -> bool:
        """A value that is the share (0.47, or 47) or the multiple (2.1) itself."""
        share = claim.kind == "share"
        for t, (shape, rows) in enumerate(zip(self._shapes, picked)):
            if t in together:
                rows = together[t]
                for j in shape.sides if share else ():
                    itself, left = shape.bears_out(said, j)
                    for rates in shape.overall(j):
                        if itself and all(low <= rate <= high for rate in rates):
                            return True
                        if left and all(low <= 1 - rate <= high for rate in rates):
                            return True
            for i, j, n in shape.cells(rows):
                part = n if 0 < n < 1 else n / 100.0 if 1 < n <= 100 and shape.is_share(i, j) else None
                itself, left = shape.bears_out(said, j)
                if itself and share and part is not None and low <= part <= high:
                    return True
                # "Most met the target" and "four in five were on time" of a
                # breach rate of 0.2: what is left of a rate, as "80%" is
                # one step of arithmetic on it. Never what is left of one
                # group's share of them all, which is the other groups.
                if left and share and part is not None and low <= 1 - part <= high and j not in shape.shared_out:
                    return True
                if not share and low <= n <= high and (not n.is_integer() or shape.is_ratio(i, j)):
                    return True
        # The 100 a query multiplies a rate by is no share of anything.
        for n in (*self._loose, *(n for n in self._told if n != 100)):
            if share and ((0 < n < 1 and low <= n <= high) or (1 < n <= 100 and low <= n / 100.0 <= high)):
                return True
            if not share and low <= n <= high and not float(n).is_integer():
                return True
        return False

    def _parts(self, named: list, picked: list, said: set, together: dict) -> T.Iterator[float]:
        """
        Every share of a whole the results hold, among the rows ``picked``,
        that may be of the side ``said``. Of a result in ``together``, the
        shares of its counts over all the rows, and of the rows given there.
        """
        across: list[tuple[int, float, bool, bool]] = []

        def of_another(shape: _Shape, j: int, n: float, of: int | None = None) -> tuple[bool, bool]:
            # Held to a column, a rate is the share already and no part of a count.
            return (False, False) if n < 1 and said else shape.bears_out(said, j, of)

        for t, (shape, rows) in enumerate(zip(self._shapes, picked)):
            is_named = bool(named[t]) or t in together
            if t in together:
                rows = together[t]
            itself = {j for j in shape.tops if shape.bears_out(said, j)[0]}
            for cells in (*(shape.numbers[i] for i in rows), *([shape.totals()] if t in together else [])):
                values = sorted((n, j) for j, n in cells.items())
                # Two values of one row: 1,400 late of 2,843, and the 1,443 that are not.
                for (a, j), (b, of) in itertools.combinations(values, 2):
                    part, left = of_another(shape, j, a, of)
                    if a != b and part:
                        yield a / b
                    if a != b and left:
                        yield 1 - a / b
                if len(values) >= 3:
                    yield from (n / sum(n for n, _ in values) for n, j in values if shape.bears_out(said, j)[0])
            for i, j, n in shape.cells(rows):
                whole = shape.wholes.get(j)
                part, left = shape.bears_out(said, j)
                if whole and n < whole:
                    if part:
                        yield n / whole
                    if left and not is_named:
                        yield 1 - n / whole
                if not part:
                    continue
                if is_named and shape.whole_rows.get(j) == i:
                    # The row named is the whole: "of the 1,000 in total, half are north's".
                    yield from (other / n for cells in shape.numbers for other in (cells.get(j, 0),) if 0 < other < n)
            if is_named and len(rows) > 1:
                # Two named rows, one column, the larger of them the largest
                # there is: "north's 500 of the 1,000 for all plants".
                for (i, j, a), (k, l, b) in itertools.combinations(shape.cells(rows), 2):
                    if i != k and j == l and j in itself and a != b and max(a, b) >= shape.tops.get(j, math.inf):
                        yield min(a, b) / max(a, b)
                # And the named rows together: "potholes and graffiti make up half".
                for j, whole in shape.wholes.items():
                    joined = sum(shape.numbers[i].get(j, 0) for i in rows if shape.whole_rows.get(j) != i)
                    if 0 < joined < whole and j in itself:
                        yield joined / whole
            if not is_named:
                for j, partials in shape.running.items():
                    if j in itself:
                        yield from (partial / shape.wholes[j] for partial in partials if partial < shape.wholes[j])
            # With a side said, a rate is no whole of another result's value either: 25 (%) is not 1 of 25.
            rates = shape.rate_columns - shape.shared_out if said else ()
            across += [(t, n, *of_another(shape, j, n)) for _, j, n in shape.cells(rows) if j not in rates][
                :_DERIVATION_VALUES
            ]
            across += [(t, whole, *of_another(shape, j, whole)) for j, whole in shape.wholes.items() if j not in rates]
        # Two results, an earlier turn's values, the user's own numbers:
        # nothing says which is a part of which, so any two may be.
        across += [(-1 - k, n, True, True) for k, n in enumerate(self._loose)]
        for one, other in itertools.combinations(across[: 2 * _DERIVATION_VALUES], 2):
            (t, a, part, left), (u, b, _, _) = sorted((one, other), key=lambda value: value[1])
            if t != u and a != b and part:
                yield a / b
            if t != u and a != b and left:
                yield 1 - a / b

    def _against_each_other(self, named: list, picked: list) -> T.Iterator[float]:
        """
        Every ratio of one value to another that a sentence may mean: two
        values of one row, or of one column. Of a named row's value to
        another's when rows are named, and between named rows when several
        are: "north made twice as many as south" is north's against south's.
        """
        several = sum(map(len, named)) > 1
        first: list[tuple[int, float]] = []
        for t, (shape, rows) in enumerate(zip(self._shapes, picked)):
            others = named[t] if several else range(len(shape.numbers))
            for i, j, a in itertools.islice(shape.cells(rows), _DERIVATION_VALUES):
                in_the_row = (b for l, b in shape.numbers[i].items() if l != j)
                in_the_column = (shape.numbers[k].get(j, 0) for k in others if k != i)
                yield from (ratio for b in (*in_the_row, *in_the_column) if b > 0 and a != b for ratio in (a / b, b / a))
            if named[t] or not any(named):
                first += [(t, a) for _, _, a in itertools.islice(shape.cells(rows), _DERIVATION_VALUES)]
        # Against another result's values, an earlier turn's, the user's:
        # nothing says which stands against which.
        second = [(t, b) for t, shape in enumerate(self._shapes) for _, _, b in shape.cells(range(len(shape.numbers)))]
        second = [*second[:_DERIVATION_VALUES], *((None, b) for b in self._loose)]
        if not any(named):
            first += [(-1 - k, a) for k, a in enumerate(self._loose)]
        for t, a in first:
            for u, b in second:
                if t != u and a != b:
                    yield a / b
                    yield b / a

    def _of_the_rows(self, after: str, named: list, low: float, high: float, said: set) -> bool:
        """Whether that share of some result's rows exists: "half of the districts" of ten rows."""
        words = {_singular(word) for word in re.findall(r"[^\W\d_]+", after.lower())[:5]}
        for shape in self._shapes:
            rows = shape.row_count
            if rows < 2:
                continue
            # A share said of a side a column is of is a share of what the
            # column counts, unless the words say it is of the rows.
            if not words & shape.label_words and (said or words & shape.measure_words or any(named)):
                continue
            if max(1, math.ceil(low * rows)) <= min(rows - 1, math.floor(high * rows)):
                return True
        return False

    def _largest(self, named: list, said: set) -> bool:
        """Whether "most" may mean the largest group: a named row that is its column's, or several rows and none named."""
        if not any(named):
            # "Most breached SLA" of a breach rate for each group is about the rate.
            rates = any(shape.is_about(said, rates=True) for shape in self._shapes)
            return not rates and any(len(shape.numbers) > 1 for shape in self._shapes)
        # Of counts, or of the parts of a whole: the group with the highest
        # rate is not where most of anything is.
        return any(
            n >= shape.peaks.get(j, math.inf)
            and (j in shape.shared_out or (n >= 1 and j not in shape.share_columns))
            and shape.bears_out(said, j)[0]
            for shape, rows in zip(self._shapes, named)
            for _, j, n in shape.cells(rows)
        )


def _borne_out(claim: _Claim, pool: T.Iterable[float], ratios: _Ratios, row_counts: T.Iterable[int] = ()) -> bool:
    """
    Whether something returned makes ``claim`` true: a value that is that
    share (0.47, or 47) or that multiple (2.1, never a whole number: any
    count is "more than double" something), two values in that ratio, or
    that share of a result's rows ("half of the districts" of ten rows).

    :param ratios: Of the values the claim may be about: see :class:`_Ratios`.
    :param row_counts: For a part of a whole only.
    """
    low, high = claim.range()
    low, high = low - 1e-9, high + 1e-9
    for value in pool:
        if claim.kind == "share":
            if (0 < value < 1 and low <= value <= high) or (1 < value <= 100 and low <= value / 100.0 <= high):
                return True
        elif low <= value <= high and not float(value).is_integer():
            return True
    if ratios.between(low, high):
        return True
    if claim.kind == "share":
        for rows in row_counts:
            if rows >= 2 and max(1, math.ceil(low * rows)) <= min(rows - 1, math.floor(high * rows)):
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
        text = _without_dates(text)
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
    row_counts: T.Iterable[int] = (),
    tables: T.Sequence[Table] | None = None,
) -> list[str]:
    """
    Numbers shown in ``answer`` that nothing accounts for, up to the rounding
    they are shown with.

    Skipped as never data: anything inside a ```sql block, dates and bare
    years ("May 2026"), small whole numbers (list sizes, day counts, ranks),
    and a question the agent asks back ("the last 30 days or the last 90?"),
    which offers a choice and states nothing.

    A number the answer writes out is read as one in digits is: "about three
    thousand" states 3,000, and has to be accounted for like "3,000". A
    number grouped the German or French way ("2.843", "2 843", "24,1 %") is
    read that way where that is the reading something accounts for.

    A share or a multiple said in words ("about half", "a third of", "twice
    as many", "one in four", "most", "die Hälfte", "两倍") is reported, as
    written, when no returned value is that share and no two of them stand
    in that relation: see :func:`_worded` and :class:`_Results`.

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
    :param row_counts: How many rows each result has, for the same numbers
        in ``tool_values``: no part of a share, but what "half of the
        districts" counts.
    :param tables: The same results with their shape, when the caller has
        it. A share said in words is then looked for where the sentence
        points (the row it names, that row's share of its column) and not
        among every pair of values: see :class:`_Results`. Left out, every
        returned value may stand against every other.
    """
    known = [n for n in (as_number(v) for v in tool_values) if n is not None]
    totals = list(totals)
    asked = set(_NUMBER.findall(question)) | set(_NUMBER.findall(handed))
    named = set(_NUMBER.findall(instructions))
    theirs = [*stated_numbers(question), *_grouped_values(question)]
    given = [*known, *totals, *theirs, *stated_numbers(handed), *stated]
    # What accounts for a number that is not written as a share.
    plain = [*given, *stated_numbers(instructions)]
    derivations = _Derivations(known, [*totals, *theirs])

    def accounted(shown: _Shown) -> bool:
        # As written, then at the size its suffix gives it: "150K" is
        # accounted for by 150 or by 150,000.
        readings = [(shown.value, 1.0)] + ([(shown.value * shown.scale, shown.scale)] if shown.scale != 1.0 else [])
        pool = given if shown.is_percent else plain
        return any(_supported(v, shown.decimals, shown.is_percent, pool, scale) for v, scale in readings) or any(
            derivations.holds(v, shown.decimals, shown.is_percent, scale) for v, scale in readings
        )

    text = _without_questions(_without_dates(_FENCED_SQL.sub(" ", answer)))
    text = _read_as_grouped(text, accounted)
    # What is still grouped with spaces was accounted for in neither reading,
    # and is reported whole: "2 900", not "900".
    spaced = [match for match in _CONTINENTAL.finditer(text) if match["spaced"]]
    out = []
    for shown in _shown(text):
        if shown.token in asked or (not shown.is_percent and shown.token in named):
            continue
        if shown.decimals == 0 and not shown.is_percent and abs(shown.value) <= 31:
            continue
        if _YEAR.fullmatch(shown.token):
            continue
        if not accounted(shown):
            whole = next((m.group(0) for m in spaced if m.start() < shown.start < m.end()), None)
            if (whole or shown.written) not in out:
                out.append(whole or shown.written)
    for value, is_percent, written in _spelled(text):
        if not is_percent and abs(value) <= 31:
            continue
        if _supported(value, 0, is_percent, given if is_percent else plain) or derivations.holds(value, 0, is_percent):
            continue
        written = " ".join(written.split())
        # "two or three hundred" is two numbers and one phrase.
        if written not in out:
            out.append(written)

    # A share or a multiple said in words. A row count is no part of one, but
    # the rows themselves may be what is counted ("half of the districts").
    row_counts = [int(n) for n in row_counts]
    cells = list(known)
    for n in row_counts:
        if n in cells:
            cells.remove(n)
    said = f"{question}\n{handed}"
    of_a_whole, of_each_other = _Ratios([*cells, *totals, *theirs]), _Ratios([*cells, *theirs])
    told = [*stated_numbers(handed), *stated]
    pool = [*cells, *totals, *theirs, *told]
    results = _Results(tables, cells, theirs, told) if tables is not None else None
    before = ""
    for sentence in _CLAIM_SENTENCE_END.split(text):
        # The sentence ahead of this one; never a row of a table the answer prints.
        ahead, before = before, sentence if sentence.strip() and not sentence.lstrip().startswith("|") else before
        for claim in _claims(sentence):
            if claim.said_in(said) or claim.written in out:
                continue
            if claim.quantifier and not cells:
                continue
            if results is not None:
                borne_out = results.bear_out(claim, sentence, ahead)
            elif claim.of_whole:
                borne_out = _borne_out(claim, pool, of_a_whole, row_counts)
            else:
                borne_out = _borne_out(claim, pool, of_each_other)
            if not borne_out:
                out.append(claim.written)
    return out


#: Words that say a value is not the value it is, by the side they put it on.
_UP = (
    r"more\s+than|upwards\s+of|in\s+excess\s+of|north\s+of|exceed(?:s|ed|ing)?|surpass(?:es|ed|ing)?|top(?:s|ped|ping)|"
    r"(?:just|well|slightly|far|a\s+little|a\s+bit)\s+(?:over|above)"
)
_DOWN = r"(?:fewer|less)\s+than|short\s+of|shy\s+of|(?:just|well|slightly|far|a\s+little|a\s+bit)\s+(?:under|below)"
_NEAR = r"nearly|almost|close\s+to|approaching"
#: These compare two values more often than they describe one: "higher than
#: the citywide 4.2 days" of a district whose own figure is in the table.
_UP_COMPARING = r"(?:greater|higher|larger|bigger)\s+than"
_DOWN_COMPARING = r"(?:lower|smaller)\s+than"
#: A bare "over" or "under" counts only after a word that has or is the
#: value: "has over 2,843", "a total of over 2,843". Elsewhere it is "across"
#: ("a gap of 20.4 points, over 285,788 closed requests").
_HAVING = (
    r"(?:is|are|was|were|be|been|has|have|had|with|at|to|of|by|saw|received|handled|logged|recorded|created|opened|"
    r"closed|filed|reached|totals?|totall?ed|counted|took|lasted|stands?|stood|remains?|remained)"
)
_NOT_THAT_VALUE = re.compile(
    r"(?<!\bno\s)(?<!\bnot\s)(?<!n't\s)(?<!n’t\s)(?:"
    rf"\b(?P<up>{_UP})|\b(?P<down>{_DOWN})|\b(?P<near>{_NEAR})"
    rf"|\b(?P<up_comparing>{_UP_COMPARING})|\b(?P<down_comparing>{_DOWN_COMPARING})"
    rf"|\b{_HAVING}\s+(?:(?P<up_bare>over|above)|(?P<down_bare>under|below))"
    r")\s+[$€£]?$",
    re.I,
)
#: A figure that names itself a setting: "more than the 45-day target",
#: "over 45 days, the limit". No column name has to say so.
_A_SETTING_AFTER = re.compile(
    r"[\s-]*(?:(?:business|calendar|working)[\s-]+)?(?:days?|hours?|hrs?|minutes?|mins?|weeks?|months?|%|percent)?[\s-]*"
    r"(?:[,(]\s*(?:(?:the|its|their|a|an|our)\s+)?|\s(?:is|are|was|as)\s+(?:the|its|their|a|an|our)\s+)?(?:[\w-]+\s+)?"
    r"(?:target|threshold|limit|goal|cut-?off|sla|deadline|cap|ceiling|floor|maximum|minimum|benchmark|standard|"
    r"allowance|window|requirement|commitment|objective)s?\b",
    re.I,
)
#: How such a phrase is reported, for telling it from a number: see :func:`is_misstated`.
_MISSTATED = re.compile(rf"(?:{_UP}|{_DOWN}|{_NEAR}|{_UP_COMPARING}|{_DOWN_COMPARING}|over|above|under|below)\s", re.I)


#: How a share or a multiple said in words ends when it is reported: no number does.
_WORDED_ITEM = re.compile(
    rf"(?:\bhalf|\bhalv(?:ed|ing)|\bfifty[\s-]fifty|\btwice|\b(?:doubl|tripl|trebl|quadrupl)(?:e|es|ed|ing)"
    rf"|\b(?:third|quarter|fifth|tenth)s?|fold|\btimes|(?:\d|\b(?:{_COUNT_WORD}))\s?[x×]"
    rf"|\bmost|\b(?:major|minor)ity"
    rf"|(?:\b(?:one|{_COUNT_WORD})|\d)\s+(?:in|out\s+of|(?:in|of|out\s+of)\s+every)\s+(?:{_COUNT_WORD}|\d{{1,2}}))$",
    re.I,
)


def is_worded(reported: str) -> bool:
    """
    Whether a reported item is a share or a multiple said in words ("more
    than half", "3x", "one in four", "plus du double", "一半以上"), and not a
    number.
    """
    if _WORDED_ITEM.search(reported):
        return True
    return any(
        match.end() == len(reported) or tongue.after.fullmatch(reported, match.end())
        for tongue in _TONGUES
        for pattern, _ in tongue.phrases
        for match in pattern.finditer(reported)
    )


def is_misstated(reported: str) -> bool:
    """Whether a reported item is a returned value put as more or less than it is, and not a number from nowhere."""
    return bool(_MISSTATED.match(reported)) and any(c.isdigit() for c in reported) and not is_worded(reported)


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


def _bears_out(side: str, value: float, other: float) -> bool:
    """Whether ``other`` is a value that "more than ``value``" (up), "less than" (down) or "nearly" (near) may be said of."""
    if side == "up":
        return other > value
    if side == "down":
        return other < value
    return other != value and abs(other - value) <= 0.2 * abs(value)


def misstated_values(
    answer: str,
    tool_values: T.Iterable[T.Any],
    question: str = "",
    handed: str = "",
    parameters: T.Iterable[T.Any] = (),
    cells: T.Iterable[T.Any] = (),
) -> list[str]:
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
      than 500 requests" of ``HAVING COUNT(*) > 500``). So is one a query
      returned as a parameter (``parameters``): "open more than 45 days" of
      a tenant's target of 45, and one the sentence itself calls a setting
      ("more than the 45-day target"). A length of time is otherwise a value
      like any other: "a median of more than 45.2 days" of a returned 45.2;
    - another figure of the same kind in the sentence that is on the side the
      words say ("3,100, more than 2,843 in the south") makes it a
      comparison, which is left alone. One that is not ("more than 2,843
      requests, 150 of them open") does not;
    - "higher than" and "lower than" compare more often than they describe.
      They are reported only when nothing bears the comparison out: no
      figure in this sentence or the one before, and no returned value at
      all on that side of it ("higher than 2,843" of the largest value there
      is).

    :param parameters: Values a query returned that are settings and not
        measurements (a target, a threshold), by the name of their column.
    :param cells: The values in the results' rows, without the row counts
        ``tool_values`` may carry: what "higher than" may be comparing with.
        Left out, ``tool_values`` are used.
    :return: Each phrase as written, qualifier first ("more than 2,843").
    """
    known = [n for n in (as_number(v) for v in tool_values) if n is not None]
    if not known:
        return []
    applied = [n for n in (as_number(v) for v in parameters) if n is not None]
    returned = [n for n in (as_number(v) for v in cells) if n is not None] or known
    # By value, not as written: the query's "n > 2843" is the answer's "more than 2,843".
    set_by_someone = {shown.value for shown in _shown(f"{question}\n{handed}")} | set(_grouped_values(question))
    text = _without_questions(_without_dates(_FENCED_SQL.sub(" ", answer or "")))
    text = _read_as_grouped(text, lambda shown: _exactly(shown, known))
    out: list[str] = []
    before: list[_Shown] = []
    for sentence in _SENTENCE_END.split(text):
        figures = [shown for shown in _shown(sentence) if _a_figure(shown)]
        for shown in figures:
            qualifier = _NOT_THAT_VALUE.search(sentence, 0, shown.start)
            if qualifier is None or shown.scale != 1.0 or shown.value in set_by_someone:
                continue
            if not _exactly(shown, known) or _exactly(shown, applied):
                continue
            if _A_SETTING_AFTER.match(sentence, shown.start + len(shown.written)):
                continue
            kind = qualifier.lastgroup
            side, comparing = kind.split("_")[0], kind.endswith("_comparing")
            others = [o for o in (*figures, *(before if comparing else ())) if o is not shown and o.is_percent == shown.is_percent]
            if any(_bears_out(side, shown.value, other.value * other.scale) for other in others):
                continue
            if comparing and any(
                _bears_out(side, cell, other) for cell in returned if _exactly(shown, [cell]) for other in returned
            ):
                continue
            out.append(f"{' '.join(qualifier[kind].split())} {shown.written}")
        before = figures
    return out
