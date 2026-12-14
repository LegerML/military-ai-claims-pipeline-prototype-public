"""
search.py - part A, step 1: search both news channels with the fixed search terms.

For every term, every channel and every slice of the period it:
  1. sends one query, keeping to each channel's request limits;
  2. saves the raw answer under data/runs/<run_id>/raw/;
  3. records the query and its outcome (also when it failed) in the `queries` table;
  4. records every item of the answer in the `hits` table.
Then it merges hits into `sources` by exact web address. Google News hits
wait for a later step that resolves their links to the publisher's address.

Running it again on the same run only sends the queries that are still
missing or failed; nothing is counted twice.
"""

import hashlib
import json
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pipeline import search_gdelt, search_google_news, web

SOURCE_TYPE = {"gdelt": "presentation", "google_news": "presentation"}  # news channels: made for attention


# ---------------------------------------------------------------------------
# Search terms and runs
# ---------------------------------------------------------------------------

def read_terms(path):
    """Reads the search-terms file: one term per line; # starts a comment line."""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]


def file_sha256(path):
    """A fingerprint of a file: it changes if a single character changes."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def check_terms_unchanged(conn, terms_file, sha):
    """Stops if an earlier run used a file of the same name with other contents.

    A terms file is frozen once used, so that every result can be traced to
    the exact terms that found it. A changed list needs a new file name.
    """
    row = conn.execute(
        "SELECT run_id, terms_sha256 FROM runs WHERE terms_file = ? AND terms_sha256 != ?",
        (terms_file, sha)).fetchone()
    if row:
        raise SystemExit(
            f"{terms_file} has changed since run {row['run_id']} used it.\n"
            f"Save the new terms under a new name (e.g. search_terms_v2.txt) "
            f"and set it in config/settings.toml.")


def git_commit():
    """The version of the code, with '+changes' if some files are not yet committed."""
    try:
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                                capture_output=True, text=True, check=True).stdout.strip()
        changed = subprocess.run(["git", "status", "--porcelain"],
                                 capture_output=True, text=True, check=True).stdout.strip()
        return commit + ("+changes" if changed else "")
    except Exception:
        return "unknown"


def start_run(conn, settings, now=None):
    """Creates a new run row and returns its id. The period ends today (UTC)."""
    now = now or datetime.now(timezone.utc)
    terms_file = settings["search"]["terms_file"]
    sha = file_sha256(terms_file)
    check_terms_unchanged(conn, terms_file, sha)
    run_id = now.strftime("run-%Y%m%d-%H%M%S")
    period_end = now.date()
    period_start = period_end - timedelta(days=settings["search"]["period_days"] - 1)
    conn.execute(
        "INSERT INTO runs (run_id, started_at, git_commit, settings_json, terms_file,"
        " terms_sha256, period_start, period_end) VALUES (?,?,?,?,?,?,?,?)",
        (run_id, now.strftime("%Y-%m-%dT%H:%M:%SZ"), git_commit(), json.dumps(settings),
         terms_file, sha, period_start.isoformat(), period_end.isoformat()))
    conn.commit()
    return run_id


# ---------------------------------------------------------------------------
# One query: send, save, record
# ---------------------------------------------------------------------------

def already_done(conn, run_id, channel, term, window_start):
    """True if this query already has a usable answer in this run."""
    row = conn.execute(
        "SELECT outcome FROM queries WHERE run_id=? AND channel=? AND term=? AND window_start=?",
        (run_id, channel, term, window_start)).fetchone()
    return row is not None and row["outcome"] in ("ok", "no_results")


def save_query(conn, record, hits):
    """Writes one query and its hits. A query that failed before is overwritten."""
    columns = ", ".join(record)
    marks = ", ".join("?" for _ in record)
    updates = ", ".join(f"{c}=excluded.{c}" for c in record)
    conn.execute(
        f"INSERT INTO queries ({columns}) VALUES ({marks}) "
        f"ON CONFLICT (run_id, channel, term, window_start) DO UPDATE SET {updates}",
        list(record.values()))
    query_id = conn.execute(
        "SELECT query_id FROM queries WHERE run_id=? AND channel=? AND term=? AND window_start=?",
        (record["run_id"], record["channel"], record["term"], record["window_start"])
    ).fetchone()["query_id"]
    for hit in hits:
        conn.execute(
            "INSERT OR IGNORE INTO hits (query_id, url_as_found, title_as_found, publisher_as_found,"
            " publisher_url, date_as_found, date_kind, language, source_country)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (query_id, hit["url_as_found"], hit["title_as_found"], hit["publisher_as_found"],
             hit["publisher_url"], hit["date_as_found"], hit["date_kind"], hit["language"],
             hit["source_country"]))
    conn.commit()


def send(channel, url, raw_path, retry_waits=()):
    """Sends one query, waiting and trying again after a "too many requests" answer.

    Saves the last raw answer to `raw_path`. Returns (http_status, body, error_note, sent_at).
    """
    for wait in [0, *retry_waits]:
        if wait:
            print(f"    {channel} asked us to slow down; waiting {wait} s and trying again")
            time.sleep(wait)
        sent_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        status, body, error = web.get(url)
        if status != 429 and not body.lstrip().startswith("Please limit requests"):
            break
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_path.write_text(body, encoding="utf-8")
    return status, body, error, sent_at


# ---------------------------------------------------------------------------
# The two channels
# ---------------------------------------------------------------------------

def search_gdelt_all(conn, run, terms, settings, raw_dir):
    """One GDELT query per term over the whole period (GDELT keeps only 3 months)."""
    cfg = settings["gdelt"]
    refused_in_a_row = 0
    for number, term in enumerate(terms, start=1):
        start, end = run["period_start"], run["period_end"]
        if already_done(conn, run["run_id"], "gdelt", term, start):
            continue
        query = search_gdelt.build_query(term)
        url = search_gdelt.build_url(query, start, end, cfg["max_records"])
        record = {"run_id": run["run_id"], "channel": "gdelt", "term": term, "query_sent": query,
                  "window_start": start, "window_end": end, "request_url": url}

        if refused_in_a_row >= cfg["stop_after_rate_limited"]:
            # Keep asking would only prolong the block. The query is recorded as
            # not sent; running the same run again later sends it.
            save_query(conn, {**record, "outcome": "not_sent",
                              "error_note": "stopped: GDELT refused several queries in a row"}, [])
            continue

        raw_path = raw_dir / "gdelt" / f"term{number:02d}.json"
        status, body, error, sent_at = send("GDELT", url, raw_path, cfg["retry_waits"])
        outcome, note, hits = search_gdelt.read_answer(status, body)
        if status is None:
            outcome, note = "error", error
        save_query(conn, {**record, "sent_at": sent_at, "http_status": status, "outcome": outcome,
                          "error_note": note, "items": len(hits),
                          "capped": int(len(hits) >= cfg["max_records"]),
                          "raw_file": str(raw_path)}, hits)
        print(f"  GDELT        {outcome:<12} {len(hits):>4} hits   {term}")
        refused_in_a_row = refused_in_a_row + 1 if outcome == "rate_limited" else 0
        time.sleep(cfg["pause_seconds"])


def search_google_news_all(conn, run, terms, settings, raw_dir):
    """One Google News query per term and per slice of the period."""
    cfg = settings["google_news"]
    slices = search_google_news.windows(run["period_start"], run["period_end"], cfg["window_days"])
    for number, term in enumerate(terms, start=1):
        for start, end in slices:
            if already_done(conn, run["run_id"], "google_news", term, start):
                continue
            query = search_google_news.build_query(term, start, end)
            url = search_google_news.build_url(query, cfg["language"], cfg["country"])
            raw_path = raw_dir / "google_news" / f"term{number:02d}_{start}.xml"
            status, body, error, sent_at = send("Google News", url, raw_path)
            outcome, note, hits = search_google_news.read_answer(status, body)
            if status is None:
                outcome, note = "error", error
            save_query(conn, {"run_id": run["run_id"], "channel": "google_news", "term": term,
                              "query_sent": query, "window_start": start, "window_end": end,
                              "request_url": url, "sent_at": sent_at, "http_status": status,
                              "outcome": outcome, "error_note": note, "items": len(hits),
                              "capped": int(len(hits) >= search_google_news.MAX_ITEMS),
                              "raw_file": str(raw_path)}, hits)
            print(f"  Google News  {outcome:<12} {len(hits):>4} hits   {term}  [{start} to {end}]")
            time.sleep(cfg["pause_seconds"])


# ---------------------------------------------------------------------------
# Merge hits into sources
# ---------------------------------------------------------------------------

def merge_into_sources(conn, run_id):
    """Links every hit that has a publisher's address to one source, by exact address.

    GDELT gives the publisher's address directly. A Google News hit gets one
    only once its link is resolved (resolve_google_news.py); until then it is
    left unmerged. An article found through both channels becomes one source.
    """
    rows = conn.execute(
        """SELECT h.hit_id, h.title_as_found, q.channel,
                  CASE WHEN q.channel = 'google_news' THEN r.publisher_url
                       ELSE h.url_as_found END AS address
           FROM hits h JOIN queries q ON q.query_id = h.query_id
           LEFT JOIN link_resolutions r
                  ON r.google_news_link = h.url_as_found AND r.outcome = 'resolved'
           WHERE q.run_id = ? AND h.source_id IS NULL
           ORDER BY h.hit_id""", (run_id,)).fetchall()
    for row in rows:
        if not row["address"]:
            continue  # a Google News link that is not resolved (yet)
        conn.execute(
            "INSERT OR IGNORE INTO sources (url, found_via, source_type, first_run_id, title)"
            " VALUES (?,?,?,?,?)",
            (row["address"], row["channel"], SOURCE_TYPE[row["channel"]], run_id,
             row["title_as_found"]))
        source_id = conn.execute("SELECT source_id FROM sources WHERE url = ?",
                                 (row["address"],)).fetchone()["source_id"]
        conn.execute("UPDATE hits SET source_id = ? WHERE hit_id = ?", (source_id, row["hit_id"]))
    conn.commit()


# ---------------------------------------------------------------------------
# Counts
# ---------------------------------------------------------------------------

def counts(conn, run_id):
    """How many queries, hits and unique links per channel and term, including failures."""
    rows = conn.execute(
        """
        SELECT q.channel, q.term,
               COUNT(DISTINCT q.query_id)                                        AS queries,
               COUNT(DISTINCT CASE WHEN q.outcome='ok' THEN q.query_id END)        AS ok,
               COUNT(DISTINCT CASE WHEN q.outcome='no_results' THEN q.query_id END) AS no_results,
               COUNT(DISTINCT CASE WHEN q.outcome IN ('rate_limited','error','not_sent')
                                   THEN q.query_id END)                          AS refused_or_failed,
               COUNT(DISTINCT CASE WHEN q.capped=1 THEN q.query_id END)          AS capped,
               COUNT(h.hit_id)                                                   AS hits,
               COUNT(DISTINCT h.url_as_found)                                    AS unique_links
        FROM queries q LEFT JOIN hits h ON h.query_id = q.query_id
        WHERE q.run_id = ?
        GROUP BY q.channel, q.term
        ORDER BY q.channel, MIN(q.query_id)
        """, (run_id,)).fetchall()
    return [dict(r) for r in rows]


def totals(conn, run_id):
    """Totals per channel, plus the number of sources so far (unique publisher addresses)."""
    per_channel = {}
    for row in conn.execute(
            "SELECT q.channel, COUNT(h.hit_id) AS hits, COUNT(DISTINCT h.url_as_found) AS unique_links,"
            " COUNT(DISTINCT h.source_id) AS sources FROM queries q"
            " LEFT JOIN hits h ON h.query_id = q.query_id WHERE q.run_id = ? GROUP BY q.channel",
            (run_id,)):
        per_channel[row["channel"]] = dict(row)
    return per_channel


# ---------------------------------------------------------------------------
# The stage
# ---------------------------------------------------------------------------

def run_search(conn, settings, run_id=None):
    """Runs the search stage. Starts a new run, or finishes `run_id` if given."""
    if run_id is None:
        run_id = start_run(conn, settings)
        print(f"New run: {run_id}")
    run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if run is None:
        raise SystemExit(f"No run called {run_id} in the database.")
    terms = read_terms(run["terms_file"])
    if file_sha256(run["terms_file"]) != run["terms_sha256"]:
        raise SystemExit(f"{run['terms_file']} has changed since {run_id} started.")
    print(f"Period: {run['period_start']} to {run['period_end']}; {len(terms)} terms")

    raw_dir = Path(settings["storage"]["runs_dir"]) / run_id / "raw"
    if "gdelt" in settings["search"]["channels"]:
        search_gdelt_all(conn, run, terms, settings, raw_dir)
    if "google_news" in settings["search"]["channels"]:
        search_google_news_all(conn, run, terms, settings, raw_dir)

    merge_into_sources(conn, run_id)
    conn.execute("UPDATE runs SET finished_at = ? WHERE run_id = ?",
                 (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), run_id))
    conn.commit()
    return run_id
