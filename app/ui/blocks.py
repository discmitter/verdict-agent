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
    kb_rows,
    kb_summary,
    pending_stamp,
    placeholder_stamp,
    render_escalation,
    render_hero,
    render_kb_stats,
    render_verdict,
    search_rows,
)
from app.ui.samples import (
    EXTRA_SAMPLE,
    INTEGRATION_NOTE,
    PRESETS,
    SAMPLES,
    Sample,
    cli_snippet,
    curl_snippet,
    example_body,
    load_preset,
)

__all__ = ["PRESETS", "build_ui", "load_preset", "require_write_key"]

EVALUATIONS_PER_MINUTE = 10
WRITES_PER_MINUTE = 5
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
        hero = gr.HTML(render_hero(model_label))
        with gr.Tabs():
            with gr.Tab("Try it", id="try"):
                _decide_tab(engine_factory, limiter, provider, model_label)
            with gr.Tab("Knowledge", id="kb") as kb_tab:
                kb_view = _knowledge_tab(engine_factory, limiter, keys_factory)
            with gr.Tab("Escalations", id="inbox") as inbox_tab:
                load_inbox, inbox_view = _inbox_tab(engine_factory, limiter, keys_factory)

        def load_kb() -> tuple[Any, ...]:
            stats = engine_factory().document_stats()
            return render_kb_stats(stats), kb_rows(stats)

        def load_page() -> tuple[Any, ...]:
            stats = engine_factory().document_stats()  # one scroll feeds the hero chip and the KB tab
            return render_hero(model_label, kb_summary(stats)), render_kb_stats(stats), kb_rows(stats)

        demo.load(load_page, outputs=[hero, *kb_view], show_progress="hidden", **PRIVATE)
        kb_tab.select(load_kb, outputs=kb_view, **PRIVATE)
        inbox_tab.select(load_inbox, outputs=inbox_view, **PRIVATE)  # auto-load, newest open item preselected
    return demo


SCROLL_TO_STAMP_JS = """() => { if (window.innerWidth < 768)
  document.querySelector('.verdict-stamp')?.scrollIntoView({behavior: 'smooth', block: 'start'}); }"""
PRIVATE: dict[str, Any] = {"api_visibility": "private"}
SNIPPET: dict[str, Any] = {
    "buttons": ["copy"],
    "interactive": False,
    "show_line_numbers": False,
    "wrap_lines": True,
}


def _sample_card(sample: Sample) -> gr.Button:
    with gr.Row(equal_height=True, elem_classes="sample-card"):
        gr.Markdown(f"**{sample.title}**  \n<span class='expect'>{sample.expect}</span>")
        return gr.Button("Run", variant="primary", size="sm", scale=0, min_width=72)


def _integration_accordion() -> None:
    with gr.Accordion("Call it from your agent — curl · CLI · JSON", open=False):
        gr.Markdown(INTEGRATION_NOTE)
        with gr.Tabs():
            for sample in SAMPLES:
                with gr.Tab(sample.key):
                    gr.Code(curl_snippet(sample), language="shell", label="curl", max_lines=16, **SNIPPET)
                    gr.Code(cli_snippet(sample), language="shell", label="CLI (keyless)", **SNIPPET)
                    gr.Code(
                        example_body(sample.filename),
                        language="json",
                        label=f"JSON body · examples/{sample.filename}",
                        max_lines=14,
                        **SNIPPET,
                    )


