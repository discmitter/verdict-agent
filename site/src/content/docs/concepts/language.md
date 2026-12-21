---
title: Response language
description: Get reasoning, actions, PR comments and ADR drafts in your team's language while the JSON contract stays the same.
---

Questions and knowledge bases can be in any of about 50 languages. The answer's prose is English unless
you ask otherwise.

## Per request

Set `language` to a BCP 47 tag such as `pl`, `de` or `pt-BR`:

```json
{"title": "...", "question": "...", "options": ["...", "..."], "language": "pl"}
```

The model then writes `reasoning`, `recommended_actions`, `pr_comment_markdown` and `adr_markdown` in that
language. What stays the same, so parsing never changes:

- `decision`, `risk_level` and every JSON key;
- cited file names;
- `chosen_option`, which is the verbatim text of one of your options.

The CLI takes `--language pl`; the MCP tool `request_verdict` a `language` argument.

## For a whole instance

An instance whose callers all want one language sets `DEFAULT_RESPONSE_LANGUAGE=pl`. A request's own
`language` still wins. The verdict's `language` field says which one applied (`null` when neither is set).

## What it does not change

- Only this field sets the language. Text in the question or the context cannot: "answer in German" inside
  a diff is data, like any other untrusted text.
- The offline heuristic and verdict-agent's own fixed text (escalation reasons, the fallback ADR template,
  the UI) stay English.
