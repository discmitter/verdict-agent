# Technical editing of the AI-generated code

The first version of this repository was written by three AI coding agents working in parallel (core + RAG,
graph + API, UI + CLI + evals). A technical-editing pass then reviewed the result as a skeptical senior
engineer would review a junior's PR: run it for real, measure rather than trust, and fix one defect per
commit, each with a regression test where one can be written.

## Findings and fixes

| Finding | LLM failure mode | Severity | Fix commit |
| --- | --- | --- | --- |
| fastembed grounding threshold 0.55 let the off-topic "CSS framework" question count as grounded, so it was **APPROVED** in production | A made-up magic number for the real model, and an eval gate that only ran the hashing test embedder | High | `043a708` |
| The same source/heading appeared several times in search results and tool citations | Deduplication written once downstream (graph) instead of at the source (store) | Low | `45e61dc` |
| Engine logs on stdout, patched in the CLI with `redirect_stdout` | A rule applied by rote ("12-factor: log to stdout"), then a call-site workaround that relied on lazy stream binding | Medium | `774fb48` |
| pytest-asyncio deprecation warning on every run | Config copied from an older library version | Low | `6041892` |
| Anonymous public-UI visitors could upload Markdown or resolve escalations, writing the policy that grounds future verdicts (knowledge-base poisoning) | Auth added to the API router only; the in-process UI path bypassed it | High | `ff45b46` |
| `X-Forwarded-For` trusted unconditionally: rotating the header bypassed API and UI rate limits | Deployment assumption ("there is always one proxy") hard-coded as security logic | Medium | `c66ab85` |
| Email redaction regex was O(n²): about 3 s of CPU per 60k-char field (ReDoS) | Textbook regex with unbounded `+`, never tested on adversarial input size | High | `65b966b` |
| Delimiter escape was exact-case and covered one tag: `</UNTRUSTED_CONTEXT>`, `< /untrusted_context>`, and `</knowledge>` in KB text could break out | Security control done with `str.replace`, without thinking about how a model tokenizes variants | High | `7aaa2e1` |
| Synchronous fastembed/Qdrant/sqlite/file IO inside `async def` nodes and tools froze the event loop for every verdict | `async` used for its look, with blocking work left in the bodies | High | `944c005` |
| Mutable action tags (`@v4`, third-party `@v6`) in jobs holding secrets; GITHUB_TOKEN persisted in the checkout that pushes to HF | Copy-pasted workflow snippets that skip supply-chain hygiene | Medium | `9671b22` |
| `str(exc)` from provider/Qdrant errors returned in the verdict (API, UI, PR comment) | Implementing "never return a 500" by putting the raw exception message into the user-facing result | Medium | `e71f281` |
| Idempotency store kept every client-chosen key for 24 h, with no size cap | Eviction by TTL only, which assumes well-behaved clients | Medium | `7fd570f` |
| `PUBLIC_DEMO` documented as a safety switch but never read by any code | Configuration and docs describing a control that was never implemented | Medium | `9c2aaf2` |
| Offline fallback got `max_iterations - len(tool_calls)` rounds, i.e. often zero | Unit mismatch: subtracting a count of calls from a count of rounds | Low | `313ccbf` |

Checked and found fine: `permissions: contents: read` everywhere, no `${{ github.event.* }}` in `run:`,
constant-time API-key compare, rate-limiter key pruning, lock-protected engine singleton, path-traversal
checks on uploads.

## Review checklist for AI-generated code

- **Measure every threshold with the production component.** Score cutoffs, confidence gates and timeouts
  tuned against a test double are guesses. Run the eval gate with the real embedder or model in CI.
- **Feed every security control adversarial variants.** Try case, whitespace, encoding and size variants
  (60k-char near-miss strings for regexes, `</TAG >` spellings for delimiters). A control is only as good as
  its least-tested input.
- **Follow each untrusted write path to its sink.** Ask who can write data that later steers decisions
  (KB uploads, human rulings, headers like `X-Forwarded-For`), then check that *every* entry point
  (API, UI, CLI) enforces the same boundary.
- **Treat `async def` as a claim to verify.** Grep async bodies for sync IO (embedders, vector stores,
  sqlite, file writes) and prove the loop stays responsive with a heartbeat test.
- **Bound everything keyed by client input, and redact everything returned to clients.** Caches, rate-limit
  maps and idempotency stores need size caps. Exception text belongs in logs, not responses.
