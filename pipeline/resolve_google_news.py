"""
resolve_google_news.py - part A, step 3: turns Google News links into the
publisher's own address.

Why this is needed: a Google News link (news.google.com/rss/articles/CBMi...)
does not contain the article's address. The Google News page behind the link
holds two values, a signature and a timestamp. Sending those to Google News's
own data service ("batchexecute") returns the address. This is the same
exchange a browser makes when you click the link.

The reading of the page and of the answer is tested offline on hand-made
examples. Google can change this undocumented exchange at any time; when it
does, links fail with a note and stay Google News links.

What can go wrong, and how it is recorded (table link_resolutions):
    consent_page  Google shows its cookie-consent page instead of the article.
                  The pipeline does not click through it: accepting Google's
                  terms is a decision for a person. After a few of these in a
                  row the step stops, and the remaining links are not_tried.
    failed        the page or the answer could not be read; the note says why
                  (HTTP 429 = Google asked us to slow down; the step then waits).
    not_tried     not attempted in this run (see above).
A link that cannot be resolved stays a Google News link. An address is never guessed.
"""

import json
import re
import time
import urllib.parse
from datetime import datetime, timezone

from pipeline import web

DATA_SERVICE = "https://news.google.com/_/DotsSplashUi/data/batchexecute"


def article_code(link):
    """'https://news.google.com/rss/articles/CBMiXYZ?oc=5' -> 'CBMiXYZ'."""
    return link.split("/articles/")[-1].split("?")[0]


def is_consent_page(final_url, body):
    """True if Google answered with its cookie-consent page instead of the article page."""
    return "consent.google." in (final_url or "") or 'action="https://consent.google' in (body or "")


def read_page_values(html):
    """Finds the signature and timestamp in the Google News page. Returns (signature, timestamp) or None."""
    signature = re.search(r'data-n-a-sg="([^"]+)"', html or "")
    timestamp = re.search(r'data-n-a-ts="(\d+)"', html or "")
    if not (signature and timestamp):
        return None
    return signature.group(1), timestamp.group(1)


def build_request(code, timestamp, signature):
    """The form that asks the data service for the address of one article."""
    question = ["garturlreq",
                [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None,
                  None, None, 0, 1], "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
                code, int(timestamp), signature]
    envelope = [[["Fbv4je", json.dumps(question), None, "generic"]]]
    return "f.req=" + urllib.parse.quote(json.dumps(envelope))


def read_answer(text):
    """Finds the publisher's address in the data service's answer. Returns it, or None."""
    # The answer starts with )]}' and a blank line, then a JSON list.
    try:
        entries = json.loads(text.split("\n\n", 1)[1])
        for entry in entries:
            if entry[:2] == ["wrb.fr", "Fbv4je"] and entry[2]:
                url = json.loads(entry[2])[1]
                return url if is_publisher_address(url) else None
    except (IndexError, ValueError, TypeError):
        pass
    return None


def is_publisher_address(url):
    """A real web address that does not lead back to Google."""
    host = urllib.parse.urlparse(url or "").netloc.lower()
    return url.startswith(("http://", "https://")) and host and not host.endswith("google.com")


def resolve_one(link, pause_seconds=1):
    """Resolves one Google News link. Returns (outcome, publisher_url, note)."""
    page = web.fetch(link)
    if is_consent_page(page["final_url"], page["body"]):
        return "consent_page", None, "Google showed its cookie-consent page"
    if page["status"] != 200:
        return "failed", None, f"Google News page: {page['error'] or page['status']}"
    values = read_page_values(page["body"])
    if values is None:
        return "failed", None, "signature and timestamp not found on the Google News page"
    time.sleep(pause_seconds)
    answer = web.fetch(DATA_SERVICE, data=build_request(article_code(link), values[1], values[0]),
                       headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
    if answer["status"] != 200:
        return "failed", None, f"data service: {answer['error'] or answer['status']}"
    url = read_answer(answer["body"])
    if url is None:
        return "failed", None, "no publisher address in the data service's answer"
    return "resolved", url, ""


def record(conn, link, outcome, url, note, run_id):
    """Saves the result for one link (overwriting an earlier failed try)."""
    conn.execute(
        "INSERT INTO link_resolutions (google_news_link, publisher_url, outcome, note, tried_at, run_id)"
        " VALUES (?,?,?,?,?,?) ON CONFLICT (google_news_link) DO UPDATE SET"
        " publisher_url=excluded.publisher_url, outcome=excluded.outcome, note=excluded.note,"
        " tried_at=excluded.tried_at, run_id=excluded.run_id",
        (link, url, outcome, note, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), run_id))
    conn.commit()


def links_to_resolve(conn, run_id):
    """The run's Google News links that are not yet resolved (earlier failures are tried again)."""
    return [r[0] for r in conn.execute(
        """SELECT DISTINCT h.url_as_found FROM hits h JOIN queries q ON q.query_id = h.query_id
           LEFT JOIN link_resolutions r ON r.google_news_link = h.url_as_found
           WHERE q.run_id = ? AND q.channel = 'google_news'
             AND (r.outcome IS NULL OR r.outcome != 'resolved')
           ORDER BY h.hit_id""", (run_id,))]


def resolve_run(conn, run_id, settings, resolve=resolve_one):
    """Resolves the run's Google News links. Returns {outcome: count} for this attempt."""
    cfg = settings["resolve"]
    links = links_to_resolve(conn, run_id)
    tally, consent_in_a_row = {}, 0
    print(f"Resolving {len(links)} Google News links")
    for number, link in enumerate(links, start=1):
        if consent_in_a_row >= cfg["stop_after_consent_pages"]:
            outcome, url, note = "not_tried", None, "stopped: Google showed its consent page several times in a row"
        else:
            outcome, url, note = resolve(link)
            consent_in_a_row = consent_in_a_row + 1 if outcome == "consent_page" else 0
            if "429" in (note or ""):
                # Google asks us to slow down: wait, and leave this link for a later try.
                print(f"  Google asked us to slow down; waiting {cfg['wait_after_rate_limit']} s")
                time.sleep(cfg["wait_after_rate_limit"])
            time.sleep(cfg["pause_seconds"])
        record(conn, link, outcome, url, note, run_id)
        tally[outcome] = tally.get(outcome, 0) + 1
        if outcome != "not_tried" and (number <= 5 or number % 50 == 0):
            print(f"  {number:>4}/{len(links)}  {outcome:<13} {url or note}")
    return tally
