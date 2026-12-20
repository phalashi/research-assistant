from __future__ import annotations

import ipaddress
import os
import re
import socket
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # pragma: no cover - compatibility with mcp 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[no-redef]

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
MEDIAWIKI_API_URL = "https://en.wikipedia.org/w/api.php"
HTTP_TIMEOUT_SEC = 8.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MB cap
MAX_REDIRECTS = 5
USER_AGENT = "ResearchAssistantMCP/0.1 (+https://github.com/phalashi/research-assistant)"

_BOILERPLATE_ATTR_RE = re.compile(
    r"(?:^|[\s_-])(?:ad|ads|advert|advertisement|adslot|promo|cookie|consent|"
    r"newsletter|subscribe|share|social|related|breadcrumb|sidebar|popup)(?:$|[\s_-])",
    re.IGNORECASE,
)
_BOILERPLATE_TEXT_RE = re.compile(
    r"^(?:advertisement|sponsored|subscribe\s+now|sign\s+up\s+for\s+our\s+newsletter|"
    r"share\s+this(?:\s+article)?|read\s+more:?|follow\s+us\s+on)\b\.?$",
    re.IGNORECASE,
)
_LEADING_AD_RE = re.compile(r"^(?:ADVERTISEMENT|SPONSORED)\s+", re.IGNORECASE)
_BLOCKED_REDIRECT_HOSTS = {"localhost", "localhost.localdomain", "metadata.google.internal"}

mcp = _MCPServer("web-tools")


def _domain_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _validate_redirect_target(url: str) -> str | None:
    """Return an error reason if a redirect hop targets a private/internal/disallowed host."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return f"Unsupported redirect scheme '{parsed.scheme}'"
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return "Redirect URL missing hostname"
    if host in _BLOCKED_REDIRECT_HOSTS or host.endswith((".local", ".internal")):
        return f"Blocked internal redirect host '{host}'"
    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return f"Blocked private/reserved redirect IP '{host}'"
        return None
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return None
    for info in infos:
        ip_str = str(info[4][0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return f"Redirect host '{host}' resolved to private/reserved IP '{ip_str}'"
    return None


def _strip_html_tags(raw: str) -> str:
    return re.sub(r"<[^>]+>", "", raw).strip()


def _parse_mediawiki_sections(extract: str) -> list[dict[str, str]]:
    """Split MediaWiki plain-text extract (`== Heading ==`) into sections."""
    sections: list[dict[str, str]] = []
    current_heading = "Introduction"
    buffer: list[str] = []

    for line in extract.splitlines():
        match = re.match(r"^(={2,6})\s*(.+?)\s*\1\s*$", line.strip())
        if match:
            body = "\n".join(buffer).strip()
            if body:
                sections.append({"heading": current_heading, "text": body})
            current_heading = match.group(2).strip()
            buffer = []
        else:
            buffer.append(line)

    tail = "\n".join(buffer).strip()
    if tail:
        sections.append({"heading": current_heading, "text": tail})
    return sections


def _extract_html_readable(html: str, url: str) -> tuple[str, list[dict[str, str]], str]:
    """Extract readable title, sections, and plain text from generic HTML."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(
        ["script", "style", "noscript", "nav", "footer", "aside", "header", "svg", "form"]
    ):
        tag.decompose()

    # Strip ad/cookie/share/promo containers while preserving primary document wrappers.
    for tag in list(soup.find_all(["div", "section", "span", "p", "ul"])):
        if tag.name in {"html", "body", "main", "article"} or tag.attrs is None:
            continue
        if tag.find(["main", "article"]) is not None:
            continue
        cls_val = " ".join(tag.get("class") or [])
        id_val = str(tag.get("id") or "")
        role_val = str(tag.get("role") or "")
        if role_val.lower() in {"navigation", "banner", "complementary", "contentinfo"} or (
            _BOILERPLATE_ATTR_RE.search(f"{cls_val} {id_val}")
            and len(tag.get_text(" ", strip=True)) < 500
        ):
            tag.decompose()

    title = ""
    if soup.title and soup.title.string:
        title = " ".join(soup.title.string.split())
    if not title:
        h1 = soup.find("h1")
        if h1:
            title = " ".join(h1.get_text(" ", strip=True).split())
    if not title:
        title = url

    root = soup.find("article") or soup.find("main") or soup.body or soup
    sections: list[dict[str, str]] = []
    current_heading = "Overview"
    current_chunks: list[str] = []

    for elem in root.find_all(["h1", "h2", "h3", "p", "li"]):
        # Avoid duplicating text when HTML nests <p> inside <li> (e.g. Sphinx docs).
        if elem.name == "li" and elem.find("p") is not None:
            continue
        text = " ".join(elem.get_text(" ", strip=True).split()).rstrip("¶").strip()
        text = _LEADING_AD_RE.sub("", text).strip()
        if not text or _BOILERPLATE_TEXT_RE.match(text):
            continue
        if elem.name in {"h1", "h2", "h3"}:
            if current_chunks:
                sections.append({"heading": current_heading, "text": "\n".join(current_chunks)})
                current_chunks = []
            current_heading = text
        else:
            current_chunks.append(text)

    if current_chunks:
        sections.append({"heading": current_heading, "text": "\n".join(current_chunks)})

    full_text = "\n\n".join(f"{s['heading']}\n{s['text']}" for s in sections).strip()
    return title, sections, full_text


