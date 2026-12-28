"""Render the host landing page and scorecard with escaped text and links."""

from __future__ import annotations

import html
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig


def _escape(value: object) -> str:
    return html.escape("-" if value is None else str(value), quote=True)


def _render_rows(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return '<tr><td colspan="9">No rows yet.</td></tr>'
    rendered: list[str] = []
    for row in rows:
        wilson = row.get("wilson_95")
        interval = f"[{wilson[0]:.3f}, {wilson[1]:.3f}]" if wilson else "-"
        rounds = row.get("review_rounds") or {}
        mean = f"{rounds['mean']:.2f}" if rounds.get("mean") is not None else "-"
        name = row.get("name") or "[unattributed]"
        rendered.append(
            "<tr>"
            f"<td>{_escape(name)}</td>"
            f"<td>{_escape(row.get('delivered'))}</td>"
            f"<td>{_escape(row.get('accepted'))}</td>"
            f"<td>{_escape(interval)}</td>"
            f"<td>{_escape(mean)}</td>"
            f"<td>{_escape(row.get('runs_total'))}</td>"
            f"<td>{_escape(row.get('failure_or_timeout_rate'))}</td>"
            f"<td>{_escape(row.get('marginal_cost_usd'))}</td>"
            f"<td>{_escape(row.get('cost_per_accepted_usd'))}</td>"
            "</tr>"
        )
    return "\n".join(rendered)


def _safe_href(url: str) -> str:
    # Reject userinfo, queries, fragments, backslashes, and protocol-relative //
    # links so static scorecard HTML cannot leak URL tokens or off-origin links.
    # Trade-off: configured URLs with queries or fragments are omitted. Re-check
    # tests/test_host_scorecard.py before relaxing any of these checks.
    cleaned = url.strip()
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return ""
    if (
        parsed.username is not None
        or parsed.query
        or parsed.fragment
        or "\\" in cleaned
    ):
        return ""
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        return html.escape(cleaned, quote=True)
    if parsed.scheme in {"http", "https"} and parsed.hostname:
        return html.escape(cleaned, quote=True)
    return ""


def render_scorecard_html(
    scorecard: dict[str, Any],
    *,
    host_name: str,
    paperclip_url: str = "",
    zulip_url: str = "",
    nested: bool = False,
) -> str:
    """Render a self-contained, escaped HTML quality and marginal-cost scorecard."""
    root = "../" if nested else ""
    nav_links = [
        f'<a href="{root}index.html">Home</a>',
        f'<a href="{root}scorecard.json">JSON</a>',
    ]
    safe_pc = _safe_href(paperclip_url)
    if safe_pc:
        nav_links.append(f'<a href="{safe_pc}">Paperclip</a>')
    safe_z = _safe_href(zulip_url)
    if safe_z:
        nav_links.append(f'<a href="{safe_z}">Zulip</a>')
    header = (
        "<tr><th>Group</th><th>Delivered</th><th>Accepted</th><th>Wilson 95%</th>"
        "<th>Mean rounds</th><th>Runs</th><th>Fail/timeout</th>"
        "<th>Marginal USD</th><th>USD/accepted</th></tr>"
    )
    as_of = _escape(scorecard.get("as_of") or "pending")
    title = _escape(host_name)
    return f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Campo Scorecard - {title}</title><style>
body {{ font-family: system-ui, sans-serif; max-width: 960px; margin: 2rem auto; padding: 0 1rem; color: #1f2937; }}
nav a {{ margin-right: 1rem; color: #2563eb; }}
table {{ border-collapse: collapse; width: 100%; margin: 1rem 0 2rem; }}
th, td {{ border: 1px solid #d1d5db; padding: 0.45rem 0.6rem; text-align: left; font-size: 0.92rem; }}
th {{ background: #f3f4f6; }}
</style></head>
<body>
<nav>{" | ".join(nav_links)}</nav>
<h1>Campo Scorecard ({title})</h1>
<p>Snapshot time: <code>{as_of}</code></p>
<h2>By identity</h2>
<table><thead>{header}</thead><tbody>{_render_rows(scorecard.get("by_identity") or [])}</tbody></table>
<h2>By model</h2>
<table><thead>{header}</thead><tbody>{_render_rows(scorecard.get("by_model") or [])}</tbody></table>
</body>
</html>
"""


def render_landing_html(config: HostConfig) -> str:
    """Render a minimal landing page linking host apps and scorecard outputs."""
    items: list[str] = []
    safe_pc = _safe_href(config.paperclip.public_url)
    if safe_pc:
        items.append(f'<li><a href="{safe_pc}">Paperclip</a></li>')
    if config.zulip.enabled:
        safe_z = _safe_href(config.zulip.url)
        if safe_z:
            items.append(f'<li><a href="{safe_z}">Zulip</a></li>')
    if config.scorecard.enabled:
        items.append('<li><a href="scorecard/">Quality &amp; Cost Scorecard</a></li>')
        items.append('<li><a href="scorecard.json">Scorecard JSON</a></li>')
    title = _escape(config.name)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Campo - {title}</title>
<style>
body {{ font-family: system-ui, sans-serif; max-width: 640px; margin: 2rem auto; padding: 0 1rem; color: #1f2937; }}
a {{ color: #2563eb; }}
li {{ margin: 0.5rem 0; }}
</style>
</head>
<body>
<h1>Campo ({title})</h1>
<ul>
{"".join(items)}
</ul>
</body>
</html>
"""
