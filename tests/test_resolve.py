"""Tests for resolving Google News links (offline: Google is replaced by stand-ins)."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from pipeline import db, export, resolve_google_news as rgn, search

GN = "https://news.google.com/rss/articles/CBMiABC?oc=5"


def test_article_code_is_taken_from_the_link():
    assert rgn.article_code(GN) == "CBMiABC"


def test_consent_page_is_recognised():
    assert rgn.is_consent_page("https://consent.google.com/m?continue=...", "")
    assert rgn.is_consent_page("https://news.google.com/x", '<form action="https://consent.google.com/save">')
    assert not rgn.is_consent_page("https://news.google.com/articles/CBMiABC", "<html></html>")


def test_signature_and_timestamp_are_read_from_the_page():
    html = '<c-wiz><div jscontroller="x" data-n-a-sg="AbC_123" data-n-a-ts="1765700000"></div></c-wiz>'
    assert rgn.read_page_values(html) == ("AbC_123", "1765700000")
    assert rgn.read_page_values("<html>nothing here</html>") is None


def test_request_carries_the_code_timestamp_and_signature():
    import urllib.parse
    form = urllib.parse.unquote(rgn.build_request("CBMiABC", "1765700000", "AbC_123")[len("f.req="):])
    question = json.loads(json.loads(form)[0][0][1])
    assert question[0] == "garturlreq" and question[2:] == ["CBMiABC", 1765700000, "AbC_123"]


def answer_with(url):
    inner = json.dumps(["garturlres", url, 1])
    return ")]}'\n\n" + json.dumps([["wrb.fr", "Fbv4je", inner, None, None, None, "generic"],
                                     ["di", 42], ["af.httprm", 41, "123", 2]])


def test_address_is_read_from_the_answer_and_google_addresses_are_refused():
    assert rgn.read_answer(answer_with("https://www.reuters.com/a/b")) == "https://www.reuters.com/a/b"
    assert rgn.read_answer(answer_with("https://news.google.com/x")) is None
    assert rgn.read_answer("not an answer") is None


@pytest.fixture
def run(tmp_path, monkeypatch):
    """A run with two Google News links and one GDELT article; GN link 1 is the same
    article as the GDELT one."""
    monkeypatch.chdir(tmp_path)
    Path("terms.txt").write_text("a\n", encoding="utf-8")
    conn = db.connect(tmp_path / "t.sqlite")
    run_id = search.start_run(conn, {"search": {"terms_file": "terms.txt", "period_days": 90}},
                              datetime(2026, 12, 14, tzinfo=timezone.utc))

    def hit(url, kind):
        return {"url_as_found": url, "title_as_found": "T - P", "publisher_as_found": "P",
                "publisher_url": "https://p.example", "date_as_found": "2026-12-01T08:00:00Z",
                "date_kind": kind, "language": None, "source_country": None}

    def query(channel):
        return {"run_id": run_id, "channel": channel, "term": "a", "query_sent": "a",
                "window_start": "2026-09-16", "window_end": "2026-12-14", "outcome": "ok"}

    search.save_query(conn, query("google_news"), [hit(GN, "published"),
                                                   hit(GN.replace("ABC", "XYZ"), "published")])
    search.save_query(conn, query("gdelt"), [hit("https://p.example/story", "seen_by_gdelt")])
    search.merge_into_sources(conn, run_id)
    return conn, run_id, tmp_path


SETTINGS = {"resolve": {"pause_seconds": 0, "stop_after_consent_pages": 3, "wait_after_rate_limit": 0}}


def test_resolved_link_merges_with_the_same_article_from_gdelt(run):
    conn, run_id, tmp = run
    fake = {GN: ("resolved", "https://p.example/story", ""),
            GN.replace("ABC", "XYZ"): ("failed", None, "no publisher address")}
    tally = rgn.resolve_run(conn, run_id, SETTINGS, resolve=lambda link: fake[link])
    search.merge_into_sources(conn, run_id)
    assert tally == {"resolved": 1, "failed": 1}
    assert conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 1   # one article, two channels

    _, out = export.export_run(conn, run_id, tmp / "runs")
    rows = {r["link"]: r for r in __import__("csv").DictReader(open(out / "results.csv", encoding="utf-8-sig"))}
    assert rows["https://p.example/story"]["found_via"] == "GDELT + Google News"
    unresolved = rows[GN.replace("ABC", "XYZ")]
    assert unresolved["link_kind"] == "google_news_not_resolved"
    assert unresolved["link_note"] == "failed: no publisher address"


def test_step_stops_after_repeated_consent_pages_and_tries_again_later(run):
    conn, run_id, _ = run
    settings = {"resolve": {"pause_seconds": 0, "stop_after_consent_pages": 1, "wait_after_rate_limit": 0}}
    tally = rgn.resolve_run(conn, run_id, settings,
                            resolve=lambda link: ("consent_page", None, "consent page"))
    assert tally == {"consent_page": 1, "not_tried": 1}
    # Nothing was resolved, so both links are tried again next time
    assert len(rgn.links_to_resolve(conn, run_id)) == 2
    tally = rgn.resolve_run(conn, run_id, SETTINGS,
                            resolve=lambda link: ("resolved", "https://p.example/" + link[-8:], ""))
    assert tally == {"resolved": 2}
    assert rgn.links_to_resolve(conn, run_id) == []
