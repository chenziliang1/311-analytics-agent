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

What this cannot tell is whether the arithmetic was the right arithmetic, or
whether a sentence miscounts the rows ("three of them are in Quebec"). So in
the eval its output is evidence handed to the judge, not a verdict; in the
app it decides whether an answer is shown as written (``number_check``).
"""

import bisect
import dataclasses
import math
import re
import typing as T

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
    half that is a period ("the first half of 2026"), and "N in M".
    """
    for match in _WORDED.finditer(text):
        kind, said, of_whole = "share", _SAID["half"], True
        if match["part"]:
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
            value = 0.5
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
            if _NOT_A_MULTIPLE_AFTER.match(text, match.end()):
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
        yield _Claim(kind, value, direction, " ".join(text[start:match.end()].split()), said, of_whole)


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
    as many") is reported, as written, when no returned value is that share
    and no two of them stand in that relation: see :func:`_worded`.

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
    pool = [*cells, *totals, *theirs, *stated_numbers(handed), *stated]
    for claim in _worded(text):
        if claim.said_in(said) or claim.written in out:
            continue
        borne_out = (
            _borne_out(claim, pool, of_a_whole, row_counts) if claim.of_whole else _borne_out(claim, pool, of_each_other)
        )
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
#: How such a phrase is reported, for telling it from a number: see :func:`is_misstated`.
_MISSTATED = re.compile(rf"(?:{_UP}|{_DOWN}|{_NEAR}|{_UP_COMPARING}|{_DOWN_COMPARING}|over|above|under|below)\s", re.I)


#: How a share or a multiple said in words ends when it is reported: no number does.
_WORDED_ITEM = re.compile(
    rf"(?:\bhalf|\bhalv(?:ed|ing)|\bfifty[\s-]fifty|\btwice|\b(?:doubl|tripl|trebl|quadrupl)(?:e|es|ed|ing)"
    rf"|\b(?:third|quarter|fifth|tenth)s?|fold|\btimes|(?:\d|\b(?:{_COUNT_WORD}))\s?[x×])$",
    re.I,
)


def is_worded(reported: str) -> bool:
    """Whether a reported item is a share or a multiple said in words ("more than half", "3x"), and not a number."""
    return bool(_WORDED_ITEM.search(reported))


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
      a tenant's target of 45. A length of time is otherwise a value like
      any other: "a median of more than 45.2 days" of a returned 45.2;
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
