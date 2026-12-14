# Coding standards

Applies to every service and to code written by AI coding agents. Reviewers enforce it; style choices that
follow these rules are LOW risk and can be approved without escalation.

## Naming

- Modules and functions use `snake_case`, classes use `PascalCase`, constants use `UPPER_SNAKE_CASE`.
- Names describe intent: `fetch_invoice` rather than `get_data`. Avoid abbreviations except well-known ones
  (`id`, `url`, `http`).
- Boolean names read as questions: `is_active`, `has_access`.

## Functions and structure

- Small, single-purpose functions (aim for fewer than 40 lines).
- Prefer composition over inheritance; inject dependencies through constructors or function arguments.
- No global mutable state except explicit, lock-protected singletons.
- Refactoring for readability (extracting functions, renaming internal symbols) is LOW risk when tests pass.

## Network calls and reliability

- Every network call has an explicit timeout. No call may wait forever.
- Retries use `tenacity` with exponential backoff and a maximum attempt count.
- External calls are wrapped so that failures degrade gracefully and are logged with context.

## Logging

- Structured JSON logs via `structlog`, one event name per log line (`invoice_created`), with a request
  or correlation id.
- Never log secrets, tokens or personal data.

## Testing

- Every change ships with tests. Bug fixes start with a failing test.
- Unit tests are deterministic and offline: no network, no real API keys, no sleeping.
- Aim for meaningful coverage of business logic rather than a coverage percentage.

## Errors

- Raise specific exceptions; never `except Exception: pass`.
- Validate input at the boundary with pydantic models and return clear 4xx errors.

## Pull requests

- Keep PRs small and focused (under 400 changed lines when possible).
- The PR description states the why, the risk, and how it was tested.
