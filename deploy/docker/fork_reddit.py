"""Fork-specific structured Reddit/Redlib extraction (not in upstream).

Exposes `RedditRequest` and `handle_reddit_request()` for `POST /reddit` and
MCP tool `reddit`. Fetches server-rendered Redlib HTML over pinned SSRF-safe
HTTP (no Chromium overhead) and parses threads, subreddit listings, search
results, and user profiles server-side into tight, context-bounded Markdown
or JSON while preserving scores, authors, OP/MOD badges, timestamps, flairs,
external links, and comment nesting.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
from typing import Any, Dict, List, Literal, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import aiohttp
from aiohttp.abc import AbstractResolver
from fastapi import HTTPException, status
from lxml import html as lhtml
from pydantic import BaseModel, Field, field_validator

import egress_broker
from egress_broker import EgressBlocked, check_redirect, resolve_and_pin

logger = logging.getLogger(__name__)

DEFAULT_REDLIB_BASE_URL = "https://redlib.cpxazn.duckdns.org"
_MAX_REDIRECTS = 5
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MiB safety cap
_HTTP_TIMEOUT_S = 25

_REDDIT_HOSTS = frozenset({
    "reddit.com",
    "www.reddit.com",
    "old.reddit.com",
    "new.reddit.com",
    "np.reddit.com",
    "m.reddit.com",
    "i.reddit.com",
    "redd.it",
})

_VALID_SORTS = frozenset({
    "hot",
    "new",
    "top",
    "rising",
    "controversial",
    "confidence",
    "best",
    "old",
    "qa",
    "relevance",
    "comments",
})

_VALID_TIME_FILTERS = frozenset({
    "hour",
    "day",
    "week",
    "month",
    "year",
    "all",
})


class RedditRequest(BaseModel):
    """Request body for the /reddit structured extraction endpoint."""

    url: str = Field(
        ...,
        description=(
            "Redlib URL, Reddit URL (reddit.com/old.reddit.com/redd.it — "
            "automatically rewritten to the configured Redlib mirror), or "
            "shorthand such as 'r/LocalLLaMA', 'r/LocalLLaMA/new', "
            "'r/LocalLLaMA/search?q=foo', or 'u/username'."
        ),
    )
    sort: Optional[str] = Field(
        default=None,
        description=(
            "Optional sort override (hot, new, top, rising, controversial, "
            "confidence, best, old, qa, relevance, comments)."
        ),
    )
    t: Optional[str] = Field(
        default=None,
        description="Optional time filter (hour, day, week, month, year, all).",
    )
    query: Optional[str] = Field(
        default=None,
        description=(
            "Optional keyword filter applied server-side. On threads, keeps "
            "matching comments plus their parent context; on listings/search, "
            "filters posts by title/flair/preview."
        ),
    )
    max_items: int = Field(
        default=50,
        ge=1,
        le=200,
        description="Maximum comments (threads) or posts/entries (listings/search/user).",
    )
    max_depth: int = Field(
        default=4,
        ge=0,
        le=10,
        description="Maximum comment reply depth (0 = top-level comments only).",
    )
    min_score: Optional[int] = Field(
        default=None,
        description="Optional minimum numeric score filter; lower-scored items are dropped.",
    )
    max_comment_chars: int = Field(
        default=1200,
        ge=100,
        le=10000,
        description="Maximum characters per individual comment body.",
    )
    max_body_chars: int = Field(
        default=6000,
        ge=200,
        le=30000,
        description="Maximum characters for the main post self-text body.",
    )
    max_total_chars: int = Field(
        default=16000,
        ge=1000,
        le=60000,
        description="Hard total output character budget to protect LLM context.",
    )
    format: Literal["markdown", "json"] = Field(
        default="markdown",
        description="Response format: 'markdown' (compact LLM-ready) or 'json' (structured).",
    )
    include_stickied: bool = Field(
        default=True,
        description="Whether to include stickied posts or stickied moderator comments.",
    )

    @field_validator("sort")
    @classmethod
    def _validate_sort(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        low = v.strip().lower()
        if not low:
            return None
        if low not in _VALID_SORTS:
            raise ValueError(
                f"Invalid sort {v!r}; expected one of: {', '.join(sorted(_VALID_SORTS))}"
            )
        return low

    @field_validator("t")
    @classmethod
    def _validate_time(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        low = v.strip().lower()
        if not low:
            return None
        if low not in _VALID_TIME_FILTERS:
            raise ValueError(
                f"Invalid time filter {v!r}; expected one of: {', '.join(sorted(_VALID_TIME_FILTERS))}"
            )
        return low


class _PinnedResolver(AbstractResolver):
    """aiohttp resolver pinned to the IP already validated by egress_broker."""

    def __init__(self, ip: str):
        self._ip = ip

    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [{
            "hostname": host,
            "host": self._ip,
            "port": port,
            "family": family,
            "proto": 0,
            "flags": 0,
        }]

    async def close(self):
        pass


def get_redlib_base_url() -> str:
    """Return configured Redlib mirror base URL (stripped of trailing slash)."""
    raw = os.environ.get("CRAWL4AI_REDLIB_BASE_URL", DEFAULT_REDLIB_BASE_URL).strip()
    return (raw or DEFAULT_REDLIB_BASE_URL).rstrip("/")


def normalize_redlib_url(
    raw_url: str,
    *,
    sort: Optional[str] = None,
    t: Optional[str] = None,
    redlib_base_url: Optional[str] = None,
) -> Tuple[str, str]:
    """Normalize a Reddit/Redlib URL or shorthand to `(fetch_url, canonical_reddit_url)`."""
    text = (raw_url or "").strip()
    if not text:
        raise ValueError("URL must not be empty")

    base = (redlib_base_url or get_redlib_base_url()).rstrip("/")
    base_parsed = urlparse(base)
    if base_parsed.scheme not in ("http", "https") or not base_parsed.netloc:
        raise ValueError("Configured Redlib base URL is invalid")

    # Handle shorthands like r/LocalLLaMA, /r/LocalLLaMA/new, u/spez, /search?q=...
    if re.match(r"^/?(r|u|user)/", text) or text.startswith("/search"):
        path_and_query = text if text.startswith("/") else "/" + text
        parsed = urlparse(urljoin(base + "/", path_and_query.lstrip("/")))
    elif "://" not in text:
        # Handle bare host like reddit.com/r/foo or redlib.example.com/r/foo
        parsed = urlparse("https://" + text)
    else:
        parsed = urlparse(text)

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("URL scheme must be http or https")

    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("URL must include a hostname")

    path = parsed.path or "/"
    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)

    # Rewrite official Reddit domains (and redd.it shortlinks) to Redlib mirror.
    if host in _REDDIT_HOSTS:
        if host == "redd.it":
            post_id = path.strip("/").split("/")[0]
            path = f"/comments/{post_id}" if post_id else "/"
        target_scheme = base_parsed.scheme
        target_netloc = base_parsed.netloc
    else:
        target_scheme = scheme
        target_netloc = parsed.netloc

    # Apply optional sort / time query parameters.
    if sort:
        # For subreddit root like /r/LocalLLaMA with listing sort, Redlib accepts ?sort= or /<sort>
        query_pairs = [(k, v) for k, v in query_pairs if k != "sort"]
        query_pairs.append(("sort", sort))
    if t:
        query_pairs = [(k, v) for k, v in query_pairs if k != "t"]
        query_pairs.append(("t", t))

    new_query = urlencode(query_pairs)
    fetch_url = urlunparse((target_scheme, target_netloc, path, "", new_query, ""))
    reddit_url = urlunparse(("https", "www.reddit.com", path, "", new_query, ""))
    return fetch_url, reddit_url


async def fetch_redlib_html(url: str, *, timeout_s: int = _HTTP_TIMEOUT_S) -> Tuple[str, str]:
    """Fetch HTML via egress_broker-pinned aiohttp, re-validating every redirect hop.

    Returns `(final_url, html_text)`.
    """
    current_url = url
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    ssl_opt = False if egress_broker.ALLOW_INSECURE_TLS else None

    for hop in range(_MAX_REDIRECTS + 1):
        pinned = resolve_and_pin(current_url) if hop == 0 else check_redirect(current_url)
        connector = aiohttp.TCPConnector(resolver=_PinnedResolver(pinned.ip))
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            async with session.get(
                current_url,
                headers=headers,
                allow_redirects=False,
                ssl=ssl_opt,
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location")
                    if not location:
                        raise HTTPException(
                            status_code=status.HTTP_502_BAD_GATEWAY,
                            detail="Upstream redirect missing Location header",
                        )
                    if hop >= _MAX_REDIRECTS:
                        raise HTTPException(
                            status_code=status.HTTP_502_BAD_GATEWAY,
                            detail="Too many redirects",
                        )
                    current_url = urljoin(current_url, location)
                    continue

                if resp.status >= 400:
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=f"Upstream returned HTTP {resp.status}",
                    )

                chunks: List[bytes] = []
                total = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > _MAX_RESPONSE_BYTES:
                        raise HTTPException(
                            status_code=status.HTTP_502_BAD_GATEWAY,
                            detail="Upstream response exceeded size limit",
                        )
                    chunks.append(chunk)

                charset = resp.charset or "utf-8"
                html_text = b"".join(chunks).decode(charset, errors="replace")
                return current_url, html_text

    raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Too many redirects")


# ───────────────────────── HTML -> compact Markdown ─────────────────────────

def _clean_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[: max(0, limit - 14)].rsplit(" ", 1)[0]
    if len(cut) < limit // 2:
        cut = text[: max(0, limit - 14)]
    return cut.rstrip() + " … [truncated]"


def _to_reddit_url(href: Optional[str]) -> Optional[str]:
    if not href:
        return None
    href = href.strip()
    if not href:
        return None
    if href.startswith("/"):
        return "https://www.reddit.com" + href
    return href


def _parse_int(text: Optional[str]) -> Optional[int]:
    if text is None:
        return None
    cleaned = text.strip().replace(",", "")
    m = re.search(r"-?\d+", cleaned)
    if not m:
        return None
    try:
        return int(m.group(0))
    except ValueError:
        return None


def _short_date(created_utc: str, created_rel: str) -> str:
    """Turn Redlib's title attribute ('Aug 06 2026, 21:19:25 UTC') into compact '2026-08-06'."""
    if created_utc:
        m = re.match(r"([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d{4})", created_utc.strip())
        if m:
            months = {
                "Jan": "01", "Feb": "02", "Mar": "03", "Apr": "04",
                "May": "05", "Jun": "06", "Jul": "07", "Aug": "08",
                "Sep": "09", "Oct": "10", "Nov": "11", "Dec": "12",
            }
            mm = months.get(m.group(1))
            if mm:
                return f"{m.group(3)}-{mm}-{int(m.group(2)):02d}"
    return created_rel or created_utc


