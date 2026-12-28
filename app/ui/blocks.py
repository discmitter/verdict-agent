"""Gradio control plane: hero · Try it · Knowledge · Escalations · Stats.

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
from app.core.scopes import normalize_scope
from app.core.versions import UpdateStatus
from app.engine import VerdictEngine
from app.schemas import DocumentStats, EscalationResolution, Mode, WorkItemContext
from app.ui.render import (
    ALL_AGENTS,
    ANY_BASIS,
    BASIS_CHOICES,
    PERIODS,
    agent_choices,
    empty_outputs,
    error_stamp,
    friendly_model,
    how_label,
    inbox_rows,
    kb_rows,
    kb_summary,
    pending_stamp,
    placeholder_stamp,
    render_agreement,
    render_badge,
    render_details,
    render_escalation,
    render_hero,
    render_kb_stats,
    render_stats_summary,
    render_verdict,
    scope_choices,
    search_rows,
    stats_filter,
    stats_rows,
    tool_rows,
    trace_rows,
)
from app.ui.samples import (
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
WritebackFactory = Callable[[], bool]  # ADR_WRITEBACK: does resolve write the ruling into the knowledge base?
UpdateFactory = Callable[[], UpdateStatus]  # the latest release, when UPDATE_CHECK knows of one (ADR-A34)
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
    cli = ",".join(settings.cli_engines)
    model = {"google": settings.google_model, "anthropic": settings.anthropic_model, "cli": cli}.get(
        provider, provider
    )
    return provider, model


def _default_writeback() -> bool:
    from app.core.config import get_settings

    return get_settings().adr_writeback


def _default_update() -> UpdateStatus:
    from app.core.config import get_settings
    from app.core.versions import update_status

    return update_status(get_settings())


def resolve_copy(writeback: bool) -> tuple[str, str, str]:
    """(accordion title, explanation, note label) of the resolve form, true to ADR_WRITEBACK."""
    if writeback:
        return (
            "Resolve · admin (writes an ADR into the knowledge base)",
            "Your ruling is written back to the knowledge base as an ADR, so future verdicts cite "
            "it. Admin only on the public demo.",
            "Note (rationale, written into the ADR)",
        )
    return (
        "Resolve · admin (records the ruling on the verdict)",
        "Your ruling is recorded on the verdict. ADR write-back is off, so the knowledge base is not "
        "changed. Admin only on the public demo.",
        "Note (rationale, stored with the ruling)",
    )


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


def _parse_form(
    mode: str, title: str, question: str, context: str, options: str, scope: str = ""
) -> WorkItemContext:
    return WorkItemContext(
        mode=Mode(mode),
        title=title.strip(),
        question=question.strip(),
        context=context or "",
        options=[line.strip() for line in (options or "").splitlines() if line.strip()],
        scopes=[scope] if scope and scope.strip() else [],
    )


def _validation_message(exc: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in exc.errors())


# ---------------------------------------------------------------- UI


def build_ui(
    engine_factory: EngineFactory = _default_engine,
    keys_factory: KeysFactory = _default_api_keys,
    model_factory: ModelFactory = _default_model,
    writeback_factory: WritebackFactory = _default_writeback,
    update_factory: UpdateFactory = _default_update,
) -> gr.Blocks:
    limiter = SlidingWindowLimiter()
    provider, model = model_factory()
    model_label = friendly_model(provider, model)

    with gr.Blocks(title="verdict-agent · engineering verdicts for AI coding agents") as demo:
        hero = gr.HTML(render_hero(model_label))
        with gr.Tabs():
            with gr.Tab("Try it", id="try"):
                scope_pick = _decide_tab(engine_factory, limiter, provider, model_label)
            with gr.Tab("Knowledge", id="kb") as kb_tab:
                kb_view = _knowledge_tab(engine_factory, limiter, keys_factory)
            with gr.Tab("Escalations", id="inbox") as inbox_tab:
                load_inbox, inbox_view = _inbox_tab(
                    engine_factory, limiter, keys_factory, writeback_factory()
                )
            with gr.Tab("Stats", id="stats") as stats_tab:
                load_stats, stats_inputs, stats_view = _stats_tab(engine_factory)

        def load_kb() -> tuple[Any, ...]:
            return kb_outputs(engine_factory().document_stats())

        def load_page() -> tuple[Any, ...]:
            stats = engine_factory().document_stats()  # one scroll feeds the hero chip, scopes and KB tab
            scopes = gr.update(choices=scope_choices(stats))
            hero_html = render_hero(model_label, kb_summary(stats), update_factory())
            return hero_html, scopes, *kb_outputs(stats)

        demo.load(load_page, outputs=[hero, scope_pick, *kb_view], show_progress="hidden", **PRIVATE)
        kb_tab.select(load_kb, outputs=kb_view, **PRIVATE)
        inbox_tab.select(load_inbox, outputs=inbox_view, **PRIVATE)  # auto-load, newest open item preselected
        stats_tab.select(load_stats, inputs=stats_inputs, outputs=stats_view, **PRIVATE)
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


def kb_outputs(stats: list[DocumentStats]) -> tuple[Any, ...]:
    """Values for the Knowledge tab's [stat strip, documents table, inspector scope dropdown]."""
    return render_kb_stats(stats), kb_rows(stats), gr.update(choices=scope_choices(stats))


