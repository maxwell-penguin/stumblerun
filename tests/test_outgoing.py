"""Forms that show success but send nothing."""

import json

import pytest

from stumblerun.agent import run_agent
from stumblerun.browser import BrowserSession
from stumblerun.outgoing import UNREADABLE, carried, readable

from test_browser import chromium, decide, url  # noqa: F401  (fixtures)

TITLE = "No request was seen sending this form's data"


def submit(browser, how="click", name="Zelda Quill", email="zelda@example.com"):
    def act(action, label, **extra):
        browser.act(decide(browser.observe(), action, label, **extra))

    if name:
        act("type", "Name", text=name)
    if how == "click":
        if email:
            act("type", "Email", text=email)
        act("click", "Send")
    else:
        act("type", "Email", text=email, submit=True)


@pytest.fixture
def open_page(url, chromium, tmp_path):
    def opener(name):
        return BrowserSession(chromium, url.replace("page.html", f"{name}.html"), tmp_path)
    return opener


@pytest.mark.parametrize("how", ["click", "enter"])
def test_fake_success_is_reported(open_page, how):
    with open_page("fake_success") as browser:
        submit(browser, how)
        assert browser.unsent.endswith("/fake_success.html")


@pytest.mark.parametrize("name", ["real_post", "fetch_submit"])
@pytest.mark.parametrize("how", ["click", "enter"])
def test_data_that_is_sent_is_not_reported(open_page, name, how):
    with open_page(name) as browser:
        submit(browser, how)
        assert browser.unsent is None


def test_failed_validation_is_not_reported(open_page):
    with open_page("invalid_form") as browser:
        submit(browser, email="")
        assert browser.unsent is None


@pytest.mark.parametrize("script, reported", [
    ("navigator.sendBeacon('/b', who.value)", False),
    ("fetch('/q?n=' + encodeURIComponent(who.value))", False),
    ("setTimeout(() => fetch('/l', {method: 'POST', body: who.value}), 1500)", False),
    ("new Image().src = '/pixel.png?n=' + who.value", True),
    ("fetch('https://www.google-analytics.com/c?n=' + who.value, {mode: 'no-cors'})", True),
    ("fetch('/track', {method: 'POST', body: 'clicked'})", True),
])
def test_what_counts_as_sending(open_page, script, reported):
    with open_page("fake_success") as browser:
        browser.context.route("https://www.google-analytics.com/**", lambda route: route.fulfill(body=""))
        browser.page.evaluate(f"""() => document.querySelector('form').addEventListener(
            'submit', () => {{ const who = {{value: document.getElementById('who').value}}; {script}; }}, true)""")
        submit(browser)
        assert (browser.unsent is not None) == reported


def test_websocket_frame_counts(open_page):
    with open_page("fake_success") as browser:
        browser.page.evaluate("""() => {
            const socket = new WebSocket('ws://' + location.host + '/ws');
            document.querySelector('form').addEventListener(
              'submit', () => socket.send(JSON.stringify({n: document.getElementById('who').value})), true);
        }""")
        submit(browser)
        assert browser.page.evaluate("document.querySelector('form') !== null")
        assert browser.unsent is None


def test_data_sent_while_typing_is_not_reported(open_page):
    with open_page("fake_success") as browser:
        browser.page.evaluate("""() => document.getElementById('who').addEventListener(
            'change', e => fetch('/draft', {method: 'POST', body: e.target.value}))""")
        submit(browser)
        assert browser.unsent is None


class Script:
    tokens_in = tokens_out = 0

    def __init__(self, *actions):
        self.actions = list(actions)

    def decide(self, goal, seen, history, timeout):
        action, label, text = self.actions.pop(0)
        return decide(seen, action, label, text=text)

    def group(self, notes, result, timeout):
        return []


def test_finding_is_added_by_code_and_holds_no_values(open_page, tmp_path):
    model = Script(("type", "Name", "Zelda Quill"), ("click", "Send", ""), ("done", None, ""))
    with open_page("fake_success") as browser:
        run_agent(browser, model, tmp_path, "send", browser.url)
    findings = json.loads((tmp_path / "findings.json").read_text())
    assert [(f["title"], f["steps"], f["source"]) for f in findings] == [(TITLE, [2], "code")]
    report = (tmp_path / "report.md").read_text()
    assert report.index(TITLE) < report.index("## Run")
    assert "does not show the data was lost" in report
    for name in ("report.md", "findings.json", "console.log", "network.log"):
        assert "Zelda" not in (tmp_path / name).read_text(), name


def test_matching():
    sent = [readable("http://a/x?m=Zo%C3%AB+B"), readable("", '{"d": {"n": "l1\\nline two"}}')]
    assert carried(["Zoë B"], sent) and carried(["l1\r\nline two"], sent)
    assert carried(["absent"], sent) is False
    assert carried(["ab"], sent) is None  # too short to search for
    assert carried(["absent"], sent + [UNREADABLE]) is None


def test_short_lived_success_message_is_still_seen(open_page):
    with open_page("fake_success") as browser:
        browser.page.evaluate("""() => document.querySelector('form').addEventListener(
            'submit', () => setTimeout(() => out.textContent = '', 1800))""")
        submit(browser)
        assert browser.unsent
