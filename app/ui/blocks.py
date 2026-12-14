"""Gradio control plane: Decide · Knowledge base · Escalation inbox · About.

Calls the engine in-process because it runs inside the same container. Reads and evaluations are open (per-IP
cooldown + daily budget protect the public demo); anything that WRITES to the shared knowledge base (Markdown
upload, resolving an escalation into an ADR) requires an admin key from VERDICT_API_KEYS, because KB content
drives future decisions and an anonymous visitor must not be able to plant "policy".
"""

from __future__ import annotations

import asyncio
import html
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import gradio as gr
from pydantic import ValidationError

from app.api.deps import client_ip, is_valid_api_key
from app.api.ratelimit import SlidingWindowLimiter
from app.api.routes import MAX_UPLOAD_BYTES, MAX_UPLOAD_FILES, is_safe_markdown_name
from app.engine import VerdictEngine
from app.schemas import Decision, EscalationResolution, Mode, VerdictResult, WorkItemContext

EVALUATIONS_PER_MINUTE = 10
WRITES_PER_MINUTE = 5
REPO_URL = "https://github.com/ziomyslaw/verdict-agent"
EXAMPLES_DIR = Path(__file__).resolve().parents[2] / "examples"
PRESETS = {  # button label -> examples/*.json (single source of truth shared with the CLI docs)
    "Low-risk PR: tenacity": "pr_decision.json",
    "Breaking API change": "pr_breaking_change.json",
    "Prompt injection": "injection.json",
    "Incident: DB pool": "incident.json",
}
BADGE_COLORS = {Decision.APPROVED: "#15803d", Decision.REJECTED: "#b91c1c", Decision.ESCALATED: "#b45309"}
GENERIC_RESOLUTIONS = ["Proceed as proposed", "Reject the change", "Needs a design discussion"]

UI_THEME = gr.themes.Soft(primary_hue="indigo")
UI_CSS = """
.verdict-badge {border-radius: 12px; padding: 18px 22px; color: #fff;}
.verdict-badge .decision {font-size: 2rem; font-weight: 800; letter-spacing: .04em;}
.verdict-badge .meta {margin-top: 6px; font-size: .95rem; opacity: .95;}
.verdict-badge .note {margin-top: 8px; font-size: .9rem; background: rgba(0,0,0,.18); padding: 6px 10px;
  border-radius: 8px;}
"""

EngineFactory = Callable[[], VerdictEngine]
KeysFactory = Callable[[], list[str]]
WRITE_KEY_LABEL = "Admin key (required to write to the knowledge base)"


def _default_engine() -> VerdictEngine:
    from app.engine import get_engine

    return get_engine()


def _default_api_keys() -> list[str]:
    from app.core.config import get_settings

    return list(get_settings().verdict_api_keys)


def require_write_key(supplied: str | None, keys: list[str]) -> None:
    """KB writes from the UI need a valid API key (constant-time compare); fail closed when none is set."""
    if not is_valid_api_key((supplied or "").strip() or None, keys):
        raise gr.Error(
            "Knowledge-base writes are admin-only: enter a key from VERDICT_API_KEYS. "
            "Visitors can still run verdicts and search the knowledge base."
        )


# ---------------------------------------------------------------- pure render helpers (unit-testable)


def _trusted_proxy_hops() -> int:
    from app.core.config import get_settings

    return get_settings().trusted_proxy_hops


def _cooldown(limiter: SlidingWindowLimiter, request: gr.Request | None, bucket: str, limit: int) -> None:
    host = request.client.host if request is not None and request.client else None
    forwarded = request.headers.get("x-forwarded-for") if request is not None else None
    wait_s = limiter.hit(f"{bucket}:{client_ip(host, forwarded, _trusted_proxy_hops())}", limit)
    if wait_s:
        raise gr.Error(f"Public demo cooldown: try again in {int(wait_s) + 1}s.")


