"""
usaspending.py - part A, step 8: search each organisation name in USAspending.gov,
the register of US federal awards (contracts, IDVs and grants).

HOW THE CODE SEARCHES: through the official, open API (api.usaspending.gov). It
answers scripts and needs no key: https://api.usaspending.gov/docs/endpoints

NOTE FOR AN AGENT OR A PERSON CHECKING A RESULT BY HAND: use a real web browser
(for example Claude in Chrome, or your own browser). The website www.usaspending.gov
is a JavaScript app: a script that downloads its pages gets an empty shell, and
automated visits can be blocked as bots. Open the links in organisations.csv
(usaspending_search_link, award_links) in the browser instead.

What a result means:
    found               at least one award to a recipient with exactly this name
                        (legal forms such as Inc, LLC, Corporation and punctuation are ignored:
                        "Ghost Robotics" matches "GHOST ROBOTICS CORPORATION")
    searched_not_found  no award under exactly this name, in this register, on this date.
                        This is NOT proof that there is no government contract: the legal name
                        can differ, Defense contracts appear about 90 days late, and other
                        transactions (OTAs) and subcontracts are not covered.
    too_many_results    more recipients contain the name than were read (100 per kind of award),
                        and none of those read has exactly this name: inconclusive, because an
                        exact match may be among the rest. Common for short names (e.g. "Ford").
    error               the register could not be searched; the note says why.
Recipients whose name contains the search text but is not an exact match are listed
for a person to check (similar_recipient_names), never counted as found.
Every award found also becomes a source of type "trace" (an administrative record).
"""

import json
import re
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from pipeline import web

API_URL = "https://api.usaspending.gov/api/v2/search/spending_by_award/"
WEBSITE_SEARCH = "https://www.usaspending.gov/keyword_search/"
WEBSITE_AWARD = "https://www.usaspending.gov/award/"
EARLIEST_DATE = "2007-10-01"  # the API searches from this date on

# The API does not allow different kinds of award in one search, so each kind is searched apart.
AWARD_GROUPS = {
    "contracts": ["A", "B", "C", "D"],
    "idvs": ["IDV_A", "IDV_B", "IDV_B_A", "IDV_B_B", "IDV_B_C", "IDV_C", "IDV_D", "IDV_E"],
    "grants": ["02", "03", "04", "05"],
}
FIELDS = ["Award ID", "Recipient Name", "Award Amount", "Awarding Agency", "Awarding Sub Agency",
          "Start Date", "End Date", "Description", "generated_internal_id"]
LIMIT = 100  # awards read per search; more are marked "capped"

LEGAL_FORMS = {"inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation", "co",
               "company", "plc", "gmbh", "ag", "sa", "lp", "llp", "the"}


def comparable(name):
    """A name reduced for comparison: lower case, no punctuation, no legal form.
    'Ghost Robotics Corp.' -> 'ghost robotics'."""
    words = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower()).split()
    return " ".join(w for w in words if w not in LEGAL_FORMS)


def search_link(name):
    """The website's keyword search for this name, to check by hand in a browser."""
    return WEBSITE_SEARCH + urllib.parse.quote(name)


def build_request(name, award_codes, end_date):
    """The question to the API: awards whose recipient name contains `name`."""
    return json.dumps({
        "filters": {"recipient_search_text": [name], "award_type_codes": award_codes,
                    "time_period": [{"start_date": EARLIEST_DATE, "end_date": end_date}]},
        "fields": FIELDS, "limit": LIMIT, "page": 1,
        "sort": "Award Amount", "order": "desc",
    })


def read_answer(name, http_status, body):
    """Reads the API's answer. Returns (outcome, note, exact_awards, other_names, returned, capped)."""
    if http_status != 200:
        return "error", f"HTTP {http_status}: {body[:200]}", [], [], 0, 0
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return "error", f"not JSON: {body[:200]}", [], [], 0, 0
    results = data.get("results") or []
    capped = int(bool((data.get("page_metadata") or {}).get("hasNext")))
    exact = [r for r in results if comparable(r.get("Recipient Name")) == comparable(name)]
    others = sorted({r.get("Recipient Name") for r in results if r not in exact and r.get("Recipient Name")})
    if exact:
        outcome = "found"
    elif capped:
        outcome = "too_many_results"  # an exact match may be beyond the results read
    else:
        outcome = "searched_not_found"
    return outcome, "", exact, others, len(results), capped