def _decide_tab(
    engine_factory: EngineFactory, limiter: SlidingWindowLimiter, provider: str, model_label: str
) -> None:
    with gr.Row():
        with gr.Column(scale=5):
            gr.Markdown("**Try a sample** — one click runs the real engine")
            run_buttons = {sample: _sample_card(sample) for sample in SAMPLES}
            run_buttons[EXTRA_SAMPLE] = gr.Button(
                f"Run: {EXTRA_SAMPLE.title} {EXTRA_SAMPLE.expect}", size="sm", variant="secondary"
            )
            with gr.Accordion("Ask your own (or edit the sample)", open=False):
                mode = gr.Radio(
                    [
                        ("PR decision", Mode.PR_DECISION.value),
                        ("Incident triage", Mode.INCIDENT_TRIAGE.value),
                    ],
                    value=Mode.PR_DECISION.value,
                    label="Mode",
                )
                title = gr.Textbox(label="Title", max_length=200)
                question = gr.Textbox(label="Question", lines=2, max_length=4_000)
                context = gr.Code(label="Context (diff, logs, stack trace)", language="markdown", lines=8)
                options = gr.Textbox(label="Options (one per line, max 6)", lines=3)
                submit = gr.Button("Get verdict", variant="primary")
            _integration_accordion()
        with gr.Column(scale=6):
            badge = gr.HTML(placeholder_stamp())
            details = gr.Markdown()
            with gr.Accordion("How it decided", open=False) as how:
                tool_calls = gr.Dataframe(headers=["tool", "args", "result"], label="Tool calls", wrap=True)
                trace = gr.Dataframe(headers=["node", "status", "ms", "detail"], label="Trace", wrap=True)
            with gr.Accordion("PR comment (Markdown)", open=False):
                pr_comment = gr.Code(language="markdown", buttons=["copy"])
            with gr.Accordion("ADR draft", open=False):
                adr = gr.Code(language="markdown", buttons=["copy"])
            with gr.Accordion("Raw JSON", open=False):
                raw = gr.JSON()

    form = [mode, title, question, context, options]
    outputs = [badge, details, how, tool_calls, trace, pr_comment, adr, raw]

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

    def make_runner(filename: str) -> Callable[[], tuple[Any, ...]]:
        return lambda: (*load_preset(filename), *pending())

    for sample, button in run_buttons.items():  # one click: fill the form, show "Deciding…", run
        button.click(make_runner(sample.filename), outputs=form + outputs, queue=False, **PRIVATE).then(
            None, js=SCROLL_TO_STAMP_JS, **PRIVATE
        ).then(decide, inputs=form, outputs=outputs, concurrency_limit=4, **PRIVATE)
    submit.click(pending, outputs=outputs, queue=False, **PRIVATE).then(
        decide, inputs=form, outputs=outputs, concurrency_limit=4, **PRIVATE
    )


KB_EXAMPLE_QUERIES = ["QueuePool limit overflow", "can I add a new dependency?", "rename a field in /api/v1"]


def _knowledge_tab(
    engine_factory: EngineFactory, limiter: SlidingWindowLimiter, keys_factory: KeysFactory
) -> list[gr.components.Component]:
    """Returns the components a KB reload refreshes: [stat strip, documents table]."""
    with gr.Row():
        with gr.Column(scale=5):
            stats_html = gr.HTML('<div class="va-stats">Loading the knowledge base…</div>')
            docs = gr.Dataframe(
                headers=["type", "title", "sections", "file"],
                label="Indexed documents",
                interactive=False,
                wrap=True,
                column_widths=["17%", "45%", "12%", "26%"],
                elem_classes="va-table",
            )
            with gr.Accordion("Add documents · admin", open=False):
                uploads = gr.File(
                    label=f"Upload Markdown (≤{MAX_UPLOAD_FILES} files, ≤1 MB each)",
                    file_count="multiple",
                    file_types=[".md"],
                )
                upload_key = gr.Textbox(label=WRITE_KEY_LABEL, type="password", max_length=200)
                upload_btn = gr.Button("Index uploaded files", variant="secondary")
                upload_report = gr.Markdown()
        with gr.Column(scale=6):
            gr.Markdown("**Retrieval inspector** — what the agent would see for a query")
            query = gr.Textbox(label="Query", placeholder="e.g. QueuePool limit overflow", max_length=1_000)
            with gr.Row():
                chips = [
                    gr.Button(q, size="sm", variant="secondary", min_width=60) for q in KB_EXAMPLE_QUERIES
                ]
            search_btn = gr.Button("Search", variant="primary")
            with gr.Accordion("Advanced", open=False):
                k = gr.Slider(1, 10, value=5, step=1, label="k (sections returned)")
            results = gr.Dataframe(
                headers=["score", "document", "section", "snippet"],
                interactive=False,
                wrap=True,
                column_widths=["10%", "27%", "21%", "42%"],
                elem_classes="va-table",
            )

    def upload(paths: list[str] | None, key: str | None, request: gr.Request) -> str:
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
        return report_md or "Nothing indexed."

    def reload() -> tuple[Any, ...]:
        stats = engine_factory().document_stats()
        return render_kb_stats(stats), kb_rows(stats)

    def search(q: str, k_v: float) -> list[list[Any]]:
        if not q or not q.strip():
            return []
        return search_rows(engine_factory().search(q.strip()[:1_000], int(k_v)))

    # the write handler only outputs its report: a gr.Error must never blank the documents table
    upload_btn.click(upload, inputs=[uploads, upload_key], outputs=upload_report, **PRIVATE).success(
        reload, outputs=[stats_html, docs], **PRIVATE
    )
    search_btn.click(search, inputs=[query, k], outputs=results, **PRIVATE)
    query.submit(search, inputs=[query, k], outputs=results, **PRIVATE)
    for chip, text in zip(chips, KB_EXAMPLE_QUERIES, strict=True):
        chip.click(lambda t=text: t, outputs=query, queue=False, **PRIVATE).then(
            search, inputs=[query, k], outputs=results, **PRIVATE
        )
    return [stats_html, docs]


