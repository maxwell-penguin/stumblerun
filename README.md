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

## Use test accounts only

Typed passwords are removed from `steps.jsonl`, `report.md`, `console.log`,
`network.log` and terminal output. **The video and the trace are not redacted**:
the trace records typed values and request bodies, passwords included. Page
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
