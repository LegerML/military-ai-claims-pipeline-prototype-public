"""
Tests for the search stage. They run offline, on saved or hand-made answers:
    .venv/bin/python -m pytest
"""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from pipeline import db, search, search_gdelt, search_google_news

FIXTURES = Path(__file__).parent / "fixtures"


# --- GDELT -----------------------------------------------------------------

def test_gdelt_query_puts_brackets_around_or_and_adds_language():
    assert (search_gdelt.build_query('"humanoid robot" procurement OR tender')
            == '"humanoid robot" (procurement OR tender) sourcelang:english')
    assert (search_gdelt.build_query('"humanoid robot" military')
            == '"humanoid robot" military sourcelang:english')
    # A term that already has brackets keeps one pair
    assert (search_gdelt.build_query('robot (army OR navy)')
            == 'robot (army OR navy) sourcelang:english')


def test_gdelt_url_covers_the_whole_period():
    url = search_gdelt.build_url("x", "2026-09-16", "2026-12-14", 250)
    assert "startdatetime=20260916000000" in url and "enddatetime=20261214235959" in url
    assert "maxrecords=250" in url and "mode=ArtList" in url


def test_gdelt_answer_with_articles():
    body = (FIXTURES / "gdelt_artlist_handmade.json").read_text(encoding="utf-8")
    outcome, note, hits = search_gdelt.read_answer(200, body)
    assert outcome == "ok" and note == ""
    assert [h["url_as_found"] for h in hits] == ["https://example.org/news/humanoid-army-test",
                                                 "https://example.com/defense/bipedal"]
    assert hits[0]["date_as_found"] == "2026-12-01T12:00:00Z"
    assert hits[0]["date_kind"] == "seen_by_gdelt"
    assert hits[0]["publisher_as_found"] == "example.org"


def test_gdelt_answer_with_a_stray_control_character_is_still_read():
    body = '{"articles": [{"url": "https://a.example/x", "title": "bad\x01title"}]}'
    outcome, _, hits = search_gdelt.read_answer(200, body)
    assert outcome == "ok" and len(hits) == 1


@pytest.mark.parametrize("status, body, expected", [
    (429, "Please limit requests to one every 5 seconds", "rate_limited"),
    (200, "Please limit requests to one every 5 seconds", "rate_limited"),
    (200, "{}", "no_results"),
    (200, "", "no_results"),
    (200, '{"articles": []}', "no_results"),
    (200, "The specified phrase is too short.", "error"),   # GDELT explains query errors in plain text
    (500, "Internal error", "error"),
])
def test_gdelt_answers_that_are_not_articles(status, body, expected):
    outcome, _, hits = search_gdelt.read_answer(status, body)
    assert outcome == expected and hits == []


# --- Google News -----------------------------------------------------------

def test_google_news_query_includes_the_last_day_of_the_slice():
    assert (search_google_news.build_query('"humanoid robot" army', "2026-09-16", "2026-10-15")
            == '"humanoid robot" army after:2026-09-16 before:2026-10-16')


def test_google_news_slices_cover_the_period_without_gaps_or_overlaps():
    slices = search_google_news.windows("2026-09-16", "2026-12-14", 30)
    assert slices == [("2026-09-16", "2026-10-15"), ("2026-10-16", "2026-11-14"),
                      ("2026-11-15", "2026-12-14")]


def test_google_news_answer_from_a_saved_feed():
    body = (FIXTURES / "google_news_two_items.xml").read_text(encoding="utf-8")
    outcome, _, hits = search_google_news.read_answer(200, body)
    assert outcome == "ok" and len(hits) == 2
    first = hits[0]
    assert first["url_as_found"].startswith("https://news.google.com/rss/articles/")
    assert first["date_as_found"] == "2026-09-29T07:00:00Z"
    assert first["date_kind"] == "published"
    assert first["publisher_url"] == "https://www.war.gov"


@pytest.mark.parametrize("status, body, expected", [
    (429, "", "rate_limited"),
    (503, "Service Unavailable", "error"),
    (200, "<html>not a feed", "error"),
    (200, "<rss><channel></channel></rss>", "no_results"),
])
def test_google_news_answers_that_are_not_items(status, body, expected):
    outcome, _, hits = search_google_news.read_answer(status, body)
    assert outcome == expected and hits == []