def _scope_dropdown(label: str) -> gr.Dropdown:
    return gr.Dropdown(
        label=label,
        choices=[("Whole knowledge base", "")],
        value="",
        allow_custom_value=True,
        info="Folders per team or project. A scope also sees the shared docs above it.",
    )


def _decide_tab(
    engine_factory: EngineFactory, limiter: SlidingWindowLimiter, provider: str, model_label: str
) -> gr.Dropdown:
    """Returns the scope dropdown, whose choices the page load fills from the knowledge base."""
    with gr.Row():
        with gr.Column(scale=5):
            gr.Markdown("**Try a sample** — one click runs the real engine")
            run_buttons = {sample: _sample_card(sample) for sample in SAMPLES}
            with gr.Accordion("Ask your own (or edit the sample)", open=True):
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
                scope = _scope_dropdown("Knowledge scope")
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
        mode_v: str,
        title_v: str,
        question_v: str,
        context_v: str,
        options_v: str,
        scope_v: str | None,
        request: gr.Request,
    ) -> tuple[Any, ...]:
        try:
            ctx = _parse_form(
                mode_v, title_v or "", question_v or "", context_v or "", options_v or "", scope_v or ""
            )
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
        ).then(decide, inputs=[*form, scope], outputs=outputs, concurrency_limit=4, **PRIVATE)
    submit.click(pending, outputs=outputs, queue=False, **PRIVATE).then(
        decide, inputs=[*form, scope], outputs=outputs, concurrency_limit=4, **PRIVATE
    )
    return scope


KB_EXAMPLE_QUERIES = ["QueuePool limit overflow", "can I add a new dependency?", "rename a field in /api/v1"]


