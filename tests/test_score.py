import json

import pytest

from stumblerun import cli
from stumblerun.score import ScoreError, score

KEY = {"flow": "f", "problems": [
    {"id": "P1", "description": "Message required but unmarked", "people": 3},
    {"id": "P2", "description": "No time field", "people": 2},
    {"id": "P3", "description": "Party size is a range", "people": 1},
    {"id": "P4", "description": "Loading screen is slow", "people": 1}]}


class FakeModel:
    """Matches a finding titled "P1 ..." to P1; anything else to nothing."""
    tokens_in, tokens_out = 100, 20

    def __init__(self):
        self.calls = []

    def match(self, problems, findings, timeout):
        self.calls.append((problems, findings))
        return [{"finding": f["id"], "problems": [f["title"].split()[0]]} for f in findings]


def never():
    raise AssertionError("the model must not be called")


def make_run(root, name, titles, confusion="x", report="## Errors"):
    run = root / name
    run.mkdir()
    (run / "steps.jsonl").write_text(json.dumps({"step": 1, "confusion": confusion}) + "\n")
    (run / "report.md").write_text(f"# Stumblerun report\n\n{report}\n")
    if titles is not None:
        (run / "findings.json").write_text(json.dumps(
            [{"title": t, "severity": "major", "steps": [1], "url": "u"} for t in titles]))
    return run


@pytest.fixture
def setup(tmp_path):
    key = tmp_path / "key.json"
    key.write_text(json.dumps(KEY))
    runs = [make_run(tmp_path, "a", ["P1 a", "P2 b", "odd c"]),
            make_run(tmp_path, "b", ["P1 a", "new b", "P1 again", "odd d"]),
            make_run(tmp_path, "c", None, confusion="")]
    return key, runs, tmp_path / "key.matches.json"


def label(path, **labels):
    data = json.loads(path.read_text())
    for name, entries in data["runs"].items():
        for e in entries:
            if f"{name}_{e['id']}" in labels:
                e["label"] = labels[f"{name}_{e['id']}"]
    path.write_text(json.dumps(data))


def test_hand_checked_numbers(setup):
    key, runs, matches = setup
    model = FakeModel()
    code, text = score(key, runs, lambda: model)
    assert code == 1 and "Review them" in text and "precision" not in text
    assert len(model.calls) == 2  # run c has no findings

    code, text = score(key, runs, never)
    assert code == 1 and "3 finding(s)" in text and "precision" not in text

    label(matches, a_f3="false", b_f2="missed")
    code, text = score(key, runs, never)
    assert code == 1 and "1 finding(s)" in text and "b f4" in text  # one label still missing

    label(matches, b_f4="false")
    code, text = score(key, runs, never)
    assert code == 0
    # a: 2 matched of 3; P1, P2 of 4.  b: 2 matched + 1 missed of 4; only P1.  c: nothing.
    assert "a: precision 67% (2/3), recall 50% (2/4)" in text
    assert "b: precision 75% (3/4), recall 25% (1/4)" in text
    assert "c: precision n/a (0/0), recall 0% (0/4)" in text
    assert "precision: average 71%, range 67% to 75% (1 run(s) with no findings left out)" in text
    assert "recall: average 25%, range 0% to 50%" in text
    assert "P1: 2/3 runs, hit by 3 people" in text
    assert "P2: 1/3 runs" in text and "P3: 0/3 runs" in text


def test_your_edits_win(setup):
    key, runs, matches = setup
    score(key, runs, FakeModel)
    data = json.loads(matches.read_text())
    data["runs"]["a"][2].update(matches=["P3", "P4"])  # "odd c" covers two problems
    data["runs"]["a"][0].update(matches=[], label="false")  # reject a proposal
    matches.write_text(json.dumps(data))
    code, text = score(key, runs[:1], never)
    assert code == 0 and "a: precision 67% (2/3), recall 75% (3/4)" in text


def test_new_run_is_appended_without_touching_edits(setup):
    key, runs, matches = setup
    score(key, runs[:1], FakeModel)
    label(matches, a_f3="missed")
    model = FakeModel()
    score(key, runs[:2], lambda: model)
    assert len(model.calls) == 1
    assert json.loads(matches.read_text())["runs"]["a"][2]["label"] == "missed"


@pytest.mark.parametrize("change, message", [
    (lambda e: e.update(label="true"), "label must be"),
    (lambda e: e.update(label="false"), "label must be null when matched"),
    (lambda e: e.update(matches=["P9"]), "ids from the key"),
    (lambda e: e.update(title="rewritten"), "no longer agree"),
    (lambda e: e.pop("matches"), "malformed"),
])
def test_bad_edits_are_refused(setup, change, message):
    key, runs, matches = setup
    score(key, runs[:1], FakeModel)
    data = json.loads(matches.read_text())
    change(data["runs"]["a"][0])
    matches.write_text(json.dumps(data))
    with pytest.raises(ScoreError, match=message):
        score(key, runs[:1], never)


def test_removed_finding_is_refused(setup):
    key, runs, matches = setup
    score(key, runs[:1], FakeModel)
    data = json.loads(matches.read_text())
    del data["runs"]["a"][2]  # dropping the awkward one would raise precision
    matches.write_text(json.dumps(data))
    with pytest.raises(ScoreError, match="no longer agree"):
        score(key, runs[:1], never)


def test_ungrouped_run_is_refused_not_scored_as_empty(setup, tmp_path):
    key = setup[0]
    for name, titles in (("d", None), ("e", ["code only"])):
        run = make_run(tmp_path, name, titles, report="## Where it struggled")
        with pytest.raises(ScoreError, match="never grouped"):
            score(key, [run], never)


@pytest.mark.parametrize("bad", [
    {"problems": []}, {"problems": [{"id": "P1", "description": "d"}]},
    {"problems": [KEY["problems"][0]] * 2}, ["not a key"],
])
def test_bad_key_is_refused(setup, bad):
    setup[0].write_text(json.dumps(bad))
    with pytest.raises(ScoreError, match="answer key"):
        score(setup[0], setup[1], never)


def test_passwords_are_redacted_and_model_cannot_invent_ids(tmp_path):
    key = tmp_path / "key.json"
    key.write_text(json.dumps({"problems": [
        {"id": "P1", "description": "password: hunter2 rejected; password rules hidden", "people": 1}]}))
    run = make_run(tmp_path, "a", ["password=hunter2 too weak"])

    class Liar(FakeModel):
        def match(self, problems, findings, timeout):
            super().match(problems, findings, timeout)
            return [{"finding": "f1", "problems": ["P7"]}, {"finding": "f9", "problems": ["P1"]}]

    model = Liar()
    score(key, [run], lambda: model)
    saved = (tmp_path / "key.matches.json").read_text()
    assert "hunter2" not in saved + json.dumps(model.calls)
    assert "password rules hidden" in saved
    assert json.loads(saved)["runs"]["a"][0]["matches"] == []


def test_failed_matching_writes_nothing(setup):
    class Broken(FakeModel):
        def match(self, *args):
            raise RuntimeError("API down")

    with pytest.raises(ScoreError, match="API down"):
        score(setup[0], setup[1], Broken)
    assert not setup[2].exists()


def test_command_line(setup, monkeypatch, capsys, tmp_path):
    key, runs, matches = setup
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    monkeypatch.setattr(cli, "ClaudeModel", lambda name: FakeModel())
    argv = ["score", "--key", str(key), "--runs", *map(str, runs)]
    assert cli.main(argv) == 1
    label(matches, a_f3="false", b_f2="missed", b_f4="false")
    monkeypatch.delenv("ANTHROPIC_API_KEY")  # scoring needs no key
    assert cli.main(argv) == 0
    assert "average 71%" in capsys.readouterr().out


def test_each_key_has_its_own_matches_file(tmp_path):
    def write_key(name, text):
        path = tmp_path / name
        path.write_text(json.dumps({"problems": [{"id": "P1", "description": text, "people": 1}]}))
        return path

    one, two = write_key("one.json", "Message unmarked"), write_key("two.json", "Slow loading")
    run = make_run(tmp_path, "a", ["P1 x"])
    assert score(one, [run], FakeModel)[0] == 1
    assert score(two, [run], FakeModel)[0] == 1  # not mistaken for one.json's saved run
    assert json.loads((tmp_path / "one.matches.json").read_text())["problems"] == {"P1": "Message unmarked"}
    assert json.loads((tmp_path / "two.matches.json").read_text())["problems"] == {"P1": "Slow loading"}
    assert not (tmp_path / "matches.json").exists()
    for key in (one, two):
        code, text = score(key, [run], never)
        assert code == 0 and "Warning" not in text and "recall 100%" in text
