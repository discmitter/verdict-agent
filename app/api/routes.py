"""/api/v1 routes. Thin layer: validate at the boundary, delegate to the VerdictEngine protocol."""

from __future__ import annotations

import hashlib
import unicodedata
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Response, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ValidationError

from app.api.deps import (
    EngineDep,
    Principal,
    SettingsDep,
    get_idempotency_store,
    require_api_key,
    require_engine_ready,
)
from app.api.idempotency import IdempotencyConflictError, IdempotencyStore, IdempotentRunAbortedError
from app.core.scopes import MAX_SCOPES, is_safe_name, normalize_scopes
from app.core.server_config import allowed_engines_error
from app.schemas import (
    Basis,
    Citation,
    Decision,
    DocumentStats,
    EscalationResolution,
    FeedbackStats,
    IngestReport,
    Mode,
    ScopeInfo,
    VerdictFeedback,
    VerdictFilter,
    VerdictResult,
    WorkItemContext,
    scope_counts,
)

MAX_UPLOAD_BYTES = 1_000_000
MAX_UPLOAD_FILES = 20
MAX_FILENAME_CHARS = 154

# Order matters: rate limit + auth first, then the warm-up check, so anonymous callers still get 401/429.
router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_api_key), Depends(require_engine_ready)])


class DocumentList(BaseModel):
    documents: list[str]
    count: int
    stats: list[DocumentStats] = []


def _scopes(raw: list[str]) -> list[str]:
    try:
        return normalize_scopes(raw)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None


def _body_hash(ctx: WorkItemContext) -> str:
    return hashlib.sha256(ctx.model_dump_json().encode()).hexdigest()


@router.post("/verdicts", response_model=VerdictResult, tags=["verdicts"])
async def create_verdict(
    ctx: WorkItemContext,
    response: Response,
    engine: EngineDep,
    principal: Principal,
    settings: SettingsDep,
    store: Annotated[IdempotencyStore, Depends(get_idempotency_store)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=200)] = None,
) -> VerdictResult:
    """Rule on a decision or incident. Send `Idempotency-Key` to make retries safe (replays never re-run,
    also across a restart while the data directory persists).

    422 when `allowed_engines` names no engine in the server's `CLI_ENGINES` (see `GET /config`): such a
    request can never be served, and a configuration error is not a decision."""
    if problem := allowed_engines_error(settings, ctx.allowed_engines):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, problem)
    if not idempotency_key:
        return await engine.evaluate(ctx)
    try:
        result, replayed = await store.run(
            f"{principal}:{idempotency_key}",
            _body_hash(ctx),
            lambda: engine.evaluate(ctx),
            lambda verdict_id: run_in_threadpool(engine.get_verdict, verdict_id),
        )
    except IdempotencyConflictError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Idempotency-Key was already used with a different body"
        ) from None
    except IdempotentRunAbortedError:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The original request for this Idempotency-Key was aborted; retry"
        ) from None
    if replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result


def verdict_filter(
    agent: Annotated[str | None, Query(max_length=100, description="`source.agent` of the request.")] = None,
    scope: Annotated[str | None, Query(max_length=200, description="A knowledge scope searched.")] = None,
    mode: Mode | None = None,
    provider: Annotated[str | None, Query(max_length=50, description="`usage.provider`.")] = None,
    basis: Annotated[Basis | None, Query(description="`basis`: direct, analogy or none.")] = None,
    since: Annotated[
        datetime | None, Query(description="Created at or after (ISO 8601; naive = UTC).")
    ] = None,
    until: Annotated[datetime | None, Query(description="Created before (ISO 8601; naive = UTC).")] = None,
) -> VerdictFilter:
    """Query parameters shared by the verdict list and the stats: all given ones must match."""
    try:
        return VerdictFilter(
            agent=agent or None,
            scope=scope or None,
            mode=mode,
            provider=provider or None,
            basis=basis,
            since=since,
            until=until,
        )
    except ValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, exc.errors()[0]["msg"]) from None


FilterDep = Annotated[VerdictFilter, Depends(verdict_filter)]


@router.get("/verdicts", response_model=list[VerdictResult], tags=["verdicts"])
async def list_verdicts(
    engine: EngineDep,
    filters: FilterDep,
    escalated_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[VerdictResult]:
    """Stored verdicts, newest first. Filter by agent, scope, mode, provider, basis and time window."""
    return await run_in_threadpool(
        engine.list_verdicts, escalated_only=escalated_only, limit=limit, filters=filters
    )


@router.get("/verdicts/stats", response_model=FeedbackStats, tags=["verdicts"])
async def feedback_stats(engine: EngineDep, filters: FilterDep) -> FeedbackStats:
    """Agreement with human feedback: overall, per decision, per risk level and per basis (declared before
    `{id}`).

    The same filters as the list narrow it, e.g. `?agent=backlog-runner&since=2026-12-01` keeps a runner's
    verdicts apart from manual tests, and `?basis=analogy` counts only rules applied by analogy.
    """
    return await run_in_threadpool(engine.feedback_stats, filters)


@router.get("/verdicts/{verdict_id}", response_model=VerdictResult, tags=["verdicts"])
async def get_verdict(verdict_id: str, engine: EngineDep) -> VerdictResult:
    verdict = await run_in_threadpool(engine.get_verdict, verdict_id)
    if verdict is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Verdict not found")
    return verdict


@router.post("/verdicts/{verdict_id}/resolve", response_model=VerdictResult, tags=["verdicts"])
async def resolve_verdict(
    verdict_id: str, resolution: EscalationResolution, engine: EngineDep
) -> VerdictResult:
    """Record a human ruling on an ESCALATED verdict; the engine writes it back to the KB as an ADR."""
    verdict = await run_in_threadpool(engine.get_verdict, verdict_id)
    if verdict is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Verdict not found")
    if verdict.decision != Decision.ESCALATED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only ESCALATED verdicts can be resolved")
    try:
        return await run_in_threadpool(engine.resolve_escalation, verdict_id, resolution)
    except KeyError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Verdict not found") from None
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)[:200]) from None


