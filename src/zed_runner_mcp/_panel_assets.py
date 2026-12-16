"""Shared panel asset loading and HTTP delivery policy."""

import os
import re
from contextlib import suppress
from html import escape, unescape
from pathlib import Path
from urllib.parse import urlparse

_META = re.compile(r"<meta\b(?:[^>'\"]|'[^']*'|\"[^\"]*\")*>", re.IGNORECASE)
_ATTRIBUTE = re.compile(r"\s+([\w:-]+)\s*=\s*(['\"])(.*?)\2", re.DOTALL)
_HTTP_CSP = "default-src 'none'; connect-src 'self'; base-uri 'none'; form-action 'none'"


def load_panel_html() -> str:
    if override := os.environ.get("ZED_RUNNER_APP_HTML"):
        with suppress(OSError, UnicodeError, ValueError, RuntimeError):
            path = Path(override).expanduser()
            if path.is_file():
                return path.read_text(encoding="utf-8")
    path = Path(__file__).with_name("assets") / "panel.html"
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise RuntimeError(
            "Zed Runner panel HTML is unavailable. Build it with npm run build in ui/ "
            "or set ZED_RUNNER_APP_HTML to a readable panel HTML file."
        ) from error


def prepare_http_panel_html(html: str) -> tuple[str, str]:
    for meta in _META.finditer(html):
        attrs = {item[1].lower(): item for item in _ATTRIBUTE.finditer(meta[0])}
        equiv, content = attrs.get("http-equiv"), attrs.get("content")
        if equiv is None or equiv[3].lower() != "content-security-policy" or content is None:
            continue
        directives = [part.strip() for part in unescape(content[3]).split(";") if part.strip()]
        directives = [part for part in directives if part.split()[0].lower() != "connect-src"]
        insert_at = next(
            (
                i + 1 for i, part in enumerate(directives)
                if part.split()[0].lower() == "default-src"
            ),
            0,
        )
        directives.insert(insert_at, "connect-src 'self'")
        csp = "; ".join(directives)
        start, end = (meta.start() + offset for offset in content.span(3))
        quote = content[2]
        encoded = escape(csp, quote=False).replace(quote, "&quot;" if quote == '"' else "&#39;")
        return html[:start] + encoded + html[end:], csp
    return html, _HTTP_CSP


def validate_panel_url(url: str) -> None:
    invalid = "Expected an HTTP or HTTPS URL with a host and no whitespace or controls."
    if any(char.isspace() or not char.isprintable() for char in url):
        raise ValueError(invalid)
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise ValueError(invalid) from error
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not host or port == 0:
        raise ValueError(invalid)
