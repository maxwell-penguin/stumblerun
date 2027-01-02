# Stumblerun

An AI tester that uses a web app like a first-time user, records the run, and
reports where it got stuck.

## Setup

Python 3.11 or newer (use `python3.12` etc. if `python3` is older).

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
playwright install chromium
cp .env.example .env     # then put your ANTHROPIC_API_KEY in .env
```

## Run

```sh
stumblerun run --url https://your-app.example --goal "Create a project" --max-steps 20
pytest
```

Run it from the folder that holds `.env`. Exit code: 0 goal reached, 1 goal not
reached, 2 the run could not start or crashed.

A run stops on: done, stuck, the step limit, 5 minutes, or the same action
failing 3 times. A click or scroll that changes nothing on screen counts as a
failure.

## Output: `runs/<session-id>/`

`report.md`, `findings.json`, `steps.jsonl`, `console.log`, `network.log`, `trace.zip`
(open with `playwright show-trace runs/<id>/trace.zip`), `video/`.

After the run, one extra model call groups the confusion notes into findings
(title, severity, steps, URL) shown at the top of `report.md`. Titles and
severity are the model's judgement; raw notes stay in `steps.jsonl`. If the call
fails, the report lists the notes step by step and there is no `findings.json`.

## Layout defects from screenshots

Each distinct view the agent sees is saved to `screenshots/step-N.png` (identical
pixels are skipped; at most 20). After the run, one extra model call looks at them
and reports only clear defects: overlapping text, clipped content, controls
spilling out. These appear in the findings marked `[from screenshots]`. Cost is
about 1,500 input tokens per distinct view plus about 500 (measured: 2 views = 3,499
input, 161 output). Cut-off at the window edge is treated as scrolling, not a defect.
`STUMBLERUN_LIVE=1 pytest` also runs a live check on `tests/overlap.html` and
`tests/clean.html`.

## Forms that send nothing

After a click or Enter submits a `<form>` and new text appears, the report adds
"No request was seen sending this form's data" if no fetch, XHR, navigation,
beacon or WebSocket message carried any of the entered values (images, fonts and
known analytics hosts are ignored). This comes from code, not the model, and does
**not** show the data was lost: an app may save it in the browser. It can be
wrong if the data is encoded or sent much later, or if a validation error is not
tied to a field. Script-only "forms" without a submit event are not checked.

## Scoring against a human answer key

Write one key per flow, from what real people hit:

```json
{"flow": "reserve a table",
 "problems": [{"id": "P1", "description": "Message is required but not marked", "people": 3}]}
```

```sh
stumblerun score --key keys/reserve.json --runs runs/<id1> runs/<id2>
```

The first call asks the model to propose matches, writes `<key>.matches.json` beside the
key (`keys/reserve.json` gives `keys/reserve.matches.json`; or use `--matches <file>`)
and stops. Each key has its own file, so ids like `P1` never collide between keys. Review it: fix any `matches`, and where it
is empty set `"label"` to `"false"` or `"missed"` (real, but not in the key). Run
the same command again to score. That uses your file and calls no model; only runs
not yet in the file get new proposals.

- Precision: findings matched or labelled `missed`, out of all findings.
- Recall: key problems matched, out of all key problems. `missed` findings do not
  change it.
- Averages are over runs, not pooled. A run with no findings has no precision.

Do not put passwords in keys; only `password: x` or `password=x` forms are redacted.

## Use test accounts only

Everything the agent types is masked in `steps.jsonl`, `report.md`,
`findings.json`, `console.log`, `network.log` and terminal output. A typed value
becomes `[typed 7 chars]` (field name and length stay, so you can debug) and a
typed password becomes `[REDACTED]`. It is masked wherever it appears in those
files: in the goal, the model's reasoning, URL query strings and page text it
quotes, in plain, URL-encoded or JSON-escaped form, ignoring case. The model still
sees everything during the run; only what is saved or printed is masked.
`--keep-values` turns this off for typed values (passwords stay masked).

Limits: values shorter than 4 characters and dropdown choices are not masked; a
value the page reformats (for example a phone number with added dashes) is not
recognised; a value in the goal that the agent never typed is not masked (only
`password: x` forms are).

**The video, the trace (`trace.zip`) and the screenshots are not masked.** They
show the page as it was, and the trace records typed values and request bodies,
passwords included. Page
text, the goal (with any credentials in it) and what you type are also sent to
the Anthropic API.

## Safety limits

- Top-level navigation off the starting host is blocked (`www.` is ignored; other
  subdomains count as off-domain). Third-party scripts and embeds still load.
- Clicks that look like paying or deleting (by label and attributes), card
  fields, HTTP `DELETE` requests and confirm dialogs are blocked.
- This is a heuristic, **not a guarantee**. A button labelled "OK" that deletes
  data through a `POST` will get through. Point it at test data.
- Iframes and shadow DOM are not seen.