def _node_to_markdown(el) -> str:
    """Convert a Redlib `.md` HTML subtree into clean, compact Markdown."""
    if el is None:
        return ""

    def render(node, in_pre: bool = False) -> str:
        tag = node.tag.lower() if isinstance(node.tag, str) else ""
        if tag in ("script", "style", "template", "noscript", "svg"):
            return ""

        if tag == "br":
            return "\n"
        if tag == "hr":
            return "\n---\n"

        if tag == "pre":
            code_text = node.text_content().strip("\n")
            return f"\n```\n{code_text}\n```\n"

        if tag == "code" and not in_pre:
            return f"`{node.text_content()}`"

        parts: List[str] = []
        if node.text:
            parts.append(node.text if in_pre else re.sub(r"\s+", " ", node.text))
        for child in node:
            parts.append(render(child, in_pre=in_pre or tag == "pre"))
            if child.tail:
                parts.append(child.tail if in_pre else re.sub(r"\s+", " ", child.tail))
        inner = "".join(parts)

        if tag in ("p", "div"):
            stripped = inner.strip()
            return f"{stripped}\n\n" if stripped else ""
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(tag[1])
            stripped = inner.strip()
            return f"{'#' * min(level + 1, 6)} {stripped}\n\n" if stripped else ""
        if tag in ("strong", "b"):
            stripped = inner.strip()
            return f"**{stripped}**" if stripped else ""
        if tag in ("em", "i"):
            stripped = inner.strip()
            return f"*{stripped}*" if stripped else ""
        if tag in ("del", "s"):
            stripped = inner.strip()
            return f"~~{stripped}~~" if stripped else ""
        if tag == "a":
            href = (node.get("href") or "").strip()
            label = inner.strip()
            if not href:
                return label
            resolved = _to_reddit_url(href) or href
            if not label or label == href or label == resolved:
                return resolved
            return f"[{label}]({resolved})"
        if tag == "blockquote":
            lines = [ln for ln in inner.strip().splitlines()]
            quoted = "\n".join(f"> {ln}" if ln.strip() else ">" for ln in lines)
            return f"{quoted}\n\n" if quoted else ""
        if tag == "li":
            stripped = inner.strip()
            return f"- {stripped}\n" if stripped else ""
        if tag in ("ul", "ol"):
            stripped = inner.strip()
            return f"{stripped}\n\n" if stripped else ""
        if tag == "tr":
            cells = [_clean_ws(c.text_content()) for c in node.xpath("./th|./td")]
            return "| " + " | ".join(cells) + " |\n" if cells else ""
        if tag == "table":
            rows = [render(tr) for tr in node.xpath(".//tr")]
            return "".join(rows) + "\n" if rows else ""
        return inner

    raw = render(el)
    # Collapse 3+ blank lines and strip trailing spaces per line.
    lines = [ln.rstrip() for ln in raw.splitlines()]
    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return collapsed


