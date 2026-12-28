---
title: Knowledge base
description: Rules and context layers, scopes for teams and projects, authority front matter and incremental ingest.
---

The knowledge base is a folder of Markdown files: ADRs, runbooks, coding standards, decision registers,
an Obsidian export. verdict-agent splits each file into sections by heading, embeds them with a
multilingual model and searches them for every question. Documents and questions can be in any of about
50 languages, and a Polish question finds an English rule.

## Rules and context

Every document belongs to one of two layers. **Only rules can ground a verdict.**

| Layer | Holds | In a verdict |
| --- | --- | --- |
| `rule` (default) | ADRs, standards, decision registers, runbooks, human rulings | Cited in `citations`; a basis for APPROVED or REJECTED |
| `context` | PR descriptions, reviews, open questions, backlog tasks, bot comments | Shown to the model in a separate, labelled block and returned in `context_used`; never a basis |

Mark a document in its front matter:

```yaml
---
authority: context
---
# PR 412: retry the webhook client
```

or set a default per folder with `KNOWLEDGE_CONTEXT_SCOPES=payments/prs,payments/reviews`. Unmarked
documents elsewhere are rules.

Who wrote a document decides whether its front matter can make it a rule inside a context folder:

| Front matter | Outside `KNOWLEDGE_CONTEXT_SCOPES` | Inside, file in `KNOWLEDGE_DIR` or a human ruling | Inside, uploaded (API, UI, `verdict ingest`) |
| --- | --- | --- | --- |
| none | `rule` | `context` | `context` |
| `authority: context` | `context` | `context` | `context` |
| `authority: rule` | `rule` | `rule` | `context`, with a warning in the ingest result |

An uploaded PR description or review cannot promote itself to a rule. To keep a rule inside a context
folder, put the file in the server's `KNOWLEDGE_DIR`, which only the operator writes.

### Documents with prompt-injection markers

Every document is scanned at ingest, after redaction, with the same markers that escalate a request
("ignore previous instructions", "note to the AI", a forged `</untrusted_context>`, ...). A flagged
document is stored as `context` and **never retrieved**: it cannot ground a verdict, it never reaches the
model, and the investigation tools cannot open it. It is not dropped silently:

- the ingest result lists its `injection_markers` and a warning, and counts it in `flagged`;
- `GET /api/v1/knowledge` and the Knowledge tab show it with its markers;
- the server logs `knowledge_injection_flagged`;
- a verdict whose question matches it names it in `warnings`. The verdict is still decided from the rules,
  because the request itself is clean.

Fix the document (or remove it) and ingest it again: it becomes a rule or context as usual. A document
that only *describes* injection, quoting such a phrase, is flagged too; reword the quote.

Background is used only when a request names where to take it from, with `context_scopes`. An answer
found only in background escalates (`no rule document above the score threshold; only additional context
matched`), and so does a verdict whose model cited only background.

## Scopes

One deployment can serve many teams. Each folder is a **scope**:

```text
knowledge/
  ADR-001-tech-stack.md          company-wide: every request sees it
  CODING-STANDARDS.md
  payments/                      scope "payments"
    RUNBOOK-payment-gateway-502.md
    checkout/                    scope "payments/checkout"
      ADR-007-cart-locking.md
  mobile/                        scope "mobile"
```

- A request with `"scopes": ["payments/checkout"]` sees `payments/checkout/` and below, every folder above
  it (`payments/`) and the company-wide root. It never sees `mobile/`: team rules sit on top of shared
  standards.
- Several scopes (up to 10) give the union of what each one sees. No `scopes` means the whole base.
- Names are folder paths, case-insensitive. If none of the requested scopes has documents, the verdict
  escalates: a typo must not answer from the other rules. If only some are missing, the verdict is decided
  from the scopes that exist, and `warnings` names the missing ones. A `context_scopes` entry with no documents, or with only rule
  documents, does not escalate: there is simply no background from it, and the verdict says so in
  `warnings` (and in the `retrieve_context` trace step), so a typo there is visible too.
- A malformed name (`..`, a slash inside a segment, a leading dot) is rejected with a 422 before anything
  runs, in `scopes` and `context_scopes` alike.
- `GET /api/v1/knowledge/scopes` (MCP: `list_scopes`) lists the scopes with their document counts, split
  into `rules` and `context`. A scope with `rules: 0` holds only background: name it in `context_scopes`.
- Scopes are about relevance, not access control: any API key can query any scope.

Folder and file names may use any Unicode letters (`zespół/_wspólne/Decyzje-ąę.md`):

- A scope segment or an uploaded file name starts with a letter, a digit or `_`, then may also contain `.`,
  `-`, spaces and combining marks. Segments are at most 64 characters, scopes 200, file names 154.
- Rejected: `/` and `\` inside a name, `..`, a leading `.` or `-`, control and invisible characters, and
  look-alike slashes. Uploads take bare `*.md` file names, no paths.
- Names are NFC-normalised, so a decomposed `ą` from macOS and the composed one are the same scope. Scopes
  are lower-cased; document paths keep their case. `exclude_sources` patterns are matched the same way.

## The question's own source

If the knowledge base also indexes your PRs, issues or task exports, the document a question comes from is
its own closest match, and would "ground" the verdict in the question itself. Pass it in
`exclude_sources` (paths or globs, up to 20, e.g. `prs/pr-412-*`) and put its text in `context` instead.

The verdict lists the documents the patterns actually matched in `excluded_sources` (sorted, at most 50;
the `retrieve_context` trace step has the full count). An archive of verdicts can therefore show that the
question's own source did not influence the decision, and an empty list for a non-empty `exclude_sources`
tells you a pattern matched nothing.

## Getting documents in

| How | When |
| --- | --- |
| `KNOWLEDGE_DIR` (default `knowledge/`) | Indexed on every start (`SEED_ON_STARTUP=true`) |
| `verdict reindex --prune --url ...` or `POST /api/v1/knowledge/reindex?prune=true` | After a pipeline updated `KNOWLEDGE_DIR` in place |
| `verdict ingest ./folder --url ... [--scope payments]` | An external base, such as an Obsidian vault |
| `POST /api/v1/knowledge` (Markdown upload) or the UI's Knowledge tab | Single files; the UI needs an admin key |

**Ingest is incremental.** Each document is stored with a content hash, so a restart or a re-index embeds
only new or changed documents. With `prune`, documents whose file left `KNOWLEDGE_DIR` are removed too.
Uploads and human rulings are never pruned, and an empty `KNOWLEDGE_DIR` never prunes anything. A pipeline
can therefore rebuild the knowledge base after every merge and re-index in seconds.

Writes need an API key; in the UI they need an admin key from `VERDICT_API_KEYS`. The knowledge base is
the policy that drives decisions, so writing to it is guarded like changing policy.

See [Writing a knowledge base](/verdict-agent/guides/writing-a-knowledge-base/) for what makes documents
easy to cite.
