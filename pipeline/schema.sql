-- schema.sql - the tables of the pipeline's working database (SQLite).
--
-- Each stage of the pipeline writes to its own tables. Later milestones add
-- new tables here instead of changing these ones, so an existing database
-- keeps working.

-- One row per run of the pipeline: what was used, so any result can be traced and rerun.
CREATE TABLE IF NOT EXISTS runs (
    run_id         TEXT PRIMARY KEY,   -- e.g. run-20261214-1630
    started_at     TEXT NOT NULL,      -- UTC time, ISO format
    finished_at    TEXT,               -- empty while the run is not finished
    git_commit     TEXT,               -- version of the code; ends in +changes if files were not yet committed
    settings_json  TEXT NOT NULL,      -- the settings used, in full
    terms_file     TEXT NOT NULL,      -- the search-terms file used
    terms_sha256   TEXT NOT NULL,      -- its fingerprint: proves the terms did not change
    period_start   TEXT NOT NULL,      -- first day searched (YYYY-MM-DD)
    period_end     TEXT NOT NULL       -- last day searched (YYYY-MM-DD)
);

-- One row per question sent to a news channel: one term, one channel, one slice of the period.
-- Failed questions are kept: they are part of what the counts must show.
CREATE TABLE IF NOT EXISTS queries (
    query_id       INTEGER PRIMARY KEY,
    run_id         TEXT NOT NULL REFERENCES runs(run_id),
    channel        TEXT NOT NULL CHECK (channel IN ('gdelt', 'google_news')),
    term           TEXT NOT NULL,      -- the line from the search-terms file
    query_sent     TEXT NOT NULL,      -- the query exactly as sent to the channel
    window_start   TEXT NOT NULL,      -- first day of the slice (YYYY-MM-DD)
    window_end     TEXT NOT NULL,      -- last day of the slice
    request_url    TEXT,
    sent_at        TEXT,
    http_status    INTEGER,
    outcome        TEXT NOT NULL CHECK (outcome IN
                     ('ok', 'no_results', 'rate_limited', 'error', 'not_sent')),
    error_note     TEXT,               -- what went wrong, in a few words
    items          INTEGER,            -- number of items in the answer
    capped         INTEGER,            -- 1 when the answer reached the channel's maximum: more items may exist
    raw_file       TEXT,               -- the raw answer, saved under data/runs/
    UNIQUE (run_id, channel, term, window_start)
);

-- One row per item in an answer, as the channel gave it.
CREATE TABLE IF NOT EXISTS hits (
    hit_id             INTEGER PRIMARY KEY,
    query_id           INTEGER NOT NULL REFERENCES queries(query_id),
    url_as_found       TEXT NOT NULL,  -- Google News: its own link, which still has to be resolved
    title_as_found     TEXT,
    publisher_as_found TEXT,           -- Google News: publisher name; GDELT: web domain
    publisher_url      TEXT,           -- Google News only: the publisher's home page
    date_as_found      TEXT,           -- ISO date and time
    date_kind          TEXT CHECK (date_kind IN ('published', 'seen_by_gdelt')),
    language           TEXT,           -- GDELT only
    source_country     TEXT,           -- GDELT only: the country of the publisher
    source_id          INTEGER REFERENCES sources(source_id),  -- set once the hit is merged into a source
    UNIQUE (query_id, url_as_found)
);

-- One row per unique document, found through any channel, in any run.
CREATE TABLE IF NOT EXISTS sources (
    source_id      INTEGER PRIMARY KEY,
    url            TEXT NOT NULL UNIQUE,  -- the publisher's own address, never a Google News link
    found_via      TEXT NOT NULL,         -- the channel of the first hit
    source_type    TEXT NOT NULL CHECK (source_type IN ('presentation', 'trace')),
                                          -- set from the channel: news = presentation, register = trace
    first_run_id   TEXT NOT NULL REFERENCES runs(run_id),
    title          TEXT                   -- title of the first hit, as found
);

