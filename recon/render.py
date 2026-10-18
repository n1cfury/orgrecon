"""Collector dict -> standalone HTML. No network, no source-specific logic."""
from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader, StrictUndefined

TEMPLATE_DIR = Path(__file__).parent / "templates"

_env = Environment(
    loader=FileSystemLoader(str(TEMPLATE_DIR)),
    autoescape=True,           # all query data is untrusted
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


def _safe_url(url: Any) -> str | None:
    """Autoescape doesn't stop javascript: hrefs; only allow https links."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    return url if parts.scheme == "https" and parts.netloc else None


_env.filters["safe_url"] = _safe_url


def render_report(result: dict[str, Any]) -> str:
    return _env.get_template("report.html").render(r=result)


def write_report(result: dict[str, Any], out_dir: str | Path = "out") -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    # domain is already validated by normalize, so it's safe as a filename
    path = out / f"{result['domain']}.html"
    path.write_text(render_report(result), encoding="utf-8")
    return path
