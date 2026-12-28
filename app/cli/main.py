"""`verdict` CLI — the hook coding agents and CI scripts call.

Exit codes (stable contract — loop scripts branch on them):
    0  APPROVED   proceed
    1  REJECTED   do not proceed
    2  ESCALATED  stop and ask a human
    3  error      bad input, unreachable server, auth failure, usage error … (treat as "do not proceed")
`verdict calibrate` exits 0 (measured) or 1 (hit@1 below --min-hit-at-1); 3 is still an error.

Examples:
    verdict evaluate examples/pr_decision.json                       # run the engine in-process
    verdict evaluate pr.json --scope payments                        # answer from one team's knowledge
    verdict evaluate pr.json --url https://<app>.azurecontainerapps.io --json  # call a deployed instance
    verdict evaluate pr.json --url http://127.0.0.1:7860 --timeout 600         # wait longer for a slow server
    verdict ingest knowledge/ --url http://127.0.0.1:7860
    verdict ingest payments-docs/ --scope payments                   # index a folder into one scope
    verdict reindex --prune --url http://127.0.0.1:7860              # sync the server's KNOWLEDGE_DIR
    verdict feedback <verdict-id> override --option 1 --note "kept v1"  # the human decided differently
    verdict calibrate --probes probes.json                           # measure retrieval, suggest a threshold
    verdict hook < event.json                                        # pre-tool-use gate for `gh pr create`
    verdict mcp                                                     # MCP server (stdio)
    verdict serve
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

import httpx
import typer
from pydantic import ValidationError

from app.cli.hook import (
    agent_name,
    build_context,
    find_gate,
    git_snapshot,
    hook_output,
    parse_event,
    permission,
    reason,
)
from app.core.client import retry_hint
from app.core.client_timeout import (
    CLIENT_TIMEOUT_ENV,
    DEFAULT_CLIENT_TIMEOUT_S,
    MAX_CLIENT_TIMEOUT_S,
    MIN_CLIENT_TIMEOUT_S,
    client_timeout,
)
from app.core.config import get_settings
from app.core.recursion import REFUSAL, inside_engine
from app.core.scopes import normalize_scopes
from app.core.server_config import (
    CONFIG_PATH,
    CONFIG_TIMEOUT_S,
    allowed_engines_error,
    check_client,
    version_warning,
)
from app.core.versions import current_version
from app.engine import get_engine
from app.schemas import Decision, IngestReport, ServerConfig, VerdictFeedback, VerdictResult, WorkItemContext

EXIT_CODES = {Decision.APPROVED: 0, Decision.REJECTED: 1, Decision.ESCALATED: 2}
EXIT_ERROR = 3
REINDEX_TIMEOUT_S = 1_800.0  # the first re-index after an upgrade embeds the whole knowledge base
UPLOAD_BATCH = 20
TimeoutOption = Annotated[
    float,
    typer.Option(
        "--timeout",
        envvar=CLIENT_TIMEOUT_ENV,
        min=MIN_CLIENT_TIMEOUT_S,
        max=MAX_CLIENT_TIMEOUT_S,
        help="Seconds to wait for the server's response (--url only). Connecting still fails after 10 s.",
    ),
]


class _VerdictTyper(typer.Typer):
    """Click exits with 2 on usage errors, which would read as ESCALATED; remap every CLI error to 3."""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        kwargs["standalone_mode"] = False
        try:
            code = super().__call__(*args, **kwargs)
        except typer.Abort:
            sys.exit(EXIT_ERROR)
        except typer.TyperException as exc:  # usage errors, bad parameters
            show = getattr(exc, "show", None)
            if callable(show):
                show()
            sys.exit(EXIT_ERROR)
        sys.exit(code if isinstance(code, int) else 0)


app = _VerdictTyper(
    name="verdict",
    help="Engineering verdicts for coding agents. Exit codes: 0=APPROVED 1=REJECTED 2=ESCALATED 3=error.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)


def _fail(message: str) -> typer.Exit:
    typer.echo(f"error: {message}", err=True)
    return typer.Exit(EXIT_ERROR)


def _refuse_inside_engine() -> None:
    """A verdict's own CLI engine must not start another verdict or record feedback (ADR-A32)."""
    if inside_engine():
        raise _fail(REFUSAL)


