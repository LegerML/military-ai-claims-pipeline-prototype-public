"""
fetch.py - part A, step 5: download each article and keep its text.

For every article of a run with a publisher's address (not an unresolved
Google News link), this step:
    1. asks the website's robots.txt whether robots may fetch the page, and
       follows the answer
    2. downloads the page once, and keeps it as downloaded (gzip) under data/pages/
    3. reads the article text from it: inside <article> when the page marks
       the article, with menus, headers and footers left out
    4. stores the text, its fingerprint (sha256) and its word count; two
       addresses with exactly the same text are linked (same_text_as)

A page that cannot be read is recorded as "could_not_access", with the reason:
an error code, a file that is not a web page (such as a PDF), robots.txt, or
too little text (usually a paywall, a cookie page, or a site that builds its
pages with JavaScript). Nothing is bypassed.

Websites are fetched in parallel, but the pages of one website one after
another, with a pause between them. Pages are fetched once for all runs;
only pages that failed for a temporary reason (no answer, HTTP 429 or 5xx)
are tried again by a later run.
"""

import gzip
import hashlib
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib import robotparser
from urllib.parse import urlparse

from pipeline import export, quotes, web

ROBOT_NAME = "military-ai-claims-pipeline"   # how robots.txt rules are matched to us
WEB_PAGE_TYPES = ("text/html", "application/xhtml+xml")
ARTICLE = re.compile(r"<article\b.*</article\s*>", re.S | re.I)


def article_text(raw_html, min_words=0):
    """The article text of a page, as one line of words.

    Inside <article> ... </article> when the page marks its article and that
    gives at least min_words; otherwise the whole page. Menus, headers,
    footers, forms, scripts and styles are left out either way."""
    marked = ARTICLE.search(raw_html)
    if marked:
        text = " ".join(quotes.page_text(marked.group(0), skip_boilerplate=True).split())
        if len(text.split()) >= min_words:
            return text
    return " ".join(quotes.page_text(raw_html, skip_boilerplate=True).split())


def robots_rules(site):
    """The robots.txt rules of a website ('https://example.com'), read with our own
    user agent. As in RFC 9309: no robots.txt (HTTP 4xx) means every page may be
    fetched; a robots.txt that cannot be read (no answer, 5xx) means none may."""
    rules = robotparser.RobotFileParser()
    answer = web.fetch(site + "/robots.txt", timeout=30)
    status = answer["status"]
    if status == 200:
        rules.parse(answer["body"].splitlines())
    elif status and 400 <= status < 500:
        rules.allow_all = True
    else:
        rules.disallow_all = True
    return rules, status


def fetch_one(url, rules, robots_status, settings):
    """Downloads one page and reads its text. Returns a dict for save()."""
    s = settings["fetch"]
    out = {"url": url, "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "http_status": None, "final_url": None, "content_type": None, "access": "could_not_access",
           "access_note": "", "html": None, "text": None}
    if not rules.can_fetch(ROBOT_NAME, url):
        out["access_note"] = ("robots.txt asks robots not to fetch this page" if robots_status == 200
                              else f"robots.txt could not be read (HTTP {robots_status}): not fetched")
        return out
    answer = web.fetch(url, timeout=s["timeout_seconds"])
    out.update(http_status=answer["status"], final_url=answer["final_url"],
               content_type=answer["content_type"])
    if answer["status"] in (401, 403):
        out["access_note"] = (f"HTTP {answer['status']}: the site refused (often a block on automated "
                              "visits); a person can read it in a web browser")
        return out
    if answer["error"]:
        out["access_note"] = answer["error"]
        return out
    if answer["content_type"] not in WEB_PAGE_TYPES:
        out["access_note"] = (f"not a web page ({answer['content_type']}); "
                              "PDFs and other files are not read in this version")
        return out
    out["html"] = answer["body"]
    text = article_text(answer["body"], s["min_words"])
    words = len(text.split())
    out["text"] = text
    if words < s["min_words"]:
        out["access_note"] = (f"too little text ({words} words): probably a paywall, a cookie page, "
                              "or a page built by JavaScript")
        return out
    out["access"] = "ok"
    return out


def fetch_site(site, urls, settings):
    """Fetches the pages of one website, one after another. Runs in a thread: no database."""
    rules, robots_status = robots_rules(site)
    results = []
    for n, url in enumerate(urls):
        if n:
            time.sleep(settings["fetch"]["pause_seconds"])
        results.append(fetch_one(url, rules, robots_status, settings))
    return results


def save(conn, result, pages_dir):
    """Stores one fetch: the page and its text on disk, the facts in the fetches table."""
    name = export.article_id(result["url"])
    html_file = text_file = sha = word_count = same = None
    folder = Path(pages_dir)
    folder.mkdir(parents=True, exist_ok=True)
    if result["html"] is not None:
        html_file = str(folder / f"{name}.html.gz")
        with gzip.open(html_file, "wt", encoding="utf-8") as f:
            f.write(result["html"])
    if result["text"] is not None:
        text_file = str(folder / f"{name}.txt")
        Path(text_file).write_text(result["text"], encoding="utf-8")
        sha = hashlib.sha256(result["text"].encode("utf-8")).hexdigest()
        word_count = len(result["text"].split())
        if result["access"] == "ok":
            row = conn.execute("SELECT url FROM fetches WHERE text_sha256 = ? AND url != ? AND access = 'ok'"
                               " ORDER BY fetched_at LIMIT 1", (sha, result["url"])).fetchone()
            same = row[0] if row else None
    conn.execute(
        "INSERT OR REPLACE INTO fetches (url, fetched_at, http_status, final_url, content_type, access,"
        " access_note, html_file, text_file, text_sha256, word_count, same_text_as)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (result["url"], result["fetched_at"], result["http_status"], result["final_url"],
         result["content_type"], result["access"], result["access_note"], html_file, text_file,
         sha, word_count, same))


def urls_to_fetch(conn, run_id):
    """The run's article addresses (publisher's addresses only) not yet fetched, or
    fetched before with a temporary failure (no answer, HTTP 429 or 5xx)."""
    _, _, hits = export.load(conn, run_id)
    terms = list(dict.fromkeys(h["term"] for h in hits))
    links = [r["link"] for r in export.build_results(hits, terms) if r["link_kind"] == "publisher"]
    done = {r[0] for r in conn.execute(
        "SELECT url FROM fetches WHERE access = 'ok' OR (http_status IS NOT NULL"
        " AND http_status != 429 AND http_status < 500)"
        " OR access_note LIKE 'robots.txt asks%' OR access_note LIKE 'too little text%'")}
    return [u for u in links if u not in done]


def fetch_run(conn, run_id, settings, fetch_site=fetch_site):
    """Fetches the run's articles. Returns {access: number of pages}."""
    urls = urls_to_fetch(conn, run_id)
    by_site = defaultdict(list)
    for url in urls:
        parts = urlparse(url)
        by_site[f"{parts.scheme}://{parts.netloc}"].append(url)
    workers = settings["fetch"]["parallel_sites"]
    print(f"Fetching {len(urls)} articles from {len(by_site)} websites, {workers} websites at a time")
    tally, done = defaultdict(int), 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fetch_site, site, site_urls, settings) for site, site_urls in by_site.items()]
        for future in as_completed(futures):
            for result in future.result():
                save(conn, result, settings["storage"]["pages_dir"])
                tally[result["access"]] += 1
                done += 1
                if done % 50 == 0:
                    print(f"  {done}/{len(urls)} articles fetched")
            conn.commit()
    return dict(tally)
