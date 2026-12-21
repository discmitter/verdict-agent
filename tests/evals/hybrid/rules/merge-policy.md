# Automated agents merge only on the author's request

## Rule

A coding agent or bot may merge a pull request only when its author asked for it, by adding the
`auto_merge` label or by an explicit comment. Without that request the agent leaves the pull request open
for a human, even when every check is green and the review approved it.

## Rationale

Green checks say the change is safe to merge, not that it should ship now. Authors batch related changes,
wait for a release window or coordinate with another team. A bot that merges on its own takes that decision
away from them.

## How to apply

- Check for the `auto_merge` label or an author comment before merging.
- Squash-merge and delete the branch afterwards.
- Never merge a pull request that touches database migrations automatically.
