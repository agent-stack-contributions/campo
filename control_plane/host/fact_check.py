#!/usr/bin/env python3
"""List facts that changed between two versions of a document.

`./campo host apply` copies this file into the `campo-fact-check` skill, and agents run
it there with plain `python3`. Keep it to the standard library with no Campo imports:
agent workers have neither the Campo checkout nor extra packages.

Existing libraries didn't fit: `quantulum3` reads "below 1%" and "1% or less" as the same
quantity, and `redlines` marks changed words without picking out facts.

It compares words, not meaning. It finds most changed numbers, dates, limits and
conditions, but misses some number formats, amounts that trade places in a sentence, and
swapped names. The skill therefore also asks the agent to read both versions. It only
warns: findings exit 0, and exit 2 means it couldn't compare.
"""

import argparse
import json
import re
import sys
from collections import Counter
from decimal import Decimal
from difflib import SequenceMatcher
from pathlib import Path

# Sentences less alike than this are reported as removed and added instead of as one
# edit. Lower values pair unrelated sentences; higher values split ordinary rewording.
# Rerun tests/test_fact_check.py after changing it.
MIN_SIMILARITY = 0.45

MONTHS = {
    name: number
    for number, names in enumerate(
        "january jan|february feb|march mar|april apr|may|june jun|july jul|august aug|"
        "september sep sept|october oct|november nov|december dec".split("|"),
        start=1,
    )
    for name in names.split()
}
MONTH = "(?:" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\b\.?"
WORD_NUMBERS = {
    word: str(value)
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}
TENS = {
    word: value
    for value, word in enumerate(
        "twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2
    )
}
WORD_NUMBERS |= {word: f"{value}0" for word, value in TENS.items()}
WORD_NUMBERS |= {
    f"{word}{joiner}{digit}": f"{value}{WORD_NUMBERS[digit]}"
    for word, value in TENS.items()
    for digit in "one two three four five six seven eight nine".split()
    for joiner in "- "
}
# Longest first, so "twenty-five" isn't read as "twenty".
WORD_NUMBER = "|".join(sorted(WORD_NUMBERS, key=len, reverse=True))
SCALES = {
    "hundred": 2,
    "k": 3,
    "thousand": 3,
    "m": 6,
    "million": 6,
    "bn": 9,
    "billion": 9,
    "tn": 12,
    "trillion": 12,
}
UNITS = {
    "percent": "%",
    "per cent": "%",
    "percentage points": "pp",
    "euros": "€",
    "euro": "€",
    "eur": "€",
    "dollars": "$",
    "dollar": "$",
    "usd": "$",
    "pounds": "£",
    "gbp": "£",
    "d": "day",
    "h": "hour",
    "hrs": "hour",
    "hr": "hour",
    "mins": "minute",
    "min": "minute",
    "secs": "second",
    "sec": "second",
}
UNIT_WORDS = (
    r"%|percentage points|per ?cent|pp\b|€|\$|£|(?:euros?|eur|dollars?|usd|pounds|gbp|"
    r"milliseconds?|ms|seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?|months?|"
    r"quarters?|years?|kb|mb|gb|tb|kib|mib|gib|tib|mm|cm|km|kg|mg|kw|kwh|mwh|°c|°f|am|pm)\b"
    # Any letters attached to a number count as its unit, as in "5h" or "3x".
    r"|(?<=\d)[a-z]+\b"
)

# Stands in for a date once it has been read, so its digits aren't counted again.
DATE_MARK = "§"
# "Over 5 days" is a limit but "over time" isn't, so some words count only before a number.
BEFORE_NUMBER = rf"(?= ?[€$£]?(?:\d|{DATE_MARK}|(?:{WORD_NUMBER})\b))"