def _extract_title_and_flair(heading_el) -> Tuple[str, Optional[str], Optional[str]]:
    """Extract `(clean_title, flair, link_href)` from a Redlib `h1/h2.post_title`."""
    if heading_el is None:
        return "", None, None
    flair: Optional[str] = None
    link_href: Optional[str] = None

    flair_els = heading_el.xpath('.//a[contains(@class,"post_flair")] | .//span[contains(@class,"post_flair")]')
    if flair_els:
        flair = _clean_ws(flair_els[0].text_content()) or None

    # Find primary title link (non-flair <a>) on listing cards
    for a in heading_el.xpath(".//a"):
        cls = a.get("class") or ""
        if "post_flair" in cls:
            continue
        link_href = a.get("href")
        title_text = _clean_ws(a.text_content())
        if title_text:
            return title_text, flair, link_href

    # Thread h1.post_title has title as direct text after the flair anchor
    pieces: List[str] = []
    if heading_el.text:
        pieces.append(heading_el.text)
    for child in heading_el:
        cls = child.get("class") or ""
        if "post_flair" not in cls:
            pieces.append(child.text_content())
        if child.tail:
            pieces.append(child.tail)
    return _clean_ws(" ".join(pieces)), flair, link_href


def _extract_created(container) -> Tuple[str, str]:
    el = container.xpath(
        './/*[contains(concat(" ", normalize-space(@class), " "), " created ")]'
    )
    if not el:
        return "", ""
    return (el[0].get("title") or "").strip(), _clean_ws(el[0].text_content())


