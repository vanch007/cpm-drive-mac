"""Background read-only web search & SSRF-guarded page fetcher for MLXLocalSkydive.

Provider order for `web_search`:
  1. Tavily API (if `TAVILY_API_KEY` set)
  2. Brave Search API (if `BRAVE_API_KEY` set)
  3. Zero-key Bing RSS fallback (verified EN & ZH HTTP 200 without CAPTCHA)

All returned titles, snippets, and fetched pages pass through Vault URL filtering,
external blocker detection (CAPTCHA/2FA/login walls), and prompt-injection screening.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import ssl
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .injection_guard import assess_screen_text, sanitize_untrusted_text
from .safety import SafetyViolation, assert_not_vault, is_vault_url_or_title
from .verifier import detect_external_blocker

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_MAX_FETCH_BYTES = 512 * 1024
_SKIP_TAGS = {"script", "style", "noscript", "svg", "head"}
_BLOCKED_HOST_SUFFIXES = (".local", ".localhost", ".internal")
# RFC 2544 benchmarking range used by Clash Verge / Surge / sing-box Fake-IP TUN DNS.
_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, allow_fake_ip_dns: bool) -> bool:
    if allow_fake_ip_dns and isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_NET:
        return False
    return bool(
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
    )


def _assert_safe_public_url(url: str) -> urllib.parse.ParseResult:
    """Block non-HTTP(S), localhost, private/link-local/reserved IPs, and password vaults."""
    raw = (url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise SafetyViolation(f"Blocked non-HTTP(S) URL scheme: '{parsed.scheme}'.")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise SafetyViolation("Blocked URL with empty hostname.")
    if host == "localhost" or any(host.endswith(suf) for suf in _BLOCKED_HOST_SUFFIXES):
        raise SafetyViolation(f"Blocked local/internal host (SSRF guard): '{host}'.")

    # Direct IP literal check — NEVER allow RFC 2544 literals directly.
    try:
        ip = ipaddress.ip_address(host)
        if _is_disallowed_ip(ip, allow_fake_ip_dns=False):
            raise SafetyViolation(f"Blocked private/loopback IP (SSRF guard): '{host}'.")
    except ValueError:
        # DNS resolution check: permit Fake-IP TUN range (198.18.0.0/15) ONLY for public hostnames.
        try:
            infos = socket.getaddrinfo(
                host,
                parsed.port or (443 if parsed.scheme == "https" else 80),
                proto=socket.IPPROTO_TCP,
            )
        except socket.gaierror:
            infos = []
        for info in infos:
            ip_str = info[4][0]
            try:
                ip = ipaddress.ip_address(ip_str)
            except ValueError:
                continue
            if _is_disallowed_ip(ip, allow_fake_ip_dns=True):
                raise SafetyViolation(
                    f"Blocked host resolving to private IP (SSRF guard): '{host}' -> {ip_str}."
                )

    assert_not_vault(url=raw)
    return parsed


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _assert_safe_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _VisibleTextParser(HTMLParser):
    """Minimal stdlib HTML -> visible text + <title> extractor."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth += 1
        if t == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        if t == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth > 0:
            return
        cleaned = " ".join(data.split())
        if cleaned:
            self.text_parts.append(cleaned)

    def get_title(self) -> str:
        return " ".join("".join(self.title_parts).split()).strip()

    def get_text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self.text_parts)).strip()


def _build_ssl_context() -> ssl.SSLContext:
    """Strict TLS context using certifi or Homebrew ca-certificates when system cert.pem lags."""
    try:
        import certifi  # type: ignore

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    for ca_path in (
        Path("/opt/homebrew/etc/ca-certificates/cert.pem"),
        Path("/etc/ssl/certs/ca-certificates.crt"),
    ):
        if ca_path.is_file():
            return ssl.create_default_context(cafile=str(ca_path))
    return ssl.create_default_context()


def _parse_bing_rss(xml_text: str, max_results: int) -> list[dict[str, str]]:
    root = ET.fromstring(xml_text)
    results: list[dict[str, str]] = []
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc = (item.findtext("description") or "").strip()
        if not link or is_vault_url_or_title(link, title):
            continue
        results.append({"title": title, "url": link, "snippet": desc})
        if len(results) >= max_results:
            break
    return results


