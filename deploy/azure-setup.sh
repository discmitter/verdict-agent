#!/usr/bin/env bash
# One-time Azure bootstrap for verdict-agent. Run it in Azure Cloud Shell (bash) - nothing to install locally.
#
#   curl -fsSL https://raw.githubusercontent.com/<owner>/verdict-agent/main/deploy/azure-setup.sh -o azure-setup.sh
#   GITHUB_REPO=<owner>/verdict-agent bash azure-setup.sh
#
# Creates (idempotently): resource group, Container Apps environment (Consumption, no Log Analytics = $0),
# the Container App (0.5 vCPU / 1 GiB, scale 0..1, external HTTPS ingress), its secrets, and an Entra app
# with a GitHub OIDC federated credential + Contributor on the resource group only, so the deploy workflow
# can roll new images without any stored cloud secret.
# Prerequisite: the GHCR image exists and is public (first push to main builds it; see docs/DEPLOY.md).
set -euo pipefail

: "${GITHUB_REPO:?set GITHUB_REPO=<owner>/<repo>}"
LOCATION="${LOCATION:-westeurope}"
RG="${RG:-verdict-agent-rg}"
ENV_NAME="${ENV_NAME:-verdict-agent-env}"
APP="${APP:-verdict-agent}"
IMAGE="${IMAGE:-ghcr.io/${GITHUB_REPO,,}:latest}"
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

echo "==> Secrets (input hidden; press Enter to skip an LLM key)"
read -rsp "  Anthropic API key: " ANTHROPIC_API_KEY; echo
read -rsp "  Google (Gemini) API key: " GOOGLE_API_KEY; echo
VERDICT_API_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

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
else
  az containerapp create -n "$APP" -g "$RG" --environment "$ENV_NAME" --image "$IMAGE" \
    --target-port 7860 --ingress external --min-replicas 0 --max-replicas 1 --cpu 0.5 --memory 1.0Gi \
    --secrets "${SECRETS[@]}" --env-vars "${ENVS[@]}" -o none
fi
FQDN="$(az containerapp show -n "$APP" -g "$RG" --query properties.configuration.ingress.fqdn -o tsv)"

echo "==> GitHub OIDC deploy identity"
CLIENT_ID="$(az ad app list --display-name "$APP-github-deploy" --query '[0].appId' -o tsv)"
if [ -z "$CLIENT_ID" ]; then
  CLIENT_ID="$(az ad app create --display-name "$APP-github-deploy" --query appId -o tsv)"
fi
az ad sp show --id "$CLIENT_ID" -o none 2>/dev/null || az ad sp create --id "$CLIENT_ID" -o none
if ! az ad app federated-credential list --id "$CLIENT_ID" --query "[?name=='github-main']" -o tsv | grep -q .; then
  az ad app federated-credential create --id "$CLIENT_ID" --parameters "{
    \"name\": \"github-main\",
    \"issuer\": \"https://token.actions.githubusercontent.com\",
    \"subject\": \"repo:${GITHUB_REPO}:ref:refs/heads/main\",
    \"audiences\": [\"api://AzureADTokenExchange\"]
  }" -o none
fi
az role assignment create --assignee "$CLIENT_ID" --role Contributor \
  --scope "/subscriptions/$SUB_ID/resourceGroups/$RG" -o none 2>/dev/null || true

cat <<EOF

Done. Demo: https://$FQDN   (first request after idle wakes the app: ~20-60 s)

API key for X-API-Key (shown once - store it in your password manager):
  $VERDICT_API_KEY

Set these GitHub repository variables (not secrets - none of them is sensitive), e.g. from your machine:
  gh variable set AZURE_CLIENT_ID       -R $GITHUB_REPO -b $CLIENT_ID
  gh variable set AZURE_TENANT_ID       -R $GITHUB_REPO -b $TENANT_ID
  gh variable set AZURE_SUBSCRIPTION_ID -R $GITHUB_REPO -b $SUB_ID
  gh variable set ACA_RESOURCE_GROUP    -R $GITHUB_REPO -b $RG
  gh variable set ACA_APP               -R $GITHUB_REPO -b $APP

Recommended: Cost Management > Budgets > add a 1 USD monthly budget with an e-mail alert on $RG.
EOF