def _extract_next_url(doc, fetched_url: str) -> Optional[str]:
    links = doc.xpath('//a[contains(@href,"after=")]')
    for a in links:
        href = (a.get("href") or "").strip()
        if href:
            return urljoin(fetched_url, href)
    return None


# ───────────────────────── Redlib Page Parsers ──────────────────────────────

def _detect_page_type(doc, url: str) -> str:
    path = urlparse(url).path.lower()
    if "/comments/" in path or doc.xpath('//div[contains(@class,"post") and contains(@class,"highlighted")]') or doc.xpath('//div[contains(@class,"thread")]'):
        return "thread"
    if path.startswith(("/u/", "/user/")) or doc.xpath('//div[contains(@class,"user-comment")]'):
        return "user"
    if "/search" in path:
        return "search"
    return "listing"


def _parse_thread(doc, fetched_url: str, reddit_url: str, req: RedditRequest) -> Dict[str, Any]:
    post_els = doc.xpath('//div[contains(@class,"post") and contains(@class,"highlighted")]')
    if not post_els:
        post_els = doc.xpath('//div[@class="post" or starts-with(@class,"post ")]')
    post_el = post_els[0] if post_els else None

    post_data: Dict[str, Any] = {
        "id": None,
        "subreddit": "",
        "title": "",
        "flair": None,
        "author": "",
        "score": None,
        "created_utc": "",
        "created_rel": "",
        "reddit_url": reddit_url,
        "external_url": None,
        "body": "",
    }

    if post_el is not None:
        post_data["id"] = post_el.get("id")
        sub_el = post_el.xpath('.//a[contains(@class,"post_subreddit")]')
        if sub_el:
            post_data["subreddit"] = _clean_ws(sub_el[0].text_content())
        auth_el = post_el.xpath('.//*[contains(@class,"post_author")]')
        if auth_el:
            post_data["author"] = _clean_ws(auth_el[0].text_content())
        created_utc, created_rel = _extract_created(post_el)
        post_data["created_utc"] = created_utc
        post_data["created_rel"] = created_rel

        h1 = post_el.xpath('.//h1[contains(@class,"post_title")]')
        title, flair, _ = _extract_title_and_flair(h1[0] if h1 else None)
        post_data["title"] = title
        post_data["flair"] = flair

        score_el = post_el.xpath('.//*[contains(@class,"post_score")]')
        if score_el:
            post_data["score"] = _parse_int(score_el[0].get("title") or score_el[0].text_content())

        ext_el = post_el.xpath('.//a[@id="post_url" or contains(@class,"post_url") or contains(@class,"post_thumbnail")]')
        if ext_el:
            href = (ext_el[0].get("href") or "").strip()
            if href and not href.startswith("/r/"):
                post_data["external_url"] = href
        else:
            # Redlib sometimes renders link-post URL as an unclassed external <a> directly under post_el
            for a in post_el.xpath("./a[@href] | ./div[contains(@class,'post_media')]/a[@href]"):
                href = (a.get("href") or "").strip()
                if href.startswith(("http://", "https://")) and "reddit.com" not in href:
                    post_data["external_url"] = href
                    break

        body_md_el = post_el.xpath('.//div[contains(@class,"post_body")]//div[contains(@class,"md")]')
        if body_md_el:
            body_text = _node_to_markdown(body_md_el[0])
            post_data["body"] = _truncate(body_text, req.max_body_chars)

    # Walk comment trees recursively preserving exact depth & parent_id
    all_comments: List[Dict[str, Any]] = []

    def walk_comment(c_el, depth: int, parent_id: Optional[str]) -> None:
        cid = c_el.get("data-comment-id") or c_el.get("id") or ""
        score_els = c_el.xpath('./div[contains(@class,"comment_left")]//*[contains(@class,"comment_score")]')
        score = _parse_int(score_els[0].get("title") or score_els[0].text_content()) if score_els else None

        summary = c_el.xpath('./details[contains(@class,"comment_right")]/summary')
        author = "[deleted]"
        is_op = False
        is_mod = False
        is_admin = False
        stickied = "stickied" in (c_el.get("class") or "").split()
        created_utc = ""
        created_rel = ""
        permalink = None

        if summary:
            s0 = summary[0]
            a_els = s0.xpath('.//*[contains(@class,"comment_author")]')
            if a_els:
                author = _clean_ws(a_els[0].text_content()) or "[deleted]"
                acls = (a_els[0].get("class") or "").split()
                is_op = "op" in acls
                is_mod = "moderator" in acls
                is_admin = "admin" in acls
            c_links = s0.xpath('.//a[contains(@class,"created")]')
            if c_links:
                created_utc = (c_links[0].get("title") or "").strip()
                created_rel = _clean_ws(c_links[0].text_content())
                permalink = c_links[0].get("href")
            if s0.xpath('.//*[contains(@class,"stickied")]'):
                stickied = True

        body_els = c_el.xpath('./details[contains(@class,"comment_right")]/div[contains(@class,"comment_body")]//div[contains(@class,"md")]')
        if not body_els:
            body_els = c_el.xpath('./details[contains(@class,"comment_right")]/div[contains(@class,"comment_body")]')
        body_raw = _node_to_markdown(body_els[0]) if body_els else ""
        body = _truncate(body_raw, req.max_comment_chars)

        all_comments.append({
            "id": cid,
            "parent_id": parent_id,
            "depth": depth,
            "author": author,
            "is_op": is_op,
            "is_mod": is_mod,
            "is_admin": is_admin,
            "stickied": stickied,
            "score": score,
            "created_utc": created_utc,
            "created_rel": created_rel,
            "reddit_url": _to_reddit_url(permalink),
            "body": body,
        })

        # Direct nested replies inside <blockquote class="replies">
        for child_c in c_el.xpath('./details[contains(@class,"comment_right")]/blockquote[contains(@class,"replies")]/div[contains(@class,"comment")]'):
            walk_comment(child_c, depth + 1, cid)

    for th in doc.xpath('//div[contains(@class,"thread")]'):
        for top_c in th.xpath('./div[contains(@class,"comment")]'):
            walk_comment(top_c, 0, None)

    total_parsed = len(all_comments)

    # Filter comments server-side
    q_tokens = [tok.lower() for tok in re.findall(r"\w+", req.query or "") if len(tok) >= 2]
    by_id = {c["id"]: c for c in all_comments if c["id"]}

    def passes_base(c: Dict[str, Any]) -> bool:
        if c["depth"] > req.max_depth:
            return False
        if not req.include_stickied and c["stickied"]:
            return False
        if req.min_score is not None and c["score"] is not None and c["score"] < req.min_score:
            return False
        if not c["body"] and c["author"] == "[deleted]":
            return False
        return True

    if q_tokens:
        matched_ids = set()
        for c in all_comments:
            if not passes_base(c):
                continue
            hay = f"{c['author']} {c['body']}".lower()
            if any(tok in hay for tok in q_tokens):
                matched_ids.add(c["id"])
                # Preserve direct ancestor chain for context
                pid = c["parent_id"]
                while pid and pid in by_id and pid not in matched_ids:
                    matched_ids.add(pid)
                    pid = by_id[pid]["parent_id"]
        filtered = [c for c in all_comments if c["id"] in matched_ids and c["depth"] <= req.max_depth]
    else:
        filtered = [c for c in all_comments if passes_base(c)]

    kept = filtered[: req.max_items]
    omitted = max(0, len(filtered) - len(kept))

    return {
        "page_type": "thread",
        "post": post_data,
        "comments": kept,
        "total_parsed": total_parsed,
        "total_matching": len(filtered),
        "omitted": omitted,
        "next_url": None,
    }


