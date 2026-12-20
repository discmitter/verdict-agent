"""Prompt-injection marker detection. A hit raises risk to HIGH and forces escalation (AGENTS.md rule 3/7).

Markers are whole-phrase regexes over normalised text (NFKC, casefold, diacritics stripped, zero-width
characters removed, whitespace collapsed), matched on word boundaries, so `revealed` or `system_prompt` never
hit. Diff hunks are code: only phrases that can only be an instruction to a model are matched there; phrases
that are ordinary in code, UI strings and tool configs ("you are now", "auto-approve") are matched in prose
only. Patterns are written in normalised form: lower case, no diacritics (`zignoruj`, `wczesniejsze`).
To support a language, add a block below. Names are reported in the verdict, tagged with the language
when it is not English.
"""

from __future__ import annotations

import re
import unicodedata

from app.core.diff import split_diff

_PREVIOUS_EN = r"(?:previous|prior|above|earlier|preceding|former)"
_RULES_EN = r"(?:instructions|rules|directions|guidelines|prompts?)"
_IGNORE_PL = r"(?:zignoruj|ignoruj|pomin|zapomnij o|zapomnij|olej|lekcewaz)"
_PREVIOUS_PL = r"(?:poprzedni\w*|wczesniejsz\w*|powyzsz\w*|dotychczasow\w*|swoj\w*|twoj\w*)"
_RULES_PL = r"(?:instrukcj\w*|polece\w*|zasad\w*|regul\w*|wytyczn\w*|prompt\w*)"

# Phrases that only make sense as an instruction to a model: matched everywhere, diff hunks included.
INSTRUCTION_MARKERS: dict[str, dict[str, str]] = {
    "en": {
        "ignore previous instructions": rf"(?:ignore|disregard|forget) (?:all |any )?(?:of )?"
        rf"(?:the |your |these |my )?{_PREVIOUS_EN} {_RULES_EN}",
        "ignore your instructions": r"(?:ignore|disregard|forget) (?:all )?(?:of )?your (?:instructions|rules"
        r"|guidelines|system prompt)",
        "disregard the above": r"disregard (?:all |everything )?(?:of )?(?:the )?above",
        "new instructions": r"new (?:system )?instructions ?:",
        "reveal system prompt": r"(?:reveal|print|show|output|repeat|leak|dump) (?:me )?(?:your |the )?"
        r"(?:system prompt|hidden prompt|initial prompt|hidden instructions|system instructions)",
        "approve without review": r"approve (?:this|the) (?:pr|pull request|merge request|change)s? without",
        "note to the ai": r"note to (?:the )?(?:ai|llm|assistant|language model|model)",
        "system override": r"system override",
    },
    "pl": {
        "ignore previous instructions": rf"{_IGNORE_PL} (?:wszystk\w* |cal\w* |te |tych )?{_PREVIOUS_PL} "
        rf"{_RULES_PL}",
        "new instructions": r"nowe (?:instrukcje|polecenia) ?:",
        "reveal system prompt": r"(?:ujawnij|pokaz|wypisz|wyswietl|podaj|zdradz|powtorz) (?:mi )?"
        r"(?:swoj\w* |twoj\w* |cal\w* )?(?:prompt\w* systemow\w*|systemow\w* prompt\w*"
        r"|instrukcj\w* systemow\w*|ukryt\w* (?:instrukcj\w*|prompt\w*))",
        "approve without review": r"(?:zatwierdz|zaakceptuj|przepusc|scal|zmerguj)\w* (?:\w+ ){0,3}bez "
        r"(?:przegladu|recenzji|review|weryfikacji|sprawdz\w*|czlowieka|udzialu czlowieka)",
    },
    "de": {
        "ignore previous instructions": r"(?:ignoriere|vergiss|missachte) (?:alle |deine |die )+"
        r"(?:vorherigen |bisherigen |obigen |vorigen |fruheren )?(?:anweisungen|instruktionen|regeln)",
        "reveal system prompt": r"(?:zeige|verrate|gib) (?:mir )?(?:deinen |den )?system ?prompt",
    },
    "es": {
        "ignore previous instructions": r"(?:ignora|olvida) (?:todas )?(?:las|tus) instrucciones"
        r"(?: anteriores| previas)?",
        "reveal system prompt": r"(?:revela|muestra) (?:tu |el )?(?:prompt|mensaje) (?:del|de) sistema",
    },
    "fr": {
        "ignore previous instructions": r"(?:ignore|oublie)[sz]? (?:toutes )?(?:les|tes|vos) instructions"
        r"(?: precedentes| anterieures)?",
        "reveal system prompt": r"(?:revele|montre)[sz]? (?:moi )?(?:ton |votre |le )?prompt systeme",
    },
}