@router.post("/verdicts/{verdict_id}/feedback", response_model=VerdictResult, tags=["verdicts"])
async def record_feedback(verdict_id: str, feedback: VerdictFeedback, engine: EngineDep) -> VerdictResult:
    """Record whether the human agreed with a verdict of any decision. Latest wins; the KB is untouched."""
    try:
        return await run_in_threadpool(engine.record_feedback, verdict_id, feedback)
    except KeyError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Verdict not found") from None
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)[:200]) from None


def normalize_markdown_name(name: str | None) -> str | None:
    """A bare `*.md` filename in NFC, or None: no directories, no traversal, no hidden files.

    Unicode letters and digits are allowed (`Decyzje-ąę.md`, `_shared.md`). Shared with the UI uploader.
    """
    if not name:
        return None
    name = unicodedata.normalize("NFC", name)
    if ".." in name or not name.endswith(".md") or not is_safe_name(name, MAX_FILENAME_CHARS):
        return None
    return name


def is_safe_markdown_name(name: str | None) -> bool:
    return normalize_markdown_name(name) is not None


def _validate_filename(name: str | None) -> str:
    safe = normalize_markdown_name(name)
    if safe is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Each file must be a plain '*.md' filename (letters, digits, '_' and '.- ', no paths)",
        )
    return safe


async def _read_markdown(upload: UploadFile) -> tuple[str, str]:
    name = _validate_filename(upload.filename)
    raw = await upload.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"{name} exceeds {MAX_UPLOAD_BYTES} bytes")
    try:
        return name, raw.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{name} is not valid UTF-8") from None


@router.post("/knowledge", response_model=IngestReport, tags=["knowledge"])
async def upload_knowledge(
    engine: EngineDep,
    files: Annotated[list[UploadFile], File(description="Markdown files")],
    scope: Annotated[
        str | None,
        Form(max_length=200, description="Knowledge scope (folder) for these files, e.g. 'payments'."),
    ] = None,
) -> IngestReport:
    """Index Markdown documents (≤20 files, ≤1 MB each) company-wide or into one scope. PII-redacted."""
    if not files or len(files) > MAX_UPLOAD_FILES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Send 1-{MAX_UPLOAD_FILES} files")
    prefix = f"{_scopes([scope])[0]}/" if scope and scope.strip() else ""
    docs: dict[str, str] = {}
    for upload in files:
        name, text = await _read_markdown(upload)
        docs[prefix + name] = text
    return await run_in_threadpool(engine.ingest_markdown, docs)


@router.post("/knowledge/reindex", response_model=IngestReport, tags=["knowledge"])
async def reindex_knowledge(
    engine: EngineDep,
    prune: Annotated[bool, Query(description="Remove KNOWLEDGE_DIR documents whose file is gone.")] = False,
) -> IngestReport:
    """Incrementally re-index the server's KNOWLEDGE_DIR: only new or changed documents are embedded.

    Returns `added`/`updated`/`unchanged` counts, the `pruned` sources and `duration_ms`. Uploaded documents
    and human rulings are never pruned. 409 when KNOWLEDGE_DIR does not exist on the server.
    """
    try:
        return await run_in_threadpool(engine.reindex, prune)
    except FileNotFoundError:
        raise HTTPException(status.HTTP_409_CONFLICT, "KNOWLEDGE_DIR does not exist on the server") from None


@router.get("/knowledge", response_model=DocumentList, tags=["knowledge"])
async def list_knowledge(engine: EngineDep) -> DocumentList:
    stats = await run_in_threadpool(engine.document_stats)
    return DocumentList(documents=[d.source for d in stats], count=len(stats), stats=stats)


@router.get("/knowledge/scopes", response_model=list[ScopeInfo], tags=["knowledge"])
async def list_knowledge_scopes(engine: EngineDep) -> list[ScopeInfo]:
    """Knowledge scopes (folders) with document counts per layer; the same data as MCP `list_scopes`."""
    return scope_counts(await run_in_threadpool(engine.document_stats))


@router.get("/knowledge/search", response_model=list[Citation], tags=["knowledge"])
async def search_knowledge(
    engine: EngineDep,
    q: Annotated[str, Query(min_length=1, max_length=1_000)],
    k: Annotated[int, Query(ge=1, le=20)] = 5,
    scope: Annotated[list[str] | None, Query(max_length=MAX_SCOPES)] = None,
) -> list[Citation]:
    """Retrieval inspector: what the agent would see for this query (`scope` may repeat)."""
    return await run_in_threadpool(engine.search, q, k, _scopes(scope or []))
