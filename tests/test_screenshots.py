import json
import os
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from stumblerun.agent import run_agent
from stumblerun.browser import BrowserSession
from stumblerun.model import ClaudeModel

PAGES = Path(__file__).parent


class ShotBrowser:
    console, network = [], []

    def __init__(self, pngs):
        self.pngs = list(pngs)

    def observe(self):
        return {"url": "http://app/", "text": "", "notices": [], "elements": []}

    def screenshot(self):
        return self.pngs.pop(0)

    def act(self, decision):
        pass


class LayoutModel:
    tokens_in = tokens_out = 0

    def __init__(self, defects):
        self.defects, self.sent = defects, None

    def decide(self, *args):
        self.tokens_in += 1
        return {"action": "click" if self.tokens_in < 4 else "done", "element": 1,
                "why": "x", "confusion": ""}

    def layout(self, shots, timeout):
        self.sent = [step for step, _ in shots]
        self.tokens_in += 50
        return self.defects


def test_repeats_are_skipped_and_defects_are_marked(tmp_path):
    model = LayoutModel([
        {"step": 3, "title": "Price  overlaps note", "severity": "major"},
        {"step": 2, "title": "repeat, never sent", "severity": "major"},  # not a step that was sent
        {"step": 99, "title": "invented step", "severity": "major"}])
    run_agent(ShotBrowser([b"a", b"a", b"b", b"b"]), model, tmp_path, "goal", "http://app/")
    assert model.sent == [1, 3]
    assert sorted(p.name for p in (tmp_path / "screenshots").iterdir()) == ["step-1.png", "step-3.png"]
    findings = json.loads((tmp_path / "findings.json").read_text())
    assert [(f["title"], f["steps"], f["source"]) for f in findings] == [
        ("Price overlaps note", [3], "screenshot")]
    report = (tmp_path / "report.md").read_text()
    assert "[from screenshots]" in report and "of which screenshots: 50 input" in report


def test_a_failed_review_does_not_lose_the_run(tmp_path):
    model = LayoutModel([])
    model.layout = lambda *a: 1 / 0
    assert run_agent(ShotBrowser([b"a"] * 4), model, tmp_path, "goal", "http://app/") == "done"
    assert not (tmp_path / "findings.json").exists()


@pytest.fixture(scope="module")
def shot_of():
    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch()

        def shot(name, tmp_path):
            with BrowserSession(chromium, (PAGES / name).as_uri(), tmp_path) as browser:
                return browser.screenshot()
        yield shot
        chromium.close()


def test_pages_give_real_png_screenshots(shot_of, tmp_path):
    overlap, clean = shot_of("overlap.html", tmp_path / "a"), shot_of("clean.html", tmp_path / "b")
    assert overlap[:4] == clean[:4] == b"\x89PNG" and overlap != clean


@pytest.mark.skipif(not os.environ.get("STUMBLERUN_LIVE"), reason="calls the API; set STUMBLERUN_LIVE=1")
def test_live_model_finds_the_overlap_and_not_the_clean_page(shot_of, tmp_path):
    model = ClaudeModel(os.environ.get("ANTHROPIC_MODEL") or "claude-sonnet-5-6")
    shots = [(1, shot_of("overlap.html", tmp_path / "a")), (2, shot_of("clean.html", tmp_path / "b"))]
    steps = {d["step"] for d in model.layout(shots, 120)}
    print("tokens", model.tokens_in, model.tokens_out)
    assert steps == {1}
