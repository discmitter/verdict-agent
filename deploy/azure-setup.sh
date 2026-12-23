#!/usr/bin/env bash
# One-time Azure bootstrap for verdict-agent. Run it in Azure Cloud Shell (bash) - nothing to install locally.
#
#   curl -fsSL https://raw.githubusercontent.com/<owner>/verdict-agent/main/deploy/azure-setup.sh -o azure-setup.sh
#   GITHUB_REPO=<owner>/verdict-agent bash azure-setup.sh
#
# Also runs locally (Linux/macOS, or Git Bash on Windows) after `az login`. Non-interactive: pre-set
# ANTHROPIC_API_KEY / GOOGLE_API_KEY (empty = skip) and the prompts are skipped. SECRETS_FILE=<path> writes
# the generated API key there instead of printing it; SET_GH_VARS=1 sets the GitHub variables via `gh`.
#
# Creates (idempotently): resource group, Container Apps environment (Consumption, no Log Analytics = $0),
# the Container App (0.5 vCPU / 1 GiB, scale 0..1, external HTTPS ingress), its secrets, and an Entra app
# with a GitHub OIDC federated credential + Contributor on the resource group only, so the deploy workflow
# can roll new images without any stored cloud secret.
# Prerequisite: the GHCR image exists and is public (first push to main builds it; see docs/DEPLOY.md).
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: don't rewrite /subscriptions/... into C:/...

: "${GITHUB_REPO:?set GITHUB_REPO=<owner>/<repo>}"
LOCATION="${LOCATION:-polandcentral}"
RG="${RG:-verdict-agent-rg}"
ENV_NAME="${ENV_NAME:-verdict-agent-env}"
APP="${APP:-verdict-agent}"
IMAGE="${IMAGE:-ghcr.io/${GITHUB_REPO,,}:edge}"   # the first image; deploy-azure.yml then rolls out :sha-<commit>
DAILY_BUDGET_USD="${DAILY_BUDGET_USD:-1}"

echo "==> Subscription: $(az account show --query name -o tsv)"
SUB_ID="$(az account show --query id -o tsv)"
TENANT_ID="$(az account show --query tenantId -o tsv)"

az extension add --name containerapp --upgrade --only-show-errors -y
az provider register -n Microsoft.App --wait

echo "==> Resource group + Container Apps environment ($LOCATION)"
az group create -n "$RG" -l "$LOCATION" -o none
if ! az containerapp env show -n "$ENV_NAME" -g "$RG" -o none 2>/dev/null; then
  az containerapp env create -n "$ENV_NAME" -g "$RG" -l "$LOCATION" --logs-destination none -o none
fi

if [ -z "${ANTHROPIC_API_KEY+set}" ] && [ -t 0 ]; then
  echo "==> Secrets (input hidden; press Enter to skip an LLM key)"
  read -rsp "  Anthropic API key: " ANTHROPIC_API_KEY; echo
  read -rsp "  Google (Gemini) API key: " GOOGLE_API_KEY; echo
fi
ANTHROPIC_API_KEY="${ANTHROPIC_API_KEY:-}"
GOOGLE_API_KEY="${GOOGLE_API_KEY:-}"
VERDICT_API_KEY="${VERDICT_API_KEY:-$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=
')}"

PROVIDER=heuristic
SECRETS=("verdict-api-keys=$VERDICT_API_KEY")
ENVS=("VERDICT_API_KEYS=secretref:verdict-api-keys" "DAILY_BUDGET_USD=$DAILY_BUDGET_USD")
if [ -n "$GOOGLE_API_KEY" ]; then
  PROVIDER=google; SECRETS+=("google-api-key=$GOOGLE_API_KEY"); ENVS+=("GOOGLE_API_KEY=secretref:google-api-key")
fi
if [ -n "$ANTHROPIC_API_KEY" ]; then
  PROVIDER=anthropic; SECRETS+=("anthropic-api-key=$ANTHROPIC_API_KEY")
  ENVS+=("ANTHROPIC_API_KEY=secretref:anthropic-api-key")
fi
ENVS+=("LLM_PROVIDER=$PROVIDER")

echo "==> Container App '$APP' (provider: $PROVIDER)"
if az containerapp show -n "$APP" -g "$RG" -o none 2>/dev/null; then
  az containerapp secret set -n "$APP" -g "$RG" --secrets "${SECRETS[@]}" -o none
  az containerapp update -n "$APP" -g "$RG" --image "$IMAGE" --set-env-vars "${ENVS[@]}" -o none
  # Secrets are read at container start and an unchanged template creates no new revision: restart it.
  REV="$(az containerapp revision list -n "$APP" -g "$RG" --query "[?properties.active].name | [0]" -o tsv)"
  az containerapp revision restart -n "$APP" -g "$RG" --revision "$REV" -o none
else
  az containerapp create -n "$APP" -g "$RG" --environment "$ENV_NAME" --image "$IMAGE" \
    --target-port 7860 --ingress external --min-replicas 0 --max-replicas 1 --cpu 0.5 --memory 1.0Gi \
    --secrets "${SECRETS[@]}" --env-vars "${ENVS[@]}" -o none \
    || echo "    create reported an error (often a transient 500 right after creation) - verifying..."
fi