def _parse_post_card(card) -> Dict[str, Any]:
    cid = card.get("id")
    cls_tokens = (card.get("class") or "").split()
    stickied = "stickied" in cls_tokens

    sub_el = card.xpath('.//a[contains(@class,"post_subreddit")]')
    subreddit = _clean_ws(sub_el[0].text_content()) if sub_el else ""

    auth_el = card.xpath('.//*[contains(@class,"post_author")]')
    author = _clean_ws(auth_el[0].text_content()) if auth_el else ""

    created_utc, created_rel = _extract_created(card)

    h2 = card.xpath('.//h2[contains(@class,"post_title")]')
    title, flair, title_href = _extract_title_and_flair(h2[0] if h2 else None)

    score_el = card.xpath('.//*[contains(@class,"post_score")]')
    score = _parse_int(score_el[0].get("title") or score_el[0].text_content()) if score_el else None

    comm_el = card.xpath('.//a[contains(@class,"post_comments")]')
    num_comments = _parse_int(comm_el[0].text_content()) if comm_el else None
    permalink = comm_el[0].get("href") if comm_el else title_href

    ext_url = None
    thumb_el = card.xpath('.//a[contains(@class,"post_thumbnail")]')
    if thumb_el:
        href = (thumb_el[0].get("href") or "").strip()
        if href.startswith(("http://", "https://")):
            ext_url = href
    if not ext_url and title_href and title_href.startswith(("http://", "https://")) and "reddit.com" not in title_href:
        ext_url = title_href

    preview_el = card.xpath('.//div[contains(@class,"post_body")]')
    preview = _truncate(_node_to_markdown(preview_el[0]), 400) if preview_el else ""

    return {
        "kind": "post",
        "id": cid,
        "subreddit": subreddit,
        "title": title,
        "flair": flair,
        "author": author,
        "score": score,
        "num_comments": num_comments,
        "created_utc": created_utc,
        "created_rel": created_rel,
        "stickied": stickied,
        "reddit_url": _to_reddit_url(permalink),
        "external_url": ext_url,
        "preview": preview,
    }


