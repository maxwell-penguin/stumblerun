"""Real Chromium against tests/page.html, served on localhost."""

import base64
import threading
import time
from functools import partial
from hashlib import sha1
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from stumblerun.agent import run_agent
from stumblerun.browser import Blocked, BrowserSession


@pytest.fixture(scope="module")
def url():
    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/ws":
                return super().do_GET()
            # Just enough of a WebSocket server: accept, then swallow frames.
            key = self.headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            self.protocol_version = "HTTP/1.1"
            self.send_response(101)
            self.send_header("upgrade", "websocket")
            self.send_header("connection", "Upgrade")
            self.send_header("sec-websocket-accept", base64.b64encode(sha1(key.encode()).digest()).decode())
            self.end_headers()
            while self.connection.recv(4096):
                pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            self.send_response(200)
            self.send_header("content-type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h1>Received, thank you</h1>")

    handler = partial(Handler, directory=Path(__file__).parent)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/page.html"
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module")
def chromium():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser
        browser.close()


def find(seen, label):
    return next(e["id"] for e in seen["elements"] if f'"{label}' in e["desc"])


def decide(seen, action, label=None, **extra):
    return {"action": action, "element": find(seen, label) if label else 0, "text": "",
            "submit": False, "direction": "down", "why": "test", "confusion": "", **extra}


class ScriptedModel:
    tokens_in = tokens_out = 0

    def __init__(self):
        self.script = [("type", "Your name", "Sam"), ("type", "Password", "hunter2"),
                       ("click", "Sign in", ""), ("done", None, "")]

    def decide(self, goal, seen, history, timeout):
        if len(self.script) == 1:
            assert "Hello Sam" in seen["text"]
        action, label, text = self.script.pop(0)
        return decide(seen, action, label, text=text)


def test_full_run_on_local_page(url, chromium, tmp_path):
    with BrowserSession(chromium, url, tmp_path) as browser:
        assert run_agent(browser, ScriptedModel(), tmp_path, "sign in", url) == "done"
    assert (tmp_path / "trace.zip").stat().st_size > 0
    assert list((tmp_path / "video").glob("*.webm"))
    for name in ("steps.jsonl", "report.md"):
        assert "hunter2" not in (tmp_path / name).read_text()


def test_observe_and_safety(url, chromium, tmp_path):
    with BrowserSession(chromium, url, tmp_path) as browser:
        seen = browser.observe()
        assert "Welcome" in seen["text"]
        assert "hidden secret" not in seen["text"] and "Bottom of page" not in seen["text"]

        with pytest.raises(Blocked, match="Safety"):
            browser.act(decide(seen, "click", "Delete account"))
        with pytest.raises(Blocked, match="DELETE request"):
            browser.act(decide(browser.observe(), "click", "Tidy up"))
        with pytest.raises(Blocked, match="leaving the domain"):
            browser.act(decide(browser.observe(), "click", "Partner site"))
        assert browser.observe()["url"] == url

        with pytest.raises(RuntimeError, match="Nothing visibly changed"):
            browser.act(decide(browser.observe(), "click", "Dead button"))
        with pytest.raises(Blocked, match="left the app"):
            browser.act(decide(browser.observe(), "back"))
        assert browser.observe()["url"] == url

        for _ in range(3):
            browser.act(decide(browser.observe(), "scroll"))
        assert "Bottom of page" in browser.observe()["text"]


def test_numbers_stay_with_their_elements_if_the_page_changes(url, chromium, tmp_path):
    with BrowserSession(chromium, url, tmp_path) as browser:
        seen = browser.observe()
        browser.page.evaluate("document.body.insertAdjacentHTML('afterbegin', '<button>Late</button>')")
        browser.act(decide(seen, "type", "Your name", text="Sam"))
        assert browser.page.input_value("#who") == "Sam"


