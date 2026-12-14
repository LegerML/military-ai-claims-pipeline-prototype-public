"""
organisations.py - part A, step 7: list the organisation names in each article title.

An LLM reads the titles (in batches) and lists every organisation named, exactly
as written, with its kind (company, research, military_or_government, other).
Code then checks every name: it must appear word for word in its title. A name
that does not is kept, but marked, and is not searched in the register.

Names in the article text are found by the "check" step (check_articles.py),
in the same LLM call as the scope check and the technique labels. Both steps
write to the same table, org_mentions, with found_in = title or text.
"""

from pipeline import export, llm

PROMPT_FILE = "prompts/organisations_from_titles_v1.txt"
STEP = "organisations_from_titles"
KINDS = ["company", "research", "military_or_government", "other"]

SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "organisations": {"type": "array", "items": {
                "type": "object",
                "properties": {"name_as_written": {"type": "string"},
                               "kind": {"type": "string", "enum": KINDS}},
                "required": ["name_as_written", "kind"]}}},
        "required": ["id", "organisations"]}}},
    "required": ["items"],
}


def articles_to_read(conn, run_id):
    """The run's articles (one per address) whose title has not yet been read successfully."""
    _, _, hits = export.load(conn, run_id)
    terms = list(dict.fromkeys(h["term"] for h in hits))
    done = {r[0] for r in conn.execute(
        "SELECT article_url FROM org_extraction WHERE run_id = ? AND outcome = 'ok'", (run_id,))}
    return [a for a in export.build_results(hits, terms) if a["link"] not in done]


def batch_text(batch):
    """The text the LLM reads: one headline per line, each with a short id."""
    lines = [f"H{n}: {a['title']}" for n, a in enumerate(batch, start=1)]
    return "Headlines:\n" + "\n".join(lines)


def save_batch(conn, run_id, batch, outcome, answer, call_id):
    """Stores the names found for each article of one batch, after checking them."""
    by_id = {item["id"]: item["organisations"] for item in (answer or {}).get("items", [])}
    for n, article in enumerate(batch, start=1):
        names = by_id.get(f"H{n}")
        if outcome != "ok" or names is None:  # the call failed, or this headline was skipped
            conn.execute("INSERT OR REPLACE INTO org_extraction VALUES (?,?,?,?)",
                         (run_id, article["link"], "failed", call_id))
            continue
        for org in names:
            name = org["name_as_written"].strip()
            if not name:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO org_mentions (run_id, article_url, name_as_written, kind,"
                " confirmed, call_id, found_in) VALUES (?,?,?,?,?,?,'title')",
                (run_id, article["link"], name, org["kind"], int(name in article["title"]), call_id))
        conn.execute("INSERT OR REPLACE INTO org_extraction VALUES (?,?,?,?)",
                     (run_id, article["link"], "ok", call_id))
    conn.commit()


def extract_run(conn, run_id, settings):
    """Reads the titles of the run's articles in batches. Returns {outcome: number of calls}."""
    size = settings["organisations"]["batch_size"]
    articles = articles_to_read(conn, run_id)
    print(f"Reading {len(articles)} titles for organisation names, {size} per LLM call")
    tally = {}
    for start in range(0, len(articles), size):
        batch = articles[start:start + size]
        outcome, answer, call_id = llm.ask_llm(conn, run_id, STEP, PROMPT_FILE,
                                               batch_text(batch), SCHEMA)
        save_batch(conn, run_id, batch, outcome, answer, call_id)
        tally[outcome] = tally.get(outcome, 0) + 1
        found = sum(len(i["organisations"]) for i in (answer or {}).get("items", []))
        print(f"  titles {start + 1}-{start + len(batch)}: {outcome}, {found} names")
    return tally


def names_to_search(conn, run_id):
    """The distinct names to look up in a spending register: those confirmed word for word
    in a title or text, of a kind that can receive an award (not armed forces or government
    bodies, which buy), and named in at least one article that the scope check did not
    reject (in, unsure, or not checked)."""
    return [r[0] for r in conn.execute(
        """SELECT DISTINCT m.name_as_written FROM org_mentions m
           LEFT JOIN article_checks c ON c.run_id = m.run_id AND c.article_url = m.article_url
           WHERE m.run_id = ? AND m.confirmed = 1 AND m.kind != 'military_or_government'
             AND COALESCE(c.scope, '') != 'out'
           ORDER BY m.name_as_written""", (run_id,))]


def mentions(conn, run_id):
    """All names found, with their article address, kind, where found and check result."""
    return [dict(r) for r in conn.execute(
        "SELECT article_url, name_as_written, kind, confirmed, found_in FROM org_mentions"
        " WHERE run_id = ?", (run_id,))]
