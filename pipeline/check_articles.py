"""
check_articles.py - part A, step 6: an LLM reads each fetched article and answers
    - scope: in, out or unsure, with a reason
    - systems: the named systems or programmes, exactly as written
    - techniques: labels T01-T11 or T99, each named or inferred, with the passage it rests on
    - organisations: every organisation named, exactly as written, with its kind

Code then checks the answer against the text the LLM read:
    - every passage word for word (quotes.check_quote: EXACT, TYPOGRAPHY, CASE or NOT FOUND)
    - every system and organisation name (it must appear in the text, after
      making quotes, dashes and spaces uniform)
Nothing the LLM says is removed: what fails a check is kept and marked.

Articles are read in batches (several per LLM call), each article cut at
max_chars_per_article characters. Several calls run at the same time; every
call is logged in llm_calls. An article whose text could not be fetched is not
sent to the LLM: it is listed as "not checked" in the results.
"""

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from pipeline import export, llm, quotes
from pipeline.organisations import KINDS

PROMPT_FILE = "prompts/check_articles_v2.txt"
STEP = "check_articles"

TECHNIQUES = {
    "T01": "Computer vision", "T02": "Language processing", "T03": "Speech and signal processing",
    "T04": "Predictive models", "T05": "Anomaly detection and clustering",
    "T06": "Planning and optimisation", "T07": "Autonomous navigation and control",
    "T08": "Generative AI", "T09": "Data fusion", "T10": "Knowledge graphs and reasoning",
    "T11": "Simulation and digital twins", "T99": "Unknown (AI named, technique not)",
}

SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "scope": {"type": "string", "enum": ["in", "out", "unsure"]},
            "scope_reason": {"type": "string"},
            "systems": {"type": "array", "items": {"type": "string"}},
            "techniques": {"type": "array", "items": {
                "type": "object",
                "properties": {"code": {"type": "string", "enum": list(TECHNIQUES)},
                               "basis": {"type": "string", "enum": ["named", "inferred"]},
                               "passage": {"type": "string"}},
                "required": ["code", "basis", "passage"]}},
            "organisations": {"type": "array", "items": {
                "type": "object",
                "properties": {"name_as_written": {"type": "string"},
                               "kind": {"type": "string", "enum": KINDS}},
                "required": ["name_as_written", "kind"]}}},
        "required": ["id", "scope", "scope_reason", "systems", "techniques", "organisations"]}}},
    "required": ["items"],
}

# Tags that would let an article's text pretend to end its own <article> block.
ARTICLE_TAG = re.compile(r"</?\s*article\b[^>]*>", re.I)


def articles_to_check(conn, run_id):
    """The run's articles with fetched text that have not yet been checked successfully,
    in the order of results.csv (found by the most terms first)."""
    _, _, hits = export.load(conn, run_id)
    terms = list(dict.fromkeys(h["term"] for h in hits))
    fetched = {r["url"]: r["text_file"] for r in conn.execute(
        "SELECT url, text_file FROM fetches WHERE access = 'ok'")}
    done = {r[0] for r in conn.execute(
        "SELECT article_url FROM article_checks WHERE run_id = ? AND outcome = 'ok'", (run_id,))}
    return [{"link": a["link"], "title": a["title"], "text_file": fetched[a["link"]]}
            for a in export.build_results(hits, terms)
            if a["link"] in fetched and a["link"] not in done]


def prepare(article, max_chars):
    """The block the LLM reads for one article: its title and its text, cut at
    max_chars (at a word boundary). Sets article['sent'] and article['cut']."""
    text = ARTICLE_TAG.sub(" ", Path(article["text_file"]).read_text(encoding="utf-8"))
    article["cut"] = len(text) > max_chars
    if article["cut"]:
        text = text[:max_chars].rsplit(" ", 1)[0]
    article["sent"] = f"Title: {ARTICLE_TAG.sub(' ', article['title'])}\n\n{text}"
    return article


