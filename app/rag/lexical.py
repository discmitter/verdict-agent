"""Lexical side of hybrid retrieval (ADR-A25): terms, identifier splitting and sparse BM25 vectors.

Dense embeddings carry meaning, but a short question or a code identifier (`RetryBudget`,
`max_pool_size`) gives a small multilingual model little to work with. The lexical side matches the words
themselves. It is language-neutral on purpose: a folded, prefix-truncated form instead of a Snowball stemmer
(none exists for Polish), so it serves every language the dense model does.
"""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable

STEM_CHARS = 6  # a word longer than this matches on its first 6 letters: "drawdowns" ~ "drawdown"
IDENTIFIER_WEIGHT = 3.0  # an exact identifier is strong evidence; its parts count as ordinary words
MIN_TERM_CHARS = 3
# BM25 term-frequency saturation, the usual defaults. IDF is applied by Qdrant (sparse modifier `idf`).
BM25_K1 = 1.2
BM25_B = 0.75
BM25_AVG_TERMS = 120.0  # typical chunk length in terms; only shapes the length normalisation

_TOKEN = re.compile(r"\w+")
_FOLD = str.maketrans({"ł": "l", "Ł": "L", "ß": "ss", "æ": "ae", "ø": "o", "đ": "d"})
# Frequent words that carry no topic in English and Polish (the languages of the seed and eval sets).
_STOPWORD_TEXT = """
    the and for are but not you all any can had her was one our out has have this that with from they will
    would there their what when which who whom why how into than then them these those been being does did
    doing should could may might must shall about above after again against before below between both down
    during each few further here more most other over own same some such only very just also use used using
    yes
    czy jak jest sa są nie tak ale lub oraz albo jako przez przy przed po pod nad dla bez ten ta to te tego
    tej tym tych ktory która które ktore który jakie jaki jaka gdzie kiedy czym mozna można moze może musi
    powinien powinna powinno bedzie będzie byc być jestem jestes jesteś mamy maja mają ich jego jej nas was
    sie się juz już tez też tylko bardzo wiec więc zeby żeby aby czyli co ze że od do na za we w z o u i a
"""
STOPWORDS = frozenset(_STOPWORD_TEXT.split())


def fold(text: str) -> str:
    """Lower-case and strip diacritics, so "zmergować" and "zmergowac" are one word."""
    decomposed = unicodedata.normalize("NFKD", text.translate(_FOLD))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def split_identifier(token: str) -> list[str]:
    """`MaxPoolSize` -> Max, Pool, Size; `max_pool_size` -> max, pool, size; `HTTPClient` -> HTTP, Client."""
    parts: list[str] = []
    for piece in token.split("_"):
        current = ""
        for i, ch in enumerate(piece):
            prev = piece[i - 1] if i else ""
            nxt = piece[i + 1] if i + 1 < len(piece) else ""
            boundary = current and (
                (ch.isupper() and (prev.islower() or prev.isdigit()))  # aB, 1B
                or (ch.isupper() and prev.isupper() and nxt.islower())  # HTTPClient: P|C
                or (ch.isdigit() != prev.isdigit() and ch.isalnum() and prev.isalnum())  # v2, 2fa
            )
            if boundary:
                parts.append(current)
                current = ""
            current += ch
        if current:
            parts.append(current)
    return [p for p in parts if p]


def is_identifier(token: str) -> bool:
    """A code name, not a word: snake_case, an inner capital (camelCase, PascalCase) or letters+digits."""
    if "_" in token.strip("_"):
        return True
    has_alpha = any(c.isalpha() for c in token)
    inner_capital = any(c.isupper() for c in token[1:]) and any(c.islower() for c in token)
    return has_alpha and (inner_capital or (any(c.isdigit() for c in token) and len(token) > 2))


def _word_key(word: str) -> str | None:
    folded = fold(word)
    if len(folded) < MIN_TERM_CHARS or folded in STOPWORDS or folded.isdigit():
        return None
    return folded[:STEM_CHARS]


def _keys(token: str) -> Iterable[tuple[str, float]]:
    """(key, weight) pairs of one raw token: the whole identifier plus its parts, or the word itself."""
    if is_identifier(token):
        yield "id:" + fold(token), IDENTIFIER_WEIGHT
        for part in split_identifier(token):
            if key := _word_key(part):
                yield key, 1.0
    elif key := _word_key(token):
        yield key, 1.0


def document_terms(text: str) -> Counter[str]:
    """Term frequencies of a chunk (identifier keys and word keys)."""
    counts: Counter[str] = Counter()
    for token in _TOKEN.findall(text):
        for key, _ in _keys(token):
            counts[key] += 1
    return counts


def query_terms(text: str) -> dict[str, float]:
    """Distinct terms of a query with their weights (an exact identifier weighs more than a word)."""
    weights: dict[str, float] = {}
    for token in _TOKEN.findall(text):
        for key, weight in _keys(token):
            weights[key] = max(weights.get(key, 0.0), weight)
    return weights


def term_id(key: str) -> int:
    """Stable 32-bit id of a term: the sparse vector's dimension (collisions are negligible at KB scale)."""
    return int.from_bytes(hashlib.blake2b(key.encode("utf-8"), digest_size=4).digest(), "little")


def sparse_document(text: str) -> tuple[list[int], list[float]]:
    """BM25-saturated term frequencies; Qdrant multiplies them by IDF at query time."""
    counts = document_terms(text)
    length = sum(counts.values())
    norm = BM25_K1 * (1 - BM25_B + BM25_B * length / BM25_AVG_TERMS)
    pairs = {term_id(k): tf * (BM25_K1 + 1) / (tf + norm) for k, tf in counts.items()}
    return list(pairs), list(pairs.values())


def sparse_query(terms: dict[str, float]) -> tuple[list[int], list[float]]:
    pairs = {term_id(k): w for k, w in terms.items()}
    return list(pairs), list(pairs.values())


def coverage(terms: dict[str, float], text: str) -> float:
    """Share of the query's term weight found in `text`, 0..1: the lexical evidence for one chunk."""
    total = sum(terms.values())
    if not total:
        return 0.0
    present = document_terms(text)
    return sum(w for k, w in terms.items() if k in present) / total


def boosted(cosine: float, lexical: float, weight: float) -> float:
    """The hybrid score: the dense cosine plus the lexical evidence, on the cosine's scale (capped at 1)."""
    return min(1.0, cosine + weight * lexical) if not math.isnan(cosine) else 0.0