def tavily_search(
    query: str,
    *,
    include_domains: list[str] | None = None,
    max_results: int = 5,
    api_key: str | None = None,
    client: httpx.Client | None = None,
) -> list[dict[str, str]]:
    """Query Tavily Search API and return normalized result items."""
    key = (api_key if api_key is not None else os.environ.get("TAVILY_API_KEY", "")).strip()
    if not key:
        return []

    payload: dict[str, Any] = {
        "api_key": key,
        "query": query,
        "max_results": max(1, min(max_results, 10)),
        "search_depth": "basic",
        "include_answer": False,
    }
    if include_domains:
        payload["include_domains"] = include_domains

    def _run(http: httpx.Client) -> list[dict[str, str]]:
        resp = http.post(TAVILY_SEARCH_URL, json=payload)
        resp.raise_for_status()
        data = resp.json()
        items: list[dict[str, str]] = []
        for raw in data.get("results", []):
            url = str(raw.get("url") or "").strip()
            if not url:
                continue
            items.append(
                {
                    "title": str(raw.get("title") or url).strip(),
                    "url": url,
                    "snippet": str(raw.get("content") or "").strip()[:500],
                    "domain": _domain_of(url),
                }
            )
        return items

    if client is not None:
        return _run(client)
    with httpx.Client(timeout=HTTP_TIMEOUT_SEC, headers={"User-Agent": USER_AGENT}) as own:
        return _run(own)


def mediawiki_search(
    query: str,
    *,
    max_results: int = 5,
    client: httpx.Client | None = None,
) -> list[dict[str, str]]:
    """Query English Wikipedia MediaWiki search API (free, no key)."""
    params = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "srlimit": max(1, min(max_results, 10)),
        "format": "json",
    }

    def _run(http: httpx.Client) -> list[dict[str, str]]:
        resp = http.get(MEDIAWIKI_API_URL, params=params)
        resp.raise_for_status()
        data = resp.json()
        items: list[dict[str, str]] = []
        for raw in data.get("query", {}).get("search", []):
            title = str(raw.get("title") or "").strip()
            if not title:
                continue
            slug = title.replace(" ", "_")
            url = f"https://en.wikipedia.org/wiki/{slug}"
            items.append(
                {
                    "title": title,
                    "url": url,
                    "snippet": _strip_html_tags(str(raw.get("snippet") or ""))[:500],
                    "domain": "en.wikipedia.org",
                }
            )
        return items

    if client is not None:
        return _run(client)
    with httpx.Client(timeout=HTTP_TIMEOUT_SEC, headers={"User-Agent": USER_AGENT}) as own:
        return _run(own)