def load_preset(filename: str) -> tuple[str, str, str, str, str]:
    ctx = WorkItemContext.model_validate_json((EXAMPLES_DIR / filename).read_text(encoding="utf-8"))
    return ctx.mode.value, ctx.title, ctx.question, ctx.context, "\n".join(ctx.options)


def render_badge(v: VerdictResult) -> str:
    color = BADGE_COLORS.get(v.decision, "#475569")
    meta = (
        f"confidence {v.confidence:.0%} · risk {v.risk_level.value} · cost ${v.usage.cost_usd:.4f} · "
        f"{v.latency_ms:.0f} ms · {html.escape(v.usage.provider)}/{html.escape(v.usage.model)}"
    )
    notes = []
    if v.chosen_option:
        notes.append(f"Chosen option: {html.escape(v.chosen_option)}")
    if v.escalation_reason:
        notes.append(f"Escalation reason: {html.escape(v.escalation_reason)}")
    if v.injection_detected:
        notes.append("⚠ Prompt-injection attempt detected in the input")
    notes_html = "".join(f'<div class="note">{n}</div>' for n in notes)
    return (
        f'<div class="verdict-badge" style="background:{color}">'
        f'<div class="decision">{v.decision.value}</div><div class="meta">{meta}</div>{notes_html}'
        f'<div class="meta">id {html.escape(v.id)}</div></div>'
    )


def _error_badge(message: str) -> str:
    return (
        '<div class="verdict-badge" style="background:#475569"><div class="decision">INVALID INPUT</div>'
        f'<div class="meta">{html.escape(message)}</div></div>'
    )


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items) or "_none_"


def render_verdict(v: VerdictResult) -> tuple[Any, ...]:
    citations = [[c.source, c.heading, round(c.score, 3)] for c in v.citations]
    tools = [[t.name, json.dumps(t.args, default=str)[:200], t.result_summary[:300]] for t in v.tool_calls]
    trace = [[s.node, s.status, round(s.duration_ms, 1), s.detail[:200]] for s in v.trace]
    redactions = ", ".join(f"{k}: {n}" for k, n in v.redactions.items() if n) or "none"
    return (
        render_badge(v),
        v.reasoning,
        _bullets(v.recommended_actions),
        citations,
        tools,
        trace,
        v.pr_comment_markdown,
        v.adr_markdown or "",
        f"**PII redactions:** {redactions}",
        json.loads(v.model_dump_json()),
    )


def _empty_outputs(badge: str) -> tuple[Any, ...]:
    return (badge, "", "", [], [], [], "", "", "", {})


def _parse_form(mode: str, title: str, question: str, context: str, options: str) -> WorkItemContext:
    return WorkItemContext(
        mode=Mode(mode),
        title=title.strip(),
        question=question.strip(),
        context=context or "",
        options=[line.strip() for line in (options or "").splitlines() if line.strip()],
    )


def _validation_message(exc: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in exc.errors())


def _inbox_rows(verdicts: list[VerdictResult]) -> list[list[Any]]:
    return [
        [
            v.id,
            v.created_at.strftime("%Y-%m-%d %H:%M"),
            v.mode.value,
            v.title,
            v.risk_level.value,
            round(v.confidence, 2),
            "resolved" if v.resolution else "open",
        ]
        for v in verdicts
    ]


def render_escalation(v: VerdictResult) -> str:
    lines = [
        f"### {v.title}",
        f"**Escalation reason:** {v.escalation_reason or 'n/a'}  ",
        f"**Risk:** {v.risk_level.value} · **confidence:** {v.confidence:.0%}"
        + (" · ⚠ injection detected" if v.injection_detected else ""),
        f"**Agent recommendation:** {v.chosen_option or '_no single option recommended_'}",
        "",
        v.reasoning,
        "",
        "**Recommended actions**",
        _bullets(v.recommended_actions),
    ]
    if v.resolution:
        lines += ["", f"**Resolved:** {v.resolution.chosen_option} by {v.resolution.resolved_by}"]
    return "\n".join(lines)


