---
title: Escalations and ADR write-back
description: Resolve escalated verdicts in the UI or over the API, and turn human rulings into ADRs the next verdict can cite.
---

An ESCALATED verdict waits for a person. Resolving it records the ruling and, by default, writes it back
to the knowledge base as an ADR, so the same question resolves itself next time.

## Where escalations show up

- The **Escalations** tab of the UI lists them with the options, the recommendation and the citations.
  Resolving there needs an admin key from `VERDICT_API_KEYS`.
- `GET /api/v1/verdicts?escalated_only=true` lists them over the API.
- Your loop posted `pr_comment_markdown` on the PR and labelled it `needs-human` (see [CI](/verdict-agent/guides/ci/)).

## Resolve over the API

```bash
curl -sS -X POST "$VERDICT_URL/api/v1/verdicts/$VERDICT_ID/resolve" \
  -H "X-API-Key: $VERDICT_API_KEY" -H "Content-Type: application/json" \
  --data '{"chosen_option": "Add /api/v2 with a 90-day deprecation", "note": "v1 is frozen", "resolved_by": "alice"}'
```

Only ESCALATED verdicts can be resolved. The response is the verdict with `resolution`, the rendered
`adr_markdown`, `adr_source` (where it was indexed) and `adr_path` (the file written).

## What happens to the ruling

| Setting | Effect |
| --- | --- |
| `ADR_WRITEBACK=true` (default) | The ruling is rendered as an ADR, indexed as a `rule` under `decisions/<first scope>/ADR-HUMAN-<id8>.md` and written to that path under `DATA_DIR`. Future verdicts cite it |
| `ADR_WRITEBACK=false` | Nothing is written or indexed. The ruling stays on the verdict, and `adr_markdown` is still returned, so you can copy it into your own decision register |
| `ADR_TEMPLATE_PATH` | Your own Markdown template instead of the built-in one |

Use `ADR_WRITEBACK=false` when your project keeps its own decision register and you do not want a second
copy. Record [feedback](/verdict-agent/concepts/feedback/) as well if you want the agreement statistics:
`resolve` and feedback are independent.

## Your own ADR template

`ADR_TEMPLATE_PATH` points at a Markdown file in Python `string.Template` syntax
([example](https://github.com/discmitter/verdict-agent/blob/main/examples/adr_template.md)):

| Placeholder | Value |
| --- | --- |
| `$adr_id` | `ADR-HUMAN-<first 8 characters of the verdict id>` (also the file name) |
| `$verdict_id` | Full verdict id |
| `$title`, `$mode` | The verdict's title and mode |
| `$decision`, `$chosen_option` | The human's ruling |
| `$note`, `$resolver`, `$date` | The rationale, `resolved_by`, the date (UTC, `YYYY-MM-DD`) |
| `$scope`, `$scopes` | The first scope (where the file lands) and all scopes |
| `$reasoning`, `$recommendation`, `$escalation_reason` | What the agent said and why it escalated |
| `$sources` | The verdict's citations as a Markdown list |

- Unknown placeholders stay as they are, and `$$` is a literal `$`: a template never fails at resolve time.
- The template is read once at startup. A missing, empty or over-64 KB file, or front matter with
  `authority:` other than `rule`, stops the engine from starting, so a broken template is found at deploy
  time, not on the first ruling.
- The rendered ADR is untrusted text: it is redacted and chunked like any other upload before it is indexed.

## Persistence

Rulings live under `DATA_DIR/decisions/` and are re-indexed on every start. On a host with an ephemeral
disk they are lost with the replica, so commit the important ones to your knowledge base repository.
