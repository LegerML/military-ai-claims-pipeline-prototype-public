# Military AI claims pipeline (prototype)

A first prototype of parts A and B of the project *Tracking AI applications with military use*:

- **Part A, finding sources:** fixed, versioned search terms; news search; scope check; search of a public spending register.
- **Part B, from claim to checked record:** claim extraction, a word-for-word quote check, evidence levels from fixed rules, human review, and an output page.

Scope of the prototype: one domain (humanoid robots with military use), English-language sources only, one register (USAspending.gov).

Principle: LLMs interpret, code verifies, and a person checks what matters most. No claim is shown unless its quote is found word for word on its source page.

How it is built, and how part B is meant to work: [docs/DESIGN.md](docs/DESIGN.md).

## Status

| Step | State |
|---|---|
| Search of GDELT and Google News with fixed terms (part A, step 1) | Built |
| Google News links resolved to the publisher's address (part A, step 3) | Built |
| Fetch of the article text, following robots.txt (part A, step 5) | Built |
| LLM check of each text: scope (in / out / unsure, with a reason), named systems, technique labels T01–T11/T99 (named or inferred, each with a passage that code checks word for word), organisation names (part A, step 6) | Built |
| Organisation names in titles, listed by an LLM and checked word for word by code (part A, step 7) | Built |
| Search of the names in USAspending.gov, except names only in articles out of scope (part A, step 8) | Built |
| Result files for researchers, with a step-by-step count table | Built |
| Part B: claims, quote check, evidence rules, review, output page | Planned; see [docs/DESIGN.md](docs/DESIGN.md) |

## How to run

You need [uv](https://docs.astral.sh/uv/) (`brew install uv`).

```
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
cp .env.example .env            # which LLM to use; by default the local Claude Code program

.venv/bin/python run.py search                  # a new run of all of part A
.venv/bin/python run.py search --run RUN_ID     # finish a run: only what is missing or failed
.venv/bin/python run.py resolve --run RUN_ID    # only: resolve Google News links (again)
.venv/bin/python run.py fetch --run RUN_ID      # only: fetch the articles and read their text
.venv/bin/python run.py check --run RUN_ID [--limit N]  # only: LLM check of the texts (--limit: a test)
.venv/bin/python run.py organisations --run RUN_ID  # only: organisation names in titles (LLM)
.venv/bin/python run.py register --run RUN_ID   # only: search those names in USAspending.gov
.venv/bin/python run.py counts --run RUN_ID     # show a run's counts on screen
.venv/bin/python run.py results --run RUN_ID    # write the result files again
.venv/bin/python -m pytest                      # the tests (offline)
```

Settings are in `config/settings.toml`, and the search terms in `config/search_terms_v1.txt`. The `data/` folder is not in git.

## Output

Every search writes a folder of result files for researchers, linked through shared ID columns:

```
data/runs/<run_id>/results/
  about_this_run.md   read first: what was searched, when, what failed, the limits
  results.csv         THE main file: one row per article found, with its scope check
  techniques.csv      one row per technique label, with its passage and code's check of it
  by_term.csv         what each search term adds, incl. articles no other term found
  by_week.csv         articles per week (empty weeks shown as 0)
  by_publisher.csv    articles per publisher (by web domain)
  search_log.csv      every question sent to a news channel, failed ones included
  found_by.csv        which question found which article
  organisations.csv   one row per organisation named in a title or text, with its USAspending.gov result
  codebook.csv        what every column in every file means
```

```
results.csv --article_id-- found_by.csv --query_id-- search_log.csv --raw_file-- raw answer
  |   |                                                   |
  |   +--publisher_domain-- by_publisher.csv              +--term-- by_term.csv
  +--article_id-- techniques.csv
  +--article_id (in article_ids)-- organisations.csv --award_links-- usaspending.gov
```

To write them again: `.venv/bin/python run.py results --run RUN_ID`. The files are UTF-8 with a byte-order mark, so Excel shows curly quotes correctly. `data/pipeline.sqlite` holds the same data for the pipeline's next steps, the raw answers are in `data/runs/<run_id>/raw/`, and the fetched pages (as downloaded, and their text) in `data/pages/`, named by `article_id`.

## What this version does not do

- **Google News links are resolved through Google's own data service.** That service is undocumented and can refuse requests (HTTP 429) or show a cookie-consent page. The pipeline does not click through that page. Unresolved links stay Google News links, with the reason in `results.csv` (`link_note`). Running `resolve` again retries them. An address is never guessed.
- **Articles are merged only by exact address.** The same story at two slightly different addresses (for example with tracking parameters) counts as two articles.
- **GDELT limits requests.** It answers "too many requests" quite often. A refused query is recorded as such and counted. Running the same run again (`--run`) sends only what is missing.
- **GDELT's date** is when GDELT saw the article, not when it was published.
- **Google News** is not an official service. It returns about 100 items per query, which is why each term is searched in 30-day slices. A slice that reaches 100 is marked "capped": more items may exist.
- **Not every article can be read.** Sites that refuse automated visits (HTTP 403), PDFs, paywalls, cookie pages and pages built by JavaScript are recorded as `could_not_access`, with the reason. Nothing is bypassed and the pipeline does not pretend to be a browser; robots.txt is followed. A person can open these in a browser. Their scope is `not_checked`, never "out".
- **The text is read with a simple rule** (inside `<article>` if the page marks it, without menus, headers and footers), so it can still contain links to other stories. The LLM reads at most the first 8,000 characters (`max_chars_per_article`).
- **The scope check and technique labels are an LLM's reading, not yet checked by a person.** Every label has a passage, checked word for word by code (`techniques.csv`, `passage_check`); a label whose passage is NOT FOUND should not be trusted unchecked. System and organisation names are checked the same way.
- **Duplicates by text:** two addresses with exactly the same text are linked (`same_text_as` in the database), but both are still checked. Near-duplicates and syndicated copies are not detected.
- **"Searched, not found" in USAspending.gov is not "no government contract".** It means: not under this exact name, in this register, on this date. Legal names differ, Defense contracts appear about 90 days late, and other transactions (OTAs) and subcontracts are not covered.
- **Check usaspending.gov links in a real browser.** The code uses the official API. The website is a JavaScript app that does not serve scripts and can block them as bots, so an agent checking by hand must use a browser.
- **The LLM runs through the local Claude Code program** for testing (`.env`). Every call is logged in the database with its prompt, model, input and raw answer.
- **The search terms decide what is found.** The terms file is frozen once used, and every run stores its fingerprint.
