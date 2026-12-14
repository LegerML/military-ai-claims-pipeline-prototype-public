# Design

How the prototype is built, and how part B is meant to work. What is built and how to run it is in the [README](../README.md).

## Principles

- **The LLM interprets, code verifies, a person checks.** Every passage an LLM gives is checked word for word against the stored page text by code. No claim is shown unless its quote is found on its source page and a person has said it supports the claim.
- **Nothing is invented.** No sources, addresses, organisation names or resolved links that were not found. What cannot be established is recorded as unknown, with the reason.
- **Failures are data.** A refused query, a page that could not be read, a failed LLM call: each is stored and counted, never hidden or silently retried.
- **Nothing is bypassed.** robots.txt is followed; the pipeline does not pretend to be a browser and does not get round paywalls or bot blocks.
- **"Searched, not found" is not "does not exist".** It means: not under this name, in this source, on this date.
- **Everything is reproducible.** Each run stores its settings, the search-terms file and its fingerprint, and every LLM call with its prompt file, the prompt's fingerprint, the model, the exact input and the raw answer.

## Part A: finding sources (built)

| Step | Done by | Result |
|---|---|---|
| 1. Search GDELT DOC 2.0 and Google News RSS with fixed terms, last 3 months, English | code | `queries`, raw answers in `data/runs/<run_id>/raw/` |
| 2. Collect the hits | code | `hits` |
| 3. Resolve Google News links to the publisher's address | code | `link_resolutions` |
| 4. Merge by exact address | code | `sources` |
| 5. Fetch each article and read its text (robots.txt followed) | code | `fetches`, pages in `data/pages/` |
| 6. Read each text: scope (in / out / unsure, with a reason), named systems, technique labels T01–T11/T99 (named or inferred, each with a passage), organisation names | LLM, checked by code | `article_checks`, `technique_labels`, `system_mentions`, `org_mentions` |
| 7. Organisation names in titles | LLM, checked by code | `org_mentions` |
| 8. Search those names in USAspending.gov (except names found only in out-of-scope articles, and government bodies) | code, official API | `register_searches`, `register_awards` |
| Result files for researchers, with a step-by-step count table | code | `data/runs/<run_id>/results/` |

All data lives in one SQLite file, `data/pipeline.sqlite`; [pipeline/schema.sql](../pipeline/schema.sql) explains every column. Each step only does what is still missing, so running it again is safe.

## Part B: from claim to checked record (planned)

```
[extract]       LLM  -> applications, organisations with their role, claims with quotes
[quote check]   code -> each quote: EXACT / TYPOGRAPHY / CASE / NOT FOUND
[register]      code -> award traces for supplier organisations (USAspending.gov)
[group + rules] code -> one record per claim, its evidence level and phase
[review out]    code -> a review sheet; a person fills one column
[review in]     code -> answers stored next to the tool's own (never overwriting them); rules run again
[build]         code -> output page, count page, open-data CSVs
```

**Extraction.** For each in-scope article: the applications, with names as written; the organisations and their role (supply, component, demand, funder, unclear); and the claims. Each claim has a quote, a milestone (announced, demonstrated, tendered, awarded, tested, deployed, ended), the role of the source (the claimant itself, a counterparty, an independent source, or a repeat) and its stance (supports, contradicts, retracts).

**Grouping.** Claims from different sources are joined by an exact key (application, claimant, milestone, amount). Each grouping appears on the review sheet.

**Evidence rules.** Pure functions with no database, network or clock. Evidence counts only if its quote was found, or if it is a register trace whose match a person confirmed. The first rule that applies wins:

| Rule | Level | When it applies |
|---|---|---|
| R1 | Withdrawn | The claimant itself retracts the claim |
| R2 | Disputed | A source that is not a repeat contradicts it |
| R3 | Confirmed | A confirmed register trace, or a counterparty's official statement that supports it (never for a capability claim) |
| R4 | Probable | An independent source supports it |
| R5 | Claimed | Everything else |

Withdrawn claims are left out of the claimed phase; disputed claims stay in it. A claim about the future ("will be tested next year") is recorded as a plan: it gets an evidence level but counts towards neither phase.

**Review.** The sheet asks a person to check, among others: support (yes or no) for every claim whose quote was found; the level of every Confirmed, Disputed or Withdrawn claim and of a random sample; sources the scope check marked unsure; proposed register matches; and LLM failures. A blank answer means "not reviewed", never agreement.

**Scoring.** Against a hand-coded test set kept outside this repository: precision and recall, agreement between coders, and the rate of overstated claims, each with its uncertainty.

## Known limits

See "What this version does not do" in the [README](../README.md).
