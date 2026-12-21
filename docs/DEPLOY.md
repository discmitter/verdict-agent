# Deploying verdict-agent for free (GitHub + Azure Container Apps)

Hosting costs $0 inside Azure's monthly free grant; LLM spend is optional and capped by you (the service runs
keyless on the offline heuristic provider, or on the Gemini free tier). Keyless, every verdict escalates
unless you set `HEURISTIC_MAY_RESOLVE=true` for a showcase demo.

```
git push -> CI (lint, tests, eval gate) -> deploy-azure: build image -> ghcr.io (public, free)
                                                      -> OIDC login -> az containerapp update -> /healthz smoke test
```

> Why not Hugging Face Spaces? Since 2026 new Docker/Gradio Spaces require a paid plan. The image is a plain
> OCI container, so Cloud Run, Render or Koyeb work too (see the end of this page).

## What is free, and the catches

| Piece | Free allowance | Catch |
| --- | --- | --- |
| GitHub repo + Actions + GHCR | unlimited for public repos | the image must be public so Azure can pull it without credentials |
| Azure Container Apps (Consumption) | 180k vCPU-s, 360k GiB-s, 2M requests per month per subscription | ≈100 active hours at 0.5 vCPU / 1 GiB; scale to zero ⇒ 20-60 s cold start |
| Container Apps environment | $0 when created without Log Analytics | logs via `az containerapp logs show` (live stream) instead of queries |
| Azure subscription | free account / Visual Studio credits | needs a card on a free account; set a budget alert anyway |
| Gemini API (optional) | free tier | rate-limited; Anthropic is paid (set a spend limit in the Console) |
| Langfuse Cloud Hobby (optional) | free | 50k observations / month |

## 1. Push to GitHub (builds the image)

```bash
gh repo create verdict-agent --public --source . --push
```

CI runs; when it is green, **Deploy to Azure Container Apps** builds and pushes
`ghcr.io/<owner>/verdict-agent:latest` (+ `sha-<commit>`). The Azure part is skipped with a notice because it is
not configured yet - that is expected.

Make the package public once: GitHub → your profile → **Packages** → `verdict-agent` → **Package settings** →
**Change visibility** → Public.

## 2. Create the Azure resources (one script, Azure Cloud Shell)

Open <https://shell.azure.com> (Bash) and run:

```bash
curl -fsSL https://raw.githubusercontent.com/<owner>/verdict-agent/main/deploy/azure-setup.sh -o azure-setup.sh
GITHUB_REPO=<owner>/verdict-agent bash azure-setup.sh        # default LOCATION=polandcentral
```

It asks (hidden input) for an Anthropic and/or Gemini key - press Enter to skip and run keyless - and creates:
resource group `verdict-agent-rg`, a Container Apps environment without Log Analytics, the Container App
(0.5 vCPU / 1 GiB, scale 0..1, HTTPS ingress on port 7860) with secrets `VERDICT_API_KEYS`, LLM keys and
`DAILY_BUDGET_USD=1`, and an Entra app with a **GitHub OIDC federated credential** limited to the `production` environment (plus same-repo PR previews) and the
Contributor role on that resource group only. It prints the demo URL, the API key (shown once) and five
`gh variable set ...` commands.

Re-running the script is safe (it updates instead of creating, and restarts the revision so new secrets
apply); use it to change LLM keys. It also runs locally (Git Bash / Linux / macOS) after `az login`, e.g.
`SECRETS_FILE=private/azure.local.env SET_GH_VARS=1 GITHUB_REPO=... bash deploy/azure-setup.sh`.

`RequestDisallowedByAzure ... not accepting new customers`: popular regions (e.g. West Europe) may refuse
new/trial subscriptions. Delete the empty resource group (`az group delete -n verdict-agent-rg`) and re-run
with another `LOCATION` (polandcentral, swedencentral, northeurope).

## 3. Connect GitHub to Azure

