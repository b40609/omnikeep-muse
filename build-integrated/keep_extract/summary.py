"""Deterministic, language-preserving extracts. Only exact spans can become bullets."""

import re
from collections import Counter
from typing import Any

BOUNDARY = re.compile(r"""[。！？]["”’」』）】]*|[.!?]["”’」』）】)]*(?=\s|$)|\n+""")
ENDING = re.compile(r"""[。！？.!?]["”’」』）】)]*$""")
ANNOTATED = re.compile(r"[，；][^（）\n]+（[^（）\n]+）$")
ABBREVIATION = re.compile(r"\b(?:(?:Dr|Mr|Mrs|Ms|Prof|Sr|Jr|vs|e\.g|i\.e)|(?:[a-z]\.)+[a-z])\.$", re.I)
CONTINUATION = re.compile(r"(?:(?<=\bCorp)|(?<=\bInc)|(?<=\bLtd)|(?<=\betc))\.(?=[ \t]+[a-z])|(?<=\bFig)\.(?=[ \t]+\d)")
CODE = re.compile(r"^(?://|/\*|[{}]|(?:const|let|var|fn|function|return|import|export)\s)| \| ")
WORD = re.compile(r"[a-z0-9][a-z0-9'-]{2,}|[\u3400-\u9fff]{2}", re.I)
DEPENDENT = re.compile(r"^(?:它|他們|這些|因此|然而|該項|this\b|they\b|it\b|however\b|for more information\b)", re.I)
STOP = set("the and for you with that from are was have not but this can its will they".split())


def sentences_in(group):
    start = 0
    for match in BOUNDARY.finditer(group):
        if match[0] == "." and match.end() < len(group) and group[match.end()] in " \t":
            if (
                ABBREVIATION.search(group, max(start, match.end() - 16), match.end())
                or CONTINUATION.match(group, match.start())
                or re.fullmatch(r"\s*(?:step[ \t]+)?\d{1,3}\.", group[start : match.end()], re.I)
            ):
                continue
        yield group[start : match.end()].strip()
        start = match.end()
    yield group[start:].strip()


def extract(body: str, ver: int, *, entries=()) -> dict[str, Any] | None:
    if entries:
        # Never splice a sentence across entry boundaries.
        groups = [body[e["start"] : e["end"]] for e in entries]
    else:
        groups = [body]
    selected = []
    indexes = []
    for index, group in enumerate(groups):
        sentences = list(dict.fromkeys(s for s in sentences_in(group) if s))
        if len(sentences) < 2 or len(group) < 64:
            continue
        words = [set(WORD.findall(s.casefold())) - STOP for s in sentences]
        freq = Counter(w for terms in words for w in terms)

        def score(i, words=words, freq=freq):
            return sum(min(freq[w], 6) for w in words[i]) / max(len(words[i]), 1) ** 0.6 + (i == 0)

        chosen = []
        for i in sorted(range(len(words)), key=score, reverse=True):
            s = sentences[i]
            if (
                not 12 <= len(s) <= 450
                or DEPENDENT.match(s)
                or not (ENDING.search(s) or ANNOTATED.search(s))
                or CODE.search(s)
                or (re.search(r"[{}]|::|=>", s) and len(re.findall(r"\b[a-zA-Z]{3,}\b|[\u3400-\u9fff]", s)) < 5)
                or any(len(words[i] & words[j]) > 0.75 * max(1, len(words[i] | words[j])) for j in chosen)
            ):
                continue
            if len(s) + sum(len(sentences[j]) for j in chosen) > len(group) * 0.65:
                continue
            chosen.append(i)
            if len(chosen) >= (1 if entries else min(3, len(sentences) // 2)):
                break
        for i in sorted(chosen):
            if sentences[i] not in selected:
                selected.append(sentences[i])
                indexes.append(index)
    quotes = selected
    if not quotes:
        return None
    result: dict[str, Any] = dict(method="extractive-v1", content_rev=ver, quotes=quotes, summary="\n".join(quotes))
    if entries:
        result.update(entry_indexes=indexes, quoted_entries=len(indexes), total_entries=len(entries))
    return result