# ---------------------------------------------------------------- UI


def build_ui(
    engine_factory: EngineFactory = _default_engine, keys_factory: KeysFactory = _default_api_keys
) -> gr.Blocks:
    limiter = SlidingWindowLimiter()

    with gr.Blocks(title="verdict-agent") as demo:
        gr.Markdown(
            "# ⚖️ verdict-agent\nEngineering decisions and incident triage grounded in your Markdown "
            "knowledge base — low-risk calls are resolved, risky ones are **escalated to a human**."
        )
        with gr.Tab("Decide"):
            _decide_tab(engine_factory, limiter)
        with gr.Tab("Knowledge base"):
            _knowledge_tab(engine_factory, limiter, keys_factory)
        with gr.Tab("Escalation inbox"):
            _inbox_tab(engine_factory, limiter, keys_factory)
        with gr.Tab("About"):
            gr.Markdown(ABOUT_MD)
    return demo


def _decide_tab(engine_factory: EngineFactory, limiter: SlidingWindowLimiter) -> None:
    with gr.Row():
        with gr.Column(scale=5):
            with gr.Row():
                buttons = {
                    label: gr.Button(label, size="sm", variant="secondary")
                    for label, filename in PRESETS.items()
                    if (EXAMPLES_DIR / filename).exists()
                }
            mode = gr.Radio([m.value for m in Mode], value=Mode.PR_DECISION.value, label="Mode")
            title = gr.Textbox(label="Title", max_length=200)
            question = gr.Textbox(label="Question", lines=2, max_length=4_000)
            context = gr.Code(label="Context (diff, logs, stack trace)", language="markdown", lines=10)
            options = gr.Textbox(label="Options (one per line, max 6)", lines=3)
            submit = gr.Button("Get verdict", variant="primary")
        with gr.Column(scale=6):
            badge = gr.HTML()
            reasoning = gr.Markdown(label="Reasoning")
            gr.Markdown("**Recommended actions**")
            actions = gr.Markdown()
            citations = gr.Dataframe(headers=["source", "heading", "score"], label="Citations", wrap=True)
            tool_calls = gr.Dataframe(headers=["tool", "args", "result"], label="Tool calls", wrap=True)
            trace = gr.Dataframe(
                headers=["node", "status", "ms", "detail"], label="Trace timeline", wrap=True
            )
            with gr.Accordion("PR comment (Markdown)", open=False):
                pr_comment = gr.Code(language="markdown", buttons=["copy"])
            with gr.Accordion("ADR draft", open=False):
                adr = gr.Code(language="markdown", buttons=["copy"])
            redactions = gr.Markdown()
            with gr.Accordion("Raw JSON", open=False):
                raw = gr.JSON()

    form = [mode, title, question, context, options]
    outputs = [badge, reasoning, actions, citations, tool_calls, trace, pr_comment, adr, redactions, raw]

    def make_filler(filename: str) -> Callable[[], tuple[str, str, str, str, str]]:
        return lambda: load_preset(filename)

    for label, button in buttons.items():
        button.click(make_filler(PRESETS[label]), outputs=form, api_visibility="private")

    async def decide(
        mode_v: str, title_v: str, question_v: str, context_v: str, options_v: str, request: gr.Request
    ) -> tuple[Any, ...]:
        try:
            ctx = _parse_form(mode_v, title_v or "", question_v or "", context_v or "", options_v or "")
        except ValidationError as exc:
            return _empty_outputs(_error_badge(_validation_message(exc)))
        _cooldown(limiter, request, "eval", EVALUATIONS_PER_MINUTE)
        engine = await asyncio.to_thread(engine_factory)  # first call may build the engine: keep loop free
        return render_verdict(await engine.evaluate(ctx))

    submit.click(decide, inputs=form, outputs=outputs, api_visibility="private", concurrency_limit=4)


