"""Reading DNA analyzer, zero-dependency SVG share card, and PNG-downloadable HTML card generator."""

from __future__ import annotations

import datetime as dt
import html
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .db import OmniKeepDB

_BUILDER_DOMAINS = frozenset({
    "github.com",
    "arxiv.org",
    "huggingface.co",
    "news.ycombinator.com",
    "gitlab.com",
})

_AI_TAGS = frozenset({
    "ai",
    "llm",
    "llms",
    "agent",
    "agents",
    "ml",
    "machine-learning",
    "deep-learning",
    "nlp",
})

_ARCHETYPE_RATIO_THRESHOLD = 0.25


@dataclass
class ReadingDNA:
    total_items: int
    active_items: int
    archived_items: int
    completion_pct: int
    span_years: str
    archetype: str
    archetype_desc: str
    top_domains: list[tuple[str, int]]
    top_tags: list[tuple[str, int]]


def _display_width(text: str) -> int:
    """Compute monospace display width counting East Asian wide/fullwidth characters as 2 columns."""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _truncate_display(text: str, max_cols: int) -> str:
    """Truncate text by East Asian display width, appending ellipsis if clipped."""
    if _display_width(text) <= max_cols:
        return text
    out: list[str] = []
    cols = 0
    limit = max(1, max_cols - 1)
    for ch in text:
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if cols + w > limit:
            break
        out.append(ch)
        cols += w
    return "".join(out) + "…"


def _domain_matches(domain: str, targets: frozenset[str]) -> bool:
    d = domain.lower().strip()
    if d.startswith("www."):
        d = d[4:]
    return any(d == t or d.endswith("." + t) for t in targets)


def _pick_archetype(
    total: int,
    completion_pct: int,
    top_domains: list[tuple[str, int]],
    top_tags: list[tuple[str, int]],
) -> tuple[str, str]:
    if total > 0:
        builder_count = sum(cnt for dom, cnt in top_domains if _domain_matches(dom, _BUILDER_DOMAINS))
        if builder_count / total >= _ARCHETYPE_RATIO_THRESHOLD:
            return ("Deep Systems Builder", "Collects specs, repos, and papers to ship real tools.")

        if completion_pct >= 60:
            return ("Relentless Finisher", "Actually reads and distills what gets saved.")

        if total >= 500 and completion_pct < 25:
            return ("Digital Alexandria Curator", "Hoards high-signal gems for the exact right moment.")

        ai_count = sum(cnt for tag, cnt in top_tags if tag.lower().strip() in _AI_TAGS)
        if ai_count / total >= _ARCHETYPE_RATIO_THRESHOLD:
            return ("Frontier Signal Hunter", "Tracks fast-moving AI research and workflows.")

    return ("Curious Synthesizer", "Connects ideas across domains into a living second brain.")


def compute_reading_dna(db: OmniKeepDB) -> ReadingDNA:
    st = db.stats()
    total = st["total"]
    active = st["active"]
    archived = st["archived"]
    completion_pct = int(round((archived / total) * 100)) if total > 0 else 0

    row = db.conn.execute(
        "SELECT MIN(created_at_ms) AS mn, MAX(created_at_ms) AS mx FROM items WHERE lifecycle_status != 'tombstone'"
    ).fetchone()
    if row and row["mn"] and row["mx"]:
        y1 = dt.datetime.fromtimestamp(row["mn"] / 1000, tz=dt.timezone.utc).year
        y2 = dt.datetime.fromtimestamp(row["mx"] / 1000, tz=dt.timezone.utc).year
        span_years = f"{y1}–{y2}" if y1 != y2 else str(y1)
    else:
        span_years = str(dt.datetime.now(tz=dt.timezone.utc).year)

    top_domains = [(d["domain"], d["count"]) for d in st["top_domains"][:5]]
    top_tags = [(t["tag"], t["count"]) for t in st["top_tags"][:6]]
    archetype, desc = _pick_archetype(total, completion_pct, top_domains, top_tags)

    return ReadingDNA(
        total_items=total,
        active_items=active,
        archived_items=archived,
        completion_pct=completion_pct,
        span_years=span_years,
        archetype=archetype,
        archetype_desc=desc,
        top_domains=top_domains,
        top_tags=top_tags,
    )


