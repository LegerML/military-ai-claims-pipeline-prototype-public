"""
quotes.py - reads the visible text of a web page, and checks that a quote
appears in it word for word.

The checking code is check_quotes.py (10 December 2026), moved here with its
behaviour unchanged. Two additions: the page text can be read from HTML that
was already downloaded, and boilerplate (menus, headers, footers) can be left
out when the text is given to an LLM.

Result codes of check_quote:
    EXACT       the quote appears on the page exactly as written
    TYPOGRAPHY  it appears once curly quotes, dashes and spaces are made uniform
    CASE        it appears, but with different capital letters
    NOT FOUND   it does not appear; the closest passage on the page is shown
"""

import difflib
import html
import unicodedata
from html.parser import HTMLParser

FOUND = ("EXACT", "TYPOGRAPHY", "CASE")

# Class names that websites use for text that only screen readers hear,
# such as "(opens in new tab)" inside a link. A reader of the page never
# sees that text, so we leave it out too.
HIDDEN_CLASSES = ("sr-only", "visually-hidden", "screen-reader-text")

# Parts of a page that are not the article: left out of the text given to an LLM.
BOILERPLATE_TAGS = ("nav", "header", "footer", "aside", "form", "button", "svg", "select")


class TextExtractor(HTMLParser):
    """Collects the visible text of a web page.

    Skips scripts, styles and screen-reader-only text, and optionally boilerplate."""

    def __init__(self, skip_boilerplate=False):
        super().__init__()
        self.parts = []
        self.skip = 0          # > 0 while we are inside <script>, <style> (or boilerplate)
        self.hidden_tag = None  # the tag that opened a screen-reader-only part
        self.hidden_depth = 0   # > 0 while we are inside that part
        self.skip_tags = ("script", "style", "noscript") + (BOILERPLATE_TAGS if skip_boilerplate else ())

    def handle_starttag(self, tag, attrs):
        if tag in self.skip_tags:
            self.skip += 1
        classes = dict(attrs).get("class") or ""
        if self.hidden_depth > 0 and tag == self.hidden_tag:
            self.hidden_depth += 1  # same tag nested inside the hidden part
        elif self.hidden_depth == 0 and any(c in classes for c in HIDDEN_CLASSES):
            self.hidden_tag, self.hidden_depth = tag, 1

    def handle_endtag(self, tag):
        if tag in self.skip_tags and self.skip > 0:
            self.skip -= 1
        if self.hidden_depth > 0 and tag == self.hidden_tag:
            self.hidden_depth -= 1

    def handle_data(self, data):
        if self.skip == 0 and self.hidden_depth == 0:
            self.parts.append(data)


def page_text(raw_html, skip_boilerplate=False):
    """The visible text of an HTML page, as one string."""
    extractor = TextExtractor(skip_boilerplate)
    extractor.feed(raw_html)
    return html.unescape(" ".join(extractor.parts))


REPLACEMENTS = {
    "‘": "'", "’": "'",   # curly single quotes
    "“": '"', "”": '"',   # curly double quotes
    "–": "-", "—": "-",   # en dash, em dash
    " ": " ",             # non-breaking space
}


def normalise(text):
    """Same words, uniform punctuation and single spaces."""
    text = unicodedata.normalize("NFKC", text)
    for old, new in REPLACEMENTS.items():
        text = text.replace(old, new)
    return " ".join(text.split())  # collapse all runs of whitespace


def closest_passage(quote, page_text):
    """Finds the passage on the page that looks most like the quote."""
    words = page_text.split()
    size = len(quote.split())
    best_score, best_passage = 0.0, ""
    for start in range(0, max(1, len(words) - size + 1)):
        passage = " ".join(words[start:start + size])
        score = difflib.SequenceMatcher(None, quote.lower(), passage.lower()).ratio()
        if score > best_score:
            best_score, best_passage = score, passage
    return best_score, best_passage


def check_quote(quote, page_text):
    """Returns (result code, note)."""
    if quote in " ".join(page_text.split()):
        return "EXACT", ""
    if normalise(quote) in normalise(page_text):
        return "TYPOGRAPHY", "same words, different punctuation style"
    if normalise(quote).lower() in normalise(page_text).lower():
        return "CASE", "same words, different capital letters"
    score, passage = closest_passage(normalise(quote), normalise(page_text))
    return "NOT FOUND", f"closest ({score:.0%} similar): {passage}"