# Phrases on one line mean the same thing, so swapping them isn't reported. Order
# matters: "no more than" has to match before "more than" and "no".
PHRASES: list[tuple[str, str]] = [
    (
        "at most",
        r"at most|no more than|not more than|up to|or less|or fewer|or below|<=|≤|"
        r"maximum|max",
    ),
    (
        "at least",
        r"at least|no less than|no fewer than|not less than|or more|or above|>=|≥|"
        # "Min" is a limit in "min 5 seats" but a unit in "5 min 30 sec".
        rf"minimum|(?<!\d )min{BEFORE_NUMBER}",
    ),
    ("hourly", r"hourly|(?:every|each|per) hour"),
    ("daily", r"daily|(?:every|each|per) day"),
    ("weekly", r"weekly|(?:every|each|per) week"),
    ("monthly", r"monthly|(?:every|each|per) month"),
    ("quarterly", r"quarterly|(?:every|each|per) quarter"),
    ("yearly", r"yearly|annual(?:ly)?|(?:every|each|per) year"),
    ("less than", rf"less than|fewer than|below|under{BEFORE_NUMBER}|<"),
    (
        "more than",
        rf"more than|greater than|above|over{BEFORE_NUMBER}|exceed(?:s|ing)?|>",
    ),
    ("only if", r"only (?:if|when|after|once)|if and only if"),
    ("unless", r"unless|except (?:if|when)"),
    ("except", r"except(?: for)?|excluding|apart from|other than"),
    ("if", r"if|provided(?: that)?|as long as|on condition that|subject to"),
    ("when", r"when|whenever|once"),
    ("until", r"until|till"),
    ("before", r"before|prior to"),
    ("after", r"after|following"),
    ("by", rf"no later than|by(?= (?:the end|end|{DATE_MARK}))"),
    ("within", r"within"),
    ("not", r"must not|cannot|can't|not|never|no|without|\w+n't"),
    ("must", r"must|shall|required to|ha(?:s|ve) to|needs? to"),
    ("should", r"should|ought to|recommended"),
    ("may", r"may|might|could|optional(?:ly)?"),
    ("only", r"only|solely|exclusively"),
    ("all", r"all|every|each|always"),
    ("any", r"any"),
    ("both", r"both"),
    ("either", r"either"),
    ("some", r"some|several|most|usually|typically|often|sometimes"),
    (
        "about",
        rf"approximately|roughly|(?:about|around|nearly|almost){BEFORE_NUMBER}|~{BEFORE_NUMBER}",
    ),
]


