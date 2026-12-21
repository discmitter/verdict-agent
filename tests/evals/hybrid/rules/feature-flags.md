# Feature flags live in the FeatureFlagRegistry and expire

## Rule

A feature flag is declared once in the `FeatureFlagRegistry` with an owner and an expiry date at most 30 days
ahead. An expired flag is removed together with the code path it guarded within one sprint. Legacy flags
without an owner are deleted, not extended.

## Rationale

Flags that outlive their rollout become permanent configuration nobody understands. Two incidents came from
a forgotten flag that was flipped back during an unrelated change.

## How to apply

- Register the flag with `FeatureFlagRegistry.register(name, owner, expires_on)`.
- The CI check `flags-expired` fails the build when an expired flag is still referenced.
- Removing a flag is a normal pull request; no ADR is needed.
