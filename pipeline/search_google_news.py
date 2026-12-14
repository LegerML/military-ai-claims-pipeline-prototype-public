"""
search_google_news.py - asks Google News (its RSS search feed) for articles
matching one search term within one slice of time.

What to know about it:
  - it is not an official, documented service, and could change or stop;
  - it returns about 100 items per query, so the period is searched in
    slices (after:/before: in the query);
  - its links point to news.google.com, not to the publisher. They are
    resolved to the publisher's own address in a later step; until then
    the hits are kept but not yet merged into sources;
  - its date is the publication date.

This file only builds the question and reads the answer. Sending it, waiting
between requests and saving everything is done in search.py.
"""

import urllib.parse
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from email.utils import parsedate_to_datetime

FEED_URL = "https://news.google.com/rss/search"
MAX_ITEMS = 100  # about the most the feed returns for one query


def build_query(term, window_start, window_end):
    """Adds the slice of time to the term. Google treats `before:` as the
    day after the slice, so the slice's last day is included."""
    day_after = (date.fromisoformat(window_end) + timedelta(days=1)).isoformat()
    return f"{term} after:{window_start} before:{day_after}"


def build_url(query, language="en-US", country="US"):
    """The full web address of the feed for one query."""
    params = {
        "q": query,
        "hl": language,
        "gl": country,
        "ceid": f"{country}:{language.split('-')[0]}",
    }
    return FEED_URL + "?" + urllib.parse.urlencode(params)


def read_answer(http_status, body):
    """Reads the feed.

    Returns (outcome, error_note, hits), where outcome is one of
    ok, no_results, rate_limited, error, and hits is a list of dicts.
    """
    if http_status == 429:
        return "rate_limited", "Google News: too many requests", []
    if http_status != 200:
        return "error", f"HTTP {http_status}: {body.strip()[:200]}", []
    try:
        root = ET.fromstring(body)
    except ET.ParseError as error:
        return "error", f"not a valid feed: {error}", []
    items = root.findall("./channel/item")
    if not items:
        return "no_results", "", []
    hits = [hit_from_item(item) for item in items]
    return "ok", "", [h for h in hits if h["url_as_found"]]


def hit_from_item(item):
    """Keeps the fields of one feed item that the pipeline uses."""
    source = item.find("source")
    return {
        "url_as_found": (item.findtext("link") or "").strip(),
        # The title ends in " - <publisher>"; it is kept exactly as given.
        "title_as_found": item.findtext("title"),
        "publisher_as_found": source.text if source is not None else None,
        "publisher_url": source.get("url") if source is not None else None,
        "date_as_found": published_date(item.findtext("pubDate")),
        "date_kind": "published",
        "language": None,
        "source_country": None,
    }


def published_date(value):
    """'Tue, 29 Sep 2026 07:00:00 GMT' -> '2026-09-29T07:00:00Z'. Anything else is kept as given."""
    try:
        return parsedate_to_datetime(value).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return value


def windows(period_start, period_end, window_days):
    """Cuts the period into slices of `window_days` days (the last may be shorter).

    Returns a list of (first day, last day) pairs, as YYYY-MM-DD.
    """
    start, end = date.fromisoformat(period_start), date.fromisoformat(period_end)
    slices = []
    while start <= end:
        last = min(start + timedelta(days=window_days - 1), end)
        slices.append((start.isoformat(), last.isoformat()))
        start = last + timedelta(days=1)
    return slices
