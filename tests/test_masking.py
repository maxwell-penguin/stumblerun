import json

import pytest

from stumblerun.agent import run_agent
from stumblerun.browser import BrowserSession
from test_browser import chromium, find, url  # noqa: F401  (fixtures and helpers)

VALUE = "zebra-4417 q&a"  # recognisable, with characters that change when URL-encoded


class Typist:
    tokens_in = tokens_out = 0

    def __init__(self):
        self.script = [("type", "Query"), ("click", "Search"), ("done", None)]

    def decide(self, goal, seen, history, timeout):
        action, label = self.script.pop(0)
        element = find(seen, label) if label else 0
        if action == "done":  # the page now echoes the value back
            assert VALUE in seen["text"]  # the model still sees it
        return {"action": action, "element": element, "text": VALUE, "submit": False,
                "direction": "down", "why": f"typing {VALUE}",
                "confusion": f"The page repeats {VALUE} on screen" if action == "click" else ""}

    def group(self, notes, result, timeout):
        assert VALUE in json.dumps(notes)  # grouping sees the same as before: only passwords masked
        return [{"title": f"Echoes {VALUE}", "severity": "minor", "steps": [n["step"] for n in notes]}]


def saved_text(run_dir):
    return {p.name: p.read_text() for p in run_dir.iterdir() if p.suffix in (".md", ".json", ".jsonl", ".log")}


def run(url, chromium, tmp_path, **kwargs):
    page = url.replace("page.html", "echo.html")
    with BrowserSession(chromium, page, tmp_path) as browser:
        run_agent(browser, Typist(), tmp_path, f"Search for {VALUE}", page, **kwargs)
    return saved_text(tmp_path)


def test_typed_value_is_in_no_saved_text_file(url, chromium, tmp_path, capsys):
    files = run(url, chromium, tmp_path)
    for name in ("steps.jsonl", "report.md", "findings.json", "console.log", "network.log"):
        assert name in files
    everything = "".join(files.values()) + capsys.readouterr().out
    for form in (VALUE, VALUE.upper(), "zebra-4417%20q%26a", "zebra-4417+q%26a"):
        assert form.lower() not in everything.lower()
    assert "[typed 14 chars]" in files["steps.jsonl"]  # length kept, to debug with
    assert "Query" in files["steps.jsonl"]  # and the field name


def test_keep_values_turns_masking_off(url, chromium, tmp_path):
    files = run(url, chromium, tmp_path, keep_values=True)
    assert all(VALUE in files[n] for n in ("steps.jsonl", "report.md", "findings.json"))
    assert "searched " + VALUE in files["console.log"]
