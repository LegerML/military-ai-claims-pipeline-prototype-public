"""
run.py - the single entry point of the pipeline. One command per stage.

How to run (from this folder, with the project's Python 3.12):
    .venv/bin/python run.py search                 a new run of all of part A: search both news channels,
                                                   resolve Google News links, fetch the articles, check
                                                   them with the LLM (scope, techniques, names), list the
                                                   organisations in the titles, search them in
                                                   USAspending.gov, write the result files
    .venv/bin/python run.py search --run RUN_ID    finish an earlier run (only what is still missing)
    .venv/bin/python run.py resolve --run RUN_ID   only: resolve a run's Google News links (again)
    .venv/bin/python run.py fetch --run RUN_ID     only: fetch the run's articles and read their text
    .venv/bin/python run.py check --run RUN_ID [--limit N]   only: LLM check of the fetched articles
                                                   (--limit: only the first N, to test)
    .venv/bin/python run.py organisations --run RUN_ID   only: list organisation names in the titles (LLM)
    .venv/bin/python run.py register --run RUN_ID  only: search the organisation names in USAspending.gov
    .venv/bin/python run.py counts --run RUN_ID    show the search counts of a run on screen
    .venv/bin/python run.py results --run RUN_ID   write the run's result files again (also done after every search)

Settings are in config/settings.toml; the search terms in the file it names.
Everything goes into data/pipeline.sqlite; the result files for researchers into
data/runs/<run_id>/results/ (start with about_this_run.md and results.csv).
"""

import argparse
import tomllib

from pipeline import (check_articles, db, export, fetch, organisations, resolve_google_news,
                      search, usaspending)

SETTINGS_FILE = "config/settings.toml"


def load_settings():
    with open(SETTINGS_FILE, "rb") as f:
        return tomllib.load(f)


def show_counts(conn, settings, run_id):
    """Prints the search counts on screen (by_term.csv has them per term, too)."""
    rows = search.counts(conn, run_id)
    print(f"\nSearch counts for {run_id}")
    print(f"{'channel':<12} {'queries':>7} {'ok':>4} {'none':>5} {'failed':>6} {'capped':>6}"
          f" {'hits':>5} {'unique':>6}  term")
    for r in rows:
        print(f"{r['channel']:<12} {r['queries']:>7} {r['ok']:>4} {r['no_results']:>5}"
              f" {r['refused_or_failed']:>6} {r['capped']:>6} {r['hits']:>5} {r['unique_links']:>6}"
              f"  {r['term']}")
    for channel, t in search.totals(conn, run_id).items():
        merged = (f"{t['sources']} sources" if channel != "google_news"
                  else "links not yet resolved to publishers, so not yet merged")
        print(f"Total {channel}: {t['hits']} hits, {t['unique_links']} unique links; {merged}")



def resolve_links(conn, settings, run_id):
    """Part A, step 3: Google News links -> publishers' addresses, then merge into sources."""
    tally = resolve_google_news.resolve_run(conn, run_id, settings)
    search.merge_into_sources(conn, run_id)
    print("Google News links, this attempt: " + (", ".join(f"{n} {o}" for o, n in tally.items()) or "none to do"))


def fetch_articles(conn, settings, run_id):
    """Part A, step 5: download the articles and read their text."""
    tally = fetch.fetch_run(conn, run_id, settings)
    print("Articles fetched, this attempt: " + (", ".join(f"{n} {o}" for o, n in tally.items()) or "none to do"))


def check(conn, settings, run_id, limit=0):
    """Part A, step 6: scope, systems, techniques and organisation names (LLM, checked by code)."""
    tally = check_articles.check_run(conn, run_id, settings, limit)
    print("LLM calls, this attempt: " + (", ".join(f"{n} {o}" for o, n in tally.items()) or "none to do"))


def find_organisations(conn, settings, run_id):
    """Part A, step 7: organisation names in the titles (LLM, checked by code)."""
    tally = organisations.extract_run(conn, run_id, settings)
    print("LLM calls, this attempt: " + (", ".join(f"{n} {o}" for o, n in tally.items()) or "none to do"))


def search_register(conn, settings, run_id):
    """Part A, step 8: search the organisation names in USAspending.gov."""
    names = organisations.names_to_search(conn, run_id)
    usaspending.search_run(conn, run_id, names, settings)


def show_results(conn, settings, run_id):
    """Writes the run's result files and says where they are."""
    written, folder = export.export_run(conn, run_id, settings["storage"]["runs_dir"])
    print(f"\nResult files in {folder}  (start with about_this_run.md and results.csv):")
    for name, rows in written.items():
        print(f"  {name:<17} {rows:>5} rows")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    stages = parser.add_subparsers(dest="stage", required=True)
    p = stages.add_parser("search", help="part A, step 1: search the news channels")
    p.add_argument("--run", help="finish this earlier run instead of starting a new one")
    p = stages.add_parser("resolve", help="part A, step 3: resolve a run's Google News links")
    p.add_argument("--run", required=True)
    p = stages.add_parser("fetch", help="part A, step 5: fetch the articles and read their text")
    p.add_argument("--run", required=True)
    p = stages.add_parser("check", help="part A, step 6: LLM check of the articles (scope, techniques, names)")
    p.add_argument("--run", required=True)
    p.add_argument("--limit", type=int, default=0, help="check only the first N articles (a test)")
    p = stages.add_parser("organisations", help="part A, step 7: organisation names in titles (LLM)")
    p.add_argument("--run", required=True)
    p = stages.add_parser("register", help="part A, step 8: search names in USAspending.gov")
    p.add_argument("--run", required=True)
    p = stages.add_parser("counts", help="show the search counts of a run")
    p.add_argument("--run", required=True)
    p = stages.add_parser("results", help="write the run's result files for researchers")
    p.add_argument("--run", required=True)
    args = parser.parse_args()

    settings = load_settings()
    conn = db.connect(settings["storage"]["database"])
    if args.stage == "search":
        run_id = search.run_search(conn, settings, args.run)
        show_counts(conn, settings, run_id)
        resolve_links(conn, settings, run_id)
        fetch_articles(conn, settings, run_id)
        check(conn, settings, run_id)
        find_organisations(conn, settings, run_id)
        search_register(conn, settings, run_id)
        show_results(conn, settings, run_id)
    elif args.stage == "fetch":
        fetch_articles(conn, settings, args.run)
        show_results(conn, settings, args.run)
    elif args.stage == "check":
        check(conn, settings, args.run, args.limit)
        show_results(conn, settings, args.run)
    elif args.stage == "organisations":
        find_organisations(conn, settings, args.run)
        show_results(conn, settings, args.run)
    elif args.stage == "register":
        search_register(conn, settings, args.run)
        show_results(conn, settings, args.run)
    elif args.stage == "resolve":
        resolve_links(conn, settings, args.run)
        show_results(conn, settings, args.run)
    elif args.stage == "counts":
        show_counts(conn, settings, args.run)
    elif args.stage == "results":
        show_results(conn, settings, args.run)


if __name__ == "__main__":
    main()
