"""GH#48: the log scrubber redacts a tokenized URL, and that redaction must not be weakened.

History: the web dashboard's launcher logged ``http://localhost:PORT/?token=...`` and the scrubber
redacted it, so the fix printed the URL straight to stdout. UX-TUI-1 deleted the web dashboard (and
with it the server, the token and the print), so the two tests that read the server are gone. What
still applies is the scrubber itself: it redacts a tokenized URL and a bare token, so nothing in
the tree can log a live credential unredacted.
"""
from __future__ import annotations

_TOKEN = "Ab3xY9zQ7mK2pL5vN8wR4tE6uI0oS1dF"  # 32 chars, matches the {20,} pattern


def test_the_scrubber_really_would_redact_this_url():
    """Guards the guard: if the pattern stopped matching, the rest is vacuous."""
    from llm_router.secret_scrubber import scrub_text

    url = f"http://localhost:7337/?token={_TOKEN}"
    scrubbed = scrub_text(f"url={url}")
    assert "REDACTED" in scrubbed and _TOKEN not in scrubbed, (
        f"the scrubber no longer redacts a tokenized URL — re-check this issue: {scrubbed}"
    )


def test_scrubber_is_not_weakened():
    """The fix must not carve a hole in redaction to solve a UX problem."""
    from llm_router.secret_scrubber import scrub_text

    for probe in (
        f"token={_TOKEN}",
        f'"token": "{_TOKEN}"',
        f"OPENAI_API_KEY=sk-{'a' * 40}",
    ):
        scrubbed = scrub_text(probe)
        assert "REDACTED" in scrubbed, f"redaction regressed for: {probe} -> {scrubbed}"
