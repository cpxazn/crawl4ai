"""Behavioural, parser, and security tests for the fork's Reddit/Redlib
extraction (`/reddit`, MCP tool `reddit`) and `<template>` / `/md` cleanup.

Coverage:
  * URL normalization: reddit.com, old.reddit.com, redd.it, shorthand
    `r/sub`, `u/user`, custom Redlib URL, `sort`/`t` validation;
  * Redlib HTML parsing for threads (post metadata, flair separation,
    external link posts, nested comments with depth, OP/MOD badges,
    negative/missing scores, server-side `min_score`, `max_depth`,
    `max_items`, `query` with ancestor preservation, char budgets);
  * Redlib listing, search, and user profile parsing + pagination `next_url`;
  * Markdown & JSON formatting with hard `max_total_chars` cap;
  * FastAPI `/reddit` endpoint: auth-gate (401 unauthenticated), SSRF block
    (400 on internal/metadata IPs), MCP tool exposure (`/mcp/schema`);
  * Core `<template>` stripping in `LXMLWebScrapingStrategy` (prevents 100KB
    Next.js/Mintlify JSON manifest leaks);
  * Optional `excluded_tags` and `max_chars` on `/md`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

DOCKER_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(DOCKER_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fork_reddit import (  # noqa: E402
    RedditRequest,
    format_reddit_markdown,
    handle_reddit_request,
    normalize_redlib_url,
    parse_redlib_html,
)


SAMPLE_THREAD_HTML = """
<!doctype html>
<html>
<head><title>Sample Thread - r/hermesagent</title></head>
<body>
  <div class="post highlighted" id="1vhh2p9">
    <p class="post_header">
      <a class="post_subreddit" href="/r/hermesagent">r/hermesagent</a>
      <span class="dot">•</span>
      <a class="post_author" href="/user/alice">u/alice</a>
      <span class="dot">•</span>
      <span class="created" title="Aug 06 2026, 21:19:25 UTC">Aug 06 '26</span>
    </p>
    <h1 class="post_title">
      <a href="/r/hermesagent/search?q=flair" class="post_flair"><span>Showcase</span></a>
      Swapped self-hosted Firecrawl for a leaner scraper
    </h1>
    <div class="post_score" title="46">46 <span class="label">Upvotes</span></div>
    <a id="post_url" href="https://github.com/example/scraper">https://github.com/example/scraper</a>
    <div class="post_body">
      <div class="md">
        <p>Built a <strong>fast</strong> scraper with <code>lxml</code>.</p>
        <pre><code>print("hello")</code></pre>
      </div>
    </div>
  </div>
  <div id="comments">
    <div class="thread">
      <div id="c1" class="comment" data-comment-id="c1">
        <div class="comment_left">
          <p class="comment_score" title="12">12</p>
        </div>
        <details class="comment_right" open>
          <summary class="comment_data">
            <a class="comment_author" href="/user/bob">u/bob</a>
            <a class="created" href="/r/hermesagent/comments/1vhh2p9/slug/c1/" title="Aug 06 2026, 22:00:00 UTC">Aug 06 '26</a>
          </summary>
          <div class="comment_body"><div class="md"><p>Does it bypass Cloudflare?</p></div></div>
          <blockquote class="replies">
            <div id="c1_1" class="comment" data-comment-id="c1_1">
              <div class="comment_left">
                <p class="comment_score" title="8">8</p>
              </div>
              <details class="comment_right" open>
                <summary class="comment_data">
                  <a class="comment_author op" href="/user/alice">u/alice</a>
                  <a class="created" href="/r/hermesagent/comments/1vhh2p9/slug/c1_1/" title="Aug 06 2026, 22:10:00 UTC">Aug 06 '26</a>
                </summary>
                <div class="comment_body"><div class="md"><p>Only light JS challenges; use Firecrawl Cloud for Turnstile.</p></div></div>
                <blockquote class="replies">
                  <div id="c1_1_1" class="comment" data-comment-id="c1_1_1">
                    <div class="comment_left">
                      <p class="comment_score" title="-3">-3</p>
                    </div>
                    <details class="comment_right" open>
                      <summary class="comment_data">
                        <a class="comment_author" href="/user/troll">u/troll</a>
                        <a class="created" href="/r/hermesagent/comments/1vhh2p9/slug/c1_1_1/" title="Aug 06 2026, 22:15:00 UTC">Aug 06 '26</a>
                      </summary>
                      <div class="comment_body"><div class="md"><p>Low-signal deeply nested comment.</p></div></div>
                    </details>
                  </div>
                </blockquote>
              </details>
            </div>
          </blockquote>
        </details>
      </div>
    </div>
    <div class="thread">
      <div id="c2" class="comment stickied" data-comment-id="c2">
        <div class="comment_left">
          <p class="comment_score" title="1">1</p>
        </div>
        <details class="comment_right" open>
          <summary class="comment_data">
            <a class="comment_author moderator" href="/user/AutoModerator">u/AutoModerator</a>
            <a class="created" href="/r/hermesagent/comments/1vhh2p9/slug/c2/" title="Aug 06 2026, 21:20:00 UTC">Aug 06 '26</a>
          </summary>
          <div class="comment_body"><div class="md"><p>Remember the subreddit rules.</p></div></div>
        </details>
      </div>
    </div>
  </div>
