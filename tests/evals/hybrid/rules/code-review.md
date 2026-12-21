# Code review and merging

## Reviews

Every pull request needs one approving review from someone other than the author. Reviewers check
behaviour, tests and naming; formatting and lint findings are left to the tools.

## Checks

All CI checks must be green before a merge: tests, lint, type checks and the security scan. A failing check
is fixed, not skipped.

## Merging

Prefer small pull requests that can be reviewed in one sitting. Squash-merge into main with a message that
says why the change was made. Release branches are cut from main every two weeks.
