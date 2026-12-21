---
title: Retrieval and citations
description: How passages are chosen, how many each document may contribute, and how much text reaches the model.
---

## How passages are chosen

For each question verdict-agent searches the rule layer with several queries: the title and question, the
options, and the start of the `context` (the first `RETRIEVAL_QUERY_CHARS`, 1,500 by default). A model
without tool calling (a CLI provider) also gets one query per file the diff touches, because no
investigate step will follow. Each query returns up to
`RETRIEVAL_K` passages above the embedding model's score threshold. Passages are ranked by similarity
(cosine of the embeddings); one passage per section (file and heading) survives, the best-scoring one.

During **investigate** the model can search again with its own queries (`search_knowledge_base`), and
those results join the same pool.

No passage above the threshold means no grounding, and the verdict escalates.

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
