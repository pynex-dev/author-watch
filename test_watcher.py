"""
Tests for author-watch watcher.py

Run with:
    cd ~/.hermes/tools/author-watch
    python -m pytest test_watcher.py -v
"""

import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

# ---------------------------------------------------------------------------
# Import the module under test
# ---------------------------------------------------------------------------
import sys
sys.path.insert(0, str(Path(__file__).parent))
import watcher  # noqa: E402


# ===========================================================================
# Fixtures
# ===========================================================================

SAMPLE_RSS = """\
<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Test Feed</title>
    <item>
      <title>Iran Policy Update by Michael Doran</title>
      <link>https://example.com/iran-update</link>
      <author>Michael Doran</author>
      <pubDate>Tue, 27 May 2026 12:00:00 +0000</pubDate>
    </item>
    <item>
      <title>Unrelated Article by Jane Smith</title>
      <link>https://example.com/unrelated</link>
      <author>Jane Smith</author>
      <pubDate>Tue, 27 May 2026 11:00:00 +0000</pubDate>
    </item>
    <item>
      <title>Another Piece — Mike Doran and colleagues</title>
      <link>https://example.com/another</link>
      <author>Mike Doran</author>
      <pubDate>Mon, 26 May 2026 09:00:00 +0000</pubDate>
    </item>
  </channel>
</rss>
"""

SAMPLE_HTML = """\
<html>
<body>
<ul>
  <li><a href="/article/one">This is Article One With a Long Enough Title</a></li>
  <li><a href="/article/two">Article Two: More Detailed Title Text Here</a></li>
  <li><a href="https://other.com/ext">External Link Title Text Here</a></li>
  <li><a href="/nav">X</a></li>
</ul>
</body>
</html>
"""

AUTHORS_YAML = {
    "authors": [
        {
            "name": "Michael Doran",
            "match_names": ["Michael Doran", "Mike Doran"],
            "venues": [
                {"type": "rss", "url": "https://example.com/rss.xml"},
                {"type": "html", "url": "https://example.com/author-page"},
            ],
        }
    ]
}


@pytest.fixture
def tmp_config(tmp_path):
    p = tmp_path / "authors.yaml"
    p.write_text(yaml.dump(AUTHORS_YAML))
    return p


@pytest.fixture
def tmp_state(tmp_path):
    return tmp_path / "state.json"


# ===========================================================================
# Unit: stable_id
# ===========================================================================

def test_stable_id_deterministic():
    id1 = watcher.stable_id("https://example.com/foo", "Title A")
    id2 = watcher.stable_id("https://example.com/foo", "Title A")
    assert id1 == id2


def test_stable_id_different_urls():
    id1 = watcher.stable_id("https://a.com/1", "Same Title")
    id2 = watcher.stable_id("https://a.com/2", "Same Title")
    assert id1 != id2


def test_stable_id_length():
    assert len(watcher.stable_id("url", "title")) == 16


# ===========================================================================
# Unit: StateStore
# ===========================================================================

def test_state_new_is_empty(tmp_path):
    store = watcher.StateStore(tmp_path / "state.json")
    assert not store.is_seen("abc")


def test_state_round_trip(tmp_path):
    path = tmp_path / "state.json"
    store = watcher.StateStore(path)
    store.mark_seen("abc123")
    store.save()

    store2 = watcher.StateStore(path)
    assert store2.is_seen("abc123")
    assert not store2.is_seen("xyz")


def test_state_mark_seen(tmp_path):
    store = watcher.StateStore(tmp_path / "state.json")
    store.mark_seen("id1")
    assert store.is_seen("id1")
    assert not store.is_seen("id2")


# ===========================================================================
# Unit: RSS scraper
# ===========================================================================

def _mock_get(url, **kwargs):
    resp = MagicMock()
    resp.text = SAMPLE_RSS
    resp.ok = True
    resp.raise_for_status = lambda: None
    return resp


def test_rss_returns_matching_articles():
    with patch("requests.get", side_effect=_mock_get):
        articles = watcher.fetch_rss(
            "https://example.com/rss.xml",
            ["Michael Doran", "Mike Doran"],
            "example.com",
        )
    titles = [a.title for a in articles]
    assert "Iran Policy Update by Michael Doran" in titles
    assert "Another Piece — Mike Doran and colleagues" in titles
    # Unrelated article should NOT be included
    assert "Unrelated Article by Jane Smith" not in titles


def test_rss_excludes_unrelated():
    with patch("requests.get", side_effect=_mock_get):
        articles = watcher.fetch_rss(
            "https://example.com/rss.xml",
            ["Michael Doran", "Mike Doran"],
            "example.com",
        )
    assert all("Jane Smith" not in a.author_name for a in articles)


def test_rss_network_error_returns_empty():
    import requests as req_module
    with patch("requests.get", side_effect=req_module.RequestException("timeout")):
        articles = watcher.fetch_rss(
            "https://example.com/rss.xml",
            ["Michael Doran"],
            "example.com",
        )
    assert articles == []


# ===========================================================================
# Unit: HTML scraper
# ===========================================================================