def test_styled_checkboxes_are_listed_and_named(url, chromium, tmp_path):
    page = url.replace("page.html", "checkboxes.html")
    with BrowserSession(chromium, page, tmp_path) as browser:
        def controls():
            return [e["desc"] for e in browser.observe()["elements"]
                    if "[checkbox]" in e["desc"] or "[radio]" in e["desc"]]

        assert controls() == [
            'input[checkbox] "Toggle" in "Buy milk" (unchecked)',
            'input[checkbox] "Toggle" in "Walk dog" (unchecked)',
            'input[checkbox] "" in "Water plants" (unchecked)',
            'input[checkbox] "Email me news" (unchecked)',
            'input[checkbox] "Dark mode" (unchecked)',
            'input[radio] "Large size" (unchecked)',
            'input[checkbox] "Select" in "alice@example.com Select" (unchecked)',
            'input[checkbox] "Select" in "bob@example.com Select" (unchecked)',
            'input[checkbox] "Delete my account" (unchecked)',
        ]
        assert not any("ghost" in e["desc"] for e in browser.observe()["elements"])

        def click(part):
            seen = browser.observe()
            number = next(e["id"] for e in seen["elements"] if part in e["desc"])
            browser.act({"action": "click", "element": number})

        for part in ("Walk dog", "Water plants", "Email me news", "Dark mode", "Large size", "bob@"):
            click(part)
        assert [d.endswith("(checked)") for d in controls()] == [
            False, True, True, True, True, True, False, True, False]
        with pytest.raises(Blocked, match="Safety"):
            click("Delete my account")


def test_validation_messages_reach_the_model(url, chromium, tmp_path):
    page = url.replace("page.html", "validation.html")
    with BrowserSession(chromium, page, tmp_path) as browser:
        seen = browser.observe()
        assert seen["new_text"] == []
        browser.act(decide(seen, "click", "Create account"))
        seen = browser.observe()

        def note(label):
            return next(e["note"] for e in seen["elements"]
                        if f'"{label}"' in e["desc"] and not e["desc"].startswith("label"))

        assert note("Name") == 'newly shown after your click: "Required"'
        assert note("Email") == 'newly shown after your click: "Required"'
        assert note("City") == note("Bio") == ""
        assert note("Code") == 'message: "Six digits from your invite"'
        assert note("First") == note("Last") == note("Create account") == ""
        assert seen["new_text"] == ["Required", "Required", "2 fields need attention"]
        everything = str([(e["desc"], e["note"]) for e in seen["elements"]])
        assert "HIDDEN" not in everything + seen["text"]


def test_invalid_fields_are_marked(url, chromium, tmp_path):
    page = url.replace("page.html", "validation.html")
    with BrowserSession(chromium, page, tmp_path) as browser:
        browser.page.evaluate("""() => {
            document.getElementById('name').setAttribute('aria-invalid', 'true');
        }""")
        browser.page.fill("#email", "not-an-email")
        browser.page.press("#email", "Tab")
        seen = browser.observe()
        notes = {e["desc"].split('"')[1]: e["note"] for e in seen["elements"]}
        assert notes["Name"] == notes["Email"] == "[invalid]"
        assert notes["City"] == ""


def test_required_field_is_marked_only_after_a_failed_submit(url, chromium, tmp_path):
    page = url.replace("page.html", "required.html")
    with BrowserSession(chromium, page, tmp_path) as browser:
        def note(label):
            seen = browser.observe()
            return next(e["note"] for e in seen["elements"] if e["desc"].startswith(f'input "{label}"'))

        assert note("Native") == note("Custom") == ""
        assert note("Flagged") == "[invalid]"  # aria-invalid needs no interaction

        browser.act(decide(browser.observe(), "click", "Send native"))
        assert (note("Native"), note("Custom")) == ("[invalid]", "")
        browser.act(decide(browser.observe(), "click", "Send custom"))
        assert note("Custom") == "[invalid]"

        browser.act(decide(browser.observe(), "type", "Native", text="filled"))
        assert note("Native") == ""


def test_waits_for_smooth_scrolling_to_finish(url, chromium, tmp_path):
    page = url.replace("page.html", "smooth.html")
    with BrowserSession(chromium, page, tmp_path) as browser:
        browser.act(decide(browser.observe(), "click", "Reserve"))
        seen = browser.observe()
        assert browser.page.evaluate("scrollY") == browser.page.evaluate("booking.offsetTop")
        assert any('"Guest name"' in e["desc"] for e in seen["elements"])


def test_waiting_for_a_page_that_never_stops_moving_is_limited(url, chromium, tmp_path):
    with BrowserSession(chromium, url, tmp_path) as browser:
        browser.page.evaluate("""() => setInterval(() => {
            document.querySelector('h1').style.marginLeft = (performance.now() % 500) + 'px';
        }, 16)""")
        start = time.monotonic()
        browser._settle()
        assert 2.5 < time.monotonic() - start < 6


def notes_by_label(seen):
    return {e["desc"].split('"')[1]: e["note"] for e in seen["elements"]
            if not e["desc"].startswith("label")}


