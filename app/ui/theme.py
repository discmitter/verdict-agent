"""Visual identity: ink on paper, with the verdict printed like a rubber stamp.

The brand colour is ink (not a hue), so primary buttons never compete with the three verdict colours.
All state colours pass WCAG AA (>= 4.5:1) as text on the card background in light and dark mode.
"""

from __future__ import annotations

import gradio as gr

UI_THEME = gr.themes.Base(
    primary_hue=gr.themes.colors.slate,
    secondary_hue=gr.themes.colors.cyan,
    neutral_hue=gr.themes.colors.slate,
    radius_size=gr.themes.sizes.radius_sm,
    font=[gr.themes.GoogleFont("IBM Plex Sans"), "system-ui", "sans-serif"],
    font_mono=[gr.themes.GoogleFont("IBM Plex Mono"), "ui-monospace", "monospace"],
).set(
    body_background_fill="#f6f5f1",
    body_background_fill_dark="#0d1117",
    block_background_fill="#ffffff",
    block_background_fill_dark="#161b22",
    block_border_color="#e5e7eb",
    block_border_color_dark="#30363d",
    button_primary_background_fill="#111827",
    button_primary_background_fill_hover="#1f2937",
    button_primary_text_color="#ffffff",
    button_primary_background_fill_dark="#e5e7eb",
    button_primary_background_fill_hover_dark="#ffffff",
    button_primary_text_color_dark="#111827",
    block_label_background_fill="transparent",
    block_label_background_fill_dark="transparent",
    block_label_text_color="#475569",
    block_label_text_color_dark="#9ca3af",
    block_title_text_color="#475569",
    block_title_text_color_dark="#9ca3af",
    link_text_color="#0e7490",
    link_text_color_dark="#22d3ee",
)