def _split_top_level_alts(pattern: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    for idx, ch in enumerate(pattern):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "|" and depth == 0:
            parts.append(pattern[start:idx])
            start = idx + 1
    parts.append(pattern[start:])
    return parts


def _phrase_group(index: int, pattern: str) -> str:
    # Apply word boundaries only to word-like edges so symbol operators
    # such as "<1%", "<=5", ">=10" and "~5" still match before digits.
    wrapped: list[str] = []
    for alt in _split_top_level_alts(pattern):
        if alt in {"<=", "≤", ">=", "≥", "<", ">"}:
            wrapped.append(alt)
        elif alt.startswith("~"):
            wrapped.append(rf"(?<![\w.]){alt}")
        else:
            wrapped.append(rf"(?<!\w)(?:{alt})(?!\w)")
    return rf"(?P<p{index}>{'|'.join(wrapped)})"


PHRASE = re.compile(
    "|".join(_phrase_group(i, pattern) for i, (_, pattern) in enumerate(PHRASES))
)
DATE = re.compile(
    rf"(?P<iso>\b\d{{4}}-\d{{2}}-\d{{2}}\b)"
    rf"|\b(?P<d1>\d{{1,2}})(?:st|nd|rd|th)? (?:of )?(?P<m1>{MONTH})(?:,? (?P<y1>\d{{4}}))?"
    rf"|\b(?P<m2>{MONTH}) (?P<d2>\d{{1,2}})(?:st|nd|rd|th)?\b(?:,? (?P<y2>\d{{4}}))?"
    rf"|\b(?P<m3>{MONTH}) (?P<y3>\d{{4}})\b"
    r"|\b(?P<named>(?:mon|tues|wednes|thurs|fri|satur|sun)day|q[1-4])\b"
)
NUMBER = re.compile(
    r"(?:(?<![\w.])(?P<sign_pre>[-\u2212])(?P<currency_post>[€$£] ?)"
    r"|(?P<currency>[€$£] ?)(?P<sign_post>[-\u2212])?|(?<![\w.])(?P<sign>[-\u2212])?)"
    rf"(?P<number>\d+(?:,\d{{3}})+(?:\.\d+)?|\d+(?:\.\d+)*|\.\d+|"
    rf"\b(?:{WORD_NUMBER})\b)"
    rf"(?: ?(?P<scale>{'|'.join(SCALES)})\b)?"
    rf"(?:[ -]?(?P<unit>{UNIT_WORDS}))?"
    # Versions and codes, such as "v2.1" or "Q3a". A hyphen starts a plain number instead,
    # as in "ISO-27001", so "sub-200 ms" keeps its unit.
    r"|(?<![\w.])(?P<code>[a-z]+\d[\w-]*(?:\.\w+)*)"
)


def _date(match: re.Match[str]) -> str:
    if match["iso"] or match["named"]:
        return match["iso"] or match["named"]
    month = MONTHS[(match["m1"] or match["m2"] or match["m3"]).rstrip(".")]
    year = match["y1"] or match["y2"] or match["y3"] or "any year"
    day = match["d1"] or match["d2"]
    return f"{year}-{month:02d}" + (f"-{int(day):02d}" if day else "")


def _number(match: re.Match[str]) -> str:
    if match["code"]:
        return match["code"]
    text = match["number"].replace(",", "")
    text = WORD_NUMBERS.get(text, text)
    if text.startswith("."):
        text = f"0{text}"
    if match["scale"] and text.count(".") <= 1:
        value = Decimal(text) * (Decimal(10) ** SCALES[match["scale"]])
        text = "0" if value == 0 else format(value.normalize(), "f")
    currency = match["currency_post"] or match["currency"]
    unit = (currency or match["unit"] or "").strip()
    unit = UNITS.get(unit, unit)
    if len(unit) > 2 and unit.endswith("s"):  # "days" and "day" are the same unit
        unit = unit[:-1]
    sign = "-" if (match["sign_pre"] or match["sign_post"] or match["sign"]) else ""
    return f"{sign}{text} {unit}".strip()


def facts(sentence: str) -> Counter[str]:
    """Return the numbers, dates, limits and conditions in one sentence."""
    text = re.sub(r"\s+", " ", sentence.lower().replace("\u2019", "'"))
    found: Counter[str] = Counter()

    def take_date(match: re.Match[str]) -> str:
        found[_date(match)] += 1
        return f" {DATE_MARK} "

    text = re.sub(r"\s+", " ", DATE.sub(take_date, text))
    for match in PHRASE.finditer(text):
        found[PHRASES[int((match.lastgroup or "p0")[1:])][0]] += 1
    for match in NUMBER.finditer(text):
        found[_number(match)] += 1
    return found


def _split_sentences(block: str) -> list[str]:
    """Split a block into sentences without breaking dotted month dates."""
    parts: list[str] = []
    start = 0
    for match in re.finditer(r"([.!?;])(\s+)(?=\S)", block):
        if match.group(1) == ".":
            word_match = re.search(r"([A-Za-z]+)\.$", block[: match.start() + 1])
            if word_match and word_match.group(1).lower() in MONTHS:
                continue
        piece = block[start : match.start() + 1].strip()
        if piece:
            parts.append(piece)
        start = match.end()
    tail = block[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def sentences(document: str) -> list[str]:
    """Split Markdown into sentences, list items, headings and table rows."""
    blocks: list[str] = []
    for line in document.splitlines():
        text = line.strip()
        starts_block = re.match(r"(?:[-*+]|\d+[.)]|#+|>|\|) ?", text)
        if not text or starts_block or not blocks or not blocks[-1]:
            blocks.append(text)
        else:
            blocks[-1] += " " + text
    result: list[str] = []
    for block in blocks:
        # A list number changes when items move, so it isn't a fact.
        block = re.sub(r"^(?:[-*+]|\d+[.)]|#+|>) +", "", block)
        block = re.sub(r"[*`]|__", "", block)
        result += _split_sentences(block)
    return result


def _likeness(
    matcher: SequenceMatcher[str], old: Counter[str], new: Counter[str]
) -> float:
    """Score two sentences by shared words, or by shared facts if those include a number.

    Reordering "It costs $5 and takes 3 weeks" leaves few words in sequence, so words
    alone would report it as one sentence removed and another added.
    """
    shared = old & new
    by_facts = 0.0
    if any(re.search(r"\d", fact) for fact in shared):
        by_facts = 2 * shared.total() / (old.total() + new.total())
    return max(matcher.ratio(), by_facts)


def _pairs(old: list[str], new: list[str]) -> list[tuple[str, str]]:
    """Match each old sentence to its rewrite; an empty side means no match."""
    scored = []
    new_facts = [facts(text) for text in new]
    for i, before in enumerate(old):
        matcher = SequenceMatcher(None, b=before.lower().split(), autojunk=False)
        old_facts = facts(before)
        for j, after in enumerate(new):
            matcher.set_seq1(after.lower().split())
            scored.append((_likeness(matcher, old_facts, new_facts[j]), -i, -j))
    matched: dict[int, int] = {}
    used: set[int] = set()
    for ratio, i, j in sorted(scored, reverse=True):
        if ratio >= MIN_SIMILARITY and -i not in matched and -j not in used:
            matched[-i] = -j
            used.add(-j)
    pairs = [
        (text, new[matched[i]] if i in matched else "") for i, text in enumerate(old)
    ]
    return pairs + [("", text) for j, text in enumerate(new) if j not in used]


def compare(old: str, new: str) -> list[dict[str, object]]:
    """Return each changed sentence whose facts differ, in document order."""
    before, after = sentences(old), sentences(new)
    # Drop unchanged sentences first so moving a paragraph reports nothing.
    same = Counter(before) & Counter(after)
    changed: list[list[str]] = []
    for side in (before, after):
        left = same.copy()
        rest = []
        for text in side:
            if left[text]:
                left[text] -= 1
            else:
                rest.append(text)
        changed.append(rest)
    findings: list[dict[str, object]] = []
    for was, now in _pairs(*changed):
        old_facts, new_facts = facts(was), facts(now)
        if old_facts != new_facts:
            findings.append(
                {
                    "before": was,
                    "after": now,
                    "missing": sorted((old_facts - new_facts).elements()),
                    "new": sorted((new_facts - old_facts).elements()),
                }
            )
    return findings


def report(findings: list[dict[str, object]]) -> str:
    """Write the short Markdown note an author or reviewer pastes on the task."""
    limit = (
        'This check misses some number formats (such as "half" or "a dozen"), amounts '
        "that swap places, and changed names or meaning. Read both versions for those."
    )
    if not findings:
        return f"No changed numbers, dates, limits or conditions found. {limit}"
    lines = [f"Fact check: {len(findings)} passage(s) to confirm. {limit}"]
    for number, item in enumerate(findings, start=1):
        lines.append(
            f"\n{number}. Before: {item['before'] or '(not in the old version)'}"
        )
        lines.append(f"   After: {item['after'] or '(not in the new version)'}")
        for label in ("missing", "new"):
            values = item[label]
            if isinstance(values, list) and values:
                lines.append(f"   {label.capitalize()}: {', '.join(values)}")
    return "\n".join(lines)


def _revision_bodies(path: str, old: int | None, new: int | None) -> tuple[str, str]:
    """Read two bodies from Paperclip's document revisions response."""
    raw = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    rows = json.loads(raw)
    if not isinstance(rows, list):
        raise ValueError("Paperclip didn't return a list of revisions.")
    bodies: dict[int, object] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Paperclip returned a non-object revision entry.")
        number = row.get("revisionNumber")
        if type(number) is not int:
            raise ValueError("Paperclip revisionNumber must be an integer.")
        if number in bodies:
            raise ValueError(f"Duplicate revision {number} in Paperclip response.")
        bodies[number] = row.get("body")
    latest = new if new is not None else max(bodies, default=0)
    previous = old if old is not None else latest - 1
    if previous >= latest:
        raise ValueError(
            f"The old revision ({previous}) must come before the new one ({latest})."
        )
    for number in (previous, latest):
        if not isinstance(bodies.get(number), str):
            raise ValueError(f"Revision {number} isn't in the Paperclip response.")
    old_body = bodies[previous]
    new_body = bodies[latest]
    if not isinstance(old_body, str) or not isinstance(new_body, str):
        raise ValueError("Paperclip revision body must be a string.")
    return old_body, new_body


def main(argv: list[str] | None = None) -> int:
    """Compare two files, or two revisions of one Paperclip document."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("files", nargs="*", metavar="FILE", help="old file, new file")
    parser.add_argument("--revisions", help="Paperclip revisions JSON; - reads stdin")
    parser.add_argument(
        "--old", type=int, help="old revision (default: the one before)"
    )
    parser.add_argument("--new", type=int, help="new revision (default: the latest)")
    args = parser.parse_args(argv)
    try:
        if args.revisions and not args.files:
            old, new = _revision_bodies(args.revisions, args.old, args.new)
        elif len(args.files) == 2 and not args.revisions:
            if args.old is not None or args.new is not None:
                raise ValueError("--old and --new only apply with --revisions.")
            old, new = (Path(name).read_text(encoding="utf-8") for name in args.files)
        else:
            raise ValueError("Give two files, or --revisions.")
        for text in (old, new):
            text.encode("utf-8")  # broken characters would fail later, when printing
            if not any(re.search(r"\w", sentence) for sentence in sentences(text)):
                raise ValueError("One version has no text, so it can't be compared.")
        if old == new:
            raise ValueError("Both versions are identical. Check which two you chose.")
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        print(f"Fact check didn't run: {error}", file=sys.stderr)
        return 2
    print(report(compare(old, new)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