def _scopes(raw: list[str] | None) -> list[str]:
    try:
        return normalize_scopes(raw or [])
    except ValueError as exc:
        raise _fail(f"--scope: {exc}") from None


def _with_language(ctx: WorkItemContext, language: str) -> WorkItemContext:
    try:  # model_copy skips validation: validate the merged data instead
        return WorkItemContext.model_validate({**ctx.model_dump(), "language": language})
    except ValidationError as exc:
        raise _fail(f"--language: {exc.errors()[0]['msg']}") from None


def _load_context(path: Path) -> WorkItemContext:
    try:
        return WorkItemContext.model_validate_json(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise _fail(f"cannot read {path}: {exc.strerror}") from None
    except ValidationError as exc:
        raise _fail(f"{path} is not a valid WorkItemContext:\n{exc}") from None


def _headers(api_key: str | None, idempotency_key: str | None = None) -> dict[str, str]:
    headers = {"X-API-Key": api_key} if api_key else {}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def _http_error(response: httpx.Response) -> typer.Exit:
    try:
        detail = response.json().get("detail", response.text)
    except ValueError:
        detail = response.text
    return _fail(f"HTTP {response.status_code}: {str(detail)[:500]}{retry_hint(response.headers)}")


def _server_config(url: str, api_key: str | None) -> ServerConfig | None:
    """The server's published limits (`GET /config`), or None from an older server or on any error.

    Best effort: the verdict request itself reports an unreachable server or a wrong key.
    """
    try:
        response = httpx.get(
            f"{url.rstrip('/')}{CONFIG_PATH}",
            headers=_headers(api_key),
            timeout=client_timeout(CONFIG_TIMEOUT_S),
        )
        if response.status_code != 200:
            return None
        return ServerConfig.model_validate(response.json())
    except (httpx.HTTPError, ValueError):
        return None


def _check_server(ctx: WorkItemContext, url: str, api_key: str | None, timeout_s: float) -> None:
    config = _server_config(url, api_key)
    if config is None:
        return
    warning, error = check_client(config, ctx.allowed_engines, timeout_s)
    for note in (warning, version_warning(config)):
        if note:
            typer.echo(f"warning: {note}", err=True)
    if error:
        raise _fail(error)


def _evaluate_remote(
    ctx: WorkItemContext, url: str, api_key: str | None, idempotency_key: str | None, timeout_s: float
) -> VerdictResult:
    _check_server(ctx, url, api_key, timeout_s)
    try:
        response = httpx.post(
            f"{url.rstrip('/')}/api/v1/verdicts",
            json=ctx.model_dump(mode="json"),
            headers=_headers(api_key, idempotency_key),
            timeout=client_timeout(timeout_s),
        )
    except httpx.HTTPError as exc:
        raise _fail(f"request to {url} failed: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise _http_error(response)
    return VerdictResult.model_validate(response.json())


def _summary(v: VerdictResult) -> str:
    lines = [
        f"{v.decision.value}  confidence={v.confidence:.2f}  risk={v.risk_level.value}  "
        f"cost={v.usage.cost_label()}  latency={v.latency_ms:.0f}ms  "
        f"provider={v.usage.model_id()}  id={v.id}",
    ]
    lines += [f"engine: {event}" for event in v.usage.engine_events()]
    if v.rejected_option:
        lines.append(f"rejected [{v.rejected_option_index}]: {v.rejected_option}")
    if v.chosen_option:
        index = f" [{v.chosen_option_index}]" if v.chosen_option_index is not None else ""
        label = "instead" if v.decision == Decision.REJECTED else "option"
        lines.append(f"{label}{index}: {v.chosen_option}")
    if v.basis:
        lines.append(f"basis: {v.basis}")
    if v.escalation_reason:
        lines.append(f"escalation: {v.escalation_reason}")
    if v.injection_detected:
        lines.append("WARNING: prompt-injection attempt detected")
    lines.append(f"reasoning: {v.reasoning.strip()[:600]}")
    lines += [f"  - {action}" for action in v.recommended_actions[:5]]
    if v.citations:
        lines.append("cites: " + ", ".join(sorted({c.source for c in v.citations})))
    return "\n".join(lines)


@app.command()
def evaluate(
    file: Annotated[Path, typer.Argument(help="WorkItemContext JSON file (see examples/).")],
    url: Annotated[
        str | None, typer.Option(help="Base URL of a running verdict-agent; omit to run locally.")
    ] = None,
    api_key: Annotated[
        str | None, typer.Option(envvar="VERDICT_API_KEY", help="X-API-Key for --url.")
    ] = None,
    idempotency_key: Annotated[str | None, typer.Option(help="Makes retries safe (--url only).")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the full VerdictResult as JSON.")] = False,
    scope: Annotated[
        list[str] | None,
        typer.Option(help="Knowledge scope to answer from (repeatable); overrides the file's `scopes`."),
    ] = None,
    context_scope: Annotated[
        list[str] | None,
        typer.Option(
            help="Scope to take background (not rules) from (repeatable); overrides `context_scopes`."
        ),
    ] = None,
    timeout: TimeoutOption = DEFAULT_CLIENT_TIMEOUT_S,
    language: Annotated[
        str | None,
        typer.Option(help="BCP 47 tag for the reasoning's language, e.g. pl; overrides `language`."),
    ] = None,
) -> None:
    """Ask for a verdict. Exit code: 0=APPROVED 1=REJECTED 2=ESCALATED 3=error."""
    _refuse_inside_engine()
    ctx = _load_context(file)
    if language:
        ctx = _with_language(ctx, language)
    if scope:
        ctx = ctx.model_copy(update={"scopes": _scopes(scope)})
    if context_scope:
        ctx = ctx.model_copy(update={"context_scopes": _scopes(context_scope)})
    if url:
        verdict = _evaluate_remote(ctx, url, api_key, idempotency_key, timeout)
    else:
        if problem := allowed_engines_error(get_settings(), ctx.allowed_engines):
            raise _fail(problem)
        try:
            verdict = asyncio.run(get_engine().evaluate(ctx))
        except Exception as exc:
            raise _fail(f"local engine failed: {type(exc).__name__}: {exc}") from None
    typer.echo(verdict.model_dump_json(indent=2) if as_json else _summary(verdict))
    raise typer.Exit(EXIT_CODES.get(verdict.decision, EXIT_ERROR))


def _hook_verdict(
    ctx: WorkItemContext, url: str | None, api_key: str | None, timeout_s: float
) -> VerdictResult:
    """The verdict from the server at `url`, or (url None) from the local engine. Raises on failure."""
    if url:
        return _evaluate_remote(ctx, url, api_key, None, timeout_s)
    if problem := allowed_engines_error(get_settings(), ctx.allowed_engines):
        raise RuntimeError(problem)
    return asyncio.run(get_engine().evaluate(ctx))


def _hook_print(payload: dict[str, Any] | None) -> None:
    if payload:
        typer.echo(json.dumps(payload))


@app.command()
def hook(
    url: Annotated[
        str | None,
        typer.Option(envvar="VERDICT_URL", help="Base URL of a running verdict-agent (or set VERDICT_URL)."),
    ] = None,
    api_key: Annotated[
        str | None, typer.Option(envvar="VERDICT_API_KEY", help="X-API-Key for --url.")
    ] = None,
    local: Annotated[
        bool, typer.Option("--local", help="Without --url: run the engine in-process on KNOWLEDGE_DIR.")
    ] = False,
    scope: Annotated[
        list[str] | None, typer.Option(help="Knowledge scope to answer from (repeatable).")
    ] = None,
    on_push: Annotated[
        bool, typer.Option("--on-push", help="Gate `git push` too, not only `gh pr create`.")
    ] = False,
    fail_closed: Annotated[
        bool,
        typer.Option("--fail-closed", help="Deny the call when no verdict could be had (default: allow)."),
    ] = False,
    timeout: TimeoutOption = DEFAULT_CLIENT_TIMEOUT_S,
    language: Annotated[str | None, typer.Option(help="BCP 47 tag for the reasoning's language.")] = None,
) -> None:
    """Gate `gh pr create` from a Claude Code or Copilot CLI pre-tool-use hook (event JSON on stdin).

    REJECTED denies the call with the reasoning, ESCALATED asks the user, APPROVED changes nothing.
    Always exits 0: the decision is the JSON it prints. A failure allows the call with a warning unless
    --fail-closed.
    """
    if inside_engine():  # a verdict's own CLI engine never gates itself (ADR-A32)
        raise typer.Exit(0)
    event = parse_event(sys.stdin.buffer.read().decode("utf-8", errors="replace"))
    gate = find_gate(event.command, on_push) if event else None
    if event is None or gate is None:
        raise typer.Exit(0)
    protocol = event.protocol

    def failed(problem: str) -> None:
        typer.echo(f"verdict hook: {problem}", err=True)
        why = f"verdict-agent gave no verdict: {problem}"
        if fail_closed:
            _hook_print(hook_output(protocol, "deny", why))
        else:
            _hook_print(hook_output(protocol, None, why, message=f"{why}. The command was allowed."))

    snapshot = git_snapshot(event.cwd, gate.base)
    if snapshot is None:
        failed("no git repository or base branch to compare with")
        raise typer.Exit(0)
    if not snapshot.diff.strip():
        raise typer.Exit(0)  # nothing to rule on
    if not url and not local:
        failed("VERDICT_URL is not set (or pass --local)")
        raise typer.Exit(0)
    try:
        ctx = build_context(gate, snapshot, agent_name(os.environ), _scopes(scope), language)
        verdict = _hook_verdict(ctx, url, api_key, timeout)
    except typer.Exit:  # the remote call or a bad --scope already said why on stderr
        failed("the request failed")
        raise typer.Exit(0) from None
    except Exception as exc:
        failed(f"{type(exc).__name__}: {exc}"[:300])
        raise typer.Exit(0) from None
    decision = permission(verdict)
    note = None if decision else f"verdict-agent APPROVED opening this pull request (id {verdict.id})."
    _hook_print(hook_output(protocol, decision, reason(verdict), message=note))
    raise typer.Exit(0)


def _collect_markdown(directory: Path) -> dict[str, str]:
    if not directory.is_dir():
        raise _fail(f"{directory} is not a directory")
    files = {
        p.relative_to(directory).as_posix(): p.read_text(encoding="utf-8") for p in directory.rglob("*.md")
    }
    if not files:
        raise _fail(f"no .md files under {directory}")
    return files


def _by_folder(files: dict[str, str]) -> dict[str, list[tuple[str, str]]]:
    """The API takes bare filenames plus one scope per request, so files are grouped by folder."""
    groups: dict[str, list[tuple[str, str]]] = {}
    for name, text in files.items():
        path = Path(name)
        folder = path.parent.as_posix()
        groups.setdefault("" if folder == "." else folder, []).append((path.name, text))
    return groups


def _ingest_remote(files: dict[str, str], url: str, api_key: str | None, timeout_s: float) -> dict[str, Any]:
    merged: dict[str, Any] = {"documents": [], "skipped": []}
    for folder, items in sorted(_by_folder(files).items()):
        for start in range(0, len(items), UPLOAD_BATCH):
            body = _upload_batch(items[start : start + UPLOAD_BATCH], folder, url, api_key, timeout_s)
            merged["documents"] += body.get("documents", [])
            merged["skipped"] += body.get("skipped", [])
    return merged


def _upload_batch(
    batch: list[tuple[str, str]], folder: str, url: str, api_key: str | None, timeout_s: float
) -> dict[str, Any]:
    multipart = [("files", (name, text.encode("utf-8"), "text/markdown")) for name, text in batch]
    try:
        response = httpx.post(
            f"{url.rstrip('/')}/api/v1/knowledge",
            files=multipart,
            data={"scope": folder} if folder else None,
            headers=_headers(api_key),
            timeout=client_timeout(timeout_s),
        )
    except httpx.HTTPError as exc:
        raise _fail(f"request to {url} failed: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise _http_error(response)
    body: dict[str, Any] = response.json()
    return body


@app.command()
def ingest(
    directory: Annotated[Path, typer.Argument(help="Directory scanned recursively for *.md files.")],
    url: Annotated[
        str | None, typer.Option(help="Base URL of a running verdict-agent; omit to run locally.")
    ] = None,
    api_key: Annotated[
        str | None, typer.Option(envvar="VERDICT_API_KEY", help="X-API-Key for --url.")
    ] = None,
    scope: Annotated[
        str | None, typer.Option(help="Index everything into this scope (sub-folders become sub-scopes).")
    ] = None,
    timeout: TimeoutOption = DEFAULT_CLIENT_TIMEOUT_S,
) -> None:
    """Index a folder of Markdown (ADRs, runbooks, Obsidian vault). Sub-folders are knowledge scopes."""
    files = _collect_markdown(directory)
    if scope:
        prefix = _scopes([scope])[0]
        files = {f"{prefix}/{name}": text for name, text in files.items()}
    if url:
        report = _ingest_remote(files, url, api_key, timeout)
    else:
        try:
            report = get_engine().ingest_markdown(files).model_dump(mode="json")
        except Exception as exc:
            raise _fail(f"local engine failed: {type(exc).__name__}: {exc}") from None
    chunks = sum(int(d.get("chunks", 0)) for d in report["documents"])
    unchanged = sum(1 for d in report["documents"] if d.get("status") == "unchanged")
    typer.echo(f"indexed {len(report['documents'])} documents ({chunks} chunks, {unchanged} unchanged)")
    if report["skipped"]:
        typer.echo("skipped: " + json.dumps(report["skipped"]))
    for line in _document_warnings(report["documents"]):
        typer.echo(line)


def _document_warnings(documents: list[dict[str, Any]]) -> list[str]:
    """One line per ingest warning (injection markers, an ignored `authority: rule`), ADR-A38."""
    return [f"WARNING {d.get('source')}: {w}" for d in documents for w in d.get("warnings") or []]


def _reindex_remote(url: str, api_key: str | None, prune: bool) -> IngestReport:
    try:
        response = httpx.post(
            f"{url.rstrip('/')}/api/v1/knowledge/reindex",
            params={"prune": "true" if prune else "false"},
            headers=_headers(api_key),
            timeout=REINDEX_TIMEOUT_S,
        )
    except httpx.HTTPError as exc:
        raise _fail(f"request to {url} failed: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise _http_error(response)
    return IngestReport.model_validate(response.json())


def _reindex_summary(report: IngestReport) -> str:
    lines = [
        f"added {report.added}, updated {report.updated}, unchanged {report.unchanged}, "
        f"pruned {len(report.pruned)}, skipped {len(report.skipped)}, flagged {report.flagged} "
        f"({report.total_chunks} chunks) in {report.duration_ms / 1000:.1f}s"
    ]
    if report.pruned:
        lines.append("pruned: " + json.dumps(report.pruned))
    if report.skipped:
        lines.append("skipped: " + json.dumps(report.skipped))
    lines += _document_warnings([d.model_dump() for d in report.documents])
    return "\n".join(lines)


@app.command()
def reindex(
    prune: Annotated[
        bool, typer.Option("--prune", help="Also remove KNOWLEDGE_DIR documents whose file is gone.")
    ] = False,
    url: Annotated[
        str | None, typer.Option(help="Base URL of a running verdict-agent; omit to run locally.")
    ] = None,
    api_key: Annotated[
        str | None, typer.Option(envvar="VERDICT_API_KEY", help="X-API-Key for --url.")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the full IngestReport as JSON.")] = False,
) -> None:
    """Re-index KNOWLEDGE_DIR incrementally: only new or changed documents are embedded again."""
    if url:
        report = _reindex_remote(url, api_key, prune)
    else:
        try:
            report = get_engine(seed=False).reindex(prune)  # no startup seed: report this run's own work
        except FileNotFoundError as exc:
            raise _fail(str(exc)) from None
        except Exception as exc:
            raise _fail(f"local engine failed: {type(exc).__name__}: {exc}") from None
    typer.echo(report.model_dump_json(indent=2) if as_json else _reindex_summary(report))


def _feedback_remote(
    verdict_id: str, feedback: VerdictFeedback, url: str, api_key: str | None, timeout_s: float
) -> VerdictResult:
    try:
        response = httpx.post(
            f"{url.rstrip('/')}/api/v1/verdicts/{verdict_id}/feedback",
            json=feedback.model_dump(mode="json"),
            headers=_headers(api_key),
            timeout=client_timeout(timeout_s),
        )
    except httpx.HTTPError as exc:
        raise _fail(f"request to {url} failed: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise _http_error(response)
    return VerdictResult.model_validate(response.json())


def _feedback_local(verdict_id: str, feedback: VerdictFeedback) -> VerdictResult:
    try:
        return get_engine().record_feedback(verdict_id, feedback)
    except KeyError:
        raise _fail(f"unknown verdict id {verdict_id}") from None
    except ValueError as exc:
        raise _fail(str(exc)) from None


@app.command()
def feedback(
    verdict_id: Annotated[str, typer.Argument(help="`id` of the verdict.")],
    outcome: Annotated[
        str, typer.Argument(help="agree | override: did the human decide as the verdict said?")
    ],
    option: Annotated[
        int | None, typer.Option(help="0-based index of the request option the human chose.")
    ] = None,
    note: Annotated[str, typer.Option(help="Why the human decided this way.")] = "",
    by: Annotated[str, typer.Option(help="Who decided (audit trail).")] = "human",
    url: Annotated[
        str | None, typer.Option(help="Base URL of a running verdict-agent; omit to run locally.")
    ] = None,
    api_key: Annotated[
        str | None, typer.Option(envvar="VERDICT_API_KEY", help="X-API-Key for --url.")
    ] = None,
    timeout: TimeoutOption = DEFAULT_CLIENT_TIMEOUT_S,
) -> None:
    """Record human feedback on a verdict (latest wins). Never writes to the knowledge base."""
    _refuse_inside_engine()
    try:
        body = VerdictFeedback.model_validate(
            {"outcome": outcome, "chosen_option_index": option, "note": note, "given_by": by}
        )
    except ValidationError as exc:
        raise _fail(f"invalid feedback:\n{exc}") from None
    if url:
        verdict = _feedback_remote(quote(verdict_id, safe=""), body, url, api_key, timeout)
    else:
        verdict = _feedback_local(verdict_id, body)
    chosen = verdict.feedback.chosen_option if verdict.feedback else None
    suffix = f" (option: {chosen})" if chosen else ""
    typer.echo(f"recorded {body.outcome} on {verdict.decision.value} verdict {verdict.id}{suffix}")


def _calibration_store(
    embedding_backend: str | None, embedding_model: str | None, in_memory: bool, knowledge_dir: Path | None
) -> tuple[Any, int]:
    """The configured knowledge store, or a fresh in-memory index of KNOWLEDGE_DIR (always so for another
    embedding model: its collection would otherwise be built inside the real store)."""
    from qdrant_client import QdrantClient

    from app.core.redaction import PIIRedactor
    from app.rag.embeddings import make_embedder
    from app.rag.store import ORIGIN_KNOWLEDGE, KnowledgeStore, make_qdrant_client

    overrides = {
        key: value
        for key, value in {"embedding_backend": embedding_backend, "embedding_model": embedding_model}.items()
        if value
    }
    settings = get_settings().model_copy(update=overrides)
    fresh = in_memory or bool(overrides)
    embedder = make_embedder(
        settings.embedding_backend, settings.embedding_model, settings.embedding_min_score
    )
    store = KnowledgeStore(
        QdrantClient(location=":memory:") if fresh else make_qdrant_client(settings),
        embedder,
        PIIRedactor(),
        context_scopes=settings.knowledge_context_scopes,
        snippet_chars=settings.snippet_chars,
        section_chars=settings.section_chars,
    )
    if fresh:
        store.ingest_directory(knowledge_dir or settings.knowledge_dir, origin=ORIGIN_KNOWLEDGE)
    return store, settings.max_citations_per_source


@app.command()
def calibrate(
    probes: Annotated[
        Path, typer.Option("--probes", help='JSON list of {question, expect: [paths/globs] | "off_topic"}.')
    ],
    scope: Annotated[
        list[str] | None, typer.Option("--scope", help="Scope for probes that name none. Repeatable.")
    ] = None,
    k: Annotated[int, typer.Option(min=3, max=20, help="Hits per probe (hit@3 needs at least 3).")] = 5,
    embedding_model: Annotated[
        str | None, typer.Option(help="Compare another fastembed model (indexes KNOWLEDGE_DIR in memory).")
    ] = None,
    embedding_backend: Annotated[
        str | None, typer.Option(help="fastembed or hashing (indexes KNOWLEDGE_DIR in memory).")
    ] = None,
    in_memory: Annotated[
        bool,
        typer.Option(
            "--in-memory", help="Index KNOWLEDGE_DIR into memory instead of opening the configured store."
        ),
    ] = False,
    knowledge_dir: Annotated[
        Path | None, typer.Option(help="Folder to index with --in-memory (default: KNOWLEDGE_DIR).")
    ] = None,
    min_hit_at_1: Annotated[
        float | None, typer.Option(min=0.0, max=1.0, help="Exit 1 when hit@1 is below this (CI gate).")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the full report as JSON.")] = False,
) -> None:
    """Measure retrieval on your knowledge base with probe questions and suggest EMBEDDING_MIN_SCORE."""
    from app.rag.calibrate import Probe, build_report, load_probes, render_text, run_probes
    from app.schemas import Citation

    if embedding_backend not in (None, "fastembed", "hashing"):
        raise _fail("--embedding-backend must be fastembed or hashing")
    try:
        items = load_probes(probes)
    except ValueError as exc:
        raise _fail(str(exc)) from None
    default_scopes = _scopes(scope)
    for p in items:
        p.scopes = _scopes(p.scopes) or default_scopes
    try:
        store, per_source = _calibration_store(embedding_backend, embedding_model, in_memory, knowledge_dir)
    except FileNotFoundError as exc:
        raise _fail(str(exc)) from None
    except Exception as exc:  # e.g. the embedded store is locked by a running server
        raise _fail(
            f"cannot open the knowledge store ({type(exc).__name__}: {exc}); "
            "stop the server that uses it, or pass --in-memory"
        ) from None

    def search(p: Probe, n: int) -> list[Citation]:  # the verdict's own search, minus the threshold
        hits: list[Citation] = store.search(
            p.question, k=n, min_score=0.0, scopes=p.scopes, layer=p.layer, per_source=per_source
        )
        return hits

    report = build_report(run_probes(items, search, k), store.min_score, k)
    typer.echo(report.model_dump_json(indent=2) if as_json else render_text(report))
    if min_hit_at_1 is not None and (report.hit_at_1 or 0.0) < min_hit_at_1:
        typer.echo(f"hit@1 {report.hit_at_1} is below --min-hit-at-1 {min_hit_at_1}", err=True)
        raise typer.Exit(1)


def _version_lines(config: ServerConfig) -> list[str]:
    lines = [f"server  {config.version}"]
    if config.latest_version is None:
        lines.append("latest  unknown (the server's UPDATE_CHECK is off or has no answer yet)")
    else:
        newer = " (update available)" if config.update_available else ""
        lines.append(f"latest  {config.latest_version}{newer}")
    return lines


@app.command("version")
def version_command(
    url: Annotated[
        str | None, typer.Option(help="Also show the server's version and the latest release it knows of.")
    ] = None,
    api_key: Annotated[
        str | None, typer.Option(envvar="VERDICT_API_KEY", help="X-API-Key for --url.")
    ] = None,
) -> None:
    """Print this client's version; with --url also the server's and the latest release (3: unreachable)."""
    typer.echo(f"client  {current_version()}")
    if not url:
        return
    config = _server_config(url, api_key)
    if config is None:
        raise _fail(f"could not read {url.rstrip('/')}{CONFIG_PATH} (unreachable, wrong key or older server)")
    for line in _version_lines(config):
        typer.echo(line)
    if warning := version_warning(config):
        typer.echo(f"warning: {warning}", err=True)


@app.command("mcp")
def mcp_server(
    url: Annotated[
        str | None,
        typer.Option(
            help="Forward to a deployed verdict-agent. Omitted or empty: run the engine locally on the "
            "project's own decision records (VERDICT_PROJECT_DIR, KNOWLEDGE_DIR, LLM_PROVIDER override)."
        ),
    ] = None,
    api_key: Annotated[
        str | None, typer.Option(envvar="VERDICT_API_KEY", help="X-API-Key for --url.")
    ] = None,
    timeout: TimeoutOption = DEFAULT_CLIENT_TIMEOUT_S,
) -> None:
    """Run the MCP server over stdio for Claude Code, Copilot, Cursor, Codex and other agents."""
    from app.mcp.server import run_stdio

    run_stdio(url, api_key, timeout)


@app.command()
def serve(
    host: Annotated[
        str,
        typer.Option(
            help="Bind address. Clients use http://127.0.0.1:<port>, not localhost (slow on Windows)."
        ),
    ] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port (7860 = container default).")] = 7860,
) -> None:
    """Run the API + UI (uvicorn)."""
    import uvicorn

    uvicorn.run("app.main:app", host=host, port=port)


if __name__ == "__main__":
    app()
