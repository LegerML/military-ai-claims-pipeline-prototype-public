"""
search_gdelt.py - asks the GDELT news database for articles matching one search term.

GDELT DOC 2.0 API: https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/
What to know about it:
  - it searches only the last 3 months;
  - it returns at most 250 articles per query;
  - it asks for at most one request every 5 seconds, and answers
    "Please limit requests..." (HTTP 429) otherwise;
  - errors in a query come back as plain text, sometimes with HTTP 200;
  - its date is the moment GDELT *saw* the article, not when it was published.

This file only builds the question and reads the answer. Sending it, waiting
between requests and saving everything is done in search.py.
"""

import json
import re
import urllib.parse
from datetime import datetime

API_URL = "https://api.gdeltproject.org/api/v2/doc/doc"

# Two words joined by OR, each a "quoted phrase" or a single word, e.g. procurement OR tender
OR_GROUP = re.compile(r'(?:"[^"]+"|[^\s()"]+)(?:\s+OR\s+(?:"[^"]+"|[^\s()"]+))+')


def build_query(term, language="english"):
    """Turns a search term into a GDELT query.

    GDELT needs brackets around words joined by OR, and the language is
    added as a filter. Example:
        '"humanoid robot" procurement OR tender'
        -> '"humanoid robot" (procurement OR tender) sourcelang:english'
    """
    query = OR_GROUP.sub(lambda m: f"({m.group(0)})", term)
    query = query.replace("((", "(").replace("))", ")")  # if the term already had brackets
    return f"{query} sourcelang:{language}"


def build_url(query, start_date, end_date, max_records):
    """The full web address for one query over one period (dates as YYYY-MM-DD)."""
    params = {
        "query": query,
        "mode": "ArtList",
        "format": "json",
        "maxrecords": str(max_records),
        "sort": "DateDesc",
        "startdatetime": start_date.replace("-", "") + "000000",
        "enddatetime": end_date.replace("-", "") + "235959",
    }
    return API_URL + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def read_answer(http_status, body):
    """Reads GDELT's answer.

    Returns (outcome, error_note, hits), where outcome is one of
    ok, no_results, rate_limited, error, and hits is a list of dicts.
    """
    text = body.strip()
    if http_status == 429 or text.startswith("Please limit requests"):
        return "rate_limited", "GDELT: too many requests", []
    if http_status != 200:
        return "error", f"HTTP {http_status}: {text[:200]}", []
    if not text or text == "{}":
        return "no_results", "", []
    try:
        # strict=False lets through stray control characters in titles,
        # which GDELT sometimes sends.
        data = json.loads(text, strict=False)
    except json.JSONDecodeError:
        # Not JSON: GDELT explains a problem with the query in plain text.
        return "error", f"not JSON: {text[:200]}", []
    articles = data.get("articles") or []
    if not articles:
        return "no_results", "", []
    return "ok", "", [hit_from_article(a) for a in articles if a.get("url")]


def hit_from_article(article):
    """Keeps the fields of one GDELT article that the pipeline uses."""
    return {
        "url_as_found": article["url"],
        "title_as_found": article.get("title"),
        "publisher_as_found": article.get("domain"),
        "publisher_url": None,
        "date_as_found": seen_date(article.get("seendate")),
        "date_kind": "seen_by_gdelt",
        "language": article.get("language"),
        "source_country": article.get("sourcecountry"),
    }


def seen_date(value):
    """'20261201T120000Z' -> '2026-12-01T12:00:00Z'. Anything else is kept as given."""
    try:
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return value