# --- Runs, queries, hits, sources -----------------------------------------

@pytest.fixture
def setup(tmp_path, monkeypatch):
    """An empty database and a terms file in a temporary folder."""
    monkeypatch.chdir(tmp_path)
    Path("terms.txt").write_text('# comment\n"humanoid robot" army\n\nhumanoid "armed forces"\n',
                                 encoding="utf-8")
    settings = {"search": {"terms_file": "terms.txt", "period_days": 90,
                           "channels": ["gdelt", "google_news"]}}
    return db.connect(tmp_path / "test.sqlite"), settings


def test_terms_file_skips_comments_and_blank_lines(setup):
    assert search.read_terms("terms.txt") == ['"humanoid robot" army', 'humanoid "armed forces"']


def test_new_run_covers_the_last_90_days(setup):
    conn, settings = setup
    now = datetime(2026, 12, 14, 16, 30, tzinfo=timezone.utc)
    run_id = search.start_run(conn, settings, now)
    run = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert run_id == "run-20261214-163000"
    assert (run["period_start"], run["period_end"]) == ("2026-09-16", "2026-12-14")


def test_a_changed_terms_file_stops_a_new_run(setup):
    conn, settings = setup
    search.start_run(conn, settings, datetime(2026, 12, 14, tzinfo=timezone.utc))
    Path("terms.txt").write_text('"humanoid robot" navy\n', encoding="utf-8")
    with pytest.raises(SystemExit, match="has changed"):
        search.start_run(conn, settings, datetime(2026, 12, 15, tzinfo=timezone.utc))


def _record(run_id, channel="gdelt", outcome="ok"):
    return {"run_id": run_id, "channel": channel, "term": "t", "query_sent": "t",
            "window_start": "2026-09-16", "window_end": "2026-12-14", "outcome": outcome}


def _hit(url):
    return {"url_as_found": url, "title_as_found": "title", "publisher_as_found": "p",
            "publisher_url": None, "date_as_found": None, "date_kind": "seen_by_gdelt",
            "language": None, "source_country": None}


def test_saving_the_same_query_twice_counts_nothing_twice(setup):
    conn, settings = setup
    run_id = search.start_run(conn, settings, datetime(2026, 12, 14, tzinfo=timezone.utc))
    search.save_query(conn, _record(run_id, outcome="rate_limited"), [])
    search.save_query(conn, _record(run_id), [_hit("https://a.example/1"), _hit("https://a.example/1")])
    search.save_query(conn, _record(run_id), [_hit("https://a.example/1")])
    assert conn.execute("SELECT COUNT(*) FROM queries").fetchone()[0] == 1
    assert conn.execute("SELECT outcome FROM queries").fetchone()[0] == "ok"
    assert conn.execute("SELECT COUNT(*) FROM hits").fetchone()[0] == 1
    assert search.already_done(conn, run_id, "gdelt", "t", "2026-09-16")


def test_merge_makes_one_source_per_address_and_leaves_google_news_links(setup):
    conn, settings = setup
    run_id = search.start_run(conn, settings, datetime(2026, 12, 14, tzinfo=timezone.utc))
    search.save_query(conn, _record(run_id), [_hit("https://a.example/1"), _hit("https://b.example/2")])
    other = {**_record(run_id), "term": "u"}
    search.save_query(conn, other, [_hit("https://a.example/1")])            # same article, other term
    search.save_query(conn, _record(run_id, channel="google_news"),
                      [_hit("https://news.google.com/rss/articles/CBMi123")])
    search.merge_into_sources(conn, run_id)
    assert conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM hits WHERE source_id IS NULL").fetchone()[0] == 1
    assert {r[0] for r in conn.execute("SELECT source_type FROM sources")} == {"presentation"}


def test_a_hit_cannot_point_to_a_query_that_does_not_exist(setup):
    conn, _ = setup
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO hits (query_id, url_as_found) VALUES (999, 'https://x.example')")