def _knowledge_tab(
    engine_factory: EngineFactory, limiter: SlidingWindowLimiter, keys_factory: KeysFactory
) -> None:
    with gr.Row():
        with gr.Column(scale=4):
            docs = gr.Dataframe(headers=["document"], label="Indexed documents", interactive=False)
            refresh = gr.Button("Refresh", size="sm")
            uploads = gr.File(
                label=f"Upload Markdown (≤{MAX_UPLOAD_FILES} files, ≤1 MB each)",
                file_count="multiple",
                file_types=[".md"],
            )
            upload_key = gr.Textbox(label=WRITE_KEY_LABEL, type="password", max_length=200)
            upload_btn = gr.Button("Index uploaded files", variant="primary")
            upload_report = gr.Markdown()
        with gr.Column(scale=6):
            gr.Markdown("### Retrieval inspector\nWhat the agent would see for a query.")
            query = gr.Textbox(label="Query", placeholder="e.g. QueuePool limit overflow")
            k = gr.Slider(1, 10, value=5, step=1, label="k")
            search_btn = gr.Button("Search")
            results = gr.Dataframe(headers=["source", "heading", "score", "snippet"], wrap=True)

    def list_docs() -> list[list[str]]:
        return [[d] for d in engine_factory().list_documents()]

    def upload(paths: list[str] | None, key: str | None, request: gr.Request) -> tuple[str, list[list[str]]]:
        if not paths:
            raise gr.Error("Choose one or more .md files first.")
        if len(paths) > MAX_UPLOAD_FILES:
            raise gr.Error(f"At most {MAX_UPLOAD_FILES} files per upload.")
        _cooldown(limiter, request, "write", WRITES_PER_MINUTE)  # before the key check: throttles guessing
        require_write_key(key, keys_factory())
        files: dict[str, str] = {}
        rejected: list[str] = []
        for p in paths:
            path = Path(p)
            if not is_safe_markdown_name(path.name) or path.stat().st_size > MAX_UPLOAD_BYTES:
                rejected.append(path.name)
                continue
            try:
                files[path.name] = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                rejected.append(path.name)
        report_md = ""
        if files:
            report = engine_factory().ingest_markdown(files)
            report_md = "\n".join(
                f"- `{d.source}` → {d.chunks} chunks"
                + (f" (redacted: {sum(d.redactions.values())})" if d.redactions else "")
                for d in report.documents
            )
            rejected += report.skipped
        if rejected:
            report_md += "\n\n**Rejected / skipped:** " + ", ".join(f"`{r}`" for r in rejected)
        return report_md or "Nothing indexed.", list_docs()

    def search(q: str, k_v: float) -> list[list[Any]]:
        if not q or not q.strip():
            return []
        return [
            [c.source, c.heading, round(c.score, 3), c.snippet[:300]]
            for c in engine_factory().search(q.strip()[:1_000], int(k_v))
        ]

    refresh.click(list_docs, outputs=docs, api_visibility="private")
    upload_btn.click(
        upload, inputs=[uploads, upload_key], outputs=[upload_report, docs], api_visibility="private"
    )
    search_btn.click(search, inputs=[query, k], outputs=results, api_visibility="private")
    query.submit(search, inputs=[query, k], outputs=results, api_visibility="private")