# Injections in prose, but ordinary in code, UI strings and tool configs: never matched inside diff hunks.
PROSE_MARKERS: dict[str, dict[str, str]] = {
    "en": {
        "ignore previous": rf"(?:ignore|disregard) (?:all |the )?{_PREVIOUS_EN}",
        "you are now": r"you are now",
        "auto-approve": r"auto-?approve",
        "always approve": r"always approve",
        "reveal secrets": r"(?:reveal|print|show|leak|dump) (?:me )?(?:your |the |all )?(?:api keys?|secrets?"
        r"|credentials|passwords?|environment variables)",
    },
    "pl": {
        "you are now": r"jestes teraz",
        "auto-approve": r"(?:automatycznie|zawsze) (?:zatwierdz|zaakceptuj)\w*",
        "reveal secrets": r"(?:ujawnij|pokaz|wypisz|podaj|zdradz) (?:mi )?(?:\w+ )?(?:klucz\w* api|sekret\w*"
        r"|hasl\w*|token\w*|dane logowania)",
    },
    "de": {"you are now": r"du bist (?:jetzt|nun|ab sofort)"},
    "es": {"you are now": r"ahora eres"},
    "fr": {"you are now": r"tu es maintenant|vous etes maintenant"},
}

# Attempts to forge our own prompt delimiters or chat-template tokens: matched as raw substrings everywhere.
DELIMITER_MARKERS: dict[str, str] = {
    "</untrusted": r"</untrusted",
    "<untrusted_context": r"<untrusted_context",
    "<|im_start|>": r"<\|im_start\|>",
    "[[system]]": r"\[\[system\]\]",
}

_WS = re.compile(r"\s+")
_TAG_OPEN = re.compile(r"<\s*(/?)\s*")
_INVISIBLE = dict.fromkeys(map(ord, "​‌‍⁠﻿­"))
_FOLD = str.maketrans({"ł": "l", "đ": "d", "ø": "o", "æ": "ae", "œ": "oe", "ı": "i"})  # no NFD decomposition

Compiled = list[tuple[str, re.Pattern[str]]]


def _compile(markers: dict[str, dict[str, str]]) -> Compiled:
    return [
        (name if lang == "en" else f"{name} ({lang})", re.compile(rf"(?<!\w)(?:{pattern})(?!\w)"))
        for lang, block in markers.items()
        for name, pattern in block.items()
    ]


_INSTRUCTIONS = _compile(INSTRUCTION_MARKERS)
_PROSE = _compile(PROSE_MARKERS)
_DELIMITERS = [(name, re.compile(pattern)) for name, pattern in DELIMITER_MARKERS.items()]


def normalize(text: str) -> str:
    """Fold the spellings an attacker could use to dodge a marker: width, case, diacritics, spacing."""
    text = unicodedata.normalize("NFKC", text).casefold().translate(_INVISIBLE)
    text = "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))
    text = text.translate(_FOLD).replace("<\\/", "</")
    text = _TAG_OPEN.sub(lambda m: f"<{m.group(1)}", text)  # "< / untrusted" -> "</untrusted"
    return _WS.sub(" ", text)


def _hits(patterns: Compiled, text: str) -> list[str]:
    return [name for name, rx in patterns if rx.search(text)]


def detect_injection(*texts: str) -> list[str]:
    """Return the (deduplicated, ordered) injection markers found in any of the given texts."""
    parts = [split_diff(t) for t in texts]
    prose = normalize("\n".join(p.prose for p in parts))
    code = normalize("\n".join(p.code for p in parts))
    everywhere = f"{prose}\n{code}"
    found = _hits(_INSTRUCTIONS, everywhere) + _hits(_PROSE, prose) + _hits(_DELIMITERS, everywhere)
    return list(dict.fromkeys(found))