def batch_text(batch):
    """The text of one LLM call: the articles in <article> blocks with short ids."""
    return "\n\n".join(f'<article id="S{n}">\n{a["sent"]}\n</article>'
                       for n, a in enumerate(batch, start=1))


def name_in_text(name, text):
    """True when the name appears in the text, with quotes, dashes and spaces made uniform."""
    return quotes.normalise(name) in quotes.normalise(text)


def save_batch(conn, run_id, batch, outcome, answer, call_id):
    """Stores the answer for each article of one batch, after checking it against the text."""
    by_id = {item["id"]: item for item in (answer or {}).get("items", [])}
    for n, article in enumerate(batch, start=1):
        url, text = article["link"], article["sent"]
        item = by_id.get(f"S{n}")
        if outcome != "ok" or item is None:  # the call failed, or this article was skipped
            conn.execute("INSERT OR REPLACE INTO article_checks (run_id, article_url, outcome, chars_read,"
                         " text_cut, call_id) VALUES (?,?,'failed',?,?,?)",
                         (run_id, url, len(text), int(article["cut"]), call_id))
            continue
        for table in ("technique_labels", "system_mentions"):  # a retry replaces earlier answers
            conn.execute(f"DELETE FROM {table} WHERE run_id = ? AND article_url = ?", (run_id, url))
        conn.execute("INSERT OR REPLACE INTO article_checks VALUES (?,?,'ok',?,?,?,?,?)",
                     (run_id, url, item["scope"], item["scope_reason"].strip(), len(text),
                      int(article["cut"]), call_id))
        for t in item["techniques"]:
            check, note = quotes.check_quote(t["passage"].strip(), text)
            conn.execute("INSERT INTO technique_labels VALUES (?,?,?,?,?,?,?,?)",
                         (run_id, url, t["code"], t["basis"], t["passage"].strip(), check, note, call_id))
        for name in dict.fromkeys(s.strip() for s in item["systems"] if s.strip()):
            conn.execute("INSERT OR IGNORE INTO system_mentions VALUES (?,?,?,?,?)",
                         (run_id, url, name, int(name_in_text(name, text)), call_id))
        for org in item["organisations"]:
            name = org["name_as_written"].strip()
            if name:
                conn.execute(
                    "INSERT OR IGNORE INTO org_mentions (run_id, article_url, name_as_written, kind,"
                    " confirmed, call_id, found_in) VALUES (?,?,?,?,?,?,'text')",
                    (run_id, url, name, org["kind"], int(name_in_text(name, text)), call_id))
    conn.commit()


def check_run(conn, run_id, settings, limit=0, call_llm=llm.call_llm):
    """Checks the run's fetched articles. limit > 0 checks only that many (for a test).
    Returns {outcome: number of LLM calls}."""
    s = settings["check"]
    articles = articles_to_check(conn, run_id)
    if limit:
        articles = articles[:limit]
    articles = [prepare(a, s["max_chars_per_article"]) for a in articles]
    size = s["batch_size"]
    batches = [articles[i:i + size] for i in range(0, len(articles), size)]
    print(f"Checking {len(articles)} articles (scope, techniques, names): {len(batches)} LLM calls,"
          f" {s['parallel_calls']} at a time")
    tally, done = {}, 0
    with ThreadPoolExecutor(max_workers=s["parallel_calls"]) as pool:
        futures = {pool.submit(call_llm, PROMPT_FILE, batch_text(b), SCHEMA): b for b in batches}
        for future in as_completed(futures):
            batch, call = futures[future], future.result()
            call_id = llm.log_call(conn, run_id, STEP, call)
            save_batch(conn, run_id, batch, call["outcome"], call["answer"], call_id)
            tally[call["outcome"]] = tally.get(call["outcome"], 0) + 1
            done += 1
            scopes = [i["scope"] for i in (call["answer"] or {}).get("items", [])]
            print(f"  call {done}/{len(batches)}: {call['outcome']}"
                  f" ({', '.join(f'{scopes.count(x)} {x}' for x in ('in', 'unsure', 'out') if x in scopes)})")
    return tally