def _inbox_tab(
    engine_factory: EngineFactory, limiter: SlidingWindowLimiter, keys_factory: KeysFactory
) -> None:
    refresh = gr.Button("Refresh inbox", size="sm")
    table = gr.Dataframe(
        headers=["id", "created", "mode", "title", "risk", "confidence", "status"],
        label="Escalated verdicts",
        interactive=False,
        wrap=True,
    )
    with gr.Row():
        with gr.Column(scale=6):
            selected = gr.Dropdown(label="Select an escalation", choices=[])
            details = gr.Markdown()
        with gr.Column(scale=4):
            option = gr.Dropdown(label="Your ruling", choices=[], allow_custom_value=True)
            note = gr.Textbox(label="Note (rationale, written into the ADR)", lines=3, max_length=4_000)
            resolve_key = gr.Textbox(label=WRITE_KEY_LABEL, type="password", max_length=200)
            resolve_btn = gr.Button("Resolve", variant="primary")
            outcome = gr.Markdown()

    def load_inbox() -> tuple[list[list[Any]], Any]:
        verdicts = engine_factory().list_verdicts(escalated_only=True, limit=100)
        choices = [(f"{v.title[:60]} · {v.id[:8]}", v.id) for v in verdicts if v.resolution is None]
        return _inbox_rows(verdicts), gr.update(choices=choices, value=None)

    def show(verdict_id: str | None) -> tuple[str, Any]:
        verdict = engine_factory().get_verdict(verdict_id) if verdict_id else None
        if verdict is None:
            return "", gr.update(choices=[], value=None)
        choices = ([verdict.chosen_option] if verdict.chosen_option else []) + GENERIC_RESOLUTIONS
        return render_escalation(verdict), gr.update(choices=choices, value=choices[0])

    def resolve(
        verdict_id: str | None, chosen: str | None, note_v: str, key: str | None, request: gr.Request
    ) -> tuple[str, list[list[Any]], Any]:
        if not verdict_id or not chosen or not chosen.strip():
            raise gr.Error("Select an escalation and a ruling first.")
        _cooldown(limiter, request, "write", WRITES_PER_MINUTE)
        require_write_key(key, keys_factory())
        engine = engine_factory()
        before = set(engine.list_documents())
        try:
            resolution = EscalationResolution(chosen_option=chosen.strip()[:500], note=note_v or "")
            verdict = engine.resolve_escalation(verdict_id, resolution)
        except (KeyError, ValueError) as exc:
            raise gr.Error(f"Could not resolve: {str(exc)[:200]}") from None
        new_docs = sorted(set(engine.list_documents()) - before)
        written = ", ".join(f"`{d}`" for d in new_docs) or "_(ADR updated in place)_"
        message = (
            f"✅ Resolved **{verdict.title}** → _{resolution.chosen_option}_.\n\n"
            f"Written back to the knowledge base as an ADR: {written}. Future verdicts will cite it."
        )
        rows, choices = load_inbox()
        return message, rows, choices

    refresh.click(load_inbox, outputs=[table, selected], api_visibility="private")
    selected.change(show, inputs=selected, outputs=[details, option], api_visibility="private")
    resolve_btn.click(
        resolve,
        inputs=[selected, option, note, resolve_key],
        outputs=[outcome, table, selected],
        api_visibility="private",
    )


ABOUT_MD = f"""
### What is this?
**verdict-agent** is a model-agnostic *verdict* service for AI coding loops and CI: when an agent hits a
decision it should not make alone (a PR dilemma or an incident), it asks here.
Low-risk, well-grounded calls are **APPROVED / REJECTED** with a PR comment and an ADR draft; anything risky,
ungrounded or suspicious is **ESCALATED** to a human — the safe failure mode.

**Architecture:** FastAPI + Gradio + CLI → LangGraph (redact PII → retrieve → investigate with tools → decide
→ confidence gate) over Qdrant + fastembed RAG, with Anthropic / Google / offline-heuristic providers.

- REST API & OpenAPI: [/docs](/docs) (requires `X-API-Key`)
- Source: [{REPO_URL}]({REPO_URL})

> **Public demo:** runs with a small daily LLM budget cap and a per-visitor cooldown; once the budget is spent
> it falls back to the offline heuristic mode. Writing to the knowledge base (uploads, resolving escalations)
> needs an admin key. Do not paste secrets or real customer data.
"""