def render_dna_svg(dna: ReadingDNA, *, handle: str = "My Second Brain") -> str:
    """Render a 1200x630 social-ready Reading DNA SVG card (zero external fonts/deps)."""
    esc = html.escape
    safe_handle = _truncate_display(handle.strip() or "My Second Brain", 28)
    max_dom = max((c for _, c in dna.top_domains), default=1)

    domain_bars = []
    for idx, (dom, cnt) in enumerate(dna.top_domains):
        y = 330 + idx * 46
        bar_w = max(24, int(360 * (cnt / max_dom)))
        dom_label = _truncate_display(dom, 24)
        domain_bars.append(
            f'<text x="72" y="{y}" fill="#cbd5e1" font-size="18" font-family="ui-sans-serif, system-ui, sans-serif">{esc(dom_label)}</text>'
            f'<rect x="330" y="{y - 16}" width="360" height="20" rx="10" fill="#1e293b"/>'
            f'<rect x="330" y="{y - 16}" width="{bar_w}" height="20" rx="10" fill="url(#barGrad)"/>'
            f'<text x="706" y="{y}" fill="#94a3b8" font-size="16" font-family="ui-monospace, monospace">{cnt}</text>'
        )

    tag_pills = []
    tx, ty = 780, 330
    for tag, cnt in dna.top_tags:
        tag_label = _truncate_display(tag, 18)
        label = f"#{tag_label} · {cnt}"
        pw = min(380, max(96, 28 + int(_display_width(label) * 9.5)))
        tag_pills.append(
            f'<rect x="{tx}" y="{ty - 22}" width="{pw}" height="34" rx="17" fill="#1e293b" stroke="#334155"/>'
            f'<text x="{tx + 14}" y="{ty}" fill="#e2e8f0" font-size="16" font-family="ui-sans-serif, system-ui, sans-serif">{esc(label)}</text>'
        )
        ty += 46

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630">
  <defs>
    <linearGradient id="bgGrad" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#0b1120"/>
      <stop offset="100%" stop-color="#172554"/>
    </linearGradient>
    <linearGradient id="barGrad" x1="0" y1="0" x2="1" y2="0">
      <stop offset="0%" stop-color="#38bdf8"/>
      <stop offset="100%" stop-color="#818cf8"/>
    </linearGradient>
  </defs>
  <rect width="1200" height="630" rx="28" fill="url(#bgGrad)"/>
  <rect x="28" y="28" width="1144" height="574" rx="20" fill="none" stroke="#1e293b" stroke-width="2"/>

  <text x="72" y="88" fill="#38bdf8" font-size="18" font-weight="700" letter-spacing="2" font-family="ui-sans-serif, system-ui, sans-serif">OMNIKEEP READING DNA · {esc(dna.span_years)}</text>
  <text x="72" y="148" fill="#f8fafc" font-size="44" font-weight="800" font-family="ui-sans-serif, system-ui, sans-serif">{esc(dna.archetype)}</text>
  <text x="72" y="186" fill="#94a3b8" font-size="20" font-family="ui-sans-serif, system-ui, sans-serif">{esc(dna.archetype_desc)} — {esc(safe_handle)}</text>

  <rect x="72" y="216" width="240" height="72" rx="14" fill="#0f172a" stroke="#1e293b"/>
  <text x="92" y="246" fill="#64748b" font-size="14" font-family="ui-sans-serif, system-ui, sans-serif">SAVED ITEMS</text>
  <text x="92" y="276" fill="#f8fafc" font-size="28" font-weight="700" font-family="ui-monospace, monospace">{dna.total_items:,}</text>

  <rect x="336" y="216" width="240" height="72" rx="14" fill="#0f172a" stroke="#1e293b"/>
  <text x="356" y="246" fill="#64748b" font-size="14" font-family="ui-sans-serif, system-ui, sans-serif">ARCHIVED / FINISHED</text>
  <text x="356" y="276" fill="#38bdf8" font-size="28" font-weight="700" font-family="ui-monospace, monospace">{dna.completion_pct}%</text>

  <rect x="600" y="216" width="240" height="72" rx="14" fill="#0f172a" stroke="#1e293b"/>
  <text x="620" y="246" fill="#64748b" font-size="14" font-family="ui-sans-serif, system-ui, sans-serif">ACTIVE QUEUE</text>
  <text x="620" y="276" fill="#a78bfa" font-size="28" font-weight="700" font-family="ui-monospace, monospace">{dna.active_items:,}</text>

  <text x="72" y="308" fill="#64748b" font-size="14" font-weight="700" letter-spacing="1.5" font-family="ui-sans-serif, system-ui, sans-serif">TOP SOURCES</text>
  {''.join(domain_bars)}

  <text x="780" y="308" fill="#64748b" font-size="14" font-weight="700" letter-spacing="1.5" font-family="ui-sans-serif, system-ui, sans-serif">TOP TOPICS</text>
  {''.join(tag_pills)}

  <text x="72" y="578" fill="#475569" font-size="15" font-family="ui-monospace, monospace">100% Local SQLite · Zero Cloud Lock-in · github.com/b40609/omnikeep-muse</text>