def _knowledge_tab(
    engine_factory: EngineFactory, limiter: SlidingWindowLimiter, keys_factory: KeysFactory
) -> list[gr.components.Component]:
    """Returns the components a KB reload refreshes: [stat strip, documents table, scope dropdown]."""
    with gr.Row():
        with gr.Column(scale=5):
            stats_html = gr.HTML('<div class="va-stats">Loading the knowledge base…</div>')
            docs = gr.Dataframe(
                headers=["type", "title", "scope", "sections", "file"],
                label="Indexed documents",
                interactive=False,
                wrap=True,
                column_widths=["15%", "35%", "14%", "10%", "26%"],
                elem_classes="va-table",
            )
            with gr.Accordion("Add documents · admin", open=False):
                uploads = gr.File(
                    label=f"Upload Markdown (≤{MAX_UPLOAD_FILES} files, ≤1 MB each)",
                    file_count="multiple",
                    file_types=[".md"],
                )
                upload_scope = gr.Textbox(
                    label="Scope (folder, optional)", placeholder="e.g. payments", max_length=200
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
            inspect_scope = _scope_dropdown("Scope")
            with gr.Accordion("Advanced", open=False):
                k = gr.Slider(1, 10, value=5, step=1, label="k (sections returned)")
            results = gr.Dataframe(
                headers=["score", "document", "section", "snippet"],
                interactive=False,
                wrap=True,
                column_widths=["10%", "27%", "21%", "42%"],
                elem_classes="va-table",
            )

    def upload(paths: list[str] | None, scope_v: str | None, key: str | None, request: gr.Request) -> str:
        if not paths:
            raise gr.Error("Choose one or more .md files first.")
        if len(paths) > MAX_UPLOAD_FILES:
            raise gr.Error(f"At most {MAX_UPLOAD_FILES} files per upload.")
        try:
            prefix = f"{normalize_scope(scope_v)}/" if scope_v and scope_v.strip() else ""
        except ValueError as exc:
            raise gr.Error(f"Scope: {exc}") from None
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
                files[prefix + path.name] = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                rejected.append(path.name)
        report_md = ""
        if files:
            report = engine_factory().ingest_markdown(files)
            report_md = "\n".join(
                f"- `{d.source}` → {d.chunks} chunks"
                + (" (unchanged, not re-embedded)" if d.status == "unchanged" else "")
                + (f" (redacted: {sum(d.redactions.values())})" if d.redactions else "")
                + "".join(f"\n  - ⚠ {w}" for w in d.warnings)
                for d in report.documents
            )
            rejected += report.skipped
        if rejected:
            report_md += "\n\n**Rejected / skipped:** " + ", ".join(f"`{r}`" for r in rejected)
        return report_md or "Nothing indexed."

    def reload() -> tuple[Any, ...]:
        return kb_outputs(engine_factory().document_stats())

    def search(q: str, k_v: float, scope_v: str | None) -> list[list[Any]]:
        if not q or not q.strip():
            return []
        try:
            scopes = [normalize_scope(scope_v)] if scope_v and scope_v.strip() else []
        except ValueError as exc:
            raise gr.Error(f"Scope: {exc}") from None
        return search_rows(engine_factory().search(q.strip()[:1_000], int(k_v), scopes))

    # the write handler only outputs its report: a gr.Error must never blank the documents table
    upload_btn.click(
        upload, inputs=[uploads, upload_scope, upload_key], outputs=upload_report, **PRIVATE
    ).success(reload, outputs=[stats_html, docs, inspect_scope], **PRIVATE)
    search_inputs = [query, k, inspect_scope]
    search_btn.click(search, inputs=search_inputs, outputs=results, **PRIVATE)
    query.submit(search, inputs=search_inputs, outputs=results, **PRIVATE)
    for chip, text in zip(chips, KB_EXAMPLE_QUERIES, strict=True):
        chip.click(lambda t=text: t, outputs=query, queue=False, **PRIVATE).then(
            search, inputs=search_inputs, outputs=results, **PRIVATE
        )
    return [stats_html, docs, inspect_scope]


EMPTY_INBOX = "No escalations yet — run **Escalate a breaking API change** on *Try it*."


def _inbox_tab(
    engine_factory: EngineFactory,
    limiter: SlidingWindowLimiter,
    keys_factory: KeysFactory,
    writeback: bool = True,
) -> tuple[Callable[[], tuple[Any, ...]], list[Any]]:
    """Returns (loader, components it refreshes); build_ui runs the loader when the tab is selected."""
    title, explanation, note_label = resolve_copy(writeback)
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
        with gr.Column(scale=4), gr.Accordion(title, open=False):
            gr.Markdown(explanation)
            option = gr.Dropdown(label="Your ruling", choices=[], allow_custom_value=True)
            note = gr.Textbox(label=note_label, lines=3, max_length=4_000)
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
        try:
            resolution = EscalationResolution(chosen_option=chosen.strip()[:500], note=note_v or "")
            verdict = engine.resolve_escalation(verdict_id, resolution)
        except (KeyError, ValueError) as exc:
            raise gr.Error(f"Could not resolve: {str(exc)[:200]}") from None
        written = (
            f"Written back to the knowledge base as an ADR: `{verdict.adr_source}`. "
            "Future verdicts will cite it."
            if verdict.adr_source
            else "Recorded on the verdict. ADR write-back is off, so the knowledge base is unchanged."
        )
        return f"✅ Resolved **{verdict.title}** → _{resolution.chosen_option}_.\n\n{written}"

    inbox_view = [empty, ids, table, selected]
    table.select(on_row, inputs=ids, outputs=selected, **PRIVATE)
    selected.change(show, inputs=selected, outputs=[details, option], **PRIVATE)
    # the write handler only outputs its message: a gr.Error must never blank the table or the dropdown
    resolve_btn.click(
        resolve, inputs=[selected, option, note, resolve_key], outputs=outcome, **PRIVATE
    ).success(load_inbox, outputs=inbox_view, **PRIVATE)
    return load_inbox, inbox_view


RECENT_VERDICTS = 50
SUMMARY_WINDOW = 1_000
STATS_NOTE = (
    "Read-only totals over the stored verdicts (already PII-redacted). The same data comes from "
    "`GET /api/v1/verdicts` and `GET /api/v1/verdicts/stats`, see [API docs](/docs)."
)


def _stats_tab(engine_factory: EngineFactory) -> tuple[Callable[..., Any], list[Any], list[Any]]:
    """Returns (async loader, its inputs, components it refreshes); build_ui runs the loader when the tab
    is selected."""
    with gr.Row(equal_height=True):
        gr.Markdown(STATS_NOTE)
        refresh = gr.Button("Refresh", variant="secondary", size="sm", scale=0, min_width=96)
    with gr.Row(equal_height=True):
        agent = gr.Dropdown(
            agent_choices([]), value=ALL_AGENTS, label="Agent (source.agent)", allow_custom_value=True
        )
        period = gr.Dropdown(list(PERIODS), value="All time", label="Period")
        basis = gr.Dropdown(list(BASIS_CHOICES), value=ANY_BASIS, label="Basis")
    summary_html = gr.HTML('<div class="va-stats">Loading…</div>')
    gr.Markdown("**Agreement with humans** — from feedback recorded on verdicts")
    agreement_html = gr.HTML()
    ids = gr.State([])
    table = gr.Dataframe(
        headers=[
            "time",
            "mode",
            "title",
            "decision",
            "risk",
            "conf.",
            "model",
            "latency",
            "cost",
            "basis",
            "feedback",
        ],
        label=f"Recent verdicts (newest {RECENT_VERDICTS}) · click a row to see how it decided",
        interactive=False,
        wrap=True,
        column_widths=["9%", "9%", "21%", "10%", "7%", "6%", "11%", "7%", "7%", "6%", "7%"],
        elem_classes=["va-table", "va-wide"],
    )
    with gr.Row(equal_height=True):
        lookup = gr.Textbox(
            label="Verdict id", max_length=64, scale=4, placeholder="id from the API or the table"
        )
        open_btn = gr.Button("Open", variant="secondary", scale=0, min_width=96)
    badge = gr.HTML()
    details = gr.Markdown()
    with gr.Accordion(how_label(), open=False) as how:
        tool_calls = gr.Dataframe(headers=["tool", "args", "result"], label="Tool calls", wrap=True)
        trace = gr.Dataframe(headers=["node", "status", "ms", "detail"], label="Trace", wrap=True)

    async def load_stats(
        agent_v: str | None, period_v: str | None, basis_v: str | None = None
    ) -> tuple[Any, ...]:
        engine = await asyncio.to_thread(engine_factory)
        filters = stats_filter(agent_v, period_v, basis=basis_v)

        def read() -> tuple[Any, ...]:  # four SQLite reads, off the event loop
            verdicts = engine.list_verdicts(limit=RECENT_VERDICTS, filters=filters)
            summary = engine.verdict_summary(SUMMARY_WINDOW, filters)
            return summary, engine.feedback_stats(filters), verdicts, engine.verdict_agents()

        summary, agreement, verdicts, agents = await asyncio.to_thread(read)
        return (
            gr.update(choices=agent_choices(agents)),
            render_stats_summary(summary, filtered=not filters.is_empty()),
            render_agreement(agreement),
            [v.id for v in verdicts],
            stats_rows(verdicts),
        )

    def on_row(row_ids: list[str], evt: gr.SelectData) -> Any:
        row = evt.index[0] if isinstance(evt.index, (list, tuple)) else evt.index
        if not isinstance(row, int) or not 0 <= row < len(row_ids):
            return gr.update()
        return row_ids[row]

    async def show(verdict_id: str | None) -> tuple[Any, ...]:
        wanted = (verdict_id or "").strip()[:64]
        if not wanted:
            return "", "", gr.update(label=how_label()), [], []
        engine = await asyncio.to_thread(engine_factory)
        verdict = await asyncio.to_thread(engine.get_verdict, wanted)
        if verdict is None:
            return (
                error_stamp("Not found", "No stored verdict has this id."),
                "",
                gr.update(label=how_label()),
                [],
                [],
            )
        return (
            render_badge(verdict),
            render_details(verdict),
            gr.update(label=how_label(verdict)),
            tool_rows(verdict),
            trace_rows(verdict),
        )

    stats_inputs = [agent, period, basis]
    stats_view = [agent, summary_html, agreement_html, ids, table]
    detail = [badge, details, how, tool_calls, trace]
    refresh.click(load_stats, inputs=stats_inputs, outputs=stats_view, **PRIVATE)
    agent.input(load_stats, inputs=stats_inputs, outputs=stats_view, **PRIVATE)
    period.input(load_stats, inputs=stats_inputs, outputs=stats_view, **PRIVATE)
    basis.input(load_stats, inputs=stats_inputs, outputs=stats_view, **PRIVATE)
    table.select(on_row, inputs=ids, outputs=lookup, **PRIVATE).then(
        show, inputs=lookup, outputs=detail, **PRIVATE
    )
    open_btn.click(show, inputs=lookup, outputs=detail, **PRIVATE)
    lookup.submit(show, inputs=lookup, outputs=detail, **PRIVATE)
    return load_stats, stats_inputs, stats_view