def search_name(conn, run_id, name, end_date, raw_dir, pause_seconds):
    """Searches one name in every award group and records the results."""
    for group, codes in AWARD_GROUPS.items():
        done = conn.execute(
            "SELECT outcome FROM register_searches WHERE run_id=? AND register='usaspending'"
            " AND name_searched=? AND award_group=?", (run_id, name, group)).fetchone()
        if done and done["outcome"] != "error":
            continue
        answer = web.fetch(API_URL, data=build_request(name, codes, end_date),
                           headers={"Content-Type": "application/json"})
        raw_path = Path(raw_dir) / f"{re.sub(r'[^A-Za-z0-9]+', '_', name)[:60]}_{group}.json"
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_text(answer["body"], encoding="utf-8")
        outcome, note, exact, others, returned, capped = read_answer(name, answer["status"], answer["body"])
        if answer["status"] is None:
            outcome, note = "error", answer["error"]
        conn.execute(
            "INSERT INTO register_searches (run_id, register, name_searched, award_group, searched_at,"
            " http_status, outcome, error_note, results_returned, capped, exact_matches,"
            " other_recipients, raw_file) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT (run_id, register, name_searched, award_group) DO UPDATE SET"
            " searched_at=excluded.searched_at, http_status=excluded.http_status,"
            " outcome=excluded.outcome, error_note=excluded.error_note,"
            " results_returned=excluded.results_returned, capped=excluded.capped,"
            " exact_matches=excluded.exact_matches, other_recipients=excluded.other_recipients,"
            " raw_file=excluded.raw_file",
            (run_id, "usaspending", name, group,
             datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), answer["status"], outcome,
             note, returned, capped, len(exact), json.dumps(others[:10], ensure_ascii=False),
             str(raw_path)))
        for award in exact:
            save_award(conn, run_id, name, group, award)
        conn.commit()
        time.sleep(pause_seconds)


def save_award(conn, run_id, name, group, award):
    """Stores one award, and adds it as a source of type trace."""
    url = WEBSITE_AWARD + urllib.parse.quote(award.get("generated_internal_id") or "")
    conn.execute(
        "INSERT OR IGNORE INTO sources (url, found_via, source_type, first_run_id, title)"
        " VALUES (?,?,?,?,?)",
        (url, "usaspending", "trace", run_id,
         f"{award.get('Recipient Name')}: {award.get('Description') or award.get('Award ID')}"))
    source_id = conn.execute("SELECT source_id FROM sources WHERE url = ?", (url,)).fetchone()[0]
    conn.execute(
        "INSERT OR IGNORE INTO register_awards (run_id, name_searched, award_group, award_id,"
        " recipient_name, amount_usd, awarding_agency, awarding_sub_agency, start_date, end_date,"
        " description, award_url, source_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, name, group, award.get("Award ID"), award.get("Recipient Name"),
         award.get("Award Amount"), award.get("Awarding Agency"), award.get("Awarding Sub Agency"),
         award.get("Start Date"), award.get("End Date"), award.get("Description"), url, source_id))


def search_run(conn, run_id, names, settings):
    """Searches every name of the run. Returns the number of names searched."""
    run = conn.execute("SELECT period_end FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    raw_dir = Path(settings["storage"]["runs_dir"]) / run_id / "raw" / "usaspending"
    print(f"Searching {len(names)} organisation names in USAspending.gov")
    for number, name in enumerate(names, start=1):
        search_name(conn, run_id, name, run["period_end"], raw_dir,
                    settings["usaspending"]["pause_seconds"])
        if number % 20 == 0:
            print(f"  {number}/{len(names)} names searched")
    return len(names)


def summary(conn, run_id):
    """Per name: the overall result over all award groups, and the awards found."""
    out = {}
    for row in conn.execute(
            "SELECT * FROM register_searches WHERE run_id=? AND register='usaspending'", (run_id,)):
        s = out.setdefault(row["name_searched"], {"outcomes": set(), "others": set(),
                                                   "searched_at": row["searched_at"], "notes": []})
        s["outcomes"].add(row["outcome"])
        s["others"].update(json.loads(row["other_recipients"] or "[]"))
        if row["error_note"]:
            s["notes"].append(f"{row['award_group']}: {row['error_note']}")
    for name, s in out.items():
        awards = [dict(a) for a in conn.execute(
            "SELECT * FROM register_awards WHERE run_id=? AND name_searched=? ORDER BY amount_usd DESC",
            (run_id, name))]
        s["awards"] = awards
        s["result"] = next(o for o in ("found", "error", "too_many_results", "searched_not_found")
                           if o in s["outcomes"])
    return out