</svg>"""


def render_dna_html(svg: str, *, handle: str = "My Second Brain") -> str:
    """Wrap the Reading DNA SVG in a standalone HTML page with a 1-click PNG download button."""
    title = html.escape(_truncate_display(handle.strip() or "My Second Brain", 28))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>OmniKeep Reading DNA — {title}</title>
  <style>
    body {{
      margin: 0;
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 20px;
      background: #020617;
      color: #e2e8f0;
      font-family: ui-sans-serif, system-ui, -apple-system, sans-serif;
      padding: 24px;
      box-sizing: border-box;
    }}
    .card-wrap {{
      width: 100%;
      max-width: 1200px;
      border-radius: 28px;
      overflow: hidden;
      box-shadow: 0 24px 64px rgba(0, 0, 0, 0.55);
    }}
    .card-wrap svg {{
      display: block;
      width: 100%;
      height: auto;
    }}
    .actions {{
      display: flex;
      gap: 12px;
      align-items: center;
    }}
    button {{
      background: linear-gradient(90deg, #38bdf8, #818cf8);
      color: #0b1120;
      border: none;
      border-radius: 999px;
      padding: 12px 24px;
      font-size: 15px;
      font-weight: 700;
      cursor: pointer;
    }}
    button:hover {{
      opacity: 0.92;
    }}
  </style>
</head>
<body>
  <div class="card-wrap" id="dna-card">
    {svg}
  </div>
  <div class="actions">
    <button id="download-png" type="button">Download PNG (2400×1260)</button>
  </div>
  <script>
    document.getElementById("download-png").addEventListener("click", function () {{
      var svgEl = document.querySelector("#dna-card svg");
      var serializer = new XMLSerializer();
      var svgStr = serializer.serializeToString(svgEl);
      var blob = new Blob([svgStr], {{ type: "image/svg+xml;charset=utf-8" }});
      var url = URL.createObjectURL(blob);
      var img = new Image();
      img.onload = function () {{
        var canvas = document.createElement("canvas");
        canvas.width = 2400;
        canvas.height = 1260;
        var ctx = canvas.getContext("2d");
        ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
        URL.revokeObjectURL(url);
        var a = document.createElement("a");
        a.download = "reading-dna.png";
        a.href = canvas.toDataURL("image/png");
        a.click();
      }};
      img.src = url;
    }});
  </script>
</body>
</html>
"""


def export_dna_card(db: OmniKeepDB, out_path: Path | str, *, handle: str = "My Second Brain") -> ReadingDNA:
    """Export both the Reading DNA SVG and its PNG-downloadable HTML companion card."""
    dna = compute_reading_dna(db)
    svg = render_dna_svg(dna, handle=handle)
    html_doc = render_dna_html(svg, handle=handle)

    path = Path(out_path)
    if path.suffix.lower() == ".html":
        html_path = path
        svg_path = path.with_suffix(".svg")
    else:
        svg_path = path
        html_path = path.with_suffix(".html")

    svg_path.parent.mkdir(parents=True, exist_ok=True)
    svg_path.write_text(svg, encoding="utf-8")
    html_path.write_text(html_doc, encoding="utf-8")
    return dna