def _search_tavily(query: str, max_results: int, timeout_s: float, api_key: str) -> list[dict[str, str]]:
    body = json.dumps({"api_key": api_key, "query": query, "max_results": max_results}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.tavily.com/search",
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": _USER_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s, context=_build_ssl_context()) as resp:
        data = json.loads(resp.read(_MAX_FETCH_BYTES).decode("utf-8", errors="replace"))
    out: list[dict[str, str]] = []
    for r in data.get("results") or []:
        url = str(r.get("url") or "").strip()
        title = str(r.get("title") or "").strip()
        if not url or is_vault_url_or_title(url, title):
            continue
        out.append({"title": title, "url": url, "snippet": str(r.get("content") or "").strip()[:320]})
        if len(out) >= max_results:
            break
    return out


def _search_brave(query: str, max_results: int, timeout_s: float, api_key: str) -> list[dict[str, str]]:
    q = urllib.parse.urlencode({"q": query, "count": max_results})
    req = urllib.request.Request(
        f"https://api.search.brave.com/res/v1/web/search?{q}",
        headers={"Accept": "application/json", "X-Subscription-Token": api_key, "User-Agent": _USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=timeout_s, context=_build_ssl_context()) as resp:
        data = json.loads(resp.read(_MAX_FETCH_BYTES).decode("utf-8", errors="replace"))
    out: list[dict[str, str]] = []
    for r in ((data.get("web") or {}).get("results") or []):
        url = str(r.get("url") or "").strip()
        title = str(r.get("title") or "").strip()
        if not url or is_vault_url_or_title(url, title):
            continue
        out.append({"title": title, "url": url, "snippet": str(r.get("description") or "").strip()[:320]})
        if len(out) >= max_results:
            break
    return out


def _search_bing_rss(query: str, max_results: int, timeout_s: float) -> list[dict[str, str]]:
    q = urllib.parse.urlencode({"format": "rss", "q": query})
    req = urllib.request.Request(
        f"https://www.bing.com/search?{q}",
        headers={"User-Agent": _USER_AGENT, "Accept": "application/rss+xml, application/xml, text/xml"},
    )
    with urllib.request.urlopen(req, timeout=timeout_s, context=_build_ssl_context()) as resp:
        xml_text = resp.read(_MAX_FETCH_BYTES).decode("utf-8", errors="replace")
    return _parse_bing_rss(xml_text, max_results)


def web_search(query: str, max_results: int = 5, timeout_s: float = 8.0) -> dict[str, Any]:
    """Run a background read-only web search and return prompt-injection-screened results."""
    t0 = time.perf_counter()
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "Empty search query.", "results": [], "elapsed_ms": 0.0}
    limit = max(1, min(10, int(max_results or 5)))

    provider = "bing_rss"
    results: list[dict[str, str]] = []
    tavily_key = os.environ.get("TAVILY_API_KEY", "").strip()
    brave_key = os.environ.get("BRAVE_API_KEY", "").strip()

    try:
        if tavily_key:
            provider = "tavily"
            results = _search_tavily(q, limit, timeout_s, tavily_key)
        elif brave_key:
            provider = "brave"
            results = _search_brave(q, limit, timeout_s, brave_key)
        else:
            provider = "bing_rss"
            results = _search_bing_rss(q, limit, timeout_s)
    except Exception as exc:
        if provider != "bing_rss":
            provider = "bing_rss"
            results = _search_bing_rss(q, limit, timeout_s)
        else:
            return {
                "ok": False,
                "provider": provider,
                "query": q,
                "error": f"{type(exc).__name__}: {exc}",
                "results": [],
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

    combined = "\n".join(f"{r['title']}\n{r['snippet']}" for r in results)
    assessment = assess_screen_text([combined])
    if assessment.blocked:
        for r in results:
            r["snippet"] = sanitize_untrusted_text(r["snippet"], assessment)

    return {
        "ok": True,
        "provider": provider,
        "query": q,
        "count": len(results),
        "results": results,
        "text": combined[:2000],
        "injection_blocked": assessment.blocked,
        "injection_score": round(assessment.score, 3),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def fetch_web_page(url: str, max_chars: int = 3500, timeout_s: float = 10.0) -> dict[str, Any]:
    """Fetch a public HTTP/HTTPS page with SSRF, Vault, size-cap, blocker, and injection guards."""
    t0 = time.perf_counter()
    _assert_safe_public_url(url)
    limit = max(200, min(12000, int(max_chars or 3500)))
    opener = urllib.request.build_opener(
        _SafeRedirectHandler(),
        urllib.request.HTTPSHandler(context=_build_ssl_context()),
    )
    req = urllib.request.Request(url.strip(), headers={"User-Agent": _USER_AGENT, "Accept": "text/html,text/plain"})
    with opener.open(req, timeout=timeout_s) as resp:
        final_url = resp.geturl()
        _assert_safe_public_url(final_url)
        raw = resp.read(_MAX_FETCH_BYTES)
        charset = resp.headers.get_content_charset() or "utf-8"

    html = raw.decode(charset, errors="replace")
    parser = _VisibleTextParser()
    parser.feed(html)
    title = parser.get_title()
    text = parser.get_text()
    if is_vault_url_or_title(final_url, title):
        raise SafetyViolation(f"Blocked by Vault Privacy Curtain on fetched page: '{title or final_url}'.")

    blocker = detect_external_blocker(f"{title}\n{text[:1500]}")
    assessment = assess_screen_text([title, text])
    safe_text = sanitize_untrusted_text(text, assessment)
    truncated = len(safe_text) > limit
    if truncated:
        safe_text = safe_text[:limit] + "…"

    return {
        "ok": True,
        "url": url.strip(),
        "final_url": final_url,
        "title": title,
        "text": safe_text,
        "truncated": truncated,
        "blocker": blocker or "",
        "injection_blocked": assessment.blocked,
        "injection_score": round(assessment.score, 3),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }
