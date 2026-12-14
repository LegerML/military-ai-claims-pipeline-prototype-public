"""
export.py - writes the results of one run as a small set of linked files,
made for researchers who were not there when the run was made.

Output folder: data/runs/<run_id>/results/

    about_this_run.md   read this first: what was searched, when, how, what failed, the limits
    results.csv         THE main file: one row per article found, with its scope check
    techniques.csv      one row per technique label, with the passage it rests on and code's check
    by_term.csv         what each search term contributed, including articles no other term found
    by_week.csv         articles per week, with empty weeks shown as 0
    by_publisher.csv    articles per publisher (by web domain)
    search_log.csv      every question sent to a news channel, failed ones included
    found_by.csv        which question found which article (the link between the two files above)
    organisations.csv   one row per organisation named in a title or text, with its USAspending.gov result
    codebook.csv        what every column in every file means

How the files link:

    results.csv ──article_id── found_by.csv ──query_id── search_log.csv ──raw_file── raw answer
         │   │                                                │
         │   └──publisher_domain── by_publisher.csv           └──term── by_term.csv
         ├──article_id── techniques.csv
         └──article_id (in article_ids)── organisations.csv ──award_links── usaspending.gov

The CSV files are UTF-8 with a byte-order mark ("utf-8-sig"), so that Excel
shows curly quotes and accented letters correctly.
"""

import csv
import hashlib
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse

from pipeline import usaspending

CHANNEL_NAMES = {"gdelt": "GDELT", "google_news": "Google News"}
FAILED = ("rate_limited", "error", "not_sent")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def article_id(url):
    """A short, stable ID made from the article's address: the same address
    always gets the same ID, in every run."""
    return "A" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:8]


def web_domain(url):
    """'https://www.example.com/page' -> 'example.com'."""
    host = urlparse(url or "").netloc.lower()
    return host[4:] if host.startswith("www.") else host


def clean_title(title, publisher_name):
    """Google News adds ' - <publisher>' to every title; this removes exactly that."""
    title = title or ""
    suffix = f" - {publisher_name}" if publisher_name else None
    return title[: -len(suffix)] if suffix and title.endswith(suffix) else title


def day(iso_datetime):
    """'2026-12-01T12:00:00Z' -> '2026-12-01'."""
    return (iso_datetime or "")[:10]


def week_start(iso_day):
    """The Monday of the week a day falls in."""
    d = date.fromisoformat(iso_day)
    return (d - timedelta(days=d.weekday())).isoformat()


def link_note(hit):
    """Why a Google News link is not (yet) the publisher's address."""
    if not hit["link_outcome"]:
        return "not yet tried"
    return f"{hit['link_outcome']}: {hit['link_outcome_note']}"


def write_csv(path, rows, columns):
    """Writes a list of dicts as a CSV file, with the columns in the order given."""
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


# ---------------------------------------------------------------------------
# Reading the run from the database
# ---------------------------------------------------------------------------

def load(conn, run_id):
    """Reads the run, its queries and its hits. Each hit gets the address of
    the article it belongs to: the publisher's address once known (a merged
    source), otherwise the address the channel gave."""
    run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if run is None:
        raise SystemExit(f"No run called {run_id} in the database.")
    queries = [dict(r) for r in conn.execute(
        "SELECT * FROM queries WHERE run_id = ? ORDER BY query_id", (run_id,))]
    hits = [dict(r) for r in conn.execute(
        """SELECT h.*, q.channel, q.term, q.window_start, q.window_end, s.url AS source_url,
                  r.outcome AS link_outcome, r.note AS link_outcome_note
           FROM hits h JOIN queries q ON q.query_id = h.query_id
           LEFT JOIN sources s ON s.source_id = h.source_id
           LEFT JOIN link_resolutions r ON r.google_news_link = h.url_as_found
           WHERE q.run_id = ? ORDER BY h.hit_id""", (run_id,))]
    for h in hits:
        h["article_url"] = h["source_url"] or h["url_as_found"]
        h["article_id"] = article_id(h["article_url"])
        if h["channel"] == "google_news":
            h["publisher_name"] = h["publisher_as_found"]
            h["publisher_domain"] = web_domain(h["publisher_url"])
        else:  # GDELT gives the web domain, not a name
            h["publisher_name"] = ""
            h["publisher_domain"] = web_domain("https://" + (h["publisher_as_found"] or ""))
    return dict(run), queries, hits


# ---------------------------------------------------------------------------
# The files
# ---------------------------------------------------------------------------

RESULTS_COLUMNS = ["article_id", "date", "date_kind", "title", "scope", "scope_reason",
                   "techniques", "systems", "organisations", "publisher_name",
                   "publisher_domain", "found_via", "terms_count", "found_by_terms",
                   "times_found", "link", "link_kind", "link_note", "access", "access_note",
                   "word_count", "searched_language"]


def load_checks(conn, run_id):
    """{article address: what the fetch and check steps found}, for build_results."""
    out = defaultdict(lambda: {"techniques": [], "systems": []})
    for r in conn.execute("SELECT url, access, access_note, word_count FROM fetches"):
        out[r["url"]].update(access=r["access"], access_note=r["access_note"], word_count=r["word_count"])
    for r in conn.execute("SELECT * FROM article_checks WHERE run_id = ?", (run_id,)):
        out[r["article_url"]].update(check=r["outcome"], scope=r["scope"], scope_reason=r["scope_reason"])
    for r in conn.execute("SELECT article_url, code, basis FROM technique_labels WHERE run_id = ?"
                          " ORDER BY code", (run_id,)):
        label = f"{r['code']} {r['basis']}"
        if label not in out[r["article_url"]]["techniques"]:
            out[r["article_url"]]["techniques"].append(label)
    for r in conn.execute("SELECT article_url, name_as_written FROM system_mentions WHERE run_id = ?"
                          " ORDER BY rowid", (run_id,)):
        out[r["article_url"]]["systems"].append(r["name_as_written"])
    return out


def scope_fields(link, resolved, check):
    """The scope, access and their notes of one article, for results.csv."""
    if not resolved:
        access, note = "not_fetched", "Google News link not resolved to the publisher's address"
    elif "access" not in check:
        access, note = "not_fetched", "the fetch step has not run for this article"
    else:
        access, note = check["access"], check["access_note"] or ""
    if check.get("check") == "ok":
        scope, reason = check["scope"], check["scope_reason"]
    elif check.get("check") == "failed":
        scope, reason = "not_checked", "the LLM call failed (see llm_calls); to be checked by a person"
    elif access != "ok":
        scope, reason = "not_checked", "no text to read (see access_note); to be checked by a person"
    else:
        scope, reason = "not_checked", "the check step has not run for this article"
    return {"scope": scope, "scope_reason": reason, "access": access, "access_note": note,
            "word_count": check.get("word_count") or ""}


def build_results(hits, terms_in_order, names_by_article=None, checks=None):
    """One row per article. Articles found by the most terms come first.
    names_by_article: {article address: [organisation names in its title or text]}, if known.
    checks: what the fetch and check steps found (load_checks), if known."""
    names_by_article = names_by_article or {}
    checks = checks or {}
    by_article = defaultdict(list)
    for h in hits:
        by_article[h["article_id"]].append(h)
    rows = []
    for aid, group in by_article.items():
        published = [day(h["date_as_found"]) for h in group if h["date_kind"] == "published"]
        seen = [day(h["date_as_found"]) for h in group if h["date_kind"] == "seen_by_gdelt"]
        terms = {h["term"] for h in group}
        channels = {h["channel"] for h in group}
        first = group[0]
        named = next((h for h in group if h["publisher_name"]), first)
        resolved = first["source_url"] is not None or first["channel"] != "google_news"
        check = checks.get(first["article_url"], {})
        rows.append({
            "article_id": aid,
            # The publication date when a channel gives one; otherwise when GDELT saw it.
            "date": min(published) if published else (min(seen) if seen else ""),
            "date_kind": "published" if published else "seen_by_gdelt",
            "title": clean_title(named["title_as_found"], named["publisher_name"]),
            "publisher_name": named["publisher_name"],
            "publisher_domain": first["publisher_domain"],
            "found_via": " + ".join(CHANNEL_NAMES[c] for c in sorted(channels)),
            "terms_count": len(terms),
            "found_by_terms": " | ".join(t for t in terms_in_order if t in terms),
            "times_found": len(group),
            "link": first["article_url"],
            "link_kind": "publisher" if resolved else "google_news_not_resolved",
            "link_note": "" if resolved else link_note(first),
            # The language the search asked for (GDELT: sourcelang filter; Google News: the
            # English edition). Not a check of the article itself.
            "searched_language": "English",
            "organisations": " | ".join(names_by_article.get(first["article_url"], [])),
            "techniques": " | ".join(check.get("techniques", [])),
            "systems": " | ".join(check.get("systems", [])),
            **scope_fields(first["article_url"], resolved, check),
        })
    rows.sort(key=lambda r: r["date"], reverse=True)          # newest first ...
    rows.sort(key=lambda r: r["terms_count"], reverse=True)   # ... within: most terms first
    return rows


TECHNIQUES_COLUMNS = ["article_id", "title", "scope", "code", "category", "basis", "passage",
                      "passage_check", "passage_note"]


def build_techniques(conn, run_id, results):
    """One row per technique label, with the passage it rests on and code's check of it."""
    from pipeline.check_articles import TECHNIQUES  # here, not at the top: check_articles imports export
    by_link = {r["link"]: r for r in results}
    rows = []
    for t in conn.execute("SELECT * FROM technique_labels WHERE run_id = ? ORDER BY rowid", (run_id,)):
        article = by_link.get(t["article_url"], {})
        rows.append({"article_id": article_id(t["article_url"]), "title": article.get("title", ""),
                     "scope": article.get("scope", ""), "code": t["code"],
                     "category": TECHNIQUES.get(t["code"], ""), "basis": t["basis"],
                     "passage": t["passage"], "passage_check": t["passage_check"],
                     "passage_note": t["passage_note"]})
    return rows


BY_TERM_COLUMNS = ["term", "queries_sent", "queries_failed_gdelt", "queries_failed_google_news",
                   "articles_gdelt", "articles_google_news", "articles_total",
                   "articles_only_this_term"]


def build_by_term(queries, hits, terms_in_order):
    """What each term contributed. 'articles_only_this_term' shows which terms
    find things no other term finds, and which add little."""
    terms_of_article = defaultdict(set)
    for h in hits:
        terms_of_article[h["article_id"]].add(h["term"])
    rows = []
    for term in terms_in_order:
        tq = [q for q in queries if q["term"] == term]
        th = [h for h in hits if h["term"] == term]
        articles = {h["article_id"] for h in th}
        rows.append({
            "term": term,
            "queries_sent": sum(q["outcome"] != "not_sent" for q in tq),
            "queries_failed_gdelt": sum(q["channel"] == "gdelt" and q["outcome"] in FAILED for q in tq),
            "queries_failed_google_news": sum(q["channel"] == "google_news" and q["outcome"] in FAILED
                                              for q in tq),
            "articles_gdelt": len({h["article_id"] for h in th if h["channel"] == "gdelt"}),
            "articles_google_news": len({h["article_id"] for h in th if h["channel"] == "google_news"}),
            "articles_total": len(articles),
            "articles_only_this_term": sum(terms_of_article[a] == {term} for a in articles),
        })
    return rows


BY_WEEK_COLUMNS = ["week_start", "articles_gdelt", "articles_google_news", "articles_total"]


def build_by_week(results, hits, period_start, period_end):
    """Articles per week (by the date in results.csv). Every week of the period
    is listed, so a quiet week shows as 0 instead of missing."""
    channels_of = defaultdict(set)
    for h in hits:
        channels_of[h["article_id"]].add(h["channel"])
    dated = [r for r in results if r["date"]]
    first = min([period_start] + [r["date"] for r in dated])
    last = max([period_end] + [r["date"] for r in dated])
    weeks = {}
    w = date.fromisoformat(week_start(first))
    while w <= date.fromisoformat(last):
        weeks[w.isoformat()] = {"week_start": w.isoformat(), "articles_gdelt": 0,
                                "articles_google_news": 0, "articles_total": 0}
        w += timedelta(days=7)
    for r in dated:
        row = weeks[week_start(r["date"])]
        row["articles_total"] += 1
        for c in channels_of[r["article_id"]]:
            row[f"articles_{c}"] += 1
    return list(weeks.values())


BY_PUBLISHER_COLUMNS = ["publisher_domain", "publisher_name", "articles", "first_date",
                        "last_date", "found_via"]


def build_by_publisher(results):
    """Articles per publisher, most first. Shows who carries the story."""
    groups = defaultdict(list)
    for r in results:
        groups[r["publisher_domain"]].append(r)
    rows = []
    for domain, group in groups.items():
        dates = [r["date"] for r in group if r["date"]]
        rows.append({
            "publisher_domain": domain,
            "publisher_name": next((r["publisher_name"] for r in group if r["publisher_name"]), ""),
            "articles": len(group),
            "first_date": min(dates) if dates else "",
            "last_date": max(dates) if dates else "",
            "found_via": " + ".join(sorted({p for r in group for p in r["found_via"].split(" + ")})),
        })
    rows.sort(key=lambda r: (-r["articles"], r["publisher_domain"]))
    return rows


SEARCH_LOG_COLUMNS = ["query_id", "channel", "term", "query_sent", "window_start", "window_end",
                      "outcome", "error_note", "http_status", "items", "capped", "sent_at",
                      "raw_file"]

FOUND_BY_COLUMNS = ["article_id", "query_id", "channel", "term", "window_start", "window_end",
                    "date_as_found", "date_kind", "title_as_found", "url_as_found",
                    "language", "source_country"]


ORGANISATIONS_COLUMNS = ["organisation", "kind", "articles", "article_ids", "found_in",
                         "name_confirmed", "article_scopes", "usaspending_result", "awards_found", "total_award_amount_usd",
                         "awarding_agencies", "award_links", "similar_recipient_names",
                         "searched_on", "usaspending_search_link", "note"]

NOT_FOUND_NOTE = ("No award to a recipient with exactly this name in USAspending.gov (contracts, IDVs "
                  "and grants since 2007-10-01). This is not proof that there is no contract: the "
                  "legal name can differ (see similar_recipient_names), Defense contracts appear "
                  "about 90 days late, and other transactions (OTAs) and subcontracts are not covered.")


TOO_MANY_NOTE = ("Inconclusive: more than 100 recipients contain this name, and none of those read "
                 "has exactly this name. An exact match may be among the rest. Check by hand in a "
                 "browser (usaspending_search_link), or with the full legal name.")


def names_by_article(conn, run_id):
    """{article address: [organisation names found in its title or text]}."""
    out = defaultdict(list)
    for row in conn.execute(
            "SELECT article_url, name_as_written FROM org_mentions WHERE run_id = ? ORDER BY rowid",
            (run_id,)):
        out[row["article_url"]].append(row["name_as_written"])
    return out


SCOPES = ("in", "unsure", "out", "not_checked")


def build_organisations(conn, run_id, results=()):
    """One row per organisation name (as written), with its USAspending.gov result.
    results: the rows of results.csv, for the scope of the articles that name it."""
    scope_of = {r["link"]: r.get("scope") or "not_checked" for r in results}
    mentions = defaultdict(list)
    for row in conn.execute(
            "SELECT article_url, name_as_written, kind, confirmed, found_in FROM org_mentions"
            " WHERE run_id = ?", (run_id,)):
        mentions[row["name_as_written"]].append(dict(row))
    register = usaspending.summary(conn, run_id)
    rows = []
    for name, group in mentions.items():
        kinds = [m["kind"] for m in group]
        kind = max(set(kinds), key=kinds.count)
        confirmed = any(m["confirmed"] for m in group)
        urls = {m["article_url"] for m in group}
        scopes = [scope_of.get(u, "not_checked") for u in urls]
        places = {m["found_in"] for m in group}
        row = {"organisation": name, "kind": kind,
               "articles": len(urls),
               "article_ids": " | ".join(sorted({article_id(u) for u in urls})),
               "found_in": "title and text" if len(places) == 2 else places.pop(),
               "name_confirmed": "yes" if confirmed else "no",
               "article_scopes": " | ".join(f"{x} {scopes.count(x)}" for x in SCOPES if x in scopes),
               "usaspending_search_link": usaspending.search_link(name)}
        s = register.get(name)
        if s:
            awards = s["awards"]
            row.update({
                "usaspending_result": s["result"],
                "awards_found": len(awards),
                "total_award_amount_usd": round(sum(a["amount_usd"] or 0 for a in awards), 2) if awards else "",
                "awarding_agencies": " | ".join(sorted({a["awarding_agency"] for a in awards if a["awarding_agency"]})),
                "award_links": " | ".join(a["award_url"] for a in awards[:10]),
                "similar_recipient_names": " | ".join(sorted(s["others"])[:10]),
                "searched_on": (s["searched_at"] or "")[:10],
                "note": (NOT_FOUND_NOTE if s["result"] == "searched_not_found"
                         else TOO_MANY_NOTE if s["result"] == "too_many_results"
                         else "; ".join(s["notes"]) if s["result"] == "error"
                         else "Awards to a recipient with exactly this name (legal form ignored). "
                              "Check in a browser that it is the same organisation."),
            })
        # The same rule as organisations.names_to_search, applied mention by mention.
        elif not confirmed:
            row.update({"usaspending_result": "not_searched",
                        "note": "Not searched: the name was not found word for word where the LLM read it."})
        elif all(m["kind"] == "military_or_government" for m in group if m["confirmed"]):
            row.update({"usaspending_result": "not_searched",
                        "note": "Not searched: an armed force or government body buys; it does not receive awards."})
        elif all(scope_of.get(m["article_url"], "not_checked") == "out" for m in group
                 if m["confirmed"] and m["kind"] != "military_or_government"):
            row.update({"usaspending_result": "not_searched",
                        "note": "Not searched: named as an organisation that can receive awards only in articles "
                                "the scope check marked out of scope."})
        else:
            row.update({"usaspending_result": "not_searched_yet",
                        "note": "The register step has not run for this name yet."})
        rows.append(row)
    rows.sort(key=lambda r: (-r["articles"], r["organisation"].lower()))
    return rows


# ---------------------------------------------------------------------------
# The codebook: what every column means
# ---------------------------------------------------------------------------

CODEBOOK = [
    # file, column, meaning, links to
    ("results.csv", "article_id", "Short stable ID of the article, made from its address. The same address gets the same ID in every run. (A Google News article gets a new ID once its link is resolved to the publisher's address.)", "found_by.csv"),
    ("results.csv", "date", "Publication date (YYYY-MM-DD) if a channel gives one; otherwise the day GDELT first saw the article. See date_kind.", ""),
    ("results.csv", "date_kind", "published = publication date (Google News); seen_by_gdelt = the day GDELT saw it, which can be later than publication.", ""),
    ("results.csv", "title", "Title as given by the channel. The ' - <publisher>' that Google News adds is removed; the original is in found_by.csv.", ""),
    ("results.csv", "publisher_name", "Publisher name as given by Google News. Empty for GDELT, which gives only the web domain.", ""),
    ("results.csv", "publisher_domain", "Web domain of the publisher, without 'www.' (e.g. thedefensepost.com). Used to compare publishers across channels.", "by_publisher.csv"),
    ("results.csv", "found_via", "Which news channels found the article: GDELT, Google News, or both.", ""),
    ("results.csv", "terms_count", "How many different search terms found the article. Articles found by many terms are usually closer to the topic.", ""),
    ("results.csv", "found_by_terms", "The search terms that found it, separated by ' | ', in the order of the terms file.", "by_term.csv"),
    ("results.csv", "times_found", "How many questions (term x channel x time slice) returned the article.", "found_by.csv"),
    ("results.csv", "link", "The article's address. For Google News articles not yet resolved, a news.google.com link that forwards to the article.", ""),
    ("results.csv", "link_kind", "publisher = the publisher's own address; google_news_not_resolved = still a Google News link, because it could not be resolved (see link_note).", ""),
    ("results.csv", "link_note", "For a link that is not resolved: why. consent_page = Google showed its cookie-consent page; failed = the exchange with Google did not give an address; not_tried = skipped in this run; not yet tried = the resolve step has not run.", ""),
    ("results.csv", "access", "ok = the article text was fetched; could_not_access = it could not be read (see access_note); not_fetched = not tried (an unresolved Google News link, or the fetch step has not run).", ""),
    ("results.csv", "access_note", "Why the text could not be read: an error code, a file that is not a web page (e.g. a PDF), robots.txt, or too little text (usually a paywall, cookie page or JavaScript site). Nothing is bypassed.", ""),
    ("results.csv", "word_count", "Words in the article text as fetched (menus, headers and footers left out). The LLM reads at most the first 8,000 characters.", ""),
    ("results.csv", "searched_language", "The language the search asked for: English for every row (GDELT: sourcelang filter; Google News: English edition). A search setting, not a check of the article. What GDELT itself reports is in found_by.csv.", ""),
    ("results.csv", "scope", "The LLM's scope check of the article text: in = describes an application (a named system or programme with an AI component and a stated military link, or a documented procurement); out = does not; unsure = the text does not allow a decision; not_checked = no text to read, or the LLM call failed (see scope_reason). Not yet checked by a person.", ""),
    ("results.csv", "scope_reason", "The LLM's reason for the scope, in one or two sentences; for not_checked, why.", ""),
    ("results.csv", "techniques", "Technique labels (field 1a), e.g. 'T07 named | T99 named', separated by ' | '. named = the article names the technique; inferred = the LLM concluded it. Only for articles in scope or unsure. Passages and their check are in techniques.csv.", "techniques.csv"),
    ("results.csv", "systems", "Named systems or programmes (applications) the article describes, exactly as written (listed by the LLM), separated by ' | '.", ""),
    ("results.csv", "organisations", "Organisation names in the title or text, exactly as written, separated by ' | ' (listed by an LLM, checked by code). Empty if none, or if the steps have not run.", "organisations.csv"),

    ("techniques.csv", "article_id", "The article.", "results.csv"),
    ("techniques.csv", "title", "Its title, for reading.", ""),
    ("techniques.csv", "scope", "Its scope (in or unsure; labels are not given to articles out of scope).", ""),
    ("techniques.csv", "code", "T01-T11 or T99, from the technique list in prompts/check_articles_v2.txt. TECHNIQUES in pipeline/check_articles.py gives each code's category.", ""),
    ("techniques.csv", "category", "The name of that category. T99 = the article says AI but names no technique.", ""),
    ("techniques.csv", "basis", "named = the article names the technique; inferred = the LLM concluded it from what the article describes. The two are counted separately.", ""),
    ("techniques.csv", "passage", "The words of the article the label rests on, copied by the LLM.", ""),
    ("techniques.csv", "passage_check", "Code's check of the passage against the text the LLM read: EXACT, TYPOGRAPHY (only quotes, dashes or spaces differ), CASE (only capital letters differ), or NOT FOUND (do not trust the label without checking).", ""),
    ("techniques.csv", "passage_note", "For NOT FOUND: the closest passage in the text and how similar it is.", ""),

    ("by_term.csv", "term", "A search term, exactly as in the terms file.", "search_log.csv"),
    ("by_term.csv", "queries_sent", "Questions sent for this term, over both channels and all time slices.", ""),
    ("by_term.csv", "queries_failed_gdelt", "GDELT questions for this term that were refused, failed or not sent. Their articles are missing from the results.", ""),
    ("by_term.csv", "queries_failed_google_news", "Same for Google News.", ""),
    ("by_term.csv", "articles_gdelt", "Different articles this term found through GDELT.", ""),
    ("by_term.csv", "articles_google_news", "Different articles this term found through Google News.", ""),
    ("by_term.csv", "articles_total", "Different articles this term found through either channel.", ""),
    ("by_term.csv", "articles_only_this_term", "Articles that no other term found. A term with 0 here adds nothing the others do not already find.", ""),

    ("by_week.csv", "week_start", "The Monday of the week (YYYY-MM-DD). Every week of the period is listed, including weeks with 0 articles.", ""),
    ("by_week.csv", "articles_gdelt", "Articles dated in this week that GDELT found.", ""),
    ("by_week.csv", "articles_google_news", "Articles dated in this week that Google News found.", ""),
    ("by_week.csv", "articles_total", "Different articles dated in this week (an article found by both channels counts once).", ""),

    ("by_publisher.csv", "publisher_domain", "Web domain of the publisher.", "results.csv"),
    ("by_publisher.csv", "publisher_name", "Publisher name, where Google News gives one.", ""),
    ("by_publisher.csv", "articles", "Different articles from this publisher.", ""),
    ("by_publisher.csv", "first_date", "Date of its earliest article in the results.", ""),
    ("by_publisher.csv", "last_date", "Date of its latest article in the results.", ""),
    ("by_publisher.csv", "found_via", "Which channels found this publisher's articles.", ""),

    ("search_log.csv", "query_id", "ID of one question sent to one channel.", "found_by.csv"),
    ("search_log.csv", "channel", "gdelt or google_news.", ""),
    ("search_log.csv", "term", "The search term, exactly as in the terms file.", "by_term.csv"),
    ("search_log.csv", "query_sent", "The query exactly as sent (the term adapted to the channel, e.g. with dates or a language filter).", ""),
    ("search_log.csv", "window_start", "First day of the time slice searched.", ""),
    ("search_log.csv", "window_end", "Last day of the time slice searched.", ""),
    ("search_log.csv", "outcome", "ok = articles returned; no_results = none; rate_limited = the channel refused (too many requests); error = something else went wrong; not_sent = skipped after repeated refusals.", ""),
    ("search_log.csv", "error_note", "What went wrong, in a few words.", ""),
    ("search_log.csv", "http_status", "The web status code of the answer (200 = fine, 429 = too many requests).", ""),
    ("search_log.csv", "items", "Number of articles in the answer.", ""),
    ("search_log.csv", "capped", "1 = the answer reached the channel's maximum (GDELT 250, Google News about 100), so more articles may exist.", ""),
    ("search_log.csv", "sent_at", "When the question was sent (UTC).", ""),
    ("search_log.csv", "raw_file", "The answer exactly as the channel sent it, saved on disk.", ""),

    ("found_by.csv", "article_id", "The article.", "results.csv"),
    ("found_by.csv", "query_id", "The question that found it.", "search_log.csv"),
    ("found_by.csv", "channel", "The channel of that question.", ""),
    ("found_by.csv", "term", "The term of that question.", "by_term.csv"),
    ("found_by.csv", "window_start", "First day of the time slice of that question.", ""),
    ("found_by.csv", "window_end", "Last day of the time slice of that question.", ""),
    ("found_by.csv", "date_as_found", "The date the channel gave, unchanged (UTC).", ""),
    ("found_by.csv", "date_kind", "published or seen_by_gdelt.", ""),
    ("found_by.csv", "title_as_found", "The title exactly as the channel gave it.", ""),
    ("found_by.csv", "url_as_found", "The address exactly as the channel gave it.", ""),
    ("found_by.csv", "language", "Language of the article, as reported by GDELT. Empty for Google News, which does not report it.", ""),
    ("found_by.csv", "source_country", "Country of the publisher, as reported by GDELT. Empty for Google News.", ""),

    ("organisations.csv", "organisation", "An organisation name exactly as written in one or more titles or article texts (listed by an LLM).", "results.csv"),
    ("organisations.csv", "kind", "company, research (university or institute), military_or_government, or other; as judged by the LLM (the most frequent judgement if it differs between titles).", ""),
    ("organisations.csv", "articles", "Number of articles that name it (in the title or text).", ""),
    ("organisations.csv", "article_ids", "Those articles, separated by ' | '.", "results.csv"),
    ("organisations.csv", "found_in", "title = found when reading the titles; text = found only when reading the article text; title and text = both, in different articles.", ""),
    ("organisations.csv", "name_confirmed", "yes = code confirmed the name appears word for word in a title or text where the LLM read it; no = it does not (not searched in the register).", ""),
    ("organisations.csv", "article_scopes", "The scope of the articles that name it, e.g. 'in 2 | out 1'. A name only in articles out of scope is not searched in the register.", ""),
    ("organisations.csv", "usaspending_result", "found = awards to a recipient with exactly this name; searched_not_found = none under this exact name (see note); too_many_results = inconclusive, more than 100 recipients contain the name and none of those read matches exactly; error = the register could not be searched; not_searched = armed force or government body, name not confirmed, or named only in articles out of scope; not_searched_yet = the register step has not run.", ""),
    ("organisations.csv", "awards_found", "Number of awards found under exactly this name (contracts, IDVs, grants; up to 100 per kind).", ""),
    ("organisations.csv", "total_award_amount_usd", "Sum of the amounts of those awards, in US dollars, as recorded in USAspending.gov.", ""),
    ("organisations.csv", "awarding_agencies", "The agencies that made those awards.", ""),
    ("organisations.csv", "award_links", "Pages of the largest awards (up to 10) on usaspending.gov. Open in a web browser.", ""),
    ("organisations.csv", "similar_recipient_names", "Recipients whose name contains the search text but is not an exact match (up to 10). Not counted as found: for a person to check.", ""),
    ("organisations.csv", "searched_on", "Date of the search (YYYY-MM-DD).", ""),
    ("organisations.csv", "usaspending_search_link", "The website's keyword search for this name, to check by hand. Open it in a real web browser: the site is a JavaScript app and blocks or cannot serve scripts.", ""),
    ("organisations.csv", "note", "What the result means and does not mean.", ""),
]

FILES = {  # file name -> its columns, in order
    "results.csv": RESULTS_COLUMNS, "by_term.csv": BY_TERM_COLUMNS, "by_week.csv": BY_WEEK_COLUMNS,
    "by_publisher.csv": BY_PUBLISHER_COLUMNS, "search_log.csv": SEARCH_LOG_COLUMNS,
    "found_by.csv": FOUND_BY_COLUMNS, "organisations.csv": ORGANISATIONS_COLUMNS,
    "techniques.csv": TECHNIQUES_COLUMNS,
}


# ---------------------------------------------------------------------------
# about_this_run.md
# ---------------------------------------------------------------------------

def step_counts(conn, run_id, queries, hits, results, organisations, techniques=()):
    """How many items each step keeps or loses, step by step."""
    gn_links = {h["url_as_found"] for h in hits if h["channel"] == "google_news"}
    resolved = {h["url_as_found"] for h in hits if h["channel"] == "google_news" and h["source_url"]}
    read = dict(conn.execute(
        "SELECT outcome, COUNT(*) FROM org_extraction WHERE run_id = ? GROUP BY outcome", (run_id,)).fetchall())
    mentions = {r["found_in"]: r for r in conn.execute(
        "SELECT found_in, COUNT(*) AS n, SUM(confirmed) AS ok FROM org_mentions WHERE run_id = ?"
        " GROUP BY found_in", (run_id,))}
    in_title = mentions.get("title") or {"n": 0, "ok": 0}
    in_text = mentions.get("text") or {"n": 0, "ok": 0}
    access = defaultdict(int)
    scope = defaultdict(int)
    for r in results:
        access[r["access"]] += 1
        scope[r["scope"]] += 1
    checked_failed = sum(r["scope_reason"].startswith("the LLM call failed") for r in results)
    same_text = conn.execute(
        "SELECT COUNT(*) FROM fetches WHERE same_text_as IS NOT NULL AND url IN (%s)"
        % ",".join("?" * len(results)), [r["link"] for r in results]).fetchone()[0] if results else 0
    basis = defaultdict(int)
    for t in techniques:
        basis[t["basis"]] += 1
    not_found = sum(t["passage_check"] == "NOT FOUND" for t in techniques)
    result_counts = defaultdict(int)
    for o in organisations:
        result_counts[o["usaspending_result"]] += 1
    failed = sum(q["outcome"] in FAILED for q in queries)
    return [
        ("1. Search the news channels", f"{len(queries) - failed} of {len(queries)} questions answered",
         f"{failed} refused or failed (`search_log.csv`)"),
        ("2. Collect hits", f"{len(hits)} hits, {len({h['url_as_found'] for h in hits})} different links",
         "the same article found by several questions counts once from here on"),
        ("3. Resolve Google News links", f"{len(resolved)} of {len(gn_links)} resolved to the publisher's address",
         f"{len(gn_links) - len(resolved)} still a Google News link (`link_note`)"),
        ("4. Merge by address", f"{len(results)} different articles",
         f"{sum(' + ' in r['found_via'] for r in results)} found by both channels"),
        ("5. Fetch the text", f"{access['ok']} of {len(results)} articles fetched with text",
         f"{access['could_not_access']} could not be accessed, {access['not_fetched']} not fetched "
         f"(`access`, `access_note`); {same_text} have exactly the same text as another address"),
        ("6. Scope check and technique label (LLM)",
         f"{scope['in']} in scope, {scope['unsure']} unsure, {scope['out']} out of scope; "
         f"{len(techniques)} technique labels ({basis['named']} named, {basis['inferred']} inferred)",
         f"{scope['not_checked']} not checked ({checked_failed} because the LLM call failed, the rest "
         f"without text); {not_found} passages not found word for word (`techniques.csv`)"),
        ("7. Organisation names (LLM): titles, then article texts",
         f"{read.get('ok', 0)} of {len(results)} titles read; {in_title['n']} names in titles, "
         f"{in_text['n']} more in texts; {len(organisations)} different",
         f"{read.get('failed', 0)} titles failed; "
         f"{(in_title['n'] - (in_title['ok'] or 0)) + (in_text['n'] - (in_text['ok'] or 0))} names not found "
         "word for word where they were read (not searched)"),
        ("8. Search USAspending.gov",
         f"{result_counts['found']} found, {result_counts['searched_not_found']} searched, not found, "
         f"{result_counts['too_many_results']} inconclusive (too many results)",
         f"{result_counts['not_searched']} not searched (armed forces, government bodies, names not "
         "confirmed, names only in articles out of scope); "
         f"{result_counts['error']} errors; {result_counts['not_searched_yet']} not yet searched"),
    ]


def about_text(run, queries, results, by_term, terms_in_order, steps, organisations):
    """A short note for a researcher who receives the folder without us."""
    sent = [q for q in queries if q["outcome"] != "not_sent"]
    failed = [q for q in queries if q["outcome"] in FAILED]
    per_channel = []
    for c, name in CHANNEL_NAMES.items():
        cq = [q for q in queries if q["channel"] == c]
        if not cq:
            continue
        n = sum(name in r["found_via"] for r in results)
        bad = sum(q["outcome"] in FAILED for q in cq)
        capped = sum(bool(q["capped"]) for q in cq)
        per_channel.append(f"| {name} | {len(cq)} | {len(cq) - bad} | {bad} | {capped} | {n} |")
    both = sum(" + " in r["found_via"] for r in results)
    weak = [t["term"] for t in by_term if t["articles_only_this_term"] == 0]
    found = [o for o in organisations if o["usaspending_result"] == "found"]
    lines = [
        f"# About this run: {run['run_id']}",
        "",
        f"- **Searched:** {run['started_at']} to {run['finished_at'] or '(not finished)'} (UTC)",
        f"- **Period covered:** {run['period_start']} to {run['period_end']}",
        "- **Domain:** humanoid robots with military use; English-language news",
        f"- **Search terms:** `{run['terms_file']}` (fingerprint `{run['terms_sha256'][:12]}`), {len(terms_in_order)} terms:",
        *[f"  - `{t}`" for t in terms_in_order],
        f"- **Code version:** `{run['git_commit']}`",
        "",
        "## Step by step: what each step keeps and loses",
        "",
        "| Step | Kept | Lost or not done |",
        "|---|---|---|",
        *[f"| {a} | {b} | {c} |" for a, b, c in steps],
        "",
        "## What was found",
        "",
        "| Channel | Questions | Answered | Refused or failed | Hit the maximum | Articles |",
        "|---|---|---|---|---|---|",
        *per_channel,
        "",
        f"**{len(results)} different articles** in total ({both} found by both channels).",
        "",
        f"- **Questions:** {len(sent)} sent, {len(failed)} refused or failed. The articles those questions would have found are missing; `search_log.csv` lists them.",
        ("- **Every term found at least one article that no other term found** (`by_term.csv`, last column)." if not weak else
         f"- **Terms that found nothing new:** {', '.join(f'`{t}`' for t in weak)}. Every article they found was also found by another term."),
        f"- **Scope check (LLM, not yet checked by a person):** "
        f"{sum(r['scope'] == 'in' for r in results)} in scope, {sum(r['scope'] == 'unsure' for r in results)} unsure, "
        f"{sum(r['scope'] == 'out' for r in results)} out of scope, {sum(r['scope'] == 'not_checked' for r in results)} not checked.",
        f"- **Organisations:** {len(organisations)} different names in the titles and texts; "
        f"{len(found)} with awards under exactly that name in USAspending.gov (`organisations.csv`).",
        "",
        "## The files",
        "",
        "| File | One row per | Use it to |",
        "|---|---|---|",
        "| `results.csv` | article | read what was found, with its scope check; start here |",
        "| `techniques.csv` | technique label | see which techniques are named or inferred, and the passage each rests on |",
        "| `organisations.csv` | organisation named in a title or text | see who is named, and what USAspending.gov shows for them |",
        "| `by_term.csv` | search term | see what each term adds |",
        "| `by_week.csv` | week | see when coverage peaks (e.g. around trade fairs) |",
        "| `by_publisher.csv` | publisher | see who carries the story |",
        "| `search_log.csv` | question sent | check the search: exact queries, failures, raw answers |",
        "| `found_by.csv` | article found by a question | link results to the search log |",
        "| `codebook.csv` | column | look up what any column means |",
        "",
        "How the files link (the shared column names):",
        "",
        "```",
        "results.csv --article_id-- found_by.csv --query_id-- search_log.csv --raw_file-- raw answer",
        "  |   |                                                   |",
        "  |   +--publisher_domain-- by_publisher.csv              +--term-- by_term.csv",
        "  +--article_id-- techniques.csv",
        "  +--article_id (in article_ids)-- organisations.csv --award_links-- usaspending.gov",
        "```",
        "",
        "## Read with care",
        "",
        "- **These are search results, not checked claims.** The scope check and the technique labels are an LLM's reading, not yet checked by a person; whether the claims are true is part B of the pipeline.",
        "- **Labels rest on passages, and code checks each passage word for word** (`techniques.csv`, `passage_check`). A label whose passage is NOT FOUND should not be trusted without checking.",
        "- **The LLM reads only the first 8,000 characters** of each article, and nothing behind a paywall or cookie page (`access_note`). Articles without text are `not_checked`, not out of scope.",
        "- **The search terms decide what is found.** Articles that use other words are missing.",
        "- **Dates differ by channel.** GDELT gives the day it saw an article, Google News the publication day (`date_kind`).",
        "- **Organisation names come from the titles and the article texts** (listed by an LLM, each checked word for word by code). Names in articles without text are found from the title only.",
        "- **\"Searched, not found\" in USAspending.gov is not \"no government contract\".** It means: not under this exact name, in this register, on this date. Legal names differ, Defense contracts appear about 90 days late, and other transactions (OTAs) are not covered.",
        "- **Open usaspending.gov links in a real browser.** The website is a JavaScript app and does not serve scripts.",
        "- **Google News is not an official service.** It returns about 100 articles per question, so each term is searched in 30-day slices.",
        "- **GDELT keeps only the last 3 months** and often refuses questions (too many requests).",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def export_run(conn, run_id, runs_dir):
    """Writes all result files of one run. Returns ({file name: rows}, folder)."""
    run, queries, hits = load(conn, run_id)
    terms_in_order = list(dict.fromkeys(q["term"] for q in queries))
    results = build_results(hits, terms_in_order, names_by_article(conn, run_id),
                            load_checks(conn, run_id))
    by_term = build_by_term(queries, hits, terms_in_order)
    organisations = build_organisations(conn, run_id, results)
    techniques = build_techniques(conn, run_id, results)
    tables = {
        "results.csv": results,
        "techniques.csv": techniques,
        "organisations.csv": organisations,
        "by_term.csv": by_term,
        "by_week.csv": build_by_week(results, hits, run["period_start"], run["period_end"]),
        "by_publisher.csv": build_by_publisher(results),
        "search_log.csv": queries,
        "found_by.csv": hits,
    }
    out = Path(runs_dir) / run_id / "results"
    out.mkdir(parents=True, exist_ok=True)
    written = {name: write_csv(out / name, rows, FILES[name]) for name, rows in tables.items()}
    written["codebook.csv"] = write_csv(
        out / "codebook.csv",
        [dict(zip(["file", "column", "meaning", "links_to"], row)) for row in CODEBOOK],
        ["file", "column", "meaning", "links_to"])
    steps = step_counts(conn, run_id, queries, hits, results, organisations, techniques)
    (out / "about_this_run.md").write_text(
        about_text(run, queries, results, by_term, terms_in_order, steps, organisations),
        encoding="utf-8")
    return written, out