</body>
</html>
"""


SAMPLE_LISTING_HTML = """
<!doctype html>
<html>
<head><title>LocalLLaMA</title></head>
<body>
  <div class="post stickied" id="p_pin">
    <p class="post_header">
      <a class="post_subreddit" href="/r/LocalLLaMA">r/LocalLLaMA</a>
      <a class="post_author" href="/u/mod1">u/mod1</a>
      <span class="created" title="Sep 07 2026, 20:38:54 UTC">Sep 07 '26</span>
    </p>
    <h2 class="post_title">
      <a href="/r/LocalLLaMA/comments/p_pin/megathread/">Megathread</a>
    </h2>
    <div class="post_score" title="100">100 Upvotes</div>
    <a class="post_comments" href="/r/LocalLLaMA/comments/p_pin/megathread/">109 comments</a>
  </div>
  <div class="post" id="p_two">
    <p class="post_header">
      <a class="post_subreddit" href="/r/LocalLLaMA">r/LocalLLaMA</a>
      <a class="post_author" href="/u/dev2">u/dev2</a>
      <span class="created" title="Dec 12 2026, 10:00:00 UTC">2h ago</span>
    </p>
    <h2 class="post_title">
      <a class="post_flair" href="/r/LocalLLaMA/search?q=flair"><span>News</span></a>
      <a href="/r/LocalLLaMA/comments/p_two/qwen4_benchmarks/">Qwen4 local benchmarks</a>
    </h2>
    <div class="post_score" title="250">250 Upvotes</div>
    <a class="post_thumbnail" href="https://example.org/qwen4">thumb</a>
    <div class="post_body post_preview"><p>Tested on a V100 32GB.</p></div>
    <a class="post_comments" href="/r/LocalLLaMA/comments/p_two/qwen4_benchmarks/">67 comments</a>
  </div>
  <footer>
    <a href="?sort=hot&amp;after=t3_p_two">NEXT</a>
  </footer>
</body>
</html>
"""


SAMPLE_USER_HTML = """
<!doctype html>
<html>
<head><title>alice (u/alice) - Redlib</title></head>
<body>
  <main>
    <div class="comment user-comment" data-comment-id="uc1">
      <div class="comment_left"><p class="comment_score" title="15">15</p></div>
      <details class="comment_right" open>
        <summary class="comment_data">
          <a class="comment_subreddit" href="/r/hermesagent">r/hermesagent</a>
          <a class="comment_link" href="/r/hermesagent/comments/1vhh2p9/slug/uc1/">Sample Thread</a>
          <span class="created" title="Dec 10 2026, 12:00:00 UTC">2d ago</span>
        </summary>
        <p class="comment_body">Great benchmarks!</p>
      </details>
    </div>
    <div class="post" id="up1">
      <p class="post_header">
        <a class="post_subreddit" href="/r/hermesagent">r/hermesagent</a>
        <a class="post_author" href="/u/alice">u/alice</a>
        <span class="created" title="Dec 09 2026, 12:00:00 UTC">3d ago</span>
      </p>
      <h2 class="post_title">
        <a href="/r/hermesagent/comments/up1/my_post/">My Post</a>
      </h2>
      <div class="post_score" title="42">42 Upvotes</div>
      <a class="post_comments" href="/r/hermesagent/comments/up1/my_post/">9 comments</a>
    </div>
  </main>
