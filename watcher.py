#!/usr/bin/env python3
"""
author-watch — Poll configured author publication venues and notify
whenever a new article is discovered.

Supports two notification outputs (configure one or both):
  - Telegram: sends a message with article title + link
  - Readwise Reader: saves the article URL for automatic ingestion

Usage:
    python watcher.py [--config authors.yaml] [--state state.json] [--dry-run]

Environment variables (read from .env or environment):
    TELEGRAM_BOT_TOKEN   — Bot token from @BotFather (optional)
    TELEGRAM_CHAT_ID     — Chat/user ID to send to (optional)
    READWISE_TOKEN       — Readwise API token (optional)

At least one of TELEGRAM_BOT_TOKEN or READWISE_TOKEN must be set.
"""

import argparse
import hashlib
import html as html_module
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
import yaml

# ---------------------------------------------------------------------------
# Optional dotenv support
# ---------------------------------------------------------------------------
try:
    from dotenv import load_dotenv
    _DOTENV_AVAILABLE = True
except ImportError:
    _DOTENV_AVAILABLE = False

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("author-watch")

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------
DEFAULT_CONFIG = Path(__file__).parent / "authors.yaml"
DEFAULT_STATE = Path(__file__).parent / "state.json"
TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
READWISE_SAVE_URL = "https://readwise.io/api/v3/save/"
REQUEST_TIMEOUT = 20   # seconds per HTTP request
USER_AGENT = (
    "Mozilla/5.0 (compatible; author-watch/1.0; +https://github.com/nousresearch/author-watch)"
)


# ===========================================================================
# Utilities
# ===========================================================================

def stable_id(url: str, title: str) -> str:
    """Return a stable, short ID for an (url, title) pair."""
    raw = f"{url}|{title}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def load_env() -> None:
    """Load .env from the tool directory if present."""
    if not _DOTENV_AVAILABLE:
        return
    env_path = Path(__file__).parent / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)
        log.debug("Loaded env from %s", env_path)


