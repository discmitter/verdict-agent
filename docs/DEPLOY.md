# Deploying verdict-agent for free (GitHub + Hugging Face Spaces)

Total cost is $0 for hosting. LLM spend is optional and capped by you: the service runs keyless on the offline
heuristic provider, or on the Gemini free tier.

```
GitHub (source of truth) --CI green on main--> GitHub Actions --git push--> HF Space (Docker, CPU basic, free)
```

## 1. Create the GitHub repository

```bash
git remote add origin https://github.com/<you>/verdict-agent.git
git push -u origin main
```

CI (`.github/workflows/ci.yml`) runs right away: lint, unit tests and the offline eval gate. No secrets are
needed.

## 2. Create the Hugging Face Space

1. Sign up at <https://huggingface.co/join> (free).
2. Go to **New Space** (<https://huggingface.co/new-space>).
   - Owner: your user. Space name: `verdict-agent`.
   - SDK: **Docker**, template **Blank**.
   - Hardware: **CPU basic, free**.
   - Visibility: Public (needed for a shareable demo) or Private.
3. Leave the Space empty. The deploy workflow pushes the code, the `Dockerfile` and the README front matter
   (`sdk: docker`, `app_port: 7860`).

## 3. Connect GitHub to the Space

1. Hugging Face: **Settings, Access Tokens, Create new token**. Use a **fine-grained** token with *write*
   access to that one Space (or a classic "Write" token).
2. GitHub repo: **Settings, Secrets and variables, Actions**.
   - **Secrets** tab, add `HF_TOKEN` = the token.
   - **Variables** tab, add `HF_SPACE` = `<hf-user>/verdict-agent`.

If either one is missing, the deploy workflow skips with a notice instead of failing.

## 4. Configure the Space secrets

In the Space: **Settings, Variables and secrets, New secret**.

| Name | Value | Notes |
| --- | --- | --- |
| `VERDICT_API_KEYS` | one or more random keys, comma-separated | **Required for the API.** Generate with `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
| `DAILY_BUDGET_USD` | `1` | Spend cap. Above it the service switches to the $0 heuristic provider |
| `LLM_PROVIDER` | `anthropic`, `google` or `heuristic` | Default `heuristic` (keyless) |
| `ANTHROPIC_API_KEY` | from <https://console.anthropic.com> | Also set a **monthly spend limit** in the Console (Settings, Limits) |
| `GOOGLE_API_KEY` | from <https://aistudio.google.com/apikey> | Use with `LLM_PROVIDER=google` for the free tier |
| `PUBLIC_DEMO` | `true` (optional) | Lets visitors use the UI without a key; rate limit and budget still apply. UI writes to the knowledge base (upload, resolve escalation) always need a key from `VERDICT_API_KEYS` |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | from <https://cloud.langfuse.com> (Hobby plan, free) | Optional tracing; `LANGFUSE_HOST` if you are not on the EU cloud |
| `QDRANT_URL`, `QDRANT_API_KEY` | Qdrant Cloud free 1 GB cluster | Optional persistent knowledge base (see caveats) |

See `.env.example` for every setting. Never put secrets in the repository.

## 5. Deploy

Push to `main` (or merge a PR). The sequence is:

1. **CI** runs and must be green.
2. **Deploy to Hugging Face Space** starts automatically (`workflow_run`). It checks out the exact commit that
   passed CI, prepends the Spaces YAML front matter to `README.md` (in the CI workspace only), and force-pushes
   a one-commit snapshot to the Space. A force-push is correct here because the Space is a deployment target,
   not a place to edit code.
3. The Space builds the Docker image (a few minutes the first time) and starts it on port 7860.

You can also deploy manually: **Actions, Deploy to Hugging Face Space, Run workflow**.

## 6. Verify

```bash
SPACE=https://<hf-user>-verdict-agent.hf.space
curl -s $SPACE/healthz                     # {"status":"ok", "provider":..., "documents": 8}
open $SPACE/docs                           # OpenAPI (Swagger UI)
open $SPACE/                               # Gradio control plane
curl -s -X POST $SPACE/api/v1/verdicts \
  -H "X-API-Key: <one of VERDICT_API_KEYS>" -H "Content-Type: application/json" \
  --data @examples/pr_decision.json | jq '.decision, .citations[].source'
```

From the CLI:

```bash
VERDICT_API_KEY=<key> uv run verdict evaluate examples/pr_decision.json --url $SPACE; echo "exit=$?"
```

## Free-tier caveats

- **Sleep:** free Spaces sleep after a period of inactivity (about 48 h). The first request wakes the Space and
  takes 1-3 minutes. `/healthz` reports `starting` during warm-up.
- **Ephemeral disk:** each restart starts from the image. The seed `knowledge/` is re-indexed on start
  (`SEED_ON_STARTUP=true`). Runtime uploads, verdict history and ADRs from resolved escalations are lost. For
  persistence, set `QDRANT_URL` to a **Qdrant Cloud free cluster (1 GB)** and commit important ADRs to
  `knowledge/`. Spaces also sell persistent storage.
- **CPU basic:** 2 vCPU and 16 GB RAM. That is enough for fastembed and the heuristic provider; LLM work happens
  at the provider.
- **Binary files:** HF rejects large or binary files pushed without Xet/LFS. Keep the repo text-only, or track
  binaries with LFS.
- **Public Space = public URL:** keep `PUBLIC_DEMO=false` unless you want visitors to spend your budget. The
  budget cap is the backstop.

## Optional: live evals in GitHub Actions

Add the repo secret `ANTHROPIC_API_KEY` (or `GOOGLE_API_KEY`). The **Live evals** workflow then runs every
Monday and on demand, and uploads `eval-report.json` with accuracy, grounding, cost and latency for the real
model. Without the secret it skips with a notice.

## Running locally (Windows / macOS / Linux)

```bash
uv sync
uv run uvicorn app.main:app --reload --port 7860      # or: make dev
uv run pytest tests/unit && uv run pytest tests/evals # or: make test eval
docker build -t verdict-agent . && docker run --rm -p 7860:7860 --env-file .env verdict-agent
```
