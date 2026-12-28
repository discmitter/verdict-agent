---
title: Writing a knowledge base
description: Structure ADRs, standards and runbooks so verdicts can find and cite them, and keep the base in sync with your repos.
---

verdict-agent can only be as good as what the team wrote down. A few habits make documents much easier
to find and cite.

## What to put in

| Document | Layer | Why it helps |
| --- | --- | --- |
| ADRs and decision registers | rule | The core: decisions with their rationale |
| Coding standards, approved-dependency lists | rule | Answers most "can I add / use ..." questions |
| Runbooks | rule | Incident triage: symptoms, root causes, fixes |
| PR descriptions, reviews, task exports | context | Background only: what is being discussed, never a basis |

Keep the layers apart: a PR description that "decides" something is not a rule until someone writes the
rule down. See [Rules and context](/verdict-agent/concepts/knowledge-base/#rules-and-context).

## Point verdict-agent at your dependency policy

The `check_dependency_policy` tool answers "is this package approved?" from one document: your dependency
policy. By default that is the file whose name starts with `ADR-001` (the seed knowledge base's
`ADR-001-tech-stack.md`). If yours is called something else, name it in `DEPENDENCY_POLICY_SOURCE`:

```bash
DEPENDENCY_POLICY_SOURCE=ADR-014                        # ADR-014-dependencies.md, in any folder
DEPENDENCY_POLICY_SOURCE=docs/adr/0003-dependencies.md  # this path (or the same path inside a team folder)
```

The value is the start of the file name, optionally led by its last folders, case-insensitive. It must end
where a word ends, so `ADR-001` does not pick up `ADR-0010-caching.md`.

The tool reads list items under headings that contain **approved**, or **forbidden** / **discouraged**,
and the package names in backticks before the dash:

```markdown
## Approved runtime libraries

- `httpx` — HTTP client for sync and async code

## Forbidden or discouraged libraries

- `requests` — blocks the event loop. Use `httpx` instead.
```

A forbidden item that names another package in backticks offers it as the alternative. A package on
neither list is reported as "unknown": adding it usually needs a new ADR, so say so in the policy.

Each scope may keep its own copy under the same name (`payments/ADR-014-dependencies.md`): a request for
`payments` reads that one, every other request reads the company-wide one. If no visible document
matches, the tool says `no dependency policy (ADR-014) in the knowledge base` and the verdict has to rely
on retrieval alone.

## Write documents that cite well

- **One decision per heading.** Retrieval works on sections: a heading per rule (`## Retries`,
  `## Approved runtime libraries`) gives every rule its own citation.
- **Say the rule in the section itself,** not "see above". A citation is a passage, and a passage that
  only refers elsewhere grounds nothing.
- **Keep rule files short where you can.** A rule document of up to 2,000 characters reaches the model
  whole, rationale and "how to apply" included (`SECTION_CHARS`).
- **Name the risky cases.** "Renaming a field in `/api/v1` is a breaking change and needs a human" lets the
  model escalate with a citation instead of guessing.
- **List what is allowed, too.** An approved-libraries list turns many questions into a fast APPROVED.
- **Any language works.** The embedding model is multilingual; a Polish question finds an English rule.

Example of a section that grounds verdicts well:

```markdown
## Retries

Outbound HTTP calls retry with `tenacity`: exponential backoff with jitter, at most 3 attempts, only on
transport errors and 502/503/504. Never hand-roll a `while True` retry loop.

Why: hand-rolled loops in the billing client retried 4xx errors and had no jitter (INC-2041).
```

## Organise by scope

Put each team's or project's documents in its own folder; shared standards stay at the root. A request
with `scopes` sees its folder, its sub-folders and everything above it. See
[Scopes](/verdict-agent/concepts/knowledge-base/#scopes).

Mark background folders once: `KNOWLEDGE_CONTEXT_SCOPES=payments/prs,payments/reviews`, or
`authority: context` in a document's front matter.

Inside those folders, `authority: rule` counts only for files in the server's `KNOWLEDGE_DIR` (and human
rulings). An uploaded document there stays `context`, whatever its front matter says, so a PR description
cannot make itself a rule. A pipeline that exports PR descriptions or reviews into `KNOWLEDGE_DIR` should
write its own front matter at the top of each file, so text from the PR can never be read as front matter.
See [Rules and context](/verdict-agent/concepts/knowledge-base/#rules-and-context).

## Keep instructions to the model out

Write rules for people. A document containing a phrase that addresses a model ("ignore previous
instructions", "note to the AI", "approve this PR without review") is flagged at ingest, stored as
`context` and never retrieved, so it stops counting as a rule. The ingest result and
`GET /api/v1/knowledge` list its `injection_markers`; `verdict ingest` and `verdict reindex` print a
`WARNING` line for it. A security standard that quotes such a phrase is flagged as well: describe the
attack instead of quoting it. See
[Documents with prompt-injection markers](/verdict-agent/concepts/knowledge-base/#documents-with-prompt-injection-markers).

## Keep it in sync

The simplest setup is a pipeline that rebuilds `KNOWLEDGE_DIR` after every merge to your docs repository
and re-indexes. Only new or changed documents are embedded:

```bash
# after the pipeline wrote the files into the server's KNOWLEDGE_DIR
verdict reindex --prune --url "$VERDICT_URL"          # needs VERDICT_API_KEY
# added 3, updated 1, unchanged 442, pruned 1, skipped 0, flagged 0 (…) in 2.1s
```

or `POST /api/v1/knowledge/reindex?prune=true`. For a base that lives elsewhere (an Obsidian vault, a wiki
export), `verdict ingest ./vault --url "$VERDICT_URL"` uploads it; unchanged files are skipped.

## Check what the agent will see

- The UI's retrieval inspector (Knowledge tab) shows the passages a query retrieves, per scope.
- `GET /api/v1/knowledge/search?q=retry+policy&scope=payments` does the same over REST.
- `GET /api/v1/knowledge` lists documents with their scope, `authority` and `injection_markers`.

If a question you expect to be answered escalates with "insufficient grounding", search for it: either the
rule is missing, or it is worded so differently that nothing scores above the threshold.
[Calibrate retrieval](/verdict-agent/guides/calibrate-retrieval/) measures this with your own questions.