def test_message_that_appears_after_a_click_is_labelled(url, chromium, tmp_path):
    page = url.replace("page.html", "newmessage.html")
    with BrowserSession(chromium, page, tmp_path) as browser:
        browser.act(decide(browser.observe(), "click", "Send"))
        notes = notes_by_label(browser.observe())
        assert notes["Message"] == 'newly shown after your click: "Tell us about your request."'
        # Old help text stays ordinary, even beside a new error.
        assert notes["Nickname"] == 'message: "Shown to others"'
        assert notes["Email"] == ('message: "We never share it" '
                                  'newly shown after your click: "Enter an email."')
        assert "[invalid]" not in str(notes)

        # The label is only for the look straight after the click.
        browser.act(decide(browser.observe(), "type", "Nickname", text="Sam"))
        assert notes_by_label(browser.observe())["Message"] == 'message: "Tell us about your request."'


def test_help_text_from_focus_or_typing_is_not_labelled(url, chromium, tmp_path):
    page = url.replace("page.html", "newmessage.html")
    with BrowserSession(chromium, page, tmp_path) as browser:
        browser.act(decide(browser.observe(), "type", "Code", text="1"))
        assert notes_by_label(browser.observe())["Code"] == 'message: "Six digits"'

    with BrowserSession(chromium, page, tmp_path) as browser:
        seen = browser.observe()
        number = next(e["id"] for e in seen["elements"] if e["desc"] == 'input "Code"')
        browser.act({"action": "click", "element": number})  # clicking it focuses it
        assert notes_by_label(browser.observe())["Code"] == 'message: "Six digits"'


class Recorder:
    """Plays a script and keeps the history it was shown before the last step."""
    tokens_in = tokens_out = 0

    def __init__(self, *script):
        self.script, self.history = list(script), []

    def decide(self, goal, seen, history, timeout):
        self.history = [dict(h) for h in history]
        action, label = self.script.pop(0)
        return decide(seen, action, label)


def test_history_keeps_what_a_click_made_appear_after_scrolling_away(url, chromium, tmp_path):
    page = url.replace("page.html", "newmessage.html")
    model = Recorder(("click", "Send"), ("scroll", None), ("scroll", None), ("done", None))
    with BrowserSession(chromium, page, tmp_path) as browser:
        run_agent(browser, model, tmp_path, "send", page)
        assert not any("Message" in e["desc"] for e in browser.observe()["elements"])  # out of view

    click, *scrolls = model.history
    assert click["appeared"] == [
        'under "Message" (empty): "Tell us about your request."',
        'under "Email" (empty): "Enter an email."',
    ]  # and nothing for the help text that was already there
    assert not any(h.get("appeared") for h in scrolls)


def test_history_has_nothing_for_unchanged_help_text(url, chromium, tmp_path):
    page = url.replace("page.html", "newmessage.html")
    model = Recorder(("click", "Nickname"), ("click", "Code"), ("done", None))
    with BrowserSession(chromium, page, tmp_path) as browser:
        run_agent(browser, model, tmp_path, "look", page)
    assert [h.get("appeared") for h in model.history] == [None, None]


def test_text_that_vanishes_before_the_observation_is_kept(url, chromium, tmp_path):
    with BrowserSession(chromium, url.replace("page.html", "vanish.html"), tmp_path) as session:
        seen = session.observe()
        session.act({"action": "click", "element": find(seen, "Send")})
        seen = session.observe()
        assert "Thanks!" not in seen["text"]  # already gone
        assert seen["appeared"] == ['"Thanks! Your message has been received." (gone now)']

        # A click whose only effect vanishes is not a failed click.
        session.act({"action": "click", "element": find(seen, "Save")})
        assert session.observe()["appeared"] == ['"Saved your choice." (gone now)']

        session.act({"action": "type", "element": find(seen, "Name"), "text": "Ann", "submit": True})
        assert session.observe()["appeared"] == ['"Thanks! Your message has been received." (gone now)']


def test_scrolled_in_and_unchanged_text_is_not_recorded(url, chromium, tmp_path):
    with BrowserSession(chromium, url.replace("page.html", "vanish.html"), tmp_path) as session:
        seen = session.observe()
        session.act({"action": "click", "element": find(seen, "Jump down")})
        seen = session.observe()
        assert "Far down the page" in seen["text"] and seen["appeared"] == []
