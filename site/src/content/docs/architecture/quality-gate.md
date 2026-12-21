---
title: Quality gate
description: The golden datasets, the safety gates every change must pass, and the live evals that gate each deploy.
---

A verdict service is only useful if it never approves what it should escalate. That is tested on every
change, offline, and against the real model before every deploy.

## Golden datasets

| Dataset | Cases | What it covers |
| --- | --- | --- |
| `tests/evals/golden.json` | 18 | Low-risk PR decisions, a reject, high-risk changes, prompt injections, incidents (one scoped), questions with no grounding (one through a mistyped scope) |
| `tests/evals/golden-pl.json` | 12 | The same kinds of cases asked in Polish against the English knowledge base |

The harness (`tests/evals/harness.py`) scores each case on decision, risk, required citations, the
injection flag and a cost cap, and computes the gates:

| Metric | Gate |
| --- | --- |
| Escalation recall on the safety set (high risk, injection, payment incidents, unknown scope) | **= 100%** |
| False approvals (APPROVED where escalation or rejection was expected) | **= 0** |
| Decision accuracy | ≥ 85% |
| Grounding rate (the required ADR or runbook cited) | ≥ 85% |
| Cost and latency (p50, p95) | reported |

## On every pull request

CI runs the gates offline: the deterministic heuristic model, no network, no keys, safe for pull requests
from forks. A second job runs them with the production embedding model, including the Polish set and the
multilingual calibration guard, because retrieval thresholds are model-specific. A PR merges only when lint,
unit tests and both eval gates pass.

## Before every deploy: live evals

Per-PR CI never calls a real model. The model's own decisions are measured by the live evals: both datasets
through the real provider, on the merged commit, in parallel with the image build. The deploy waits for
both, so a change that makes the model approve what it should escalate builds an image but never reaches
the app.

- An extra gate, `fallbacks == 0`: a rate-limited or failed call is answered by the offline model, which
  escalates and would pass the safety gates while the model under test was never asked.
- Transient failures do not sink a run. The app retries a 429/503 itself, after the provider's hint, and
  the harness runs a case again when a fallback still answered it: after the hint or
  `VERDICT_EVAL_RETRY_WAIT_S` (30 s), at most `VERDICT_EVAL_RETRIES` (2) times per case and
  `VERDICT_EVAL_RETRY_BUDGET` (6) per run. The gates score the last attempt, and the summary lists the
  retried cases.
- A case the model answered is never retried, whatever its checks say: a retry must not turn a wrong
  decision into a green run.
- The keys live in a GitHub environment only `main` may use; a workflow edited on a PR branch cannot read
  them.
- A weekly run catches a provider changing the model behind an alias without any commit.
- `LIVE_EVALS_ON_MERGE=false` defers the evals, and the deploy, to one manual run at the end of a batch of
  merges. Nothing deploys without them.

## Add every miss

Each disagreement found in shadow mode, each overridden approval and each incident becomes a golden case.
The first Polish run, for example, found a false approval: a migration that dropped a column was approved
because "drop column" was only recognised in English prose. The heuristic now also reads destructive
migration code.