EMPTY_INBOX = "No escalations yet — run **Escalate a breaking API change** on *Try it*."


def _inbox_tab(
    engine_factory: EngineFactory, limiter: SlidingWindowLimiter, keys_factory: KeysFactory
) -> tuple[Callable[[], tuple[Any, ...]], list[Any]]:
    """Returns (loader, components it refreshes); build_ui runs the loader when the tab is selected."""
    empty = gr.Markdown(EMPTY_INBOX)
    ids = gr.State([])
    table = gr.Dataframe(
        headers=["time", "mode", "title", "risk", "confidence", "status"],
        label="Escalated verdicts (newest first) · click a row to open it",
        interactive=False,
        wrap=True,
        column_widths=["10%", "16%", "42%", "10%", "12%", "10%"],
        elem_classes="va-table",
    )
    with gr.Row():
        with gr.Column(scale=6):
            selected = gr.Dropdown(label="Open escalation", choices=[])
            details = gr.Markdown()
        with (
            gr.Column(scale=4),
            gr.Accordion("Resolve · admin (writes an ADR into the knowledge base)", open=False),
        ):
            gr.Markdown(
                "Your ruling is written back to the knowledge base as an ADR, so future verdicts cite "
                "it. Admin only on the public demo."
            )
            option = gr.Dropdown(label="Your ruling", choices=[], allow_custom_value=True)
            note = gr.Textbox(label="Note (rationale, written into the ADR)", lines=3, max_length=4_000)
            resolve_key = gr.Textbox(label=WRITE_KEY_LABEL, type="password", max_length=200)
            resolve_btn = gr.Button("Resolve", variant="secondary")
            outcome = gr.Markdown()

    def load_inbox() -> tuple[Any, ...]:
        verdicts = engine_factory().list_verdicts(escalated_only=True, limit=100)
        choices = [(f"{v.title[:60]} · {v.created_at:%H:%M}", v.id) for v in verdicts if v.resolution is None]
        return (
            gr.update(visible=not verdicts),
            [v.id for v in verdicts],
            inbox_rows(verdicts),
            gr.update(choices=choices, value=choices[0][1] if choices else None),  # newest open item
        )

    def on_row(row_ids: list[str], evt: gr.SelectData) -> Any:
        row = evt.index[0] if isinstance(evt.index, (list, tuple)) else evt.index
        if not isinstance(row, int) or not 0 <= row < len(row_ids):
            return gr.update()
        return gr.update(value=row_ids[row])

    def show(verdict_id: str | None) -> tuple[str, Any]:
        verdict = engine_factory().get_verdict(verdict_id) if verdict_id else None
        if verdict is None:
            return "", gr.update(choices=[], value=None)
        choices = ([verdict.chosen_option] if verdict.chosen_option else []) + GENERIC_RESOLUTIONS
        return render_escalation(verdict), gr.update(choices=choices, value=choices[0])

    def resolve(
        verdict_id: str | None, chosen: str | None, note_v: str, key: str | None, request: gr.Request
    ) -> str:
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
        return (
            f"✅ Resolved **{verdict.title}** → _{resolution.chosen_option}_.\n\n"
            f"Written back to the knowledge base as an ADR: {written}. Future verdicts will cite it."
        )

    inbox_view = [empty, ids, table, selected]
    table.select(on_row, inputs=ids, outputs=selected, **PRIVATE)
    selected.change(show, inputs=selected, outputs=[details, option], **PRIVATE)
    # the write handler only outputs its message: a gr.Error must never blank the table or the dropdown
    resolve_btn.click(
        resolve, inputs=[selected, option, note, resolve_key], outputs=outcome, **PRIVATE
    ).success(load_inbox, outputs=inbox_view, **PRIVATE)
    return load_inbox, inbox_view
