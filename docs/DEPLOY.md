# Deploying verdict-agent

This guide moved to the documentation site:

- [Deploy](https://discmitter.github.io/verdict-agent/guides/deploy/): Docker Compose on one machine, Azure
  Container Apps on the free grant with GitHub Actions and OIDC, other hosts.
- [Private instance](https://discmitter.github.io/verdict-agent/guides/private-instance/): your own knowledge base
  with nothing leaving the host.
- [Quality gate](https://discmitter.github.io/verdict-agent/architecture/quality-gate/): live evals before every
  deploy, `LIVE_EVALS_ON_MERGE`.
- [Configuration](https://discmitter.github.io/verdict-agent/reference/configuration/): every environment
  variable.

Operations (rollback, incidents, secret rotation) stay in [RUNBOOK.md](RUNBOOK.md). The Azure setup script is
[`deploy/azure-setup.sh`](../deploy/azure-setup.sh).
