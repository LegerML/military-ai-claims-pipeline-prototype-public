"""Tests for the result files (offline)."""

import csv
from datetime import datetime, timezone
from pathlib import Path

import pytest

from pipeline import db, export, search


def read(folder, name):
    with open(folder / name, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def hit(url, title="Robot “Alex” tested - The Paper", publisher="The Paper", day="2026-12-01"):
    return {"url_as_found": url, "title_as_found": title, "publisher_as_found": publisher,
            "publisher_url": "https://www.thepaper.example", "date_as_found": f"{day}T08:00:00Z",
            "date_kind": "published", "language": None, "source_country": None}


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """A run where term a finds articles 1 and 2, term b finds 1 and 3 (Google News),
    and one GDELT question was refused."""
    monkeypatch.chdir(tmp_path)
    Path("terms.txt").write_text("a\nb\n", encoding="utf-8")
    conn = db.connect(tmp_path / "t.sqlite")
    run_id = search.start_run(conn, {"search": {"terms_file": "terms.txt", "period_days": 90}},
                              datetime(2026, 12, 14, tzinfo=timezone.utc))

    def query(term, channel="google_news", outcome="ok"):
        return {"run_id": run_id, "channel": channel, "term": term, "query_sent": term,
                "window_start": "2026-09-16", "window_end": "2026-12-14", "outcome": outcome}

    search.save_query(conn, query("a"), [hit("https://g.example/1"), hit("https://g.example/2")])
    search.save_query(conn, query("b"), [hit("https://g.example/1"),
                                         hit("https://g.example/3", day="2026-10-05")])
    search.save_query(conn, query("a", channel="gdelt", outcome="rate_limited"), [])
    written, out = export.export_run(conn, run_id, tmp_path / "runs")
    return out, written


def test_results_has_one_row_per_article_with_its_terms(folder):
    out, written = folder
    rows = read(out, "results.csv")
    assert written["results.csv"] == 3 and written["found_by.csv"] == 4
    first = rows[0]                                   # found by most terms comes first
    assert first["terms_count"] == "2" and first["found_by_terms"] == "a | b"
    assert first["title"] == "Robot “Alex” tested"    # Google News ' - publisher' removed
    assert first["publisher_domain"] == "thepaper.example"
    assert first["date"] == "2026-12-01" and first["date_kind"] == "published"
    assert first["link_kind"] == "google_news_not_resolved" and first["link_note"] == "not yet tried"


def test_files_link_through_their_ids(folder):
    out, _ = folder
    article_ids = {r["article_id"] for r in read(out, "results.csv")}
    query_ids = {r["query_id"] for r in read(out, "search_log.csv")}
    for link in read(out, "found_by.csv"):
        assert link["article_id"] in article_ids and link["query_id"] in query_ids


def test_by_term_shows_what_only_one_term_found_and_failures(folder):
    out, _ = folder
    rows = {r["term"]: r for r in read(out, "by_term.csv")}
    assert rows["a"]["articles_total"] == "2" and rows["a"]["articles_only_this_term"] == "1"
    assert rows["b"]["articles_only_this_term"] == "1"
    assert rows["a"]["queries_failed_gdelt"] == "1"


def test_by_week_lists_every_week_including_empty_ones(folder):
    out, _ = folder
    weeks = read(out, "by_week.csv")
    assert weeks[0]["week_start"] == "2026-09-14"     # Monday of the first day of the period
    assert len(weeks) == 14
    assert sum(int(w["articles_total"]) for w in weeks) == 3
    assert any(w["articles_total"] == "0" for w in weeks)


def test_every_column_of_every_file_is_in_the_codebook(folder):
    out, _ = folder
    documented = {(r["file"], r["column"]) for r in read(out, "codebook.csv")}
    for name in export.FILES:
        with open(out / name, encoding="utf-8-sig", newline="") as f:
            header = next(csv.reader(f))
        for column in header:
            assert (name, column) in documented, f"{name}: {column} is not in the codebook"


def test_files_open_correctly_in_excel_and_the_note_is_written(folder):
    out, _ = folder
    assert (out / "results.csv").read_bytes().startswith(b"\xef\xbb\xbf")   # byte-order mark
    note = (out / "about_this_run.md").read_text(encoding="utf-8")
    assert "3 different articles" in note and "refused or failed" in note


def test_article_id_is_stable():
    assert export.article_id("https://a.example/1") == export.article_id("https://a.example/1")
    assert export.article_id("https://a.example/1") != export.article_id("https://a.example/2")
