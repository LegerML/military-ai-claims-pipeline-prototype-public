"""
web.py - downloads one web address and reports what happened.

It never raises an error: a failed download is a result to record
("could not access", with the reason), not something to hide.
"""

import urllib.error
import urllib.request

# Some sites refuse requests without a browser-like name. This name says
# honestly what is asking.
USER_AGENT = "Mozilla/5.0 (research prototype: military-ai-claims-pipeline)"


def get(url, timeout=60):
    """Downloads `url`.

    Returns (http_status, body_text, error_note):
        http_status  a number such as 200 or 429, or None if no answer came
        body_text    the answer as text ("" if there was none)
        error_note   "" when the download worked, otherwise a short reason
    """
    answer = fetch(url, timeout=timeout)
    return answer["status"], answer["body"], answer["error"]


def fetch(url, data=None, headers=None, timeout=60):
    """Downloads `url`, or sends `data` to it (a POST) when data is given.

    Redirects are followed. Returns a dict with:
        status     a number such as 200 or 429, or None if no answer came
        body       the answer as text ("" if there was none)
        error      "" when it worked, otherwise a short reason
        final_url  the address after any redirects
        content_type  what the server says the answer is, e.g. "text/html" ("" if unknown)
    """
    request = urllib.request.Request(
        url, data=data.encode("utf-8") if data is not None else None,
        headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            body = response.read().decode(charset, errors="replace")
            return {"status": response.status, "body": body, "error": "",
                    "final_url": response.url,
                    "content_type": response.headers.get_content_type() or ""}
    except urllib.error.HTTPError as error:  # the server answered with an error code
        body = error.read().decode("utf-8", errors="replace")
        return {"status": error.code, "body": body, "error": f"HTTP {error.code}",
                "final_url": error.url, "content_type": error.headers.get_content_type() or ""}
    except Exception as error:  # no answer at all: offline, timeout, bad address...
        return {"status": None, "body": "", "error": f"{type(error).__name__}: {error}",
                "final_url": url, "content_type": ""}
