"""v69.58 (Prof Xavier) - a "matches pattern" rule must not be able to hang
the server.

Python's `re` backtracks, and no static check catches every slow pattern
(`a*a*a*a*a*a*a*a*b`, `(a?){25}a{25}` have no nested group at all). So the
pattern RUNS on the `regex` engine, which takes a timeout:

  * each cell gets CELL_TIMEOUT seconds and each rule RULE_BUDGET seconds of
    THIS THREAD'S CPU TIME in all (time.thread_time, v69.58 re-review: wall
    time made the answer depend on how busy the server was); running out
    raises RegexTimeout and the rule is reported "not evaluated" for this
    file - never a silent pass, never a hung worker;

and, when a rule is SAVED (or drafted by a document import), the pattern is
checked so the customer hears about an obviously slow shape straight away.
It is a WARNING, not a refusal (the runtime limit is the protection): the
rule saves with SLOW_NOTE.

  * at most MAX_PATTERN characters; it must compile; no back-references;
  * no unbounded repeat (*, +, {n,}) of a group whose LAST piece is itself an
    unbounded repeat (`(a+)+`, `(\\d*)*`, `(\\d+){2,}`), and no unbounded repeat of
    alternatives that start alike (`(a|a)*`, `(ab|a)+`). Fixed counts ({3},
    `(\\d{3}-){2}`), optional groups and separated repeats
    (`([a-z0-9-]+\\.)+` - the dot ends each pass) are fine.

`unsafe_regex_reason` returns None for an acceptable pattern, or the sentence
to show.
"""
from __future__ import annotations

import re
import time
from typing import Any, Optional

import pandas as pd
import regex as _regex

MAX_PATTERN = 200
CELL_TIMEOUT = 0.05          # seconds per cell
RULE_BUDGET = 1.0            # seconds per rule per file
SLOW_MESSAGE = "This pattern could be very slow. Use [\\w.-]+ instead of a repeated group."
SLOW_NOTE = "This pattern may be slow; Gohvio stops checking it after 1 second."

_BACKREF = re.compile(r"\\[1-9]|\(\?P=")


class RegexTimeout(Exception):
    def __str__(self):
        return "its pattern took too long on this file, so it was not checked"


def regex_match_series(data: pd.Series, pattern: Any,
                       cell_timeout: float = CELL_TIMEOUT,
                       budget: float = RULE_BUDGET) -> pd.Series:
    """Like data.astype(str).str.match(pattern, na=False), on the `regex`
    engine, bounded in time. Raises RegexTimeout; an invalid pattern raises
    the engine's error (the rule is then skipped like any failing rule)."""
    compiled = _regex.compile(str(pattern))
    start = time.thread_time()
    out = []
    for v in data.astype(str).tolist():
        left = budget - (time.thread_time() - start)
        if left <= 0:
            raise RegexTimeout()
        try:
            # concurrent=False keeps the GIL for the (at most cell_timeout)
            # match: releasing it on every cell let a busy neighbour thread
            # stretch a 0.3 s scan of 200k cells to 35 s of wall time.
            out.append(compiled.match(v, timeout=min(cell_timeout, left),
                                      concurrent=False) is not None)
        except TimeoutError:
            raise RegexTimeout()
    return pd.Series(out, index=data.index, dtype=bool)


# ---------------------------------------------------------------------------
# The save-time check
# ---------------------------------------------------------------------------
def _unbounded_after(p: str, i: int) -> bool:
    """Is p[i] (just after an atom) an unbounded repeat: * + or {n,}?"""
    if i >= len(p):
        return False
    if p[i] in "*+":
        return True
    if p[i] == "{":
        m = re.match(r"\{(\d*),(\d*)\}", p[i:])
        return bool(m) and m.group(2) == ""
    return False


def _top_level_alternatives(inner: str):
    parts, depth, cur, j, in_class = [], 0, [], 0, False
    while j < len(inner):
        c = inner[j]
        if c == "\\":
            cur.append(inner[j:j + 2]); j += 2; continue
        if in_class:
            in_class = c != "]"
        elif c == "[":
            in_class = True
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif c == "|" and depth == 0:
            parts.append("".join(cur)); cur = []; j += 1; continue
        cur.append(c); j += 1
    parts.append("".join(cur))
    return parts


def _last_piece_unbounded(inner: str) -> bool:
    """Does the group's last element repeat without bound (`a+`, `\\d*`, `[x]+`,
    `(..)+`)? A literal after the repeat (`[a-z]+\\.`) separates passes."""
    s = inner.rstrip()
    if not s:
        return False
    if s.endswith(("*", "+")) and not s.endswith(("\\*", "\\+")):
        return True
    m = re.search(r"\{(\d*),\}$", s)
    return bool(m)


def _separated(inner: str) -> bool:
    """`(\\.[\\w-]+)+`: the group opens with a literal the repeated piece at
    its end cannot match, so each pass is pinned to that literal and the
    engine cannot re-split the text. Such a repeat is linear."""
    # A literal: an escaped punctuation mark (\\. \\-) or a plain character.
    # \\d \\w \\s are classes, not literals.
    m = re.match(r"\\([^A-Za-z0-9])|([^\\\[\](){}.*+?|^$])", inner)
    if not m:
        return False
    sep = m.group(1) or m.group(2)
    last = re.search(r"(\[(?:\\.|[^\]])*\]|\\.|[^\\])(?:[*+]|\{\d*,\})$", inner)
    if not last:
        return False
    try:
        return re.fullmatch(last.group(1), sep) is None
    except re.error:
        return False


def _alternatives_overlap(inner: str) -> bool:
    alts = [a for a in _top_level_alternatives(inner)]
    if len(alts) < 2:
        return False
    firsts = [a[:2] if a.startswith("\\") else a[:1] for a in alts]
    return len(set(firsts)) < len(firsts) or any(a == "" for a in alts)


def unsafe_regex_reason(pattern: Any) -> Optional[str]:
    if not isinstance(pattern, str):
        return "The pattern must be text."
    if len(pattern) > MAX_PATTERN:
        return f"The pattern is longer than {MAX_PATTERN} characters. Shorten it."
    try:
        re.compile(pattern)
    except re.error:
        return "The pattern is not a valid regular expression."
    if _BACKREF.search(pattern):
        return "The pattern refers back to an earlier group, which Gohvio does not run."
    stack, i, in_class = [], 0, False
    while i < len(pattern):
        c = pattern[i]
        if c == "\\":
            i += 2
            continue
        if in_class:
            if c == "]":
                in_class = False
        elif c == "[":
            in_class = True
        elif c == "(":
            stack.append(i)
        elif c == ")" and stack:
            start = stack.pop()
            inner = pattern[start + 1:i]
            for pre in ("?:", "?>"):
                if inner.startswith(pre):
                    inner = inner[2:]
            if _unbounded_after(pattern, i + 1) and (
                    (_last_piece_unbounded(inner) and not _separated(inner))
                    or _alternatives_overlap(inner)):
                return SLOW_MESSAGE
        i += 1
    return None
