"""Application settings. Every value comes from the environment (or `.env`); nothing secret lives in code."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.core.language import normalize_language
from app.core.scopes import normalize_scopes
from app.schemas import MAX_CONTEXT_CHARS

Provider = Literal["heuristic", "anthropic", "google", "cli"]
# Multilingual (~50 languages), INT8: ~750 MB peak working set fits the 1 GiB demo container. See ADR-A11.
DEFAULT_EMBEDDING_MODEL = "paraphrase-multilingual-MiniLM-L12-v2-int8"
# The seed knowledge base's dependency policy: knowledge/ADR-001-tech-stack.md. See ADR-A40.
DEFAULT_DEPENDENCY_POLICY = "ADR-001"


class CliEngineSettings(BaseModel):
    """Overrides for one CLI engine (LLM_PROVIDER=cli). Unset fields keep the engine's defaults."""

    command: str | None = None  # executable name or path, e.g. `claude` or `/opt/bin/claude`
    model: str | None = None  # passed with the engine's model flag; unset = the CLI's own default
    effort: str | None = None  # reasoning effort, where the CLI supports it (claude, copilot, codex)
    args: list[str] | None = None  # replaces the engine's default flags (model/effort/schema still added)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", env_nested_delimiter="__"
    )

    # LLM providers
    llm_provider: Provider = "heuristic"
    fallback_provider: Provider = "heuristic"
    anthropic_api_key: SecretStr | None = None
    anthropic_model: str = "claude-sonnet-5-5"
    anthropic_fallback_model: str = "claude-haiku-5-5"
    # How much Claude thinks before it answers (`output_config.effort`). Thinking is on by default on the
    # current models and adds latency: `low` keeps a verdict's stages inside LLM_DEADLINE_S. Raise it together
    # with LLM_TIMEOUT_S and LLM_DEADLINE_S.
    anthropic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    google_api_key: SecretStr | None = None
    google_model: str = "gemini-flash-lite-latest"  # alias: survives model retirements
    llm_timeout_s: float = 20
    llm_deadline_s: float = 30  # wall-clock cap per LLM stage, across retries and fallbacks
    # Retries of a transient provider error (429, 503, 529, timeout) before the fallback chain; the app owns
    # them, the SDKs' own retries are off (ADR-A23). A retry starts only if it can finish before the deadline.
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    # Longest wait before one retry, in seconds: caps the provider's own hint ("retry in 17s", Retry-After)
    # and the exponential backoff (1-2 s, 2-4 s, ...).
    llm_retry_max_wait_s: float = Field(default=20, ge=0, le=60)
    max_tool_iterations: int = 3
    # BCP 47 tag (e.g. `pl`) for requests that do not set `language`; the request's field wins. See ADR-A19.
    default_response_language: str | None = None
    # LLM_PROVIDER=cli: coding-agent CLIs on the user's subscription (ADR-A14). Engines in preference order;
    # the first one installed (and allowed by the request's `allowed_engines`) answers.
    cli_engines: Annotated[list[str], NoDecode] = ["claude"]
    # Per-engine overrides, e.g. CLI_ENGINE_SETTINGS__CLAUDE__MODEL=sonnet or a JSON object.
    cli_engine_settings: dict[str, CliEngineSettings] = {}
    cli_timeout_s: float = Field(default=180, gt=0)  # one CLI run; the process is killed when it expires
    cli_deadline_s: float = Field(default=360, gt=0)  # wall-clock cap for the decide stage, incl. the retry
    min_confidence: float = 0.75
    # The offline heuristic matches phrases; it does not understand code. By default it may only escalate,
    # so a keyless run, a model outage or a spent budget never yields APPROVED/REJECTED. True: CI evals, demo.
    heuristic_may_resolve: bool = False
    daily_budget_usd: float = 2.0

    # Retrieval
    embedding_backend: Literal["fastembed", "hashing"] = "fastembed"
    embedding_model: str = DEFAULT_EMBEDDING_MODEL  # fastembed model; part of the Qdrant collection name
    # Overrides the measured threshold of a known model; required for a model outside KNOWN_MODELS.
    embedding_min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    # Citations one document may take in a verdict (different headings of one file count together), so a
    # long document cannot fill every citation slot. Upper bound: the verdict's citation limit (6).
    max_citations_per_source: int = Field(default=2, ge=1, le=6)
    # How much text reaches the model (ADR-A21). A request may carry MAX_CONTEXT_CHARS of context; the prompt
    # gets the first PROMPT_CONTEXT_CHARS of it, and the verdict's `context_truncated_at` says when that cut.
    prompt_context_chars: int = Field(default=20_000, ge=1_000, le=MAX_CONTEXT_CHARS)
    retrieval_k: int = Field(default=4, ge=1, le=20)  # rule passages per retrieval query and tool search
    retrieval_query_chars: int = Field(default=1_500, ge=100, le=20_000)  # leading context used as a query
    snippet_chars: int = Field(default=600, ge=100, le=8_000)  # passage text per citation (one chunk)
    # A rule document, or else the matched section, at most this long reaches the model whole instead of
    # one chunk, so a short rule keeps its rationale and "how to apply". 0 = always one chunk.
    section_chars: int = Field(default=2_000, ge=0, le=20_000)
    # Hybrid retrieval (ADR-A25): candidates come from the dense vector and from a sparse BM25 vector over the
    # words and code identifiers; a chunk's score is its cosine plus HYBRID_LEXICAL_WEIGHT x the share of the
    # query's terms it contains, on the cosine's scale, so EMBEDDING_MIN_SCORE keeps its meaning. `dense`:
    # cosine only, as before.
    retrieval_mode: Literal["hybrid", "dense"] = "hybrid"
    # Score bonus for a passage that contains all of the question's terms (words, code identifiers); a passage
    # with half of them gets half. 0 makes hybrid rank like dense. Measured: 0.15 (ADR-A25).
    hybrid_lexical_weight: float = Field(default=0.15, ge=0.0, le=0.5)
    qdrant_url: str | None = None
    qdrant_api_key: SecretStr | None = None
    qdrant_path: str = "data/qdrant"

    # Storage / knowledge
    data_dir: str = "data"
    knowledge_dir: str = "knowledge"
    # Scopes whose documents default to the `context` layer (background, never a basis), e.g.
    # `proj/prs,proj/reviews`. A document's `authority:` front matter overrides it. Applied at ingest time.
    knowledge_context_scopes: Annotated[list[str], NoDecode] = []
    # The document `check_dependency_policy` reads its approved and forbidden lists from (ADR-A40): the start
    # of its file name (`ADR-014`, `0003-dependencies.md`), optionally led by its last folders (`adr/0003`).
    # Case-insensitive; the name must end at a `-`, `_`, `.` or the end, so `ADR-001` is not `ADR-0010`.
    # Every scope may hold its own copy: the one nearest the request's scope wins.
    dependency_policy_source: str = Field(default=DEFAULT_DEPENDENCY_POLICY, min_length=1, max_length=200)
    seed_on_startup: bool = True  # incremental: unchanged documents are not embedded again (ADR-A13)
    # The startup seed also removes documents it indexed from KNOWLEDGE_DIR earlier whose file is gone.
    # Uploads and human rulings are never pruned, and an empty KNOWLEDGE_DIR never prunes anything.
    seed_prune: bool = True
    # Human rulings (resolve). false: record the ruling on the verdict only, write no ADR file and index
    # nothing (for projects with their own decision register). See ADR-A17.
    adr_writeback: bool = True
    # `string.Template` file for the ruling's ADR ($verdict_id, $title, $decision ...); unset = built-in.
    adr_template_path: str | None = None

    # API
    verdict_api_keys: Annotated[list[str], NoDecode] = []
    idempotency_ttl_s: int = 86_400
    rate_limit_per_minute: int = 20
    # Reverse proxies in front of the app that append to X-Forwarded-For. 0 = ignore the header (it is
    # client-controlled and would let anyone rotate their rate-limit identity); 1 behind the ACA ingress.
    trusted_proxy_hops: int = Field(default=0, ge=0, le=5)

    # Observability
    # Hard switch for every exporter that ships traces (questions, context, diffs) off the host. False: no
    # tracing callbacks are created and LangSmith env tracing is off, whatever keys the environment has.
    telemetry_allowed: bool = True
    # Look for a newer release on GitHub once a day and show it in /healthz, /api/v1/config and the UI
    # (ADR-A34). auto: only while TELEMETRY_ALLOWED is true; it sends a GET with the version, nothing else.
    update_check: Literal["auto", "off"] = "auto"
    # Where traces go (ADR-A22). auto: Langfuse when both keys are set, otherwise nothing. An
    # explicit value means only that channel: none, langfuse (cloud or self-hosted, by LANGFUSE_HOST) or
    # otlp (app-emitted OpenTelemetry spans to OTEL_EXPORTER_OTLP_TRACES_ENDPOINT, read by the OTel SDK).
    tracing_backend: Literal["auto", "none", "langfuse", "otlp"] = "auto"
    # OTLP spans carry the redacted prompt and output (redacted) or only metrics and structure (none).
    trace_content: Literal["redacted", "none"] = "redacted"
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_host: str = "https://cloud.langfuse.com"
    log_level: str = "INFO"

    @field_validator("default_response_language")
    @classmethod
    def _check_language(cls, value: str | None) -> str | None:
        return normalize_language(value)

    @field_validator("verdict_api_keys", mode="before")
    @classmethod
    def _split_keys(cls, value: object) -> object:
        if isinstance(value, str):
            return [k.strip() for k in value.split(",") if k.strip()]
        return value

    @field_validator("cli_engines", mode="before")
    @classmethod
    def _split_engines(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.split(",")
        return [str(e).strip().lower() for e in value if str(e).strip()] if isinstance(value, list) else value

    @field_validator("knowledge_context_scopes", mode="before")
    @classmethod
    def _split_context_scopes(cls, value: object) -> object:
        if isinstance(value, str):
            value = [s for s in value.split(",") if s.strip()]
        return normalize_scopes(value) if isinstance(value, list) else value

    @field_validator("dependency_policy_source")
    @classmethod
    def _check_policy_source(cls, value: str) -> str:
        cleaned = value.replace("\\", "/").strip().strip("/")
        if not cleaned:
            raise ValueError("DEPENDENCY_POLICY_SOURCE names no document")
        return cleaned

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir)

    @property
    def in_memory(self) -> bool:
        return self.data_dir == ":memory:"

    @property
    def verdicts_db(self) -> str | Path:
        """SQLite file for verdicts and Idempotency-Key records (`:memory:` when DATA_DIR is)."""
        return ":memory:" if self.in_memory else self.data_path / "verdicts.sqlite3"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
