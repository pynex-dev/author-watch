#!/usr/bin/env python3
"""
author-watch discover — Find new publication venues for a watched author.

Searches the web for recent articles by the author across multiple sites,
deduplicates by domain, and presents an interactive menu so you can choose
which venues to add to authors.yaml.

Usage:
    python discover.py "Michael Doran" [--limit 15] [--year 1] [--author-config AUTHORS]
    python discover.py "Michael Doran" --add   # search + interactive add flow
    python discover.py "Michael Doran" --json  # machine-readable output only

Requirements:
    pip install requests pyyaml beautifulsoup4
    Optional: SERPER_API_KEY or BRAVE_API_KEY in env / .env for richer results.
    Falls back to DuckDuckGo HTML scraping when no API key is present.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse, urlencode, quote_plus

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

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("author-watch.discover")

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------
DEFAULT_AUTHORS_YAML = Path(__file__).parent / "authors.yaml"
REQUEST_TIMEOUT = 20
USER_AGENT = (
    "Mozilla/5.0 (compatible; author-watch-discover/1.0; "
    "+https://github.com/nousresearch/author-watch)"
)

# Domains that are search engines, social platforms, or not real publishers.
# Results from these are collapsed/skipped.
SKIP_DOMAINS = {
    "google.com", "google.co.uk", "bing.com", "yahoo.com", "duckduckgo.com",
    "twitter.com", "x.com", "facebook.com", "instagram.com", "linkedin.com",
    "tiktok.com", "youtube.com", "reddit.com", "pinterest.com",
    "amazon.com", "goodreads.com", "wikipedia.org", "wikimedia.org",
    "web.archive.org", "archive.org",
    "academia.edu", "researchgate.net",  # these are fine venues but rarely have RSS
}

# Known RSS path patterns to probe automatically
RSS_PROBE_PATHS = [
    "/feed", "/rss", "/rss.xml", "/feed.xml", "/atom.xml",
    "/feeds/posts/default",  # blogger
    "/?feed=rss2",           # wordpress
]


# ===========================================================================
# Data model
# ===========================================================================

@dataclass
class VenueResult:
    domain: str
    sample_url: str
    sample_title: str
    published_hint: str | None = None     # raw date string from search snippet
    article_count: int = 1               # how many results hit this domain
    rss_url: str | None = None           # discovered RSS feed (if probed)
    already_watched: bool = False        # True if domain already in authors.yaml


# ===========================================================================
# Load .env
# ===========================================================================

def load_env() -> None:
    if not _DOTENV_AVAILABLE:
        return
    env_path = Path(__file__).parent / ".env"
    if env_path.exists():
        from dotenv import load_dotenv as _load_dotenv
        _load_dotenv(env_path, override=False)


# ===========================================================================
# Domain helpers
# ===========================================================================

def normalise_domain(url: str) -> str:
    """Return bare domain without www., e.g. 'hudson.org'."""
    netloc = urlparse(url).netloc.lower()
    return netloc.removeprefix("www.")


def is_skip_domain(domain: str) -> bool:
    return any(domain == s or domain.endswith("." + s) for s in SKIP_DOMAINS)


# ===========================================================================
# RSS probe
# ===========================================================================

def probe_rss(domain: str, sample_url: str) -> str | None:
    """
    Try common RSS paths on the domain. Returns the first working feed URL,
    or None if none found. Also checks for <link rel='alternate'> in the
    sample page head.
    """
    base = f"https://{domain}"

    # First: check the sample page's <head> for RSS autodiscovery
    try:
        resp = requests.get(
            sample_url,
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
            allow_redirects=True,
        )
        if resp.ok:
            m = re.search(
                r'<link[^>]+type=["\']application/(?:rss|atom)\+xml["\'][^>]+href=["\']([^"\']+)["\']',
                resp.text,
                re.IGNORECASE,
            )
            if not m:
                # Attribute order may differ
                m = re.search(
                    r'<link[^>]+href=["\']([^"\']+)["\'][^>]+type=["\']application/(?:rss|atom)\+xml["\']',
                    resp.text,
                    re.IGNORECASE,
                )
            if m:
                rss = m.group(1)
                if not rss.startswith("http"):
                    rss = urljoin(sample_url, rss)
                return rss
    except Exception:
        pass

    # Second: probe standard paths
    for path in RSS_PROBE_PATHS:
        url = base + path
        try:
            resp = requests.get(
                url,
                timeout=REQUEST_TIMEOUT,
                headers={"User-Agent": USER_AGENT},
                allow_redirects=True,
            )
            ct = resp.headers.get("Content-Type", "")
            if resp.ok and ("xml" in ct or "rss" in ct or "atom" in ct or resp.text.lstrip().startswith("<")):
                # Cheap check: does it look like a feed?
                if re.search(r"<(?:rss|feed|channel)\b", resp.text[:2000], re.IGNORECASE):
                    return url
        except Exception:
            pass
        time.sleep(0.1)

    return None


# ===========================================================================
# Web search backends
# ===========================================================================

def _search_serper(query: str, num: int = 30) -> list[dict]:
    """Use Serper.dev API (requires SERPER_API_KEY)."""
    api_key = os.environ.get("SERPER_API_KEY", "").strip()
    if not api_key:
        return []
    try:
        resp = requests.post(
            "https://google.serper.dev/search",
            headers={
                "X-API-KEY": api_key,
                "Content-Type": "application/json",
            },
            json={"q": query, "num": num, "tbs": "qdr:y"},  # tbs=qdr:y → past year
            timeout=REQUEST_TIMEOUT,
        )
        if not resp.ok:
            log.debug("Serper error %s: %s", resp.status_code, resp.text[:200])
            return []
        return resp.json().get("organic", [])
    except Exception as exc:
        log.debug("Serper request failed: %s", exc)
        return []


def _search_brave(query: str, num: int = 20) -> list[dict]:
    """Use Brave Search API (requires BRAVE_API_KEY)."""
    api_key = os.environ.get("BRAVE_API_KEY", "").strip()
    if not api_key:
        return []
    try:
        params = {
            "q": query,
            "count": min(num, 20),
            "freshness": "py",  # past year
        }
        resp = requests.get(
            "https://api.search.brave.com/res/v1/web/search",
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
                "X-Subscription-Token": api_key,
            },
            params=params,
            timeout=REQUEST_TIMEOUT,
        )
        if not resp.ok:
            log.debug("Brave error %s: %s", resp.status_code, resp.text[:200])
            return []
        results = resp.json().get("web", {}).get("results", [])
        # Normalise to common shape: {link, title, snippet}
        return [
            {"link": r.get("url", ""), "title": r.get("title", ""), "snippet": r.get("description", "")}
            for r in results
        ]
    except Exception as exc:
        log.debug("Brave request failed: %s", exc)
        return []


def _search_duckduckgo(query: str, num: int = 20) -> list[dict]:
    """
    Scrape DuckDuckGo HTML results (no API key required).
    Fragile but functional as a fallback. DuckDuckGo rate-limits
    aggressive scrapers (returns 202 with empty body); adding a
    short sleep between queries reduces this. For reliable results
    set SERPER_API_KEY or BRAVE_API_KEY in .env.
    """
    results = []
    try:
        params = {"q": query, "df": "y"}  # df=y → past year filter
        resp = requests.get(
            "https://html.duckduckgo.com/html/",
            params=params,
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=REQUEST_TIMEOUT,
        )
        # 202 = rate-limited, body is empty
        if resp.status_code == 202 or not resp.ok:
            log.debug("DuckDuckGo returned %s — may be rate-limited", resp.status_code)
            return results

        # Extract result links + titles
        link_re = re.compile(
            r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
            re.DOTALL | re.IGNORECASE,
        )
        snippet_re = re.compile(
            r'class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|span|div)>',
            re.DOTALL | re.IGNORECASE,
        )

        links = link_re.findall(resp.text)
        snippets = [re.sub(r"<[^>]+>", "", s).strip() for s in snippet_re.findall(resp.text)]

        for i, (href, title_html) in enumerate(links[:num]):
            # DuckDuckGo wraps hrefs in redirect URLs; extract the real URL
            m = re.search(r"uddg=([^&]+)", href)
            if m:
                from urllib.parse import unquote
                href = unquote(m.group(1))
            title = re.sub(r"<[^>]+>", "", title_html).strip()
            snippet = snippets[i] if i < len(snippets) else ""
            if href.startswith("http"):
                results.append({"link": href, "title": title, "snippet": snippet})

    except Exception as exc:
        log.debug("DuckDuckGo scrape failed: %s", exc)

    return results


def web_search(query: str, num: int = 30) -> list[dict]:
    """
    Try search backends in priority order:
      1. Serper (if SERPER_API_KEY set)
      2. Brave  (if BRAVE_API_KEY set)
      3. DuckDuckGo HTML (fallback, no key needed)
    Returns list of {link, title, snippet} dicts.
    """
    results = _search_serper(query, num)
    if results:
        log.debug("Used Serper (%d results)", len(results))
        return results

    results = _search_brave(query, num)
    if results:
        log.debug("Used Brave (%d results)", len(results))
        return results

    log.debug("Falling back to DuckDuckGo HTML scraping")
    return _search_duckduckgo(query, num)


# ===========================================================================
# Discovery logic
# ===========================================================================

def build_queries(author_name: str, years_back: int = 1) -> list[str]:
    """
    Return a list of search queries that cast a wide net for the author's
    recent work. Multiple targeted queries yield better domain diversity than
    a single broad one.
    """
    name = author_name.strip()
    year = datetime.now(timezone.utc).year
    since_year = year - years_back

    return [
        f'"{name}" site:* article {since_year}..{year}',
        f'author:"{name}" published {since_year}',
        f'"{name}" wrote opinion commentary essay analysis',
        f'"{name}" interview podcast transcript',
        f'"{name}" published {year}',
        f'"{name}" published {since_year}',
    ]


def discover_venues(
    author_name: str,
    limit: int = 12,
    years_back: int = 1,
    probe_rss_feeds: bool = True,
    existing_domains: set[str] | None = None,
) -> list[VenueResult]:
    """
    Run multiple searches, aggregate results, deduplicate by domain,
    and return up to `limit` unique venues sorted by article count.

    existing_domains: domains already in authors.yaml (will be flagged, not excluded).
    """
    load_env()

    raw_hits: list[dict] = []
    queries = build_queries(author_name, years_back)

    for q in queries:
        log.info("Searching: %s", q)
        hits = web_search(q, num=20)
        raw_hits.extend(hits)
        # Polite delay — especially important for DuckDuckGo HTML fallback
        time.sleep(1.5)

    # Deduplicate + aggregate by domain
    domain_map: dict[str, VenueResult] = {}

    for hit in raw_hits:
        url = hit.get("link", "").strip()
        title = hit.get("title", "").strip()
        snippet = hit.get("snippet", "").strip()

        if not url or not title:
            continue
        if not url.startswith("http"):
            continue

        domain = normalise_domain(url)
        if not domain:
            continue
        if is_skip_domain(domain):
            continue

        if domain in domain_map:
            domain_map[domain].article_count += 1
            # Prefer the result with the longer, more descriptive title
            if len(title) > len(domain_map[domain].sample_title):
                domain_map[domain].sample_title = title
                domain_map[domain].sample_url = url
        else:
            domain_map[domain] = VenueResult(
                domain=domain,
                sample_url=url,
                sample_title=title,
                published_hint=_extract_date_hint(snippet),
                article_count=1,
                already_watched=(domain in (existing_domains or set())),
            )

    # Sort: already-watched first (so user can see them clearly), then by hit count
    sorted_venues = sorted(
        domain_map.values(),
        key=lambda v: (-v.article_count, v.domain),
    )

    # Take up to limit *new* venues (show already-watched ones after)
    new_venues = [v for v in sorted_venues if not v.already_watched][:limit]
    watched_venues = [v for v in sorted_venues if v.already_watched]

    # Probe RSS for new venues only (saves time on already-configured ones)
    if probe_rss_feeds:
        log.info("Probing RSS feeds for %d venue(s)…", len(new_venues))
        for venue in new_venues:
            venue.rss_url = probe_rss(venue.domain, venue.sample_url)
            if venue.rss_url:
                log.debug("  RSS found for %s: %s", venue.domain, venue.rss_url)

    return watched_venues + new_venues


def _extract_date_hint(snippet: str) -> str | None:
    """Pull a rough date from a search snippet, if present."""
    m = re.search(
        r"\b(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4}"
        r"|\d{4}-\d{2}-\d{2}"
        r"|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4})\b",
        snippet,
        re.IGNORECASE,
    )
    return m.group(0) if m else None


# ===========================================================================
# Existing venue domains from authors.yaml
# ===========================================================================

def load_existing_domains(authors_yaml: Path, author_name: str) -> set[str]:
    """Return the set of domains already configured for the given author."""
    if not authors_yaml.exists():
        return set()
    config = yaml.safe_load(authors_yaml.read_text()) or {}
    domains: set[str] = set()
    for author in config.get("authors", []):
        if author.get("name", "").lower() != author_name.lower():
            continue
        for venue in author.get("venues", []):
            url = venue.get("url", "")
            if url:
                domains.add(normalise_domain(url))
    return domains


# ===========================================================================
# Display
# ===========================================================================

def print_results(venues: list[VenueResult], author_name: str) -> None:
    watched = [v for v in venues if v.already_watched]
    new = [v for v in venues if not v.already_watched]

    print(f"\nDiscovery results for: {author_name}")
    print("=" * 60)

    if watched:
        print(f"\nAlready watched ({len(watched)} domain(s)):")
        for v in watched:
            print(f"  ✓ {v.domain}  [{v.article_count} hit(s)]")

    if not new:
        print("\nNo new venues found beyond already-watched domains.")
        return

    print(f"\nNew venues found ({len(new)}):\n")
    for i, v in enumerate(new, 1):
        rss_tag = f"  [RSS: {v.rss_url}]" if v.rss_url else "  [no RSS detected]"
        date_tag = f"  ({v.published_hint})" if v.published_hint else ""
        print(f"  [{i}] {v.domain}  — {v.article_count} hit(s){date_tag}")
        print(f"       {v.sample_title[:80]}")
        print(f"       {v.sample_url[:80]}")
        print(f"       {rss_tag.strip()}")
        print()


# ===========================================================================
# Interactive add flow
# ===========================================================================

def interactive_add(
    venues: list[VenueResult],
    author_name: str,
    authors_yaml: Path,
) -> None:
    """
    Show the user numbered new venues and let them pick which to add.
    Then append the selected venues to authors.yaml.
    """
    new_venues = [v for v in venues if not v.already_watched]
    if not new_venues:
        print("Nothing new to add.")
        return

    print_results(venues, author_name)

    print("Enter the numbers of venues to add (e.g. 1 3 5), or 'all', or 'none':")
    raw = input("> ").strip().lower()

    if raw in ("none", "q", "quit", ""):
        print("Nothing added.")
        return

    if raw == "all":
        selected = new_venues
    else:
        chosen_nums: list[int] = []
        for tok in re.split(r"[\s,]+", raw):
            try:
                n = int(tok)
                if 1 <= n <= len(new_venues):
                    chosen_nums.append(n)
                else:
                    print(f"  Skipping out-of-range: {n}")
            except ValueError:
                print(f"  Skipping non-number: {tok!r}")
        selected = [new_venues[n - 1] for n in chosen_nums]

    if not selected:
        print("Nothing selected.")
        return

    _append_to_authors_yaml(selected, author_name, authors_yaml)
    print(f"\nAdded {len(selected)} venue(s) to {authors_yaml}")
    print("Tip: run 'python watcher.py --dry-run --verbose' to verify.")


def _append_to_authors_yaml(
    venues: list[VenueResult],
    author_name: str,
    authors_yaml: Path,
) -> None:
    """
    Append venue entries to the named author in authors.yaml.
    If the author doesn't exist yet, adds a minimal new entry.
    """
    config = yaml.safe_load(authors_yaml.read_text()) if authors_yaml.exists() else {}
    if not config:
        config = {"authors": []}

    # Find the author block
    author_block = None
    for a in config.get("authors", []):
        if a.get("name", "").lower() == author_name.lower():
            author_block = a
            break

    if author_block is None:
        # Create minimal new author
        author_block = {
            "name": author_name,
            "match_names": [author_name],
            "venues": [],
        }
        config.setdefault("authors", []).append(author_block)

    existing = {normalise_domain(v.get("url", "")) for v in author_block.get("venues", [])}

    added = 0
    for venue in venues:
        if venue.domain in existing:
            print(f"  Skipping {venue.domain} — already present.")
            continue

        if venue.rss_url:
            entry: dict[str, Any] = {"type": "rss", "url": venue.rss_url}
        else:
            entry = {
                "type": "html",
                "url": venue.sample_url,
                "# TODO": "add item_selector / date_selector if needed",
            }

        author_block.setdefault("venues", []).append(entry)
        existing.add(venue.domain)
        added += 1
        rss_note = f" (RSS: {venue.rss_url})" if venue.rss_url else " (HTML — review selectors)"
        print(f"  + {venue.domain}{rss_note}")

    # Write back using ruamel if available (preserves comments), else fallback to pyyaml
    try:
        from ruamel.yaml import YAML  # type: ignore
        ryaml = YAML()
        ryaml.preserve_quotes = True
        ryaml.default_flow_style = False
        ryaml.indent(mapping=2, sequence=4, offset=2)
        from io import StringIO
        buf = StringIO()
        ryaml.dump(config, buf)
        authors_yaml.write_text(buf.getvalue())
    except ImportError:
        authors_yaml.write_text(yaml.dump(config, default_flow_style=False, allow_unicode=True))


# ===========================================================================
# Entry point
# ===========================================================================

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Discover new publication venues for a watched author.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "author",
        help='Author name to search for (e.g. "Michael Doran")',
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=12,
        metavar="N",
        help="Max number of new venues to return (default: 12)",
    )
    parser.add_argument(
        "--year", "--years",
        type=int,
        default=1,
        dest="years",
        metavar="N",
        help="How many years back to search (default: 1)",
    )
    parser.add_argument(
        "--no-rss-probe",
        action="store_true",
        help="Skip RSS autodiscovery probing (faster, less info)",
    )
    parser.add_argument(
        "--add",
        action="store_true",
        help="After discovery, interactively choose venues to add to authors.yaml",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Output results as JSON (skips interactive add)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_AUTHORS_YAML,
        metavar="FILE",
        help=f"Path to authors.yaml (default: {DEFAULT_AUTHORS_YAML})",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable DEBUG logging",
    )
    args = parser.parse_args(argv)

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    existing_domains = load_existing_domains(args.config, args.author)
    log.info(
        "Author '%s' — %d existing domain(s) already watched",
        args.author, len(existing_domains),
    )

    venues = discover_venues(
        author_name=args.author,
        limit=args.limit,
        years_back=args.years,
        probe_rss_feeds=not args.no_rss_probe,
        existing_domains=existing_domains,
    )

    if args.json_output:
        output = []
        for v in venues:
            output.append({
                "domain": v.domain,
                "sample_url": v.sample_url,
                "sample_title": v.sample_title,
                "article_count": v.article_count,
                "rss_url": v.rss_url,
                "already_watched": v.already_watched,
                "published_hint": v.published_hint,
            })
        print(json.dumps(output, indent=2))
        return 0

    if args.add:
        interactive_add(venues, args.author, args.config)
    else:
        print_results(venues, args.author)
        new_count = sum(1 for v in venues if not v.already_watched)
        if new_count:
            print(f"Tip: run with --add to interactively add venues to authors.yaml")

    return 0


if __name__ == "__main__":
    sys.exit(main())