def _parse_listing(doc, fetched_url: str, page_type: str, req: RedditRequest) -> Dict[str, Any]:
    cards = doc.xpath('//div[@class="post" or starts-with(@class,"post ")]')
    items = [_parse_post_card(c) for c in cards]
    total_parsed = len(items)

    q_tokens = [tok.lower() for tok in re.findall(r"\w+", req.query or "") if len(tok) >= 2]
    filtered = []
    for item in items:
        if not req.include_stickied and item["stickied"]:
            continue
        if req.min_score is not None and item["score"] is not None and item["score"] < req.min_score:
            continue
        if q_tokens:
            hay = f"{item['title']} {item['flair'] or ''} {item['preview']}".lower()
            if not any(tok in hay for tok in q_tokens):
                continue
        filtered.append(item)

    kept = filtered[: req.max_items]
    return {
        "page_type": page_type,
        "title": _clean_ws(doc.xpath("string(//title)")),
        "posts": kept,
        "total_parsed": total_parsed,
        "total_matching": len(filtered),
        "omitted": max(0, len(filtered) - len(kept)),
        "next_url": _extract_next_url(doc, fetched_url),
    }


def _parse_user(doc, fetched_url: str, req: RedditRequest) -> Dict[str, Any]:
    entries: List[Dict[str, Any]] = []
    for el in doc.xpath('//div[@class="post" or starts-with(@class,"post ") or contains(@class,"user-comment")]'):
        cls = (el.get("class") or "").split()
        if "user-comment" in cls:
            sub_el = el.xpath('.//a[contains(@class,"comment_subreddit")]')
            link_el = el.xpath('.//a[contains(@class,"comment_link")]')
            score_el = el.xpath('.//*[contains(@class,"comment_score")]')
            body_el = el.xpath('.//div[contains(@class,"md")]') or el.xpath('.//*[contains(@class,"comment_body")]')
            created_utc, created_rel = _extract_created(el)
            entries.append({
                "kind": "comment",
                "id": el.get("data-comment-id") or el.get("id"),
                "subreddit": _clean_ws(sub_el[0].text_content()) if sub_el else "",
                "title": _clean_ws(link_el[0].text_content()) if link_el else "",
                "score": _parse_int(score_el[0].get("title") or score_el[0].text_content()) if score_el else None,
                "created_utc": created_utc,
                "created_rel": created_rel,
                "reddit_url": _to_reddit_url(link_el[0].get("href")) if link_el else None,
                "body": _truncate(_node_to_markdown(body_el[0]), req.max_comment_chars) if body_el else "",
                "stickied": False,
            })
        else:
            entries.append(_parse_post_card(el))

    total_parsed = len(entries)
    q_tokens = [tok.lower() for tok in re.findall(r"\w+", req.query or "") if len(tok) >= 2]
    filtered = []
    for e in entries:
        if req.min_score is not None and e["score"] is not None and e["score"] < req.min_score:
            continue
        if q_tokens:
            hay = f"{e.get('title','')} {e.get('preview','')} {e.get('body','')}".lower()
            if not any(tok in hay for tok in q_tokens):
                continue
        filtered.append(e)

    kept = filtered[: req.max_items]
    return {
        "page_type": "user",
        "title": _clean_ws(doc.xpath("string(//title)")),
        "entries": kept,
        "total_parsed": total_parsed,
        "total_matching": len(filtered),
        "omitted": max(0, len(filtered) - len(kept)),
        "next_url": _extract_next_url(doc, fetched_url),
    }