UI_CSS = """
:root{--va-ink:#111827;--va-muted:#475569;--va-line:#e5e7eb;--va-card:#ffffff;--va-accent:#0e7490;
      --va-ok:#15803d;--va-no:#b91c1c;--va-esc:#b45309;--va-neutral:#475569}
.dark{--va-ink:#e5e7eb;--va-muted:#9ca3af;--va-line:#30363d;--va-card:#161b22;--va-accent:#22d3ee;
      --va-ok:#4ade80;--va-no:#f87171;--va-esc:#fbbf24;--va-neutral:#9ca3af}
.gradio-container{width:100%!important;max-width:1180px!important;margin:0 auto!important}
@media (max-width:480px){.gradio-container{padding-left:12px!important;padding-right:12px!important}}
.va-hero{display:flex;flex-direction:column;gap:6px;padding:4px 2px 0}
.va-hero .top{display:flex;flex-wrap:wrap;align-items:center;gap:6px 18px}
.va-hero .brand{display:inline-flex;align-items:center;gap:8px;color:var(--va-ink)}
.va-hero .brand svg{flex:none}
.va-hero .mark{font:600 1.5rem/1.2 var(--font-mono);color:var(--va-ink)!important;letter-spacing:-.01em}
.va-hero .mark b{color:var(--va-accent);font-weight:600}
.va-hero .links{font-size:.9rem;color:var(--va-muted)}
.va-hero .links a{color:var(--va-accent)!important;text-decoration:none}
.va-hero .links a:hover{text-decoration:underline}
.va-hero .pitch{color:var(--va-ink)!important;max-width:72ch;margin:0;font-size:1rem;line-height:1.45}
.va-hero .chips{display:flex;flex-wrap:wrap;gap:6px}
.va-chip{display:inline-block;border:1px solid var(--va-line);border-radius:999px;padding:1px 10px;
         font:.78rem/1.6 var(--font-mono);color:var(--va-muted)!important;background:var(--va-card)}
.va-chip.strong{color:var(--va-ink)!important;border-color:var(--va-muted)}
.va-foot{font-size:.8rem;color:var(--va-muted)!important;margin:2px 0 0}
.va-update{font-size:.85rem;color:var(--va-ink)!important;margin:2px 0 0;padding:4px 10px;
           border-left:3px solid var(--va-accent);background:var(--va-card)}
.va-update a{color:var(--va-accent)!important}
.sample-card{border:1px solid var(--va-line)!important;border-radius:8px!important;
             padding:8px 10px 8px 14px!important;background:var(--va-card)!important;
             align-items:center!important;gap:10px!important;flex-wrap:nowrap!important}
.sample-card>*:not(button){background:transparent!important;border:none!important;box-shadow:none!important;
                           padding:0!important}
.sample-card .prose{background:transparent!important}
.sample-card .expect{font:.78rem var(--font-mono);color:var(--va-muted)}
.sample-card p{margin:0!important}
.verdict-stamp{--c:var(--va-neutral);background:var(--va-card);border:1px solid var(--va-line);
               border-left:8px solid var(--c);border-radius:6px;padding:16px 20px;overflow-wrap:anywhere}
.verdict-stamp.approved{--c:var(--va-ok)}
.verdict-stamp.rejected{--c:var(--va-no)}
.verdict-stamp.escalated{--c:var(--va-esc)}
.verdict-stamp .decision{display:inline-block;font:700 1rem/1 var(--font-mono);letter-spacing:.12em;
               color:var(--c)!important;border:3px double var(--c);padding:6px 12px;
               text-transform:uppercase;max-width:100%}
.verdict-stamp .meta,.verdict-stamp .note{color:var(--va-muted)!important;font-size:.9rem;margin-top:10px}
.verdict-stamp .note strong{color:var(--va-ink)!important}
.verdict-stamp .note.warn strong{color:var(--va-esc)!important}
.verdict-stamp.placeholder{border-left-color:var(--va-line);color:var(--va-muted)}
.verdict-stamp.placeholder .decision{border-style:dashed;border-width:2px}
.verdict-stamp.pending .decision{animation:va-pulse 1.2s ease-in-out infinite}
@keyframes va-pulse{50%{opacity:.35}}
@media (max-width:480px){.verdict-stamp{padding:12px 14px}}
.va-table{--font-mono:var(--font)}
.va-table table{font-size:.85rem!important}
@media (max-width:640px){.va-table{overflow-x:auto!important}.va-table .table-container{min-width:560px}}
@media (max-width:640px){.va-wide .table-container{min-width:880px}}
.va-stats{font-size:.95rem;color:var(--va-ink)}
.va-stats .sub{color:var(--va-muted);font-size:.85rem}
.va-cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(136px,1fr));gap:10px;margin:2px 0 8px}
.va-card{--c:var(--va-line);background:var(--va-card);border:1px solid var(--va-line);
         border-top:4px solid var(--c);border-radius:6px;padding:10px 12px;min-width:0}
.va-card.approved{--c:var(--va-ok)}
.va-card.rejected{--c:var(--va-no)}
.va-card.escalated{--c:var(--va-esc)}
.va-card .label{font:.75rem var(--font-mono);color:var(--va-muted)!important;text-transform:uppercase;
                letter-spacing:.06em}
.va-card .value{font:600 1.35rem/1.3 var(--font-mono);color:var(--va-ink)!important;overflow-wrap:anywhere}
.va-card .sub{font-size:.8rem;color:var(--va-muted)!important}
.va-empty{border:1px dashed var(--va-line);border-radius:6px;padding:12px 14px;color:var(--va-muted)}
.va-agree-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px}
.va-agree{width:100%;border-collapse:collapse;font-size:.85rem;border:none!important}
.va-agree th,.va-agree td{text-align:left;padding:4px 8px;border:none!important;
                         border-bottom:1px solid var(--va-line)!important}
.va-agree th{color:var(--va-muted)!important;font-weight:500}
"""

BRAND_GLYPH = (
    '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M5 2H2v16h3M15 2h3v16h-3"/><path d="M6 10.5l3 3 5-7"/><path d="M12 6.5h2v2"/></svg>'
)