Run the printed `gh variable set` commands on your machine (`AZURE_CLIENT_ID`, `AZURE_TENANT_ID`,
`AZURE_SUBSCRIPTION_ID`, `ACA_RESOURCE_GROUP`, `ACA_APP`). These are variables, not secrets: with OIDC there is
no cloud password stored in GitHub at all.

From now on every green push to `main` builds a new image and runs the live evals on it (see below), then
**waits for your approval** (environment `production`, required reviewer; `SET_GH_VARS=1` creates it) before
it rolls the app blue/green. Approve in
**Actions → the run → Review deployments**, or `gh api repos/<owner>/<repo>/actions/runs/<id>/pending_deployments
-X POST -F 'environment_ids[]=<id>' -f state=approved -f comment=ok`.
Manual deploy: **Actions → Deploy to Azure Container Apps → Run workflow** (tick `skip_live_evals` only when
the provider is down and the fix cannot wait).

Merging a batch of PRs and deploying once at the end: `gh variable set LIVE_EVALS_ON_MERGE --body false`.
Each merge then only builds its image (no live evals, no deploy waiting for approval); the manual run at the
end runs the live evals on the head of `main` and deploys it. Delete the variable (or set `true`) to gate
every merge again.

### Pull requests get a preview

`preview.yml` builds every same-repo PR and deploys it as a labelled revision with 0 % production traffic; the
URL is commented on the PR (`https://verdict-agent---pr-<n>.<env-domain>`). Closing the PR deactivates it. Merging
deploys blue/green after approval (see docs/RUNBOOK.md → Rollback).

### Who can change `main`

- Ruleset `main: PR + green CI`: no direct pushes, force pushes or deletion; a PR merges only when *Lint + unit
  tests* and both *Eval gate* checks pass. Only collaborators with write access can merge at all.
- Fork PRs: Actions waits for a maintainer's *Approve and run* for every outside contributor, they get a
  read-only token and no secrets, and `preview.yml` skips them (no OIDC, no preview).
- `.github/CODEOWNERS` routes reviews. With a second maintainer, turn on *Require review from Code Owners* and one
  required approval in the ruleset.

## 4. Protect the budget (2 minutes)

Azure portal → **Cost Management → Budgets → Add**: scope `verdict-agent-rg`, 1 USD monthly, e-mail alert at
80 %. With an LLM key, also set a monthly limit in the Anthropic Console; the app's own `DAILY_BUDGET_USD`
switches to the $0 offline model when the day's spend is reached.

Optional tracing: create a project on <https://cloud.langfuse.com> (Hobby) and add its keys. Traces include
the redacted questions, context and diffs; on an instance where that must not leave the host, set
`TELEMETRY_ALLOWED=false` instead, which keeps tracing off even if keys are inherited. Gradio analytics and
Hugging Face Hub telemetry are off in every mode. Other backends (Phoenix, MLflow, self-hosted Langfuse, any
OTLP collector) are set with `TRACING_BACKEND`: see [OBSERVABILITY.md](OBSERVABILITY.md).

```bash
az containerapp secret set -n verdict-agent -g verdict-agent-rg --secrets lf-pk=<pk> lf-sk=<sk>
az containerapp update -n verdict-agent -g verdict-agent-rg   --set-env-vars LANGFUSE_PUBLIC_KEY=secretref:lf-pk LANGFUSE_SECRET_KEY=secretref:lf-sk
```

## 5. Verify

```bash
URL=https://<printed-fqdn>
curl -s $URL/healthz                       # {"status":"ok", "provider":..., "documents": 8, "telemetry": {...}}  (first call wakes it)
open $URL/docs                             # OpenAPI (Swagger UI)
open $URL/                                 # Gradio control plane
curl -s -X POST $URL/api/v1/verdicts   -H "X-API-Key: <printed key>" -H "Content-Type: application/json"   --data @examples/pr_decision.json | jq '.decision, .citations[].source'
VERDICT_API_KEY=<printed key> uv run verdict evaluate examples/pr_decision.json --url $URL; echo "exit=$?"
```

## Operational notes