# Multiple-revision mode with traffic pinned to a named revision: deploys are blue/green and PR previews
# (labelled revisions with 0 % traffic) can never take production traffic.
LIVE="$(az containerapp show -n "$APP" -g "$RG" --query properties.latestReadyRevisionName -o tsv 2>/dev/null || true)"
if [ -n "$LIVE" ]; then
  az containerapp revision set-mode -n "$APP" -g "$RG" --mode multiple -o none
  PINNED="$(az containerapp ingress traffic show -n "$APP" -g "$RG" \
    --query "[?weight==\`100\` && !latestRevision].revisionName | [0]" -o tsv)"
  [ -n "$PINNED" ] || az containerapp ingress traffic set -n "$APP" -g "$RG" --revision-weight "$LIVE=100" -o none
fi

FQDN=""
for _ in $(seq 1 12); do
  FQDN="$(az containerapp show -n "$APP" -g "$RG" --query properties.configuration.ingress.fqdn -o tsv 2>/dev/null || true)"
  [ -n "$FQDN" ] && break
  sleep 10
done
[ -n "$FQDN" ] || { echo "Container App '$APP' not found after create - re-run this script." >&2; exit 1; }

echo "==> GitHub OIDC deploy identity"
CLIENT_ID="$(az ad app list --display-name "$APP-github-deploy" --query '[0].appId' -o tsv)"
if [ -z "$CLIENT_ID" ]; then
  CLIENT_ID="$(az ad app create --display-name "$APP-github-deploy" --query appId -o tsv)"
fi
az ad sp show --id "$CLIENT_ID" -o none 2>/dev/null || az ad sp create --id "$CLIENT_ID" -o none
# GitHub issues OIDC subjects either as repo:<owner>/<repo>:... (legacy) or with immutable IDs,
# repo:<owner>@<owner_id>/<repo>@<repo_id>:... (newer repos). Register both so either format matches.
GH_API="https://api.github.com/repos/$GITHUB_REPO"
OWNER_ID="$(az rest --method get --url "$GH_API" --skip-authorization-header --query owner.id -o tsv)"
REPO_ID="$(az rest --method get --url "$GH_API" --skip-authorization-header --query id -o tsv)"
add_federated_credential() {  # $1 = name, $2 = subject
  if ! az ad app federated-credential list --id "$CLIENT_ID" --query "[?name=='$1']" -o tsv | grep -q .; then
    az ad app federated-credential create --id "$CLIENT_ID" --parameters "{
      \"name\": \"$1\",
      \"issuer\": \"https://token.actions.githubusercontent.com\",
      \"subject\": \"$2\",
      \"audiences\": [\"api://AzureADTokenExchange\"]
    }" -o none
  fi
}
# Production deploys log in only from the `production` GitHub environment (required reviewer), not from
# any workflow on main: an unapproved run never gets an Azure token.
add_federated_credential github-env-production "repo:${GITHUB_REPO}:environment:production"
add_federated_credential github-env-production-ids \
  "repo:${GITHUB_REPO%%/*}@${OWNER_ID}/${GITHUB_REPO#*/}@${REPO_ID}:environment:production"
# PR previews (preview.yml) log in from pull_request events.
add_federated_credential github-pr "repo:${GITHUB_REPO}:pull_request"
add_federated_credential github-pr-ids \
  "repo:${GITHUB_REPO%%/*}@${OWNER_ID}/${GITHUB_REPO#*/}@${REPO_ID}:pull_request"
az role assignment create --assignee "$CLIENT_ID" --role Contributor \
  --scope "/subscriptions/$SUB_ID/resourceGroups/$RG" -o none 2>/dev/null || true

GH_VARS=("AZURE_CLIENT_ID=$CLIENT_ID" "AZURE_TENANT_ID=$TENANT_ID" "AZURE_SUBSCRIPTION_ID=$SUB_ID"
         "ACA_RESOURCE_GROUP=$RG" "ACA_APP=$APP")
if [ "${SET_GH_VARS:-0}" = "1" ] && command -v gh >/dev/null; then
  for kv in "${GH_VARS[@]}"; do gh variable set "${kv%%=*}" -R "$GITHUB_REPO" -b "${kv#*=}"; done
  # `production` environment: the repo owner must approve every deploy; only main may deploy.
  printf '{"reviewers":[{"type":"User","id":%s}],"deployment_branch_policy":%s}' "$OWNER_ID" \
    '{"protected_branches":false,"custom_branch_policies":true}' \
    | gh api -X PUT "repos/$GITHUB_REPO/environments/production" --input - >/dev/null
  gh api "repos/$GITHUB_REPO/environments/production/deployment-branch-policies" --jq '.branch_policies[].name' \
    | grep -qx main || gh api -X POST "repos/$GITHUB_REPO/environments/production/deployment-branch-policies" \
      -f name=main -f type=branch >/dev/null
  GH_NOTE="GitHub repository variables and the 'production' environment (you approve each deploy) set with gh."
else
  GH_NOTE="Set these GitHub repository variables (not secrets - none of them is sensitive), e.g. from your machine:"
  for kv in "${GH_VARS[@]}"; do GH_NOTE+=$'\n'"  gh variable set ${kv%%=*} -R $GITHUB_REPO -b ${kv#*=}"; done
fi

if [ -n "${SECRETS_FILE:-}" ]; then
  (umask 077; printf 'VERDICT_URL=https://%s\nVERDICT_API_KEY=%s\n' "$FQDN" "$VERDICT_API_KEY" > "$SECRETS_FILE")
  KEY_NOTE="API key written to $SECRETS_FILE (keep it out of git)."
else
  KEY_NOTE="API key for X-API-Key (shown once - store it in your password manager):"$'\n'"  $VERDICT_API_KEY"
fi

cat <<EOF

Done. Demo: https://$FQDN   (first request after idle wakes the app: ~20-60 s)

$KEY_NOTE

$GH_NOTE

Recommended: Cost Management > Budgets > add a 1 USD monthly budget with an e-mail alert on $RG.
EOF
