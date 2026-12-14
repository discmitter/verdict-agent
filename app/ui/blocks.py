"""Gradio control plane: hero · Try it · Knowledge · Escalations.

Calls the engine in-process because it runs inside the same container. Reads and evaluations are open (per-IP
cooldown + daily budget protect the public demo); anything that WRITES to the shared knowledge base (Markdown
upload, resolving an escalation into an ADR) requires an admin key from VERDICT_API_KEYS, because KB content
drives future decisions and an anonymous visitor must not be able to plant "policy".
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import gradio as gr
from pydantic import ValidationError

from app.api.deps import client_ip, is_valid_api_key
from app.api.ratelimit import SlidingWindowLimiter
from app.api.routes import MAX_UPLOAD_BYTES, MAX_UPLOAD_FILES, is_safe_markdown_name
from app.engine import VerdictEngine
from app.schemas import EscalationResolution, Mode, WorkItemContext
from app.ui.render import (
    empty_outputs,
    error_stamp,
    friendly_model,
    inbox_rows,
    pending_stamp,
    placeholder_stamp,
    render_escalation,
    render_hero,
    render_verdict,
)

EVALUATIONS_PER_MINUTE = 10
WRITES_PER_MINUTE = 5
EXAMPLES_DIR = Path(__file__).resolve().parents[2] / "examples"
PRESETS = {  # button label -> examples/*.json (single source of truth shared with the CLI docs)
    "Low-risk PR: tenacity": "pr_decision.json",
    "Breaking API change": "pr_breaking_change.json",
    "Prompt injection": "injection.json",
    "Incident: DB pool": "incident.json",
}
GENERIC_RESOLUTIONS = ["Proceed as proposed", "Reject the change", "Needs a design discussion"]

EngineFactory = Callable[[], VerdictEngine]
KeysFactory = Callable[[], list[str]]
ModelFactory = Callable[[], tuple[str, str]]  # (configured provider, configured model id)
WRITE_KEY_LABEL = "Admin key (required to write to the knowledge base)"


def _default_engine() -> VerdictEngine:
    from app.engine import get_engine

    return get_engine()


def _default_api_keys() -> list[str]:
    from app.core.config import get_settings

    return list(get_settings().verdict_api_keys)


def _default_model() -> tuple[str, str]:
    from app.core.config import get_settings

    settings = get_settings()
    provider = str(settings.llm_provider)
    model = {"google": settings.google_model, "anthropic": settings.anthropic_model}.get(provider, provider)
    return provider, model


def require_write_key(supplied: str | None, keys: list[str]) -> None:
    """KB writes from the UI need a valid API key (constant-time compare); fail closed when none is set."""
    if not is_valid_api_key((supplied or "").strip() or None, keys):
        raise gr.Error(
            "Knowledge-base writes are admin-only: enter a key from VERDICT_API_KEYS. "
            "Visitors can still run verdicts and search the knowledge base."
        )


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


# ---------------------------------------------------------------- UI


def build_ui(
    engine_factory: EngineFactory = _default_engine,
    keys_factory: KeysFactory = _default_api_keys,
    model_factory: ModelFactory = _default_model,
) -> gr.Blocks:
    limiter = SlidingWindowLimiter()
    provider, model = model_factory()
    model_label = friendly_model(provider, model)

    with gr.Blocks(title="verdict-agent · engineering verdicts for AI coding agents") as demo:
        gr.HTML(render_hero(model_label))
        with gr.Tabs():
            with gr.Tab("Try it", id="try"):
                _decide_tab(engine_factory, limiter, provider, model_label)
            with gr.Tab("Knowledge", id="kb"):
                _knowledge_tab(engine_factory, limiter, keys_factory)
            with gr.Tab("Escalations", id="inbox"):
                _inbox_tab(engine_factory, limiter, keys_factory)
    return demo


def _decide_tab(
    engine_factory: EngineFactory, limiter: SlidingWindowLimiter, provider: str, model_label: str
) -> None:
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
            badge = gr.HTML(placeholder_stamp())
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
            return empty_outputs(error_stamp("Invalid input", _validation_message(exc)))
        try:
            _cooldown(limiter, request, "eval", EVALUATIONS_PER_MINUTE)
        except gr.Error as exc:  # show it in the stamp too, so the pending state never sticks
            return empty_outputs(error_stamp("Slow down", str(exc.message)))
        engine = await asyncio.to_thread(engine_factory)  # first call may build the engine: keep loop free
        return render_verdict(await engine.evaluate(ctx), provider)

    def pending() -> tuple[Any, ...]:
        return empty_outputs(pending_stamp(model_label))

    submit.click(pending, outputs=outputs, api_visibility="private", queue=False).then(
        decide, inputs=form, outputs=outputs, api_visibility="private", concurrency_limit=4
    )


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
        return inbox_rows(verdicts), gr.update(choices=choices, value=None)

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
