"""Tests for the LLM call, organisation names in titles, and the USAspending.gov search.
Offline: the claude program and the register are replaced by stand-ins."""

import csv
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from pipeline import db, export, llm, organisations, search, usaspending


# --- llm.py ----------------------------------------------------------------

@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("prompt.txt").write_text("List organisations.", encoding="utf-8")
    monkeypatch.setenv("LLM_PROVIDER", "claude_code")
    monkeypatch.setenv("CLAUDE_CLI_PATH", "/fake/claude")
    return db.connect(tmp_path / "t.sqlite")


def fake_cli(monkeypatch, reply=None, exception=None):
    def run(command, **kwargs):
        if exception:
            raise exception
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(reply), stderr="")
    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize("reply, expected", [
    ({"is_error": False, "stop_reason": "end_turn", "structured_output": {"items": []},
      "usage": {"input_tokens": 5, "output_tokens": 7}, "modelUsage": {"claude-opus-5-5": {}},
      "total_cost_usd": 0.01}, "ok"),
    ({"is_error": False, "stop_reason": "refusal", "structured_output": None}, "refused"),
    ({"is_error": True, "result": "overloaded"}, "api_error"),
    ({"is_error": False, "stop_reason": "end_turn", "result": "plain text"}, "invalid_format"),
])
def test_every_llm_call_is_logged_with_its_outcome(conn, monkeypatch, reply, expected):
    fake_cli(monkeypatch, reply)
    outcome, answer, call_id = llm.ask_llm(conn, None, "test", "prompt.txt", "Headlines: x", {})
    row = conn.execute("SELECT * FROM llm_calls WHERE call_id = ?", (call_id,)).fetchone()
    assert outcome == expected == row["outcome"]
    assert row["input_text"] == "Headlines: x" and row["raw_answer"] == json.dumps(reply)
    assert len(row["prompt_sha256"]) == 64
    assert (answer is not None) == (expected == "ok")


def test_a_timeout_is_logged_too(conn, monkeypatch):
    fake_cli(monkeypatch, exception=subprocess.TimeoutExpired("claude", 1))
    outcome, answer, _ = llm.ask_llm(conn, None, "test", "prompt.txt", "x", {})
    assert outcome == "timeout" and answer is None


# --- organisations.py ------------------------------------------------------

@pytest.fixture
def run(conn):
    Path("terms.txt").write_text("a\n", encoding="utf-8")
    run_id = search.start_run(conn, {"search": {"terms_file": "terms.txt", "period_days": 90}},
                              datetime(2026, 12, 14, tzinfo=timezone.utc))
    return conn, run_id


ARTICLES = [{"link": "https://a.example/1", "title": "Rheinmetall's humanoid robot tested by US Army"},
            {"link": "https://a.example/2", "title": "Robots everywhere"}]


def test_names_are_checked_word_for_word_against_the_title(run):
    conn, run_id = run
    answer = {"items": [
        {"id": "H1", "organisations": [{"name_as_written": "Rheinmetall", "kind": "company"},
                                       {"name_as_written": "US Army", "kind": "military_or_government"},
                                       {"name_as_written": "Rheinmetall AG", "kind": "company"}]},
        {"id": "H2", "organisations": []}]}
    organisations.save_batch(conn, run_id, ARTICLES, "ok", answer, None)
    rows = {r["name_as_written"]: r["confirmed"] for r in organisations.mentions(conn, run_id)}
    assert rows == {"Rheinmetall": 1, "US Army": 1, "Rheinmetall AG": 0}   # "AG" is not in the title
    # Only confirmed names of organisations that can receive awards are searched
    assert organisations.names_to_search(conn, run_id) == ["Rheinmetall"]


def test_a_failed_call_or_a_skipped_headline_is_recorded_as_failed(run):
    conn, run_id = run
    organisations.save_batch(conn, run_id, ARTICLES, "ok",
                             {"items": [{"id": "H1", "organisations": []}]}, None)
    outcomes = dict(conn.execute("SELECT article_url, outcome FROM org_extraction").fetchall())
    assert outcomes == {"https://a.example/1": "ok", "https://a.example/2": "failed"}


def test_batch_text_numbers_the_headlines():
    assert organisations.batch_text(ARTICLES) == (
        "Headlines:\nH1: Rheinmetall's humanoid robot tested by US Army\nH2: Robots everywhere")


# --- usaspending.py --------------------------------------------------------

def test_names_are_compared_without_legal_form_case_or_punctuation():
    assert usaspending.comparable("GHOST ROBOTICS CORPORATION") == usaspending.comparable("Ghost Robotics")
    assert usaspending.comparable("Anduril Industries, Inc.") == "anduril industries"
    assert usaspending.comparable("Foundation") != usaspending.comparable("Robotics Foundation")


