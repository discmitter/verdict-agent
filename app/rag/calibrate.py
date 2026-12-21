"""Retrieval calibration: measure a knowledge base with probe questions and suggest EMBEDDING_MIN_SCORE.

A probe is a question with the documents that should answer it, or `off_topic` for a question the knowledge
base must not answer. Each probe is searched exactly as a verdict searches (same store, redaction, layer,
scopes and per-document cap), but without a score threshold, so the whole score distribution is visible.
The suggested threshold separates the best score of the expected document on on-topic probes from the best
score of anything on off-topic probes. Everything here except `run_probes` is pure and unit-tested.
"""

from __future__ import annotations

import json
import statistics
from collections.abc import Callable, Sequence
from fnmatch import fnmatchcase
from itertools import pairwise
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from app.schemas import Authority, Citation

OFF_TOPIC = "off_topic"
THRESHOLD_MARGIN = 0.02  # headroom kept when only one side of the distribution is known
Search = Callable[["Probe", int], list[Citation]]


class Probe(BaseModel):
    question: str = Field(min_length=1, max_length=4_000)
    expect: list[str] | Literal["off_topic"]
    scopes: list[str] = Field(default_factory=list)
    layer: Authority = "rule"

    @field_validator("expect")
    @classmethod
    def _non_empty(cls, value: list[str] | str) -> list[str] | str:
        if isinstance(value, list) and not [v for v in value if v.strip()]:
            raise ValueError('list at least one expected source (path or glob), or use "off_topic"')
        return value

    @property
    def off_topic(self) -> bool:
        return self.expect == OFF_TOPIC


class Hit(BaseModel):
    source: str
    heading: str
    score: float


class ProbeResult(BaseModel):
    question: str
    expect: list[str] | Literal["off_topic"]
    hits: list[Hit]
    expected_rank: int | None = None  # 1-based position of the first expected hit; None: not in the top-k
    expected_score: float | None = None  # best score of an expected document (on-topic probes)
    top_score: float | None = None  # best score of any hit (what an off-topic probe leaks)

    @property
    def off_topic(self) -> bool:
        return self.expect == OFF_TOPIC


class Distribution(BaseModel):
    count: int
    min: float | None = None
    median: float | None = None
    max: float | None = None


class Threshold(BaseModel):
    value: float | None
    margin: float | None  # >0: gap between the distributions; <0: how far they overlap
    method: Literal["midpoint", "best_cut", "below_on_topic", "above_off_topic", "none"]


class CalibrationReport(BaseModel):
    current_threshold: float
    k: int
    probes: list[ProbeResult]
    on_topic: Distribution
    off_topic: Distribution
    suggested: Threshold
    hit_at_1: float | None  # share of on-topic probes whose first hit is an expected document
    hit_at_3: float | None
    coverage: float | None  # on-topic probes whose expected document clears the suggested threshold
    leaks: float | None  # off-topic probes with a hit at or above the suggested threshold
    current_coverage: float | None  # the same two, at the threshold in use now
    current_leaks: float | None
    warnings: list[str]


