---
title: Retrieval and citations
description: How passages are chosen, how many each document may contribute, and how much text reaches the model.
---

## How passages are chosen

For each question verdict-agent searches the rule layer with several queries: the title and question, the
options, and the start of the `context` (the first `RETRIEVAL_QUERY_CHARS`, 1,500 by default). A model
without tool calling (a CLI provider) also gets one query per file the diff touches, because no
investigate step will follow. Each query returns up to
`RETRIEVAL_K` passages above the embedding model's score threshold. Passages are ranked by their score;
one passage per section (file and heading) survives, the best-scoring one.

During **investigate** the model can search again with its own queries (`search_knowledge_base`), and
those results join the same pool.

No passage above the threshold means no grounding, and the verdict escalates.

## What the question matched grounds the verdict

Every citation records which queries found it, in `matched_by`: `question` (title and question),
`options`, `tool` (a search the model or the tool plan ran), `context` (the start of the context) and
`path` (a file the diff touches). The last two come from the request's context, not the question.

That distinction matters when several questions share one context, as when an agent asks about one pull
request several times. The context query then finds the same rules with the same score every time, also
for a question those rules have nothing to do with. And a long context query scores systematically higher
than a short question, so the two scores are not comparable. Therefore:

- **Ranking:** rules the question matched come first; scores only order citations within each group. A
  rule found by both keeps the question's score, so the shown score says how well it answers the question.
- **Grounding:** an `APPROVED` or `REJECTED` needs at least one rule the question matched. A rule found
  only through the context is shown to the model as related (marked "matched the context, not the
  question"), but alone it escalates: `insufficient grounding: rules matched only through the context (…),
  none for the question`.
- **The model's basis:** if the model cites only such rules although the question matched others, the
  verdict escalates too (`no basis for the question: …`).
- **Returned citations:** the ones the model cited; when it cited none, the ones the question matched.

```json
{"source": "rules/feature-flags.md", "heading": "Legacy feature flags", "score": 0.75, "matched_by": ["context"]}
```

## Hybrid search: meaning and exact words

A small multilingual embedding model understands meaning, but a short question ("Can a bot merge without
the author?") or a code name (`RetryBudget`, `max_pool_size`) gives it little to work with. So retrieval is
**hybrid** by default (`RETRIEVAL_MODE=hybrid`):

- Every passage is stored with two vectors: the dense embedding and a sparse BM25 vector over its words.
- Code identifiers count twice over: the whole name (`retrybudget`) and its parts (`retry`, `budget`), split
  at camelCase, PascalCase and snake_case. "max pool size" finds `MaxPoolSize`, and the exact name finds it
  better.
- Words are compared without diacritics and by their first six letters, so "zmergować" matches
  "zmergowania" and "drawdowns" matches "drawdown". This works the same in every language (no stemmer
  is needed, and none exists for Polish).
- Candidates come from both vectors. Each is scored as **cosine + `HYBRID_LEXICAL_WEIGHT` × the share of
  the question's terms it contains** (weight 0.15). The score stays on the cosine's scale, so the
  embedding model's threshold keeps its meaning: an off-topic question shares no terms with your rules and
  scores exactly as before.

Measured on the multilingual model: questions about a rule by its code name, and short Polish questions,
reached the threshold in 12 of 12 cases instead of 9 of 12, and no off-topic question was grounded.
`RETRIEVAL_MODE=dense` turns the lexical side off (cosine only).

## At most two citations per document

A long document with many matching headings would otherwise fill every citation slot and hide the other
documents that apply. `MAX_CITATIONS_PER_SOURCE` (default 2) caps how many passages one file may
contribute. The cap keeps a document's **best-scoring** passages, not its first ones, and the search looks
past documents at their cap, so the next documents get their turn.

| Limit | Default |
| --- | --- |
| Citations per verdict | 6 (8 for a CLI provider, which gets its context up front) |
| Citations per document | `MAX_CITATIONS_PER_SOURCE` = 2, in each layer |

Rules and background are capped separately, so the cap never replaces a rule citation with background.

## Short rules reach the model whole

A rule, its rationale and "how to apply" are often longer than one chunk, and the cut-off part is often
the one that decides the case. So a rule document of at most `SECTION_CHARS` (2,000 characters) is cited
**once and whole**. In a longer document, the whole matched section is used if it fits; otherwise the
citation keeps one chunk of `SNIPPET_CHARS` (600). Background always gets one chunk per passage.
`SECTION_CHARS=0` turns this off.

## How much of your context the model sees

| Setting | Default | Limits |
| --- | --- | --- |
| Request schema | 60,000 | `context` characters a request may carry; more is a 422 |
| `PROMPT_CONTEXT_CHARS` | 20,000 | Leading characters of the redacted `context` that go into the prompt |
| `RETRIEVAL_QUERY_CHARS` | 1,500 | Leading characters of `context` used as a search query |

A longer `context` is never cut silently. The verdict carries `context_truncated_at` (how many characters
the model saw), the `redact_input` trace step says `first N of M chars`, the prompt tells the model it sees
a prefix, and the PR comment ends with a note for its reader. Put the most relevant part of a long diff or
log first, or split the question.

All of these are operator settings; see [Configuration](/verdict-agent/reference/configuration/).

## Choosing an embedding model

The default, `paraphrase-multilingual-MiniLM-L12-v2-int8`, covers about 50 languages and fits a 1 GiB
container. Thresholds are model-specific and measured: a model outside the calibrated list refuses to
start without `EMBEDDING_MIN_SCORE`. Changing `EMBEDDING_MODEL` builds a new collection and re-indexes;
the old one stays, so switching back is instant.

The shipped thresholds are 0.35 for the multilingual models and 0.65 for `BAAI/bge-small-en-v1.5`. The
multilingual one was measured with hybrid retrieval on 43 on-topic questions (English and Polish, short
questions, code identifiers) and 15 off-topic ones: the right rule scored 0.40-0.83, off-topic questions
at most 0.305, and 0.35 sits in the middle of the gap. Your base differs: measure it with
[`verdict calibrate`](/verdict-agent/guides/calibrate-retrieval/) and set `EMBEDDING_MIN_SCORE` to what it
suggests. Too high, and real questions escalate with `insufficient grounding`; too low, and off-topic
questions get grounded in some rule.

The hybrid layout is a new collection too (`knowledge_<model>_<dim>_v2`). On the first start after the
upgrade, an existing index is copied into it: the dense vectors are reused and the sparse ones computed from
the stored text, so uploaded documents and human rulings carry over without re-embedding. The old collection
is left in place for a rollback; delete it once you are settled.