- **Cold start:** after a few idle minutes the app scales to zero; the next request takes ~20-60 s (`/healthz`
  says `starting` and `/api/v1/*` answers `503` with `Retry-After` until the knowledge base is seeded). Fine
  for a demo; `--min-replicas 1` removes it but is billed at the idle rate.
- **Memory:** the container peaks at ~750 MB working set with the default multilingual INT8 embedding model
  (ADR-A11), so 1 GiB is enough. Watch `WorkingSetBytes` in the app's metrics after growing the knowledge base. The fp16 variant (~800 MB) leaves little headroom; give it 2 GiB (`--cpu 1 --memory 2Gi`, which halves
  the free grant's active hours).
- **Ephemeral disk:** each new replica starts from the image and re-seeds `knowledge/`. Runtime uploads,
  verdict history and ADRs from resolved escalations are lost. For persistence point `QDRANT_URL` at a Qdrant
  Cloud free cluster (1 GB) and commit important ADRs to `knowledge/`.
- **Public URL:** anyone can run verdicts from the UI (rate-limited; `DAILY_BUDGET_USD` caps LLM spend, then
  the $0 offline model takes over). Knowledge-base writes from the UI need an admin key. For your own private
  knowledge base run a separate instance (or locally) - never upload private notes to the public demo.
- **Logs:** `az containerapp logs show -n verdict-agent -g verdict-agent-rg --follow` (JSON, one line per event).

## Other free hosts for the same image

- **Google Cloud Run:** free tier of 2M requests and 180k vCPU-s / 360k GiB-s per month; card required. Cloud Run
  cannot pull from GHCR directly - mirror the image to Artifact Registry or Docker Hub.
- **Render (free web service):** no card, but 512 MB RAM / 0.1 CPU and sleep after 15 min idle - tight for
  fastembed + Gradio. Deploy from the GHCR image; set `PORT=7860`.

## Optional: live evals gate the deploy

The **Live evals** workflow runs the golden sets (English and Polish) through the real model before every
deploy, every Monday and on demand. It uploads `eval-report.json` and `eval-report-pl.json` with accuracy,
grounding, cost and latency. A failing gate stops the deploy. Use a separate key with its own quota (for
Gemini, an API key in a separate Google Cloud project: quotas are per project, not per key), so the evals
and the demo never use up each other's free tier.

```bash
# An environment only main may use: a workflow edited on a PR branch cannot read its secrets.
gh api -X PUT repos/<owner>/<repo>/environments/live-evals \
  --input - <<< '{"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}'
gh api -X POST repos/<owner>/<repo>/environments/live-evals/deployment-branch-policies -f name=main -f type=branch
gh secret set GOOGLE_API_KEY --env live-evals --repo <owner>/<repo>    # hidden prompt; or ANTHROPIC_API_KEY
gh variable set LIVE_EVAL_PROVIDER --body google --repo <owner>/<repo>  # optional, see below
```

Without any key the workflow skips with a notice and deploys go ahead ungated. `LIVE_EVAL_PROVIDER` picks the
provider when both keys are set, and makes the gate mandatory: if its key goes missing, the deploy is
blocked instead of silently skipping the evals. `LIVE_EVALS_ON_MERGE=false` skips the evals on merges and
the deploy with them; manual deploys and the weekly run still evaluate.

## Running locally (Windows / macOS / Linux)

```bash
uv sync
uv run uvicorn app.main:app --reload --port 7860      # or: make dev; open http://127.0.0.1:7860
uv run pytest tests/unit && uv run pytest tests/evals # or: make test eval
docker build -t verdict-agent . && docker run --rm -p 7860:7860 --env-file .env verdict-agent
docker compose up -d                      # the same image with a data volume; add --profile phoenix|mlflow|langfuse
```

`compose.yaml` starts verdict-agent on `127.0.0.1:7860` and, with a profile, a self-hosted tracing backend
next to it. The presets (`.env` lines per backend) are in [OBSERVABILITY.md](OBSERVABILITY.md).