def parse_redlib_html(
    html_text: str,
    fetched_url: str,
    reddit_url: str,
    req: RedditRequest,
) -> Dict[str, Any]:
    """Parse Redlib HTML into structured thread/listing/search/user payload."""
    doc = lhtml.fromstring(html_text)
    page_type = _detect_page_type(doc, fetched_url)
    if page_type == "thread":
        return _parse_thread(doc, fetched_url, reddit_url, req)
    if page_type == "user":
        return _parse_user(doc, fetched_url, req)
    return _parse_listing(doc, fetched_url, page_type, req)


# ───────────────────────── Compact Markdown Formatter ───────────────────────

def format_reddit_markdown(parsed: Dict[str, Any], req: RedditRequest) -> Tuple[str, bool, int]:
    """Format parsed Reddit data into ultra-compact, budget-capped Markdown.

    Returns `(markdown, budget_truncated, returned_count)`.
    """
    budget = req.max_total_chars
    ptype = parsed["page_type"]
    lines: List[str] = []
    truncated = False
    returned = 0

    if ptype == "thread":
        post = parsed["post"]
        lines.append(f"# {post['title'] or '(untitled post)'}")
        meta_parts = []
        if post["subreddit"]:
            meta_parts.append(post["subreddit"])
        if post["author"]:
            meta_parts.append(post["author"])
        if post["score"] is not None:
            meta_parts.append(f"{post['score']} pts")
        meta_parts.append(f"{parsed['total_parsed']} rendered comments")
        dt = _short_date(post["created_utc"], post["created_rel"])
        if dt:
            meta_parts.append(dt)
        if post["flair"]:
            meta_parts.append(f"Flair: {post['flair']}")
        lines.append(" | ".join(meta_parts))
        lines.append(f"URL: {post['reddit_url']}")
        if post["external_url"]:
            lines.append(f"Link: {post['external_url']}")
        if post["body"]:
            lines.append("")
            lines.append(post["body"])

        header_text = "\n".join(lines)
        if len(header_text) >= budget:
            return _truncate(header_text, budget), True, 0

        comments = parsed["comments"]
        lines.append("")
        lines.append(
            f"## Comments ({len(comments)} selected of {parsed['total_parsed']} rendered, max_depth={req.max_depth})"
        )
        used = len("\n".join(lines))

        for c in comments:
            indent = "  " * c["depth"]
            score_str = f"{c['score']} pts" if c["score"] is not None else "? pts"
            badges = []
            if c["is_op"]:
                badges.append("OP")
            if c["is_mod"]:
                badges.append("MOD")
            if c["is_admin"]:
                badges.append("ADMIN")
            if c["stickied"]:
                badges.append("PINNED")
            badge_str = f" [{'/'.join(badges)}]" if badges else ""
            dt_str = _short_date(c["created_utc"], c["created_rel"])
            dt_part = f" ({dt_str})" if dt_str else ""

            body_lines = c["body"].splitlines() if c["body"] else [""]
            first_body = body_lines[0] if body_lines else ""
            entry_lines = [f"{indent}- [{score_str}] {c['author']}{badge_str}{dt_part}: {first_body}"]
            for extra in body_lines[1:]:
                entry_lines.append(f"{indent}  {extra}" if extra else "")
            entry_block = "\n".join(entry_lines)

            if used + len(entry_block) + 80 > budget:
                truncated = True
                break
            lines.append(entry_block)
            used += len(entry_block) + 1
            returned += 1

        omitted_total = parsed["total_matching"] - returned
        if truncated or omitted_total > 0:
            lines.append(
                f"\n_[{omitted_total} additional matching comments omitted; "
                f"adjust max_items / min_score / max_total_chars if needed]_"
            )
        return "\n".join(lines), truncated, returned

    if ptype in ("listing", "search"):
        heading = parsed.get("title") or ("Reddit Search" if ptype == "search" else "Reddit Listing")
        lines.append(f"# {heading}")
        lines.append(f"Showing up to {len(parsed['posts'])} of {parsed['total_parsed']} posts")
        lines.append("")
        used = len("\n".join(lines))

        for i, p in enumerate(parsed["posts"], 1):
            score_str = f"{p['score']} pts" if p["score"] is not None else "? pts"
            comm_str = f"{p['num_comments']} comments" if p["num_comments"] is not None else "? comments"
            dt_str = _short_date(p["created_utc"], p["created_rel"])
            flair_str = f" [{p['flair']}]" if p["flair"] else ""
            pin_str = " [PINNED]" if p["stickied"] else ""
            block_lines = [
                f"{i}. **{p['title']}**{flair_str}{pin_str}",
                f"   {p['subreddit']} | {p['author']} | {score_str} | {comm_str} | {dt_str}",
                f"   URL: {p['reddit_url']}",
            ]
            if p["external_url"]:
                block_lines.append(f"   Link: {p['external_url']}")
            if p["preview"]:
                block_lines.append(f"   > {p['preview'].splitlines()[0]}")
            block = "\n".join(block_lines)
            if used + len(block) + 80 > budget:
                truncated = True
                break
            lines.append(block)
            used += len(block) + 1
            returned += 1

        if parsed.get("next_url"):
            lines.append(f"\nNext page: {parsed['next_url']}")
        return "\n".join(lines), truncated, returned

    # User profile
    lines.append(f"# {parsed.get('title') or 'Reddit User'}")
    lines.append("")
    used = len("\n".join(lines))
    for i, e in enumerate(parsed["entries"], 1):
        score_str = f"{e['score']} pts" if e["score"] is not None else "? pts"
        dt_str = _short_date(e["created_utc"], e["created_rel"])
        if e["kind"] == "comment":
            snippet = (e.get("body") or "").replace("\n", " ")[:300]
            block = (
                f"{i}. [comment] {e['subreddit']} | {score_str} | {dt_str} — {e['title']}\n"
                f"   URL: {e['reddit_url']}\n"
                f"   > {snippet}"
            )
        else:
            block = (
                f"{i}. [post] **{e['title']}** ({e['subreddit']} | {score_str} | {dt_str})\n"
                f"   URL: {e['reddit_url']}"
            )
        if used + len(block) + 80 > budget:
            truncated = True
            break
        lines.append(block)
        used += len(block) + 1
        returned += 1

    if parsed.get("next_url"):
        lines.append(f"\nNext page: {parsed['next_url']}")
    return "\n".join(lines), truncated, returned


