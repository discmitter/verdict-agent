# Static analysis baseline: the KnownIssues list only shrinks

## Rule

Existing static-analysis findings are recorded in the `KnownIssues` baseline file. A pull request may remove
entries from `KnownIssues`, never add them: every new finding is fixed or suppressed inline with a reason. A
new linter warning in changed code blocks the merge.

## Rationale

A baseline that grows hides regressions behind old noise. Keeping it shrink-only lets the team adopt a strict
linter on a legacy codebase without a big-bang cleanup.

## How to apply

- Regenerate the baseline only to delete fixed entries (`lint --prune-baseline`).
- An inline suppression names the rule and the reason, for example `# noqa: S608 - query is parameterised`.
- Reviewers reject a diff that adds lines to `KnownIssues`.