def register_answer(*names, has_next=False):
    return json.dumps({"results": [{"Recipient Name": n, "Award ID": f"W{i}", "Award Amount": 1000.0 * (i + 1),
                                    "Awarding Agency": "Department of Defense",
                                    "generated_internal_id": f"CONT_AWD_W{i}"} for i, n in enumerate(names)],
                       "page_metadata": {"hasNext": has_next}})


def test_only_exact_names_count_as_found_and_the_others_are_listed():
    outcome, _, exact, others, returned, capped = usaspending.read_answer(
        "Ghost Robotics", 200, register_answer("GHOST ROBOTICS CORPORATION", "GHOST ROBOTICS CAMP LLC"))
    assert outcome == "found" and len(exact) == 1 and others == ["GHOST ROBOTICS CAMP LLC"]
    assert returned == 2 and capped == 0


def test_no_exact_name_is_searched_not_found_and_errors_are_errors():
    assert usaspending.read_answer("Foundation", 200, register_answer("OPEN ROBOTICS FOUNDATION"))[0] \
        == "searched_not_found"
    # More results than read, none exact: inconclusive, never "not found"
    assert usaspending.read_answer("Foundation", 200, register_answer("OPEN ROBOTICS FOUNDATION", has_next=True))[0] \
        == "too_many_results"
    assert usaspending.read_answer("X", 500, "Server error")[0] == "error"
    assert usaspending.read_answer("X", 200, "<html>")[0] == "error"


def test_register_results_reach_organisations_csv(run, monkeypatch, tmp_path):
    conn, run_id = run
    hit = {"url_as_found": "https://a.example/1", "title_as_found": ARTICLES[0]["title"],
           "publisher_as_found": "a.example", "publisher_url": None, "date_as_found": "2026-12-01T00:00:00Z",
           "date_kind": "seen_by_gdelt", "language": "English", "source_country": "Germany"}
    search.save_query(conn, {"run_id": run_id, "channel": "gdelt", "term": "a", "query_sent": "a",
                             "window_start": "2026-09-16", "window_end": "2026-12-14", "outcome": "ok"}, [hit])
    search.merge_into_sources(conn, run_id)
    organisations.save_batch(conn, run_id, ARTICLES[:1], "ok", {"items": [{"id": "H1", "organisations": [
        {"name_as_written": "Rheinmetall", "kind": "company"},
        {"name_as_written": "US Army", "kind": "military_or_government"}]}]}, None)

    answers = {"contracts": register_answer("RHEINMETALL"), "idvs": register_answer(), "grants": register_answer()}
    def fake_fetch(url, data=None, headers=None, timeout=60):
        group = next(g for g, codes in usaspending.AWARD_GROUPS.items() if json.loads(data)["filters"]["award_type_codes"] == codes)
        return {"status": 200, "body": answers[group], "error": "", "final_url": url}
    monkeypatch.setattr(usaspending.web, "fetch", fake_fetch)
    usaspending.search_run(conn, run_id, organisations.names_to_search(conn, run_id),
                           {"storage": {"runs_dir": str(tmp_path / "runs")}, "usaspending": {"pause_seconds": 0}})

    # The award became a source of type trace
    assert conn.execute("SELECT source_type FROM sources WHERE found_via='usaspending'").fetchone()[0] == "trace"

    _, out = export.export_run(conn, run_id, tmp_path / "runs")
    orgs = {r["organisation"]: r for r in csv.DictReader(open(out / "organisations.csv", encoding="utf-8-sig"))}
    assert orgs["Rheinmetall"]["usaspending_result"] == "found" and orgs["Rheinmetall"]["awards_found"] == "1"
    assert orgs["Rheinmetall"]["award_links"] == "https://www.usaspending.gov/award/CONT_AWD_W0"
    assert orgs["Rheinmetall"]["usaspending_search_link"] == "https://www.usaspending.gov/keyword_search/Rheinmetall"
    assert orgs["US Army"]["usaspending_result"] == "not_searched"

    result = next(csv.DictReader(open(out / "results.csv", encoding="utf-8-sig")))
    assert result["organisations"] == "Rheinmetall | US Army" and result["searched_language"] == "English"
    assert "language" not in result and "source_country" not in result
    found_by = next(csv.DictReader(open(out / "found_by.csv", encoding="utf-8-sig")))
    assert found_by["language"] == "English" and found_by["source_country"] == "Germany"
    assert "1 found, 0 searched, not found, 0 inconclusive" in (out / "about_this_run.md").read_text(encoding="utf-8")