def fetch_mediawiki_article(
    url: str,
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch plain-text Wikipedia article via MediaWiki Extracts API with redirect resolution."""
    parsed = urlparse(url)
    title_slug = unquote(parsed.path.removeprefix("/wiki/")).strip()
    if not title_slug:
        return {
            "requested_url": url,
            "final_url": url,
            "status_code": 400,
            "title": "",
            "sections": [],
            "text": "",
            "error": "Empty Wikipedia article title in URL.",
        }

    params = {
        "action": "query",
        "prop": "extracts|info",
        "inprop": "url",
        "explaintext": "1",
        "redirects": "1",
        "titles": title_slug,
        "format": "json",
    }

    def _run(http: httpx.Client) -> dict[str, Any]:
        resp = http.get(MEDIAWIKI_API_URL, params=params)
        if resp.status_code != 200:
            return {
                "requested_url": url,
                "final_url": url,
                "status_code": resp.status_code,
                "title": "",
                "sections": [],
                "text": "",
                "error": f"MediaWiki API returned HTTP {resp.status_code}.",
            }
        data = resp.json()
        pages = data.get("query", {}).get("pages", {})
        if not pages:
            return {
                "requested_url": url,
                "final_url": url,
                "status_code": 404,
                "title": "",
                "sections": [],
                "text": "",
                "error": "No page returned by MediaWiki API.",
            }
        page = next(iter(pages.values()))
        if "missing" in page:
            return {
                "requested_url": url,
                "final_url": url,
                "status_code": 404,
                "title": str(page.get("title") or ""),
                "sections": [],
                "text": "",
                "error": f"Wikipedia page not found: {title_slug}",
            }

        title = str(page.get("title") or title_slug.replace("_", " ")).strip()
        final_url = str(
            page.get("canonicalurl")
            or page.get("fullurl")
            or f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"
        ).strip()
        extract = str(page.get("extract") or "").strip()
        sections = _parse_mediawiki_sections(extract)
        return {
            "requested_url": url,
            "final_url": final_url,
            "status_code": 200,
            "title": title,
            "sections": sections,
            "text": extract,
        }

    try:
        if client is not None:
            return _run(client)
        with httpx.Client(timeout=HTTP_TIMEOUT_SEC, headers={"User-Agent": USER_AGENT}) as own:
            return _run(own)
    except (httpx.HTTPError, ValueError) as exc:
        return {
            "requested_url": url,
            "final_url": url,
            "status_code": 503,
            "title": "",
            "sections": [],
            "text": "",
            "error": f"MediaWiki fetch failed: {exc}",
        }


def tavily_extract(
    url: str,
    *,
    api_key: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any] | None:
    """Fallback webpage text extraction via Tavily Extract API."""
    key = (api_key if api_key is not None else os.environ.get("TAVILY_API_KEY", "")).strip()
    if not key:
        return None

    payload = {"api_key": key, "urls": [url]}

    def _run(http: httpx.Client) -> dict[str, Any] | None:
        resp = http.post(TAVILY_EXTRACT_URL, json=payload)
        resp.raise_for_status()
        results = resp.json().get("results", [])
        if not results:
            return None
        first = results[0]
        raw_content = str(first.get("raw_content") or "").strip()
        if not raw_content:
            return None
        final_url = str(first.get("url") or url).strip()
        return {
            "requested_url": url,
            "final_url": final_url,
            "status_code": 200,
            "title": str(first.get("title") or final_url).strip(),
            "sections": [{"heading": "Extracted Content", "text": raw_content}],
            "text": raw_content,
        }

    try:
        if client is not None:
            return _run(client)
        with httpx.Client(timeout=HTTP_TIMEOUT_SEC, headers={"User-Agent": USER_AGENT}) as own:
            return _run(own)
    except (httpx.HTTPError, ValueError):
        return None


def fetch_generic_webpage(
    url: str,
    *,
    api_key: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch and extract readable text from any HTTP(S) webpage with Tavily fallback."""

    def _run(http: httpx.Client) -> dict[str, Any]:
        current_url = url
        resp: httpx.Response | None = None
        for _ in range(MAX_REDIRECTS + 1):
            resp = http.get(current_url, follow_redirects=False)
            if resp.status_code in {301, 302, 303, 307, 308}:
                location = resp.headers.get("location")
                if not location:
                    break
                next_url = urljoin(current_url, location)
                ssrf_err = _validate_redirect_target(next_url)
                if ssrf_err is not None:
                    return {
                        "requested_url": url,
                        "final_url": current_url,
                        "status_code": 403,
                        "title": "",
                        "sections": [],
                        "text": "",
                        "error": f"Redirect blocked by SSRF policy: {ssrf_err}",
                    }
                current_url = next_url
                continue
            break

        assert resp is not None
        final_url = str(resp.url)
        if resp.status_code in {301, 302, 303, 307, 308}:
            return {
                "requested_url": url,
                "final_url": final_url,
                "status_code": 508,
                "title": "",
                "sections": [],
                "text": "",
                "error": f"Too many redirects (>{MAX_REDIRECTS}) fetching {url}",
            }
        if resp.status_code >= 400:
            fallback = tavily_extract(url, api_key=api_key, client=http)
            if fallback is not None:
                return fallback
            return {
                "requested_url": url,
                "final_url": final_url,
                "status_code": resp.status_code,
                "title": "",
                "sections": [],
                "text": "",
                "error": f"HTTP {resp.status_code} fetching {url}",
            }

        raw_bytes = resp.content
        if len(raw_bytes) > MAX_RESPONSE_BYTES:
            return {
                "requested_url": url,
                "final_url": final_url,
                "status_code": 413,
                "title": "",
                "sections": [],
                "text": "",
                "error": f"Response exceeded {MAX_RESPONSE_BYTES} byte limit.",
            }

        title, sections, text = _extract_html_readable(resp.text, final_url)
        if len(text) < 80:
            fallback = tavily_extract(url, api_key=api_key, client=http)
            if fallback is not None:
                return fallback

        return {
            "requested_url": url,
            "final_url": final_url,
            "status_code": resp.status_code,
            "title": title,
            "sections": sections,
            "text": text,
        }

    try:
        if client is not None:
            return _run(client)
        with httpx.Client(timeout=HTTP_TIMEOUT_SEC, headers={"User-Agent": USER_AGENT}) as own:
            return _run(own)
    except (httpx.HTTPError, ValueError) as exc:
        fallback = tavily_extract(url, api_key=api_key, client=client)
        if fallback is not None:
            return fallback
        err_str = str(exc)
        if (
            "getaddrinfo failed" in err_str.lower()
            or "name or service not known" in err_str.lower()
        ):
            friendly_err = f"DNS resolution failed for host '{_domain_of(url)}'."
        else:
            friendly_err = f"HTTP fetch failed: {err_str}"
        return {
            "requested_url": url,
            "final_url": url,
            "status_code": 503,
            "title": "",
            "sections": [],
            "text": "",
            "error": friendly_err,
        }


def execute_web_search(
    query: str,
    *,
    include_domains: list[str] | None = None,
    max_results: int = 5,
    api_key: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Domain-agnostic web search backed by Tavily with MediaWiki fallback for Wikipedia."""
    cleaned_query = query.strip()
    if not cleaned_query:
        return {"query": "", "results": [], "source": "none", "error": "Empty search query."}

    tavily_error: str | None = None
    try:
        results = tavily_search(
            cleaned_query,
            include_domains=include_domains,
            max_results=max_results,
            api_key=api_key,
            client=client,
        )
        if results:
            return {"query": cleaned_query, "results": results, "source": "tavily"}
    except (httpx.HTTPError, ValueError) as exc:
        tavily_error = str(exc)

    # Free MediaWiki search fallback when searching English Wikipedia.
    wiki_scoped = not include_domains or any("wikipedia.org" in d.lower() for d in include_domains)
    if wiki_scoped:
        try:
            wiki_results = mediawiki_search(cleaned_query, max_results=max_results, client=client)
            if wiki_results:
                return {"query": cleaned_query, "results": wiki_results, "source": "mediawiki"}
        except (httpx.HTTPError, ValueError) as exc:
            if not tavily_error:
                tavily_error = str(exc)

    return {
        "query": cleaned_query,
        "results": [],
        "source": "none",
        "error": tavily_error or "No search results returned.",
    }


def execute_fetch_webpage(
    url: str,
    *,
    api_key: str | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Domain-agnostic webpage fetch: MediaWiki API for Wikipedia, HTTP+BS4/Tavily otherwise."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if host in {"en.wikipedia.org", "en.m.wikipedia.org"} and parsed.path.startswith("/wiki/"):
        return fetch_mediawiki_article(cleaned, client=client)
    return fetch_generic_webpage(cleaned, api_key=api_key, client=client)


@mcp.tool()
def web_search(
    query: str,
    include_domains: list[str] | None = None,
    max_results: int = 5,
) -> dict[str, Any]:
    """Search the web for relevant pages. Optionally restrict results to include_domains."""
    return execute_web_search(
        query,
        include_domains=include_domains,
        max_results=max_results,
    )


@mcp.tool()
def fetch_webpage(url: str) -> dict[str, Any]:
    """Fetch a webpage URL and extract its title, section structure, and readable plain text."""
    return execute_fetch_webpage(url)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