def get_telegram_creds() -> tuple[str, str] | None:
    """Return (bot_token, chat_id) from environment, or None if not configured."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = (
        os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        or os.environ.get("TELEGRAM_HOME_CHANNEL", "").strip()
    )
    if token and chat_id:
        return token, chat_id
    if token and not chat_id:
        log.warning(
            "TELEGRAM_BOT_TOKEN is set but TELEGRAM_CHAT_ID / "
            "TELEGRAM_HOME_CHANNEL is missing — Telegram notifications disabled."
        )
    return None


# ===========================================================================
# State management
# ===========================================================================

class StateStore:
    """Persist a set of seen article IDs to a JSON file."""

    def __init__(self, path: Path):
        self.path = path
        self._seen: set[str] = set()
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text())
                self._seen = set(data.get("seen", []))
                log.debug("Loaded %d seen IDs from %s", len(self._seen), self.path)
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not load state from %s: %s — starting fresh", self.path, exc)
                self._seen = set()

    def save(self) -> None:
        self.path.write_text(json.dumps({"seen": sorted(self._seen)}, indent=2))
        log.debug("Saved %d seen IDs to %s", len(self._seen), self.path)

    def is_seen(self, article_id: str) -> bool:
        return article_id in self._seen

    def mark_seen(self, article_id: str) -> None:
        self._seen.add(article_id)


# ===========================================================================
# Article model
# ===========================================================================

class Article:
    def __init__(
        self,
        *,
        author_name: str,
        title: str,
        url: str,
        source: str,
        published: str | None = None,
    ):
        self.author_name = author_name
        self.title = title.strip()
        self.url = url.strip()
        self.source = source
        self.published = published
        self.id = stable_id(self.url, self.title)

    def __repr__(self) -> str:
        return f"Article({self.author_name!r}, {self.title!r}, {self.url!r})"


# ===========================================================================
# RSS scraper
# ===========================================================================

def _clean_text(text: str) -> str:
    """Strip HTML tags and decode HTML entities."""
    text = re.sub(r"<[^>]+>", "", text)
    return html_module.unescape(text).strip()


def fetch_rss(url: str, match_names: list[str], source_label: str) -> list[Article]:
    """Fetch an RSS/Atom feed and return articles matching any of match_names."""
    articles: list[Article] = []
    try:
        resp = requests.get(
            url,
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        log.warning("RSS fetch failed for %s: %s", url, exc)
        return articles

    xml = resp.text

    # Simple regex-based item extraction (avoids heavy XML parser dependency).
    # Handles both <item> (RSS 2.0) and <entry> (Atom).
    item_pattern = re.compile(
        r"<(?:item|entry)>(.*?)</(?:item|entry)>", re.DOTALL | re.IGNORECASE
    )
    title_pattern = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)
    link_pattern = re.compile(
        r"<link[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>|<link[^>]+href=[\"'](.*?)[\"']",
        re.DOTALL | re.IGNORECASE,
    )
    date_pattern = re.compile(
        r"<(?:pubDate|published|updated)[^>]*>(.*?)</(?:pubDate|published|updated)>",
        re.DOTALL | re.IGNORECASE,
    )
    author_pattern = re.compile(
        r"<(?:author|dc:creator)[^>]*>(?:<name>)?(.*?)(?:</name>)?</(?:author|dc:creator)>",
        re.DOTALL | re.IGNORECASE,
    )
    content_pattern = re.compile(
        r"<(?:description|content|content:encoded)[^>]*>(.*?)</(?:description|content|content:encoded)>",
        re.DOTALL | re.IGNORECASE,
    )

    name_lower = [n.lower() for n in match_names]

    for m in item_pattern.finditer(xml):
        item_xml = m.group(1)

        title_m = title_pattern.search(item_xml)
        if not title_m:
            continue
        title = _clean_text(title_m.group(1))

        link_m = link_pattern.search(item_xml)
        if not link_m:
            continue
        link = _clean_text(link_m.group(1) or link_m.group(2) or "")
        if not link:
            continue

        # Check if any match_name appears in title, author field, or content
        author_m = author_pattern.search(item_xml)
        rss_author = _clean_text(author_m.group(1)) if author_m else ""

        content_m = content_pattern.search(item_xml)
        content_text = _clean_text(content_m.group(1)) if content_m else ""

        haystack = f"{title} {rss_author} {content_text}".lower()
        if not any(n in haystack for n in name_lower):
            continue

        date_m = date_pattern.search(item_xml)
        published = _clean_text(date_m.group(1)) if date_m else None

        # Determine display author name
        display_author = rss_author if rss_author else match_names[0]
        articles.append(
            Article(
                author_name=display_author,
                title=title,
                url=link,
                source=source_label,
                published=published,
            )
        )
        log.debug("RSS match: %r", title)

    return articles


# ===========================================================================
# HTML scraper
# ===========================================================================

def _extract_hostname(url: str) -> str:
    parsed = urlparse(url)
    return parsed.netloc.replace("www.", "")


def fetch_html(url: str, match_names: list[str], venue_cfg: dict[str, Any]) -> list[Article]:
    """
    Scrape an HTML author page for article links.

    Strategy:
    1. If item_selector / title_selector / link_selector are provided, use them
       via BeautifulSoup (if available).
    2. Otherwise fall back to a regex heuristic: find <a> tags whose text or
       surrounding context contain a date-like pattern (indicating a recent post).
    """
    articles: list[Article] = []
    try:
        resp = requests.get(
            url,
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        log.warning("HTML fetch failed for %s: %s", url, exc)
        return articles

    source_label = _extract_hostname(url)

    # --- Try BeautifulSoup first ----
    try:
        from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning  # type: ignore
        import warnings
        warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
        soup = BeautifulSoup(resp.text, "html.parser")

        item_sel = venue_cfg.get("item_selector")
        title_sel = venue_cfg.get("title_selector")
        link_sel = venue_cfg.get("link_selector")
        date_sel = venue_cfg.get("date_selector")
        author_link_contains = venue_cfg.get("author_link_contains", "")

        if item_sel:
            items = soup.select(item_sel)
            for item in items:
                # If author_link_contains is set, skip items that don't have
                # an <a href> containing that substring — this filters out
                # articles on multi-author pages not attributed to our author.
                if author_link_contains:
                    item_links = [a.get("href", "") for a in item.find_all("a", href=True)]
                    if not any(author_link_contains in h for h in item_links):
                        continue

                d_el = item.select_one(date_sel) if date_sel else None
                pub = d_el.get_text(strip=True) if d_el else None

                if title_sel and link_sel:
                    t_el = item.select_one(title_sel)
                    l_el = item.select_one(link_sel)
                    title = t_el.get_text(strip=True) if t_el else ""
                    link_tag = l_el if l_el and l_el.name == "a" else (l_el.find("a") if l_el else None)
                    href = link_tag.get("href", "") if link_tag else ""
                    if href and not href.startswith("http"):
                        href = urljoin(url, href)
                    if title and href:
                        articles.append(
                            Article(
                                author_name=match_names[0],
                                title=title,
                                url=href,
                                source=source_label,
                                published=pub,
                            )
                        )
                else:
                    # No explicit title/link selectors — pick the best link:
                    # Strategy: prefer links that look like article slugs
                    # (multiple path segments, contains dashes, not /experts/).
                    # A "topic/category" link has only one path segment (e.g. /foreign-policy).
                    item_all_links = item.find_all("a", href=True)
                    article_link = None
                    for a in item_all_links:
                        h = a.get("href", "")
                        t = a.get_text(strip=True)
                        if not t or not h:
                            continue
                        # Skip author profile links
                        if "/experts/" in h:
                            continue
                        # Count path segments (strip leading slash, split)
                        path_parts = [p for p in h.lstrip("/").split("/") if p]
                        # Category/topic links have exactly 1 segment; article
                        # slugs have 2+ segments.
                        if len(path_parts) < 2:
                            continue
                        if len(t) < 10:
                            continue
                        article_link = a
                        break
                    if article_link is None:
                        # Fall back: any non-expert link with enough text
                        for a in item_all_links:
                            h = a.get("href", "")
                            if len(a.get_text(strip=True)) >= 10 and "/experts/" not in h:
                                article_link = a
                                break
                    if article_link:
                        title = article_link.get_text(strip=True)
                        href = article_link["href"]
                        if not href.startswith("http"):
                            href = urljoin(url, href)
                        articles.append(
                            Article(
                                author_name=match_names[0],
                                title=title,
                                url=href,
                                source=source_label,
                                published=pub,
                            )
                        )
        else:
            # Generic: find all <a> on the page that look like article links
            # (non-navigation, reasonably long text, on-domain or absolute)
            seen_links: set[str] = set()
            for a in soup.find_all("a", href=True):
                href = a["href"]
                if not href.startswith("http"):
                    href = urljoin(url, href)
                # Skip same-domain navigation fragments or known non-article paths
                if href in seen_links:
                    continue
                text = a.get_text(strip=True)
                if len(text) < 15 or len(text) > 300:
                    continue
                # Only links pointing to the same domain
                if urlparse(href).netloc != urlparse(url).netloc:
                    continue
                seen_links.add(href)
                articles.append(
                    Article(
                        author_name=match_names[0],
                        title=text,
                        url=href,
                        source=source_label,
                    )
                )

        return articles

    except ImportError:
        log.debug("BeautifulSoup not available, using regex fallback")

    # --- Regex fallback ----
    link_re = re.compile(r'<a\s[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.DOTALL | re.IGNORECASE)
    seen_links: set[str] = set()
    for m in link_re.finditer(resp.text):
        href, text = m.group(1), _clean_text(m.group(2))
        if not href.startswith("http"):
            href = urljoin(url, href)
        if href in seen_links or len(text) < 15 or len(text) > 300:
            continue
        if urlparse(href).netloc != urlparse(url).netloc:
            continue
        seen_links.add(href)
        articles.append(
            Article(
                author_name=match_names[0],
                title=text,
                url=href,
                source=source_label,
            )
        )

    return articles


# ===========================================================================
# Readwise Reader integration
# ===========================================================================

def get_readwise_token() -> str | None:
    """Return Readwise API token from environment, or None if not set."""
    return os.environ.get("READWISE_TOKEN", "").strip() or None


def save_to_readwise(
    token: str,
    article: "Article",
    dry_run: bool = False,
) -> bool:
    """
    POST the article URL to Readwise Reader's /api/v3/save/ endpoint.
    Returns True on success, False on failure.
    """
    if dry_run:
        log.info("[DRY RUN] Would save to Readwise: %s", article.url)
        return True

    payload = {
        "url": article.url,
        "tags": [article.author_name.lower().replace(" ", "-")],
    }
    try:
        resp = requests.post(
            READWISE_SAVE_URL,
            headers={"Authorization": f"Token {token}"},
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code in (200, 201):
            action = "already existed" if resp.status_code == 200 else "saved"
            log.info("Readwise: %s — %s", action, article.url)
            return True
        else:
            log.warning(
                "Readwise API error %s for %s: %s",
                resp.status_code,
                article.url,
                resp.text[:200],
            )
            return False
    except Exception as exc:  # noqa: BLE001
        log.warning("Readwise request failed for %s: %s", article.url, exc)
        return False


# ===========================================================================
# Telegram notification
# ===========================================================================

def send_telegram(token: str, chat_id: str, text: str, dry_run: bool = False) -> None:
    """Send a Telegram message. Raises on failure."""
    if dry_run:
        log.info("[DRY RUN] Would send Telegram message:\n%s", text)
        return

    url = TELEGRAM_API.format(token=token, method="sendMessage")
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    resp = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT)
    if not resp.ok:
        log.error("Telegram API error %s: %s", resp.status_code, resp.text[:200])
        resp.raise_for_status()
    log.info("Telegram notification sent (chat_id=%s)", chat_id)


def format_notification(article: Article) -> str:
    """Return a Telegram HTML-formatted notification string."""
    pub_line = f"\n📅 {html_module.escape(article.published)}" if article.published else ""
    return (
        f"✍️ <b>{html_module.escape(article.author_name)}</b> published on "
        f"<b>{html_module.escape(article.source)}</b>\n\n"
        f"<a href=\"{article.url}\">{html_module.escape(article.title)}</a>"
        f"{pub_line}"
    )


# ===========================================================================
# Main poll loop
# ===========================================================================

def poll_once(
    config_path: Path,
    state_path: Path,
    dry_run: bool = False,
) -> int:
    """
    Run one poll cycle. Returns the number of new articles found.
    """
    # Load credentials
    load_env()
    telegram_creds = get_telegram_creds()
    readwise_token = get_readwise_token()

    if telegram_creds:
        log.info("Telegram notifications enabled.")
    else:
        log.info("Telegram notifications disabled (TELEGRAM_BOT_TOKEN not set).")

    if readwise_token:
        log.info("Readwise integration enabled.")
    else:
        log.info("Readwise integration disabled (READWISE_TOKEN not set).")

    if not telegram_creds and not readwise_token:
        raise RuntimeError(
            "No outputs configured. Set at least one of: "
            "TELEGRAM_BOT_TOKEN or READWISE_TOKEN in your .env file."
        )

    # Load config
    config = yaml.safe_load(config_path.read_text())
    authors = config.get("authors", [])

    # Load state
    state = StateStore(state_path)

    new_count = 0

    for author_cfg in authors:
        author_name: str = author_cfg["name"]
        match_names: list[str] = author_cfg.get("match_names", [author_name])
        venues: list[dict[str, Any]] = author_cfg.get("venues", [])

        log.info("Checking %d venue(s) for %s …", len(venues), author_name)

        seen_this_run: set[str] = set()  # deduplicate across venues in one run

        for venue in venues:
            vtype = venue.get("type", "rss").lower()
            vurl = venue.get("url", "")

            if vtype == "rss":
                articles = fetch_rss(vurl, match_names, _extract_hostname(vurl))
            elif vtype == "html":
                articles = fetch_html(vurl, match_names, venue)
            else:
                log.warning("Unknown venue type %r for %s — skipping", vtype, author_name)
                continue

            log.info("  %s (%s): %d article(s) found", vtype, vurl, len(articles))

            for article in articles:
                if article.id in seen_this_run:
                    continue
                seen_this_run.add(article.id)

                if state.is_seen(article.id):
                    log.debug("  Already seen: %r", article.title)
                    continue

                # New article!
                log.info("  NEW: %r (%s)", article.title, article.url)
                if telegram_creds:
                    msg = format_notification(article)
                    send_telegram(telegram_creds[0], telegram_creds[1], msg, dry_run=dry_run)
                if readwise_token:
                    save_to_readwise(readwise_token, article, dry_run=dry_run)
                state.mark_seen(article.id)
                new_count += 1

    state.save()
    log.info("Poll complete — %d new article(s) found.", new_count)
    return new_count


# ===========================================================================
# Entry point
# ===========================================================================

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Poll watched authors and notify via Telegram.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help=f"Path to authors.yaml (default: {DEFAULT_CONFIG})",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=DEFAULT_STATE,
        help=f"Path to state.json (default: {DEFAULT_STATE})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check for new articles but do not send Telegram messages.",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable DEBUG logging.",
    )
    args = parser.parse_args(argv)

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    try:
        count = poll_once(
            config_path=args.config,
            state_path=args.state,
            dry_run=args.dry_run,
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        log.error("Fatal error: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