-- One row per Google News link: the publisher's address it leads to, or why that
-- could not be found. A link always leads to the same article, so a result is
-- reused by later runs; links that failed are tried again.
CREATE TABLE IF NOT EXISTS link_resolutions (
    google_news_link TEXT PRIMARY KEY,   -- the link exactly as Google News gave it
    publisher_url    TEXT,               -- the publisher's own address, once resolved
    outcome          TEXT NOT NULL CHECK (outcome IN
                       ('resolved', 'consent_page', 'failed', 'not_tried')),
    note             TEXT,               -- why it failed, in a few words
    tried_at         TEXT,               -- UTC
    run_id           TEXT REFERENCES runs(run_id)   -- the run in which it was last tried
);

-- One row per question asked to an LLM, failed ones included: what it read,
-- what it answered, and with which prompt and model, so every label can be traced.
CREATE TABLE IF NOT EXISTS llm_calls (
    call_id        INTEGER PRIMARY KEY,
    run_id         TEXT REFERENCES runs(run_id),
    step           TEXT NOT NULL,      -- e.g. organisations_from_titles
    prompt_file    TEXT NOT NULL,      -- the prompt used (prompts/...)
    prompt_sha256  TEXT NOT NULL,      -- its fingerprint
    provider       TEXT NOT NULL,      -- claude_code, anthropic, azure_openai
    model_requested TEXT,
    models_reported TEXT,              -- the models the answer says were used
    called_at      TEXT NOT NULL,      -- UTC
    input_text     TEXT NOT NULL,      -- exactly what the LLM read
    raw_answer     TEXT,               -- exactly what came back
    outcome        TEXT NOT NULL CHECK (outcome IN
                     ('ok', 'invalid_format', 'refused', 'api_error', 'timeout')),
    error_detail   TEXT,
    tokens_in      INTEGER,
    tokens_out     INTEGER,
    cost_usd_reported REAL             -- as reported by the provider (on a subscription: not billed per call)
);

-- Which articles have been read for organisation names, per run (so a rerun only does the rest).
CREATE TABLE IF NOT EXISTS org_extraction (
    run_id         TEXT NOT NULL REFERENCES runs(run_id),
    article_url    TEXT NOT NULL,      -- the article's address (publisher's, or Google News if unresolved)
    outcome        TEXT NOT NULL CHECK (outcome IN ('ok', 'failed')),
    call_id        INTEGER REFERENCES llm_calls(call_id),
    PRIMARY KEY (run_id, article_url)
);

-- One row per organisation name found in an article: in its title (step "organisations")
-- or in its text (step "check"). A name found in both keeps the row of the first step.
CREATE TABLE IF NOT EXISTS org_mentions (
    run_id          TEXT NOT NULL REFERENCES runs(run_id),
    article_url     TEXT NOT NULL,
    name_as_written TEXT NOT NULL,     -- exactly as in the title or text
    kind            TEXT NOT NULL CHECK (kind IN
                      ('company', 'research', 'military_or_government', 'other')),
    confirmed       INTEGER NOT NULL,  -- 1 = code confirmed the name appears word for word where it was read
    call_id         INTEGER REFERENCES llm_calls(call_id),
    found_in        TEXT NOT NULL DEFAULT 'title' CHECK (found_in IN ('title', 'text')),
    UNIQUE (run_id, article_url, name_as_written)
);

-- One row per search in a public spending register: one name, one kind of award.
-- "searched_not_found" means: not under this exact name, in this register, on this date.
-- "too_many_results" means: more recipients contain the text than were read, and none of
-- those read has exactly this name; an exact match may be among the rest (inconclusive).
CREATE TABLE IF NOT EXISTS register_searches (
    search_id       INTEGER PRIMARY KEY,
    run_id          TEXT NOT NULL REFERENCES runs(run_id),
    register        TEXT NOT NULL,     -- usaspending
    name_searched   TEXT NOT NULL,     -- the organisation name, as written in the article
    award_group     TEXT NOT NULL,     -- contracts, idvs, grants
    searched_at     TEXT,
    http_status     INTEGER,
    outcome         TEXT NOT NULL CHECK (outcome IN
                      ('found', 'searched_not_found', 'too_many_results', 'error')),
    error_note      TEXT,
    results_returned INTEGER,          -- awards the register returned for the search text
    capped          INTEGER,           -- 1 = more results existed than were read
    exact_matches   INTEGER,           -- of those, awards to a recipient with exactly this name
    other_recipients TEXT,             -- JSON list: recipient names that contain the text but are not exact
    raw_file        TEXT,
    UNIQUE (run_id, register, name_searched, award_group)
);