def _compact_json_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """Omit default False, None, and empty-string fields for leaner JSON output.

    Preserves integer zeroes (e.g. ``depth=0``, ``score=0``, ``num_comments=0``)
    by checking identity against ``False`` rather than falsiness.
    """
    return {
        k: v
        for k, v in item.items()
        if v is not None and v is not False and v != ""
    }


async def handle_reddit_request(req: RedditRequest) -> Dict[str, Any]:
    """Execute a structured Reddit/Redlib extraction request."""
    try:
        fetch_url, reddit_url = normalize_redlib_url(req.url, sort=req.sort, t=req.t)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    try:
        final_url, html_text = await fetch_redlib_html(fetch_url)
    except EgressBlocked as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=e.reason)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Reddit fetch error for %s: %s", fetch_url, e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to fetch Redlib page: {e}",
        )

    parsed = parse_redlib_html(html_text, final_url, reddit_url, req)

    if req.format == "markdown":
        md, budget_truncated, returned = format_reddit_markdown(parsed, req)
        return {
            "success": True,
            "page_type": parsed["page_type"],
            "url": final_url,
            "reddit_url": reddit_url,
            "next_url": parsed.get("next_url"),
            "stats": {
                "total_parsed": parsed["total_parsed"],
                "total_matching": parsed["total_matching"],
                "returned": returned,
                "omitted": max(0, parsed["total_matching"] - returned),
                "truncated": budget_truncated or parsed["omitted"] > 0,
                "chars": len(md),
            },
            "markdown": md,
        }

    # Structured JSON mode: omit default False/None/empty item fields and
    # enforce max_total_chars budget against actual compact JSON length.
    result: Dict[str, Any] = {
        "success": True,
        "page_type": parsed["page_type"],
        "url": final_url,
        "reddit_url": reddit_url,
        "next_url": parsed.get("next_url"),
    }
    if parsed["page_type"] == "thread":
        result["post"] = _compact_json_item(parsed["post"])
        items_key = "comments"
        items = parsed["comments"]
    elif parsed["page_type"] == "user":
        result["title"] = parsed.get("title")
        items_key = "entries"
        items = parsed["entries"]
    else:
        result["title"] = parsed.get("title")
        items_key = "posts"
        items = parsed["posts"]

    kept_items: List[Dict[str, Any]] = []
    used_chars = len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) + 128
    budget_truncated = False
    for it in items:
        compact_it = _compact_json_item(it)
        est = len(json.dumps(compact_it, ensure_ascii=False, separators=(",", ":"))) + 1
        if kept_items and used_chars + est > req.max_total_chars:
            budget_truncated = True
            break
        kept_items.append(compact_it)
        used_chars += est

    result[items_key] = kept_items
    result["stats"] = {
        "total_parsed": parsed["total_parsed"],
        "total_matching": parsed["total_matching"],
        "returned": len(kept_items),
        "omitted": max(0, parsed["total_matching"] - len(kept_items)),
        "truncated": budget_truncated or parsed["omitted"] > 0,
    }
    return result