</body>
</html>
"""


def _auth_headers():
    from auth import create_access_token

    return {"Authorization": f"Bearer {create_access_token({'sub': 'test@example.com'})}"}


# ───────────────────────── URL Normalization ─────────────────────────

def test_normalize_reddit_urls_and_shorthands():
    base = "https://redlib.example.test"

    f, r = normalize_redlib_url("https://www.reddit.com/r/LocalLLaMA/comments/abc/slug/", redlib_base_url=base)
    assert f == "https://redlib.example.test/r/LocalLLaMA/comments/abc/slug/"
    assert r == "https://www.reddit.com/r/LocalLLaMA/comments/abc/slug/"

    f2, r2 = normalize_redlib_url("https://old.reddit.com/r/anime/top", sort="top", t="week", redlib_base_url=base)
    assert f2 == "https://redlib.example.test/r/anime/top?sort=top&t=week"
    assert r2 == "https://www.reddit.com/r/anime/top?sort=top&t=week"

    f3, r3 = normalize_redlib_url("https://redd.it/1vhh2p9", redlib_base_url=base)
    assert f3 == "https://redlib.example.test/comments/1vhh2p9"
    assert r3 == "https://www.reddit.com/comments/1vhh2p9"

    f4, _ = normalize_redlib_url("r/LocalLLaMA/new", redlib_base_url=base)
    assert f4 == "https://redlib.example.test/r/LocalLLaMA/new"

    f5, _ = normalize_redlib_url("u/spez", redlib_base_url=base)
    assert f5 == "https://redlib.example.test/u/spez"

    # Custom Redlib host stays intact
    f6, r6 = normalize_redlib_url("https://custom.redlib.org/r/selfhosted/hot", redlib_base_url=base)
    assert f6 == "https://custom.redlib.org/r/selfhosted/hot"
    assert r6 == "https://www.reddit.com/r/selfhosted/hot"


def test_request_defaults_and_rejects_invalid_sort_and_time():
    default_req = RedditRequest(url="r/LocalLLaMA")
    assert default_req.max_items == 50
    assert default_req.max_total_chars == 16000
    assert default_req.format == "markdown"

    with pytest.raises(ValueError):
        RedditRequest(url="r/LocalLLaMA", sort="bogus")
    with pytest.raises(ValueError):
        RedditRequest(url="r/LocalLLaMA", t="century")


# ───────────────────────── Thread Parsing & Filtering ─────────────────────────

def test_parse_thread_extracts_metadata_nesting_and_badges():
    req = RedditRequest(url="https://redlib.example.test/r/hermesagent/comments/1vhh2p9/slug/")
    parsed = parse_redlib_html(
        SAMPLE_THREAD_HTML,
        "https://redlib.example.test/r/hermesagent/comments/1vhh2p9/slug/",
        "https://www.reddit.com/r/hermesagent/comments/1vhh2p9/slug/",
        req,
    )
    assert parsed["page_type"] == "thread"
    post = parsed["post"]
    assert post["title"] == "Swapped self-hosted Firecrawl for a leaner scraper"
    assert post["flair"] == "Showcase"
    assert post["author"] == "u/alice"
    assert post["score"] == 46
    assert post["external_url"] == "https://github.com/example/scraper"
    assert "**fast**" in post["body"] and "`lxml`" in post["body"]

    comments = parsed["comments"]
    assert [c["id"] for c in comments] == ["c1", "c1_1", "c1_1_1", "c2"]
    assert [c["depth"] for c in comments] == [0, 1, 2, 0]
    assert comments[1]["is_op"] is True
    assert comments[2]["score"] == -3
    assert comments[3]["is_mod"] is True
    assert comments[3]["stickied"] is True


def test_parse_thread_filters_score_depth_stickied_and_query():
    # min_score + max_depth + include_stickied=False
    req = RedditRequest(
        url="r/hermesagent/comments/1vhh2p9/slug/",
        min_score=5,
        max_depth=1,
        include_stickied=False,
    )
    parsed = parse_redlib_html(
        SAMPLE_THREAD_HTML,
        "https://redlib.example.test/r/hermesagent/comments/1vhh2p9/slug/",
        "https://www.reddit.com/r/hermesagent/comments/1vhh2p9/slug/",
        req,
    )
    assert [c["id"] for c in parsed["comments"]] == ["c1", "c1_1"]

    # query matches child c1_1 ('Turnstile') and preserves its parent c1 for context
    q_req = RedditRequest(
        url="r/hermesagent/comments/1vhh2p9/slug/",
        query="Turnstile",
    )
    q_parsed = parse_redlib_html(
        SAMPLE_THREAD_HTML,
        "https://redlib.example.test/r/hermesagent/comments/1vhh2p9/slug/",
        "https://www.reddit.com/r/hermesagent/comments/1vhh2p9/slug/",
        q_req,
    )
    assert [c["id"] for c in q_parsed["comments"]] == ["c1", "c1_1"]


def test_format_markdown_preserves_signal_and_respects_budget():
    req = RedditRequest(
        url="r/hermesagent/comments/1vhh2p9/slug/",
        max_total_chars=1000,
    )
    parsed = parse_redlib_html(
        SAMPLE_THREAD_HTML,
        "https://redlib.example.test/r/hermesagent/comments/1vhh2p9/slug/",
        "https://www.reddit.com/r/hermesagent/comments/1vhh2p9/slug/",
        req,
    )
    md, truncated, returned = format_reddit_markdown(parsed, req)
    assert "# Swapped self-hosted Firecrawl for a leaner scraper" in md
    assert "Flair: Showcase" in md
    assert "[12 pts] u/bob (2026-08-06)" in md
    assert "  - [8 pts] u/alice [OP] (2026-08-06)" in md
    assert len(md) <= 1050
    assert returned >= 1


# ───────────────────────── Listing & User Parsing ─────────────────────────

def test_parse_listing_filters_stickied_and_extracts_pagination():
    req = RedditRequest(
        url="https://redlib.example.test/r/LocalLLaMA/hot",
        include_stickied=False,
    )
    parsed = parse_redlib_html(
        SAMPLE_LISTING_HTML,
        "https://redlib.example.test/r/LocalLLaMA/hot",
        "https://www.reddit.com/r/LocalLLaMA/hot",
        req,
    )
    assert parsed["page_type"] == "listing"
    assert len(parsed["posts"]) == 1
    p = parsed["posts"][0]
    assert p["title"] == "Qwen4 local benchmarks"
    assert p["flair"] == "News"
    assert p["score"] == 250
    assert p["num_comments"] == 67
    assert p["external_url"] == "https://example.org/qwen4"
    assert "V100 32GB" in p["preview"]
    assert parsed["next_url"] == "https://redlib.example.test/r/LocalLLaMA/hot?sort=hot&after=t3_p_two"


def test_parse_user_profile():
    req = RedditRequest(url="u/alice")
    parsed = parse_redlib_html(
        SAMPLE_USER_HTML,
        "https://redlib.example.test/u/alice",
        "https://www.reddit.com/u/alice",
        req,
    )
    assert parsed["page_type"] == "user"
    assert [e["kind"] for e in parsed["entries"]] == ["comment", "post"]
    assert parsed["entries"][0]["score"] == 15
    assert parsed["entries"][1]["title"] == "My Post"


# ───────────────────────── Core <template> Bug Fix ─────────────────────────

def test_lxml_scraping_strategy_strips_template_json_manifests():
    from crawl4ai.content_scraping_strategy import LXMLWebScrapingStrategy

    huge_manifest = '{"deploymentId":"dpl_leak","routes":[' + ",".join(
        f'{{"slug":"/p/{i}"}}' for i in range(500)
    ) + "]}"
    html = f"""
    <html><body>
      <main><h1>Real Title</h1><p>Clean body paragraph.</p></main>
      <template data-mint="manifest">{huge_manifest}</template>
    </body></html>
    """
    strat = LXMLWebScrapingStrategy()
    res = strat.scrap("https://docs.example.com/guide", html)
    assert "Clean body paragraph." in res.cleaned_html
    assert "deploymentId" not in res.cleaned_html
    assert len(res.cleaned_html) < 2000


# ───────────────────────── Server Endpoint + Security + MCP ─────────────────────────

def test_reddit_endpoint_requires_auth(stock_client):
    r = stock_client.post("/reddit", json={"url": "r/LocalLLaMA"})
    assert r.status_code == 401


def test_reddit_endpoint_blocks_ssrf_internal_urls(stock_client):
    r = stock_client.post(
        "/reddit",
        json={"url": "http://169.254.169.254/latest/meta-data/"},
        headers=_auth_headers(),
    )
    assert r.status_code == 400
    assert "blocked" in r.text.lower()


def test_reddit_endpoint_returns_markdown_and_json(stock_client, monkeypatch):
    import fork_reddit

    async def _fake_fetch(url: str, *, timeout_s: int = 25):
        return url, SAMPLE_THREAD_HTML

    monkeypatch.setattr(fork_reddit, "fetch_redlib_html", _fake_fetch)

    r_md = stock_client.post(
        "/reddit",
        json={"url": "https://www.reddit.com/r/hermesagent/comments/1vhh2p9/slug/", "format": "markdown"},
        headers=_auth_headers(),
    )
    assert r_md.status_code == 200, r_md.text
    body_md = r_md.json()
    assert body_md["success"] is True
    assert body_md["page_type"] == "thread"
    assert "Swapped self-hosted Firecrawl" in body_md["markdown"]
    assert "[OP]" in body_md["markdown"]

    r_json = stock_client.post(
        "/reddit",
        json={"url": "https://www.reddit.com/r/hermesagent/comments/1vhh2p9/slug/", "format": "json"},
        headers=_auth_headers(),
    )
    assert r_json.status_code == 200, r_json.text
    body_json = r_json.json()
    assert body_json["post"]["flair"] == "Showcase"
    assert len(body_json["comments"]) == 4

    # Compact JSON omits False/None/empty optional keys while preserving 0 & True
    c1, c1_1, c1_1_1, c2 = body_json["comments"]
    assert c1["depth"] == 0
    assert "parent_id" not in c1
    for flag in ("is_op", "is_mod", "is_admin", "stickied"):
        assert flag not in c1
    assert c1_1["parent_id"] == "c1"
    assert c1_1["is_op"] is True
    assert "is_mod" not in c1_1
    assert c1_1_1["score"] == -3
    assert c2["is_mod"] is True
    assert c2["stickied"] is True


def test_reddit_tool_registered_in_mcp_schema(stock_client):
    r = stock_client.get("/mcp/schema", headers=_auth_headers())
    assert r.status_code == 200, r.text
    tool_names = [t["name"] for t in r.json().get("tools", [])]
    assert "reddit" in tool_names


def test_md_endpoint_forwards_excluded_tags_and_max_chars(stock_client, server_module, monkeypatch):
    captured = {}

    async def _fake_handle_md(url, f, q, c, cfg, provider, temperature, *, excluded_tags=None, max_chars=None):
        captured["excluded_tags"] = excluded_tags
        captured["max_chars"] = max_chars
        return "trimmed markdown"

    monkeypatch.setattr(server_module, "handle_markdown_request", _fake_handle_md)

    r = stock_client.post(
        "/md",
        json={
            "url": "https://example.com",
            "excluded_tags": ["nav", "footer"],
            "max_chars": 2000,
        },
        headers=_auth_headers(),
    )
    assert r.status_code == 200, r.text
    assert captured == {"excluded_tags": ["nav", "footer"], "max_chars": 2000}
    assert r.json()["markdown"] == "trimmed markdown"