-- One row per award found under an exact name. Each award is also a source (type: trace).
CREATE TABLE IF NOT EXISTS register_awards (
    run_id          TEXT NOT NULL REFERENCES runs(run_id),
    name_searched   TEXT NOT NULL,
    award_group     TEXT NOT NULL,
    award_id        TEXT,              -- the government's award number
    recipient_name  TEXT,              -- the legal name in the register
    amount_usd      REAL,
    awarding_agency TEXT,
    awarding_sub_agency TEXT,
    start_date      TEXT,
    end_date        TEXT,
    description     TEXT,
    award_url       TEXT NOT NULL,     -- the award's page on usaspending.gov
    source_id       INTEGER REFERENCES sources(source_id),
    UNIQUE (run_id, name_searched, award_url)
);

-- One row per article address: the page as downloaded, once, for all runs.
-- "could_not_access" is a result, with the reason; nothing is bypassed (no paywalls,
-- no cookie walls, robots.txt is followed).
CREATE TABLE IF NOT EXISTS fetches (
    url             TEXT PRIMARY KEY,  -- the article's address (as in results.csv)
    fetched_at      TEXT NOT NULL,     -- UTC
    http_status     INTEGER,
    final_url       TEXT,              -- the address after redirects
    content_type    TEXT,              -- e.g. text/html
    access          TEXT NOT NULL CHECK (access IN ('ok', 'could_not_access')),
    access_note     TEXT,              -- why not, in a few words; or a warning (e.g. short text)
    html_file       TEXT,              -- the page as downloaded (gzip), under data/pages/
    text_file       TEXT,              -- the article text read from it (menus, headers, footers left out)
    text_sha256     TEXT,              -- fingerprint of that text: the same text has the same fingerprint
    word_count      INTEGER,
    same_text_as    TEXT               -- an earlier address with exactly the same text, if any
);

-- One row per article read by the LLM for scope, techniques and names (step "check").
CREATE TABLE IF NOT EXISTS article_checks (
    run_id          TEXT NOT NULL REFERENCES runs(run_id),
    article_url     TEXT NOT NULL,
    outcome         TEXT NOT NULL CHECK (outcome IN ('ok', 'failed')),
    scope           TEXT CHECK (scope IN ('in', 'out', 'unsure')),
    scope_reason    TEXT,
    chars_read      INTEGER,           -- characters of the text the LLM read
    text_cut        INTEGER,           -- 1 = the text was longer and was cut at max_chars_per_article
    call_id         INTEGER REFERENCES llm_calls(call_id),
    PRIMARY KEY (run_id, article_url)
);

-- One row per technique label (field 1a) the LLM gave an article, with the passage it rests on.
CREATE TABLE IF NOT EXISTS technique_labels (
    run_id          TEXT NOT NULL REFERENCES runs(run_id),
    article_url     TEXT NOT NULL,
    code            TEXT NOT NULL,     -- T01-T11 or T99
    basis           TEXT NOT NULL CHECK (basis IN ('named', 'inferred')),
    passage         TEXT NOT NULL,     -- copied by the LLM from the text
    passage_check   TEXT NOT NULL,     -- code's check: EXACT, TYPOGRAPHY, CASE or NOT FOUND
    passage_note    TEXT,
    call_id         INTEGER REFERENCES llm_calls(call_id)
);

-- One row per named system or programme (the "application") the LLM found in an article's text.
CREATE TABLE IF NOT EXISTS system_mentions (
    run_id          TEXT NOT NULL REFERENCES runs(run_id),
    article_url     TEXT NOT NULL,
    name_as_written TEXT NOT NULL,
    confirmed       INTEGER NOT NULL,  -- 1 = code confirmed the name appears word for word in the text
    call_id         INTEGER REFERENCES llm_calls(call_id),
    UNIQUE (run_id, article_url, name_as_written)
);