def _mock_get_html(url, **kwargs):
    resp = MagicMock()
    resp.text = SAMPLE_HTML
    resp.ok = True
    resp.raise_for_status = lambda: None
    return resp


def test_html_finds_local_links():
    with patch("requests.get", side_effect=_mock_get_html):
        articles = watcher.fetch_html(
            "https://example.com/author-page",
            ["Michael Doran"],
            {},
        )
    urls = [a.url for a in articles]
    assert any("article/one" in u for u in urls)
    assert any("article/two" in u for u in urls)


def test_html_excludes_external_links():
    with patch("requests.get", side_effect=_mock_get_html):
        articles = watcher.fetch_html(
            "https://example.com/author-page",
            ["Michael Doran"],
            {},
        )
    assert not any("other.com" in a.url for a in articles)


def test_html_excludes_short_text_links():
    with patch("requests.get", side_effect=_mock_get_html):
        articles = watcher.fetch_html(
            "https://example.com/author-page",
            ["Michael Doran"],
            {},
        )
    # "X" link should be excluded (too short)
    assert not any(a.title == "X" for a in articles)


# ===========================================================================
# Unit: format_notification
# ===========================================================================

def test_format_notification_contains_title():
    a = watcher.Article(
        author_name="Michael Doran",
        title="Test Title",
        url="https://example.com/t",
        source="example.com",
        published="May 27, 2026",
    )
    msg = watcher.format_notification(a)
    assert "Test Title" in msg
    assert "Michael Doran" in msg
    assert "example.com" in msg
    assert "https://example.com/t" in msg
    assert "May 27, 2026" in msg


def test_format_notification_no_date():
    a = watcher.Article(
        author_name="Michael Doran",
        title="Test Title",
        url="https://example.com/t",
        source="example.com",
    )
    msg = watcher.format_notification(a)
    assert "📅" not in msg


# ===========================================================================
# Unit: send_telegram dry-run
# ===========================================================================

def test_send_telegram_dry_run_does_not_call_api():
    with patch("requests.post") as mock_post:
        watcher.send_telegram("token", "chat_id", "test message", dry_run=True)
    mock_post.assert_not_called()


def test_send_telegram_sends_message():
    mock_resp = MagicMock()
    mock_resp.ok = True
    mock_resp.raise_for_status = lambda: None
    with patch("requests.post", return_value=mock_resp) as mock_post:
        watcher.send_telegram("mytoken", "12345", "hello", dry_run=False)
    mock_post.assert_called_once()
    call_kwargs = mock_post.call_args
    assert "mytoken" in call_kwargs[0][0]  # URL contains token
    payload = call_kwargs[1]["json"]
    assert payload["chat_id"] == "12345"
    assert payload["text"] == "hello"


# ===========================================================================
# Integration: poll_once — new article triggers notification
# ===========================================================================

def _make_rss_response(xml):
    resp = MagicMock()
    resp.text = xml
    resp.ok = True
    resp.raise_for_status = lambda: None
    return resp


def test_poll_once_new_article_sends_notification(tmp_config, tmp_state, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "test-chat")
    monkeypatch.delenv("READWISE_TOKEN", raising=False)

    tg_post_resp = MagicMock()
    tg_post_resp.ok = True
    tg_post_resp.raise_for_status = lambda: None

    with (
        patch("requests.get", side_effect=lambda url, **kw: _make_rss_response(SAMPLE_RSS)),
        patch("requests.post", return_value=tg_post_resp) as mock_post,
        patch("watcher.load_env"),  # prevent .env from re-adding READWISE_TOKEN
    ):
        count = watcher.poll_once(tmp_config, tmp_state)

    assert count > 0
    assert mock_post.call_count == count

    # State file should exist after the run
    assert tmp_state.exists()
    state_data = json.loads(tmp_state.read_text())
    assert len(state_data["seen"]) == count


def test_poll_once_already_seen_no_notification(tmp_config, tmp_state, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "test-chat")

    tg_post_resp = MagicMock()
    tg_post_resp.ok = True
    tg_post_resp.raise_for_status = lambda: None

    # First run: seed the state
    with (
        patch("requests.get", side_effect=lambda url, **kw: _make_rss_response(SAMPLE_RSS)),
        patch("requests.post", return_value=tg_post_resp),
    ):
        first_count = watcher.poll_once(tmp_config, tmp_state)

    assert first_count > 0

    # Second run: same feed, no new articles
    with (
        patch("requests.get", side_effect=lambda url, **kw: _make_rss_response(SAMPLE_RSS)),
        patch("requests.post", return_value=tg_post_resp) as mock_post_second,
    ):
        second_count = watcher.poll_once(tmp_config, tmp_state)

    assert second_count == 0
    mock_post_second.assert_not_called()


def test_poll_once_dry_run_no_telegram(tmp_config, tmp_state, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "test-chat")

    with (
        patch("requests.get", side_effect=lambda url, **kw: _make_rss_response(SAMPLE_RSS)),
        patch("requests.post") as mock_post,
    ):
        count = watcher.poll_once(tmp_config, tmp_state, dry_run=True)

    assert count > 0
    mock_post.assert_not_called()  # dry-run: no Telegram calls