def load_probes(path: Path) -> list[Probe]:
    """Read a probes file (a JSON list); raises ValueError with a readable message when it is invalid."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: {exc}") from None
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{path}: expected a non-empty JSON list of probes")
    probes: list[Probe] = []
    for i, item in enumerate(raw):
        try:
            probes.append(Probe.model_validate(item))
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(p) for p in first["loc"]) or "probe"
            raise ValueError(f"{path}: probe {i}: {where}: {first['msg']}") from None
    return probes


def matches(source: str, patterns: Sequence[str]) -> bool:
    """Exact path or glob (`decisions/*.md`), compared case-sensitively like the stored sources."""
    return any(source == p or fnmatchcase(source, p) for p in patterns if p.strip())


def evaluate_probe(probe: Probe, hits: Sequence[Citation]) -> ProbeResult:
    ranked = [Hit(source=c.source, heading=c.heading, score=c.score) for c in hits]
    result = ProbeResult(
        question=probe.question,
        expect=probe.expect,
        hits=ranked,
        top_score=max((h.score for h in ranked), default=None),
    )
    if isinstance(probe.expect, list):
        expected = [i for i, h in enumerate(ranked) if matches(h.source, probe.expect)]
        if expected:
            result.expected_rank = expected[0] + 1
            result.expected_score = max(ranked[i].score for i in expected)
    return result


def distribution(scores: Sequence[float]) -> Distribution:
    if not scores:
        return Distribution(count=0)
    return Distribution(
        count=len(scores),
        min=round(min(scores), 4),
        median=round(statistics.median(scores), 4),
        max=round(max(scores), 4),
    )


def suggest_threshold(on_topic: Sequence[float], off_topic: Sequence[float]) -> Threshold:
    """A cut between the expected documents' scores and the off-topic scores.

    Separated distributions: the midpoint of the gap. Overlapping: the cut that maximises balanced accuracy
    (on-topic kept + off-topic rejected), ties broken towards the widest local gap. One side only: just
    below the on-topic minimum, or just above the off-topic maximum.
    """
    if on_topic and off_topic:
        low, high = max(off_topic), min(on_topic)
        if high > low:
            return Threshold(value=round((low + high) / 2, 4), margin=round(high - low, 4), method="midpoint")
        return Threshold(value=_best_cut(on_topic, off_topic), margin=round(high - low, 4), method="best_cut")
    if on_topic:
        return Threshold(
            value=round(max(0.0, min(on_topic) - THRESHOLD_MARGIN), 4), margin=None, method="below_on_topic"
        )
    if off_topic:
        return Threshold(
            value=round(min(1.0, max(off_topic) + THRESHOLD_MARGIN), 4), margin=None, method="above_off_topic"
        )
    return Threshold(value=None, margin=None, method="none")


def _best_cut(on_topic: Sequence[float], off_topic: Sequence[float]) -> float:
    scores = sorted(set(on_topic) | set(off_topic))
    cuts = [(a + b) / 2 for a, b in pairwise(scores)] or scores

    def quality(t: float) -> tuple[float, float]:
        kept = sum(s >= t for s in on_topic) / len(on_topic)
        rejected = sum(s < t for s in off_topic) / len(off_topic)
        gap = min((abs(s - t) for s in scores), default=0.0)
        return (kept + rejected) / 2, gap

    return round(max(cuts, key=quality), 4)


def build_report(results: Sequence[ProbeResult], current_threshold: float, k: int) -> CalibrationReport:
    on = [r for r in results if not r.off_topic]
    off = [r for r in results if r.off_topic]
    on_scores = [r.expected_score for r in on if r.expected_score is not None]
    off_scores = [r.top_score for r in off if r.top_score is not None]
    suggested = suggest_threshold(on_scores, off_scores)
    warnings = _warnings(on, off, on_scores, suggested, k)
    t = suggested.value
    return CalibrationReport(
        current_threshold=current_threshold,
        k=k,
        probes=list(results),
        on_topic=distribution(on_scores),
        off_topic=distribution(off_scores),
        suggested=suggested,
        hit_at_1=_share(on, lambda r: r.expected_rank == 1),
        hit_at_3=_share(on, lambda r: r.expected_rank is not None and r.expected_rank <= 3),
        coverage=None if t is None else _share(on, lambda r: _at_least(r.expected_score, t)),
        leaks=None if t is None else _share(off, lambda r: _at_least(r.top_score, t)),
        current_coverage=_share(on, lambda r: _at_least(r.expected_score, current_threshold)),
        current_leaks=_share(off, lambda r: _at_least(r.top_score, current_threshold)),
        warnings=warnings,
    )


def _at_least(score: float | None, threshold: float) -> bool:
    return score is not None and score >= threshold


def _share(items: Sequence[ProbeResult], test: Callable[[ProbeResult], bool]) -> float | None:
    return round(sum(map(test, items)) / len(items), 4) if items else None


def _warnings(
    on: Sequence[ProbeResult],
    off: Sequence[ProbeResult],
    on_scores: Sequence[float],
    suggested: Threshold,
    k: int,
) -> list[str]:
    warnings: list[str] = []
    missing = [r.question for r in on if r.expected_rank is None]
    if missing:
        warnings.append(
            f"{len(missing)} on-topic probe(s) did not find an expected document in the top {k}: "
            + "; ".join(q[:60] for q in missing[:3])
        )
    if suggested.margin is not None and suggested.margin <= 0:
        warnings.append(
            f"on-topic and off-topic scores overlap by {-suggested.margin:.2f}: no threshold separates them; "
            "the suggestion is the best compromise. Consider another embedding model or rewording the rules."
        )
    elif suggested.margin is not None and suggested.margin < 2 * THRESHOLD_MARGIN:
        warnings.append(f"the gap between on-topic and off-topic scores is only {suggested.margin:.2f}")
    if not off:
        warnings.append("no off_topic probes: the suggestion keeps recall but cannot measure false positives")
    if not on_scores:
        warnings.append("no on-topic probe found its expected document: the suggestion cannot keep recall")
    return warnings


def run_probes(probes: Sequence[Probe], search: Search, k: int) -> list[ProbeResult]:
    """Search each probe (the caller decides how: store, scopes, layer) and score the hits."""
    return [evaluate_probe(p, search(p, k)) for p in probes]


def render_text(report: CalibrationReport) -> str:
    """Human-readable report: one block per probe, then the distributions and the suggestion."""
    lines: list[str] = []
    for r in report.probes:
        if r.off_topic:
            verdict = (
                f"off-topic, best {r.top_score:.2f}" if r.top_score is not None else "off-topic, no hits"
            )
        elif r.expected_rank is None:
            verdict = f"MISS (not in top {report.k})"
        else:
            verdict = f"rank {r.expected_rank}, score {r.expected_score:.2f}"
        lines.append(f"- {r.question[:90]}  [{verdict}]")
        for i, h in enumerate(r.hits[:3], 1):
            mark = "*" if isinstance(r.expect, list) and matches(h.source, r.expect) else " "
            lines.append(f"    {i}.{mark} {h.score:.2f}  {h.source}  ({h.heading[:50]})")
    lines.append("")
    lines.append(f"on-topic  (expected doc) {_fmt(report.on_topic)}")
    lines.append(f"off-topic (best hit)     {_fmt(report.off_topic)}")
    s = report.suggested
    if s.value is not None:
        gap = f", margin {s.margin:+.2f}" if s.margin is not None else ""
        current = f"current {report.current_threshold:.2f}"
        lines.append(f"suggested EMBEDDING_MIN_SCORE={s.value:.2f} ({s.method}{gap}); {current}")
    lines.append(f"hit@1 {_pct(report.hit_at_1)}  hit@3 {_pct(report.hit_at_3)}")
    lines.append(f"at the suggestion: coverage {_pct(report.coverage)}  off-topic leaks {_pct(report.leaks)}")
    lines.append(
        f"at the current {report.current_threshold:.2f}: coverage {_pct(report.current_coverage)}  "
        f"off-topic leaks {_pct(report.current_leaks)}"
    )
    lines.extend(f"warning: {w}" for w in report.warnings)
    return "\n".join(lines)


def _fmt(d: Distribution) -> str:
    if not d.count:
        return "n=0"
    return f"n={d.count}  min {d.min:.2f}  median {d.median:.2f}  max {d.max:.2f}"


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value:.0%}"
