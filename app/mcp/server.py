"""MCP server: verdict-agent as native tools for coding agents (Claude Code, Copilot, Cursor, Codex …).

`verdict mcp` speaks MCP over stdio. By default the engine runs in-process on the decision records of the
project the agent works in (no server, no key; see app.mcp.project). With `--url` every call goes to a
deployed verdict-agent over REST, so a company runs one service and each developer's agent talks to it.
stdout belongs to the protocol: logs go to stderr.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Annotated, Any, Protocol

import httpx
from mcp.server.mcpserver import Context, ListRoots, MCPServer, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ListRootsResult, ToolAnnotations
from pydantic import BaseModel, Field, ValidationError

from app.core.client import retry_hint
from app.core.client_timeout import DEFAULT_CLIENT_TIMEOUT_S, client_timeout
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.recursion import REFUSAL, inside_engine
from app.core.server_config import CONFIG_TIMEOUT_S, allowed_engines_error, check_client, version_warning
from app.engine import VerdictEngine
from app.mcp.project import Project, SessionInfo, no_knowledge_message, resolve_project
from app.schemas import (
    Citation,
    Decision,
    DocumentStats,
    FeedbackOutcome,
    Mode,
    ScopeInfo,
    ServerConfig,
    SourceRef,
    VerdictFeedback,
    VerdictResult,
    WorkItemContext,
    scope_counts,
)

log = get_logger(__name__)
VERDICT_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"  # also keeps the id safe inside a REST path
NEXT_STEP = {
    Decision.APPROVED: "Proceed with chosen_option.",
    Decision.REJECTED: "Do not proceed with the rejected option. Pursue chosen_option instead when it is "
    "set; otherwise change the approach as the reasoning explains.",
    Decision.ESCALATED: "Stop and ask the user. Show escalation_reason, the options and the recommendation "
    "(chosen_option). Do not decide yourself.",
}
INSTRUCTIONS = """verdict-agent rules on engineering decisions from the team's ADRs, runbooks and standards.
Call request_verdict before you make a decision the team may have rules about: adding a dependency, changing a
public API, schema migrations, security or PII handling, retries and timeouts, or triaging an incident from
logs. Act on `next_step`. ESCALATED means a human decides: stop and ask, never work around it. If the tool
fails, do not proceed with the risky change. Use list_scopes to find the team's scope when the repo belongs
to one team; leave scopes empty to search the whole knowledge base. When the user decides on a verdict
(for example after an escalation), call record_feedback: agree if they took the verdict's decision or
recommendation, override if they chose differently."""


class VerdictSummary(BaseModel):
    """What an agent needs to act on a verdict. The full record is in the verdict-agent UI/API under `id`."""

    id: str
    decision: Decision
    next_step: str
    chosen_option: str | None
    chosen_option_index: int | None = Field(
        default=None,
        description="0-based index into options of the option to pursue (REJECTED: the alternative)",
    )
    rejected_option_index: int | None = Field(
        default=None, description="REJECTED only: 0-based index of the rejected option"
    )
    confidence: float
    risk_level: str
    reasoning: str
    recommended_actions: list[str]
    escalation_reason: str | None
    basis: str | None = Field(
        default=None,
        description="direct | analogy | none: how the rules support the decision (a signal, never a gate)",
    )
    citations: list[str] = Field(description="Knowledge base rules the verdict relied on")
    context_used: list[str] = Field(
        default_factory=list, description="Background shown to the model (not rules, never a basis)"
    )
    scopes: list[str]
    pr_comment_markdown: str


class KnowledgeHit(BaseModel):
    source: str
    section: str
    score: float
    snippet: str
    authority: str = Field(default="rule", description="rule (a basis for decisions) or context (background)")


class FeedbackReceipt(BaseModel):
    id: str
    decision: Decision
    outcome: FeedbackOutcome
    chosen_option: str | None


def _section(c: Citation) -> str:
    return f"{c.source} § {c.heading.split(' > ')[-1]}" if c.heading else c.source


def summarize(v: VerdictResult) -> VerdictSummary:
    return VerdictSummary(
        id=v.id,
        decision=v.decision,
        next_step=NEXT_STEP[v.decision],
        chosen_option=v.chosen_option,
        chosen_option_index=v.chosen_option_index,
        rejected_option_index=v.rejected_option_index,
        confidence=v.confidence,
        risk_level=v.risk_level.value,
        reasoning=v.reasoning,
        recommended_actions=v.recommended_actions,
        escalation_reason=v.escalation_reason,
        basis=v.basis,
        citations=[_section(c) for c in v.citations],
        context_used=[_section(c) for c in v.context_used],
        scopes=v.scopes,
        pr_comment_markdown=v.pr_comment_markdown,
    )


# ---------------------------------------------------------------- backends


class Backend(Protocol):
    def needs_session(self) -> bool:
        """True until the backend knows the session's project (the client's roots and name)."""
        ...

    async def prepare(self, session: SessionInfo) -> None: ...

    async def evaluate(self, ctx: WorkItemContext) -> VerdictResult: ...

    async def search(self, query: str, k: int, scopes: list[str]) -> list[Citation]: ...

    async def document_stats(self) -> list[DocumentStats]: ...

    async def record_feedback(self, verdict_id: str, feedback: VerdictFeedback) -> VerdictResult: ...


class LocalBackend:
    """The in-process engine. It is built on a background thread at start, so the first call is fast."""

    def __init__(
        self, engine_factory: Callable[[], VerdictEngine], settings_factory: Callable[[], Any] | None = None
    ) -> None:
        self._factory = engine_factory
        self._settings = settings_factory or get_settings

    def warm_up(self) -> None:
        threading.Thread(target=self._factory, name="verdict-engine-warmup", daemon=True).start()

    def needs_session(self) -> bool:
        return False

    async def prepare(self, session: SessionInfo) -> None:
        return None

    async def _engine(self) -> VerdictEngine:
        return await asyncio.to_thread(self._factory)

    async def evaluate(self, ctx: WorkItemContext) -> VerdictResult:
        if problem := allowed_engines_error(self._settings(), ctx.allowed_engines):
            raise ToolError(problem)  # a configuration error, not a decision (the API answers 422)
        return await (await self._engine()).evaluate(ctx)

    async def search(self, query: str, k: int, scopes: list[str]) -> list[Citation]:
        engine = await self._engine()
        return await asyncio.to_thread(engine.search, query, k, scopes)

    async def document_stats(self) -> list[DocumentStats]:
        return await asyncio.to_thread((await self._engine()).document_stats)

    async def record_feedback(self, verdict_id: str, feedback: VerdictFeedback) -> VerdictResult:
        engine = await self._engine()
        try:
            return await asyncio.to_thread(engine.record_feedback, verdict_id, feedback)
        except KeyError:
            raise ToolError(f"unknown verdict id {verdict_id}") from None
        except ValueError as exc:
            raise ToolError(str(exc)) from None


class ProjectBackend(LocalBackend):
    """The in-process engine for the session's project, built on the first tool call (ADR-A37).

    The project folder is known only once the client has said who it is and, for Claude Code, sent its roots.
    Until then a background thread loads the embedding model, the slow part of the first build.
    """

    def __init__(
        self,
        build: Callable[[Any], VerdictEngine],
        resolve: Callable[[SessionInfo], Project] = resolve_project,
    ) -> None:
        super().__init__(self._built, settings_factory=self._project_settings)
        self._build = build
        self._resolve = resolve
        self._lock = threading.Lock()
        self._engine_obj: VerdictEngine | None = None
        self._project: Project | None = None

    def warm_up(self) -> None:
        threading.Thread(target=_load_embedder, name="verdict-embedder-warmup", daemon=True).start()

    def needs_session(self) -> bool:
        return self._engine_obj is None

    async def prepare(self, session: SessionInfo) -> None:
        if self._engine_obj is None:
            await asyncio.to_thread(self._build_once, session)

    def _build_once(self, session: SessionInfo) -> None:
        with self._lock:
            if self._engine_obj is not None:
                return
            project = self._resolve(session)
            if project.knowledge_dir is None:
                raise ToolError(no_knowledge_message(project))  # not kept: the next call looks again
            log.info(
                "mcp_project",
                root=str(project.root),
                knowledge_dir=str(project.knowledge_dir),
                data_dir=project.settings.data_dir,
                provider=project.settings.llm_provider,
                cli_engines=project.settings.cli_engines,
            )
            self._engine_obj = self._build(project.settings)
            self._project = project

    def _built(self) -> VerdictEngine:
        if self._engine_obj is None:
            raise ToolError("verdict-agent has not found the project yet; call the tool again")
        return self._engine_obj

    def _project_settings(self) -> Any:
        return self._project.settings if self._project else get_settings()


def _load_embedder() -> None:
    """Load (and on first use download) the embedding model, so the first verdict does not wait for it."""
    from app.mcp.project import LocalSettings
    from app.rag.embeddings import make_embedder

    try:
        settings = LocalSettings()
        make_embedder(
            settings.embedding_backend, settings.embedding_model, settings.embedding_min_score
        ).embed_query("warm-up")
    except Exception as exc:  # best effort: the first build reports a real problem
        log.warning("mcp_embedder_warmup_failed", error=type(exc).__name__)


class RemoteBackend:
    """A deployed verdict-agent over REST (`X-API-Key`). Errors become ToolErrors, never partial results."""

    def __init__(
        self,
        url: str,
        api_key: str | None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = DEFAULT_CLIENT_TIMEOUT_S,
    ) -> None:
        headers = {"X-API-Key": api_key} if api_key else {}
        self._client = httpx.AsyncClient(
            base_url=f"{url.rstrip('/')}/api/v1",
            headers=headers,
            timeout=client_timeout(timeout_s),
            transport=transport,
        )
        self._url = url
        self._timeout_s = timeout_s
        self._config: ServerConfig | None = None
        self._config_checked = False

    def needs_session(self) -> bool:
        return False

    async def prepare(self, session: SessionInfo) -> None:
        return None

    async def _server_config(self) -> ServerConfig | None:
        """`GET /config` once per session; None from an older server or on any error (best effort)."""
        if not self._config_checked:
            self._config_checked = True
            try:
                response = await self._client.get("/config", timeout=client_timeout(CONFIG_TIMEOUT_S))
                if response.status_code == 200:
                    self._config = ServerConfig.model_validate(response.json())
            except (httpx.HTTPError, ValueError):
                self._config = None
            if self._config and (warning := check_client(self._config, [], self._timeout_s)[0]):
                log.warning("client_timeout_below_recommended", detail=warning)  # stderr: stdout is MCP's
            if self._config and (mismatch := version_warning(self._config)):
                log.warning("client_server_version_mismatch", detail=mismatch)
        return self._config

    async def _check(self, ctx: WorkItemContext) -> None:
        config = await self._server_config()
        if config and (error := check_client(config, ctx.allowed_engines, self._timeout_s)[1]):
            raise ToolError(error)

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ToolError(f"verdict-agent at {self._url} is unreachable ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise ToolError(
                f"verdict-agent returned HTTP {response.status_code}: {response.text[:300]}"
                f"{retry_hint(response.headers)}"
            )
        return response.json()

    async def evaluate(self, ctx: WorkItemContext) -> VerdictResult:
        await self._check(ctx)
        body = await self._request("POST", "/verdicts", json=ctx.model_dump(mode="json"))
        return VerdictResult.model_validate(body)

    async def search(self, query: str, k: int, scopes: list[str]) -> list[Citation]:
        params: list[tuple[str, str | int]] = [("q", query), ("k", k), *(("scope", s) for s in scopes)]
        body = await self._request("GET", "/knowledge/search", params=params)
        return [Citation.model_validate(c) for c in body]

    async def document_stats(self) -> list[DocumentStats]:
        body = await self._request("GET", "/knowledge")
        return [DocumentStats.model_validate(s) for s in body.get("stats", [])]

    async def record_feedback(self, verdict_id: str, feedback: VerdictFeedback) -> VerdictResult:
        body = await self._request(
            "POST", f"/verdicts/{verdict_id}/feedback", json=feedback.model_dump(mode="json")
        )
        return VerdictResult.model_validate(body)


# ---------------------------------------------------------------- server

Scopes = Annotated[
    list[str],
    Field(description='Knowledge scopes (folders) such as ["payments"]; empty searches the whole base'),
]


def _refuse_inside_engine() -> None:
    """A verdict's own CLI engine must not start another verdict or record feedback (ADR-A32).

    Read-only lookups (`search_knowledge`, `list_scopes`) stay available: they run no model, so they cannot
    loop, and they only show the knowledge base the engine already answers from.
    """
    if inside_engine():
        raise ToolError(REFUSAL)


def _client_name(ctx: Context) -> str | None:
    params = getattr(ctx.session, "client_params", None)
    info = getattr(params, "client_info", None)
    return getattr(info, "name", None)


class VerdictServer(MCPServer):
    """The MCP server with its backend, so the roots resolver can ask whether the project is known yet."""

    def __init__(self, backend: Backend) -> None:
        super().__init__(name="verdict-agent", instructions=INSTRUCTIONS)
        self.backend = backend


def _backend(ctx: Context) -> Backend:
    server = ctx.mcp_server
    assert isinstance(server, VerdictServer)
    return server.backend


async def _client_roots(ctx: Context) -> ListRootsResult | ListRoots:
    """The client's roots, asked only while the backend looks for the project and only from a client that
    supports roots (Claude Code does; Copilot CLI does not)."""
    capabilities = ctx.client_capabilities
    if not _backend(ctx).needs_session() or capabilities is None or capabilities.roots is None:
        return ListRootsResult(roots=[])
    return ListRoots()


Roots = Annotated[ListRootsResult, Resolve(_client_roots)]


async def _prepare(roots: ListRootsResult, ctx: Context) -> None:
    backend = _backend(ctx)
    if backend.needs_session():
        await backend.prepare(SessionInfo([str(r.uri) for r in roots.roots], _client_name(ctx)))


def build_server(backend: Backend) -> MCPServer:
    server = VerdictServer(backend)

    @server.tool(
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
    )
    async def request_verdict(
        title: Annotated[str, Field(description="Short name of the decision or incident")],
        question: Annotated[str, Field(description="The decision to make, as a question")],
        context: Annotated[str, Field(description="Diff, logs or stack trace (secrets are redacted)")] = "",
        options: Annotated[list[str], Field(description="The alternatives you are choosing between")] = [],  # noqa: B006
        mode: Annotated[
            Mode, Field(description="pr_decision, or incident_triage for logs")
        ] = Mode.PR_DECISION,
        scopes: Scopes = [],  # noqa: B006
        exclude_sources: Annotated[
            list[str],
            Field(
                description="Knowledge base documents never to cite, as paths or globs (e.g. the PR or issue "
                "export the question came from: prs/pr-121-*)"
            ),
        ] = [],  # noqa: B006
        context_scopes: Annotated[
            list[str],
            Field(
                description="Scopes to take background from (PR descriptions, reviews, tasks): shown to "
                "the verdict model as additional information, never as a basis for the decision"
            ),
        ] = [],  # noqa: B006
        allowed_engines: Annotated[
            list[str],
            Field(
                description="CLI engines the verdict may use when verdict-agent runs on coding-agent CLIs "
                "(e.g. ['claude']): leave out an engine whose subscription window you need or have exhausted"
            ),
        ] = [],  # noqa: B006
        language: Annotated[
            str | None,
            Field(
                description="BCP 47 tag of the language for the reasoning and recommended actions "
                "(e.g. 'pl'); decision values stay in English. Omit for English"
            ),
        ] = None,
        repo: Annotated[str | None, Field(description="Repository, for the audit trail")] = None,
        pr: Annotated[str | None, Field(description="Pull request or task id, for the audit trail")] = None,
        *,
        roots: Roots,
        ctx: Context,
    ) -> VerdictSummary:
        """Ask for a verdict on an engineering decision or incident before acting on it.

        Answers from the team's ADRs, runbooks and standards. Returns APPROVED (proceed), REJECTED (do not)
        or ESCALATED (stop and ask the user). Follow `next_step`.
        """
        _refuse_inside_engine()
        await _prepare(roots, ctx)
        try:
            work = WorkItemContext(
                mode=mode,
                title=title,
                question=question,
                context=context,
                options=options,
                scopes=scopes,
                exclude_sources=exclude_sources,
                context_scopes=context_scopes,
                allowed_engines=allowed_engines,
                language=language,
                source=SourceRef(agent="mcp", repo=repo, pr=pr),
            )
        except ValidationError as exc:
            raise ToolError(_validation_message(exc)) from None
        return summarize(await backend.evaluate(work))

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    async def search_knowledge(
        query: Annotated[str, Field(description="What to look up, e.g. 'retry policy for HTTP clients'")],
        k: Annotated[int, Field(ge=1, le=20, description="Sections to return")] = 5,
        scopes: Scopes = [],  # noqa: B006
        *,
        roots: Roots,
        ctx: Context,
    ) -> list[KnowledgeHit]:
        """Search the team's ADRs, runbooks and standards without asking for a verdict."""
        if not query.strip():
            raise ToolError("query is empty")
        await _prepare(roots, ctx)
        try:
            normalized = WorkItemContext(title="search", question="search", scopes=scopes).scopes
        except ValidationError as exc:
            raise ToolError(_validation_message(exc)) from None
        hits = await backend.search(query.strip()[:1_000], k, normalized)
        return [
            KnowledgeHit(
                source=c.source,
                section=c.heading.split(" > ")[-1],
                score=round(c.score, 3),
                snippet=" ".join(c.snippet.split())[:400],
                authority=c.authority,
            )
            for c in hits
        ]

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    async def list_scopes(*, roots: Roots, ctx: Context) -> list[ScopeInfo]:
        """List the knowledge scopes (team, domain or project folders) and how many documents each holds.

        `rules` documents can ground a verdict; `context` documents are background only.
        """
        await _prepare(roots, ctx)
        return scope_counts(await backend.document_stats())

    @server.tool(
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
        )
    )
    async def record_feedback(
        verdict_id: Annotated[str, Field(pattern=VERDICT_ID_PATTERN, description="`id` of the verdict")],
        outcome: Annotated[
            FeedbackOutcome,
            Field(description="agree: the user took the verdict's decision or recommendation; override: not"),
        ],
        chosen_option_index: Annotated[
            int | None, Field(description="0-based index of the option the user chose, if any")
        ] = None,
        note: Annotated[str, Field(description="Why the user decided this way (optional)")] = "",
        *,
        roots: Roots,
        ctx: Context,
    ) -> FeedbackReceipt:
        """Record how the user decided on a verdict, so the team can measure how often verdicts are right.

        Latest feedback wins. It does not change the verdict or the knowledge base.
        """
        _refuse_inside_engine()
        await _prepare(roots, ctx)
        try:
            feedback = VerdictFeedback(
                outcome=outcome, chosen_option_index=chosen_option_index, note=note, given_by="mcp"
            )
        except ValidationError as exc:
            raise ToolError(_validation_message(exc)) from None
        verdict = await backend.record_feedback(verdict_id, feedback)
        recorded = verdict.feedback
        return FeedbackReceipt(
            id=verdict.id,
            decision=verdict.decision,
            outcome=outcome,
            chosen_option=recorded.chosen_option if recorded else None,
        )

    return server


def _validation_message(exc: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in exc.errors())


def run_stdio(
    url: str | None = None, api_key: str | None = None, timeout_s: float = DEFAULT_CLIENT_TIMEOUT_S
) -> None:
    """Entry point of `verdict mcp`; `timeout_s` applies to `--url` requests only."""
    if url:
        backend: Backend = RemoteBackend(url, api_key, timeout_s=timeout_s)
    else:
        from app.graph.service import build_engine

        local = ProjectBackend(build_engine)
        local.warm_up()
        backend = local
    build_server(backend).run("stdio")
